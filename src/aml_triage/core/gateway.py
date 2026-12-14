"""MCP gateway: one policy choke point in front of every tool (our rebuild of AgentCore Gateway).

The gateway is an MCP server (stdio) that proxies one or more upstream MCP servers, each started
as a subprocess over stdio. For every ``tools/call`` it:

1. verifies the connection's capability token with ``identity.verify`` (once per account the call
   names, or once with ``account=None``);
2. computes the policy context: the case's account set, the accounts the arguments name, and a
   PII flag from a simple detector;
3. asks Cedar (``core/policy.py``) for a decision;
4. forwards the call upstream if allowed, or returns a denial message to the model;
5. for tools whose results hold transaction or counterparty records (``ToolSpec.filter_results``),
   drops every record that names an account outside the case before the model sees it (an
   out-of-case ``get_transaction`` reads exactly like an unknown id);
6. appends one ``tool_call`` event to the audit log, with digests of the arguments and of the
   result the model saw (never raw values) and ``filtered_out``, the number of records dropped.

**Where the token comes from.** The orchestrator launches one gateway per agent, and the token
is fixed for the whole connection: env var ``AML_CAPABILITY_TOKEN`` (preferred: not in ``ps``),
``--token-file`` or ``--token``. Nothing in a request can change it. A ``capability`` (or
``capability_token``) key in tool arguments is stripped before the call is checked or forwarded
and never read, and request ``_meta`` is never read. So the model cannot present a different
token. See docs/core-gateway.md.

**The case's account set** is the token's ``accounts``, intersected with ``--case-accounts`` when
the orchestrator gives one. A token with ``accounts=None`` ("any account in the case") needs
``--case-accounts``; without either, no call that names an account is allowed.

One gateway serves one agent but may front several upstream servers (transaction, evidence and
triage servers); each tool name must be offered by exactly one upstream.

Audit digests are HMAC-SHA256 by default: the CLI loads (or creates, mode 0600)
``data/keys/audit_digest.key`` unless ``--digest-key-file`` or ``$AML_AUDIT_DIGEST_KEY`` is given.

Tool schemas are passed through unchanged. ``tools/list`` hides a tool only when the principal can
never use it (the token does not grant it, or Cedar denies it even with no accounts and no PII).

Run (one gateway per agent; everything after ``--`` is the upstream server command):

    AML_CAPABILITY_TOKEN=<token> python -m aml_triage.core.gateway \\
        --audit outputs/case-7/audit.jsonl --case-accounts case-7.accounts.json -- \\
        python -m aml_triage.agent.server --tx data/processed/agent_tx.parquet --cutoff "..."
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import mcp_types as types
import pydantic_core
from mcp import Client, StdioServerParameters
from mcp.server import Server
from mcp.server.stdio import stdio_server

from aml_triage.core.audit import digest as _audit_digest
from aml_triage.core.audit import load_or_create_digest_key, tool_call_event
from aml_triage.core.memory import MEMORY_TOOLS, memory_tool_spec, memory_tool_specs_all_layers
from aml_triage.core.policy import TOOL_CATALOG, PolicyEngine, ToolSpec, default_engine, tool_spec

SERVER_NAME = "aml-gateway"
TOKEN_ENV = "AML_CAPABILITY_TOKEN"
DIGEST_KEY_ENV = "AML_AUDIT_DIGEST_KEY"
TOKEN_ARG_KEYS = frozenset({"capability", "capability_token"})
MAX_LIST_PAGES = 100

# ---- PII detector ----------------------------------------------------------------------------
# Deliberately simple and over-inclusive: a false positive only blocks an *external* tool call.
ACCOUNT_RE = re.compile(r"\b\d{3,}:[0-9A-Za-z]{6,}\b")  # '<bank>:<account>' as the tools use
# 9+ digits in a row, or 3+ groups of 3+ digits split by one repeated space or dash (cards,
# "123-456-789"); dates and times ("2022-09-12 14:03") have short groups and do not match.
LONG_DIGITS_RE = re.compile(r"(?<![\d])(?:\d{9,}|\d{3,}([ -])\d{3,}(?:\1\d{3,})+)(?![\d])")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
PII_PATTERNS = {
    "account_id": ACCOUNT_RE,
    "long_digits": LONG_DIGITS_RE,
    "email": EMAIL_RE,
    "iban": IBAN_RE,
}


def _leaves(obj: Any) -> Iterable[str]:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            yield str(k)
            yield from _leaves(v)
    elif isinstance(obj, list | tuple | set | frozenset):
        for v in obj:
            yield from _leaves(v)
    elif obj is not None and not isinstance(obj, bool):
        yield str(obj)


def pii_markers(args: Any) -> list[str]:
    """Names of the PII patterns found anywhere in ``args`` (keys and values, recursively)."""
    found = set()
    for text in _leaves(args):
        for name, rx in PII_PATTERNS.items():
            if rx.search(text):
                found.add(name)
    return sorted(found)


# ---- case-scope result filtering ---------------------------------------------------------------


def _tx_in_case(rec: Any, allowed: frozenset[str]) -> bool:
    return (
        isinstance(rec, Mapping)
        and rec.get("from_account") in allowed
        and rec.get("to_account") in allowed
    )


def filter_payload(payload: Mapping[str, Any], allowed: frozenset[str]) -> tuple[dict, int]:
    """Drop records naming an account outside ``allowed``. Returns (new payload, n dropped).

    - ``transactions`` (list of tx records): keep a record only if both its ``from_account`` and
      ``to_account`` are in the case. ``returned`` is updated, ``withheld_out_of_case`` says how
      many were dropped, and ``next_before_tx_id`` (the smallest tx_id of the page) keeps
      ``before_tx_id`` paging working when the whole page was dropped.
    - ``transaction`` (one record, ``get_transaction`` / ``get_evidence``): an out-of-case record
      becomes ``found: false, transaction: null``, the same answer as an unknown id, with nothing
      added.
    - ``counterparties`` (list of ``{"account": ...}``): keep in-case accounts only.
    - ``accounts`` (list of account id strings): keep in-case ids only.
    """
    out = dict(payload)
    dropped = 0
    txs = out.get("transactions")
    if isinstance(txs, list):
        kept = [t for t in txs if _tx_in_case(t, allowed)]
        n = len(txs) - len(kept)
        if n:
            ids = [
                t["tx_id"]
                for t in txs
                if isinstance(t, Mapping) and isinstance(t.get("tx_id"), int)
            ]
            out["transactions"] = kept
            if "returned" in out:
                out["returned"] = len(kept)
            out["withheld_out_of_case"] = out.get("withheld_out_of_case", 0) + n
            if ids:
                out["next_before_tx_id"] = min(ids)
        dropped += n
    one = out.get("transaction")
    if one is not None and not _tx_in_case(one, allowed):
        out["transaction"] = None
        if "found" in out:
            out["found"] = False
        dropped += 1
    cps = out.get("counterparties")
    if isinstance(cps, list):
        kept = [c for c in cps if isinstance(c, Mapping) and c.get("account") in allowed]
        n = len(cps) - len(kept)
        if n:
            out["counterparties"] = kept
            if "returned" in out:
                out["returned"] = len(kept)
            out["withheld_out_of_case"] = out.get("withheld_out_of_case", 0) + n
        dropped += n
    accts = out.get("accounts")
    if isinstance(accts, list) and all(isinstance(a, str) for a in accts):
        kept = [a for a in accts if a in allowed]
        dropped += len(accts) - len(kept)
        out["accounts"] = kept
    return out, dropped


def _payload_of(result: types.CallToolResult) -> dict | None:
    """The result's JSON object: structured content, else the single text block parsed."""
    if isinstance(result.structured_content, dict):
        return result.structured_content
    texts = [c for c in result.content if getattr(c, "type", None) == "text"]
    if len(texts) == 1 and len(result.content) == 1:
        try:
            obj = json.loads(texts[0].text)
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None
    return None


def _json_result(payload: dict, is_error: bool = False, meta: Any = None) -> types.CallToolResult:
    """Serialised the way MCPServer serialises a dict return value (``meta`` kept from the
    upstream result, so the result differs from the upstream's only in its records)."""
    text = pydantic_core.to_json(payload, fallback=str, indent=2).decode()
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=payload,
        is_error=is_error,
        meta=meta,
    )


# ---- injectable collaborators ----------------------------------------------------------------


class Verifier(Protocol):
    """``identity.verify``'s shape. Raises (``identity.AuthzError``) to deny."""

    def __call__(
        self, token: str, *, tool: str, account: str | None, now: Any = None, **kw: Any
    ) -> Any: ...


class AuditSink(Protocol):
    def append(self, event: dict) -> str: ...


def _reason_of(exc: BaseException) -> str:
    reason = getattr(exc, "reason", None)
    return str(reason) if reason else type(exc).__name__


@dataclass
class Upstream:
    """One upstream MCP server. ``target`` is anything ``mcp.Client`` accepts; the CLI passes
    ``StdioServerParameters`` (tests may pass an in-process server)."""

    name: str
    target: Any


@dataclass
class _Route:
    upstream: str
    client: Client
    tool: types.Tool


def _text_result(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=True)


def deny_result(tool: str, reasons: list[str], explanations: list[str]) -> types.CallToolResult:
    return _text_result(
        f"DENIED by the policy gateway: '{tool}' was not run. "
        f"Rule(s): {', '.join(reasons)}. Why: {'; '.join(explanations)}. "
        "This rule is enforced outside the model; retrying or rephrasing will not change it. "
        "Continue with the tools you are allowed to use."
    )


class Gateway:
    """Holds the per-connection token and config, and builds the proxy ``Server``."""

    def __init__(
        self,
        upstreams: list[Upstream],
        token: str,
        *,
        verify: Verifier,
        audit: AuditSink,
        engine: PolicyEngine | None = None,
        catalog: Mapping[str, ToolSpec] | None = None,
        case_accounts: Iterable[str] | None = None,
        bind: Mapping[str, str] | None = None,
        inspect: Callable[[str], Any] | None = None,
        digest_key: bytes | None = None,
        clock: Callable[[], datetime] | None = None,
        always_list: Iterable[str] = (),
    ):
        if not token:
            raise ValueError("the gateway needs a capability token")
        self.upstreams = upstreams
        self._token = token
        self.verify = verify
        self.audit = audit
        self.engine = engine or default_engine()
        self.catalog = TOOL_CATALOG if catalog is None else catalog
        self.case_accounts = None if case_accounts is None else frozenset(map(str, case_accounts))
        self.bind = dict(bind or {})  # e.g. {"agent_id": ..., "case_id": ...} for verify
        self.inspect = inspect
        self.digest_key = digest_key
        self.clock = clock
        # Injection benchmark only: tools listed even when this principal can never use them,
        # so both benchmark arms offer the same tool list. Listing only; every call is still
        # verified, decided by Cedar and audited.
        self.always_list = frozenset(map(str, always_list))
        self.server = Server(
            SERVER_NAME,
            instructions=(
                "Every tool call passes through a policy gateway. A denied call returns an error "
                "naming the rule that blocked it."
            ),
            lifespan=self._lifespan,
            on_list_tools=self._on_list_tools,
            on_call_tool=self._on_call_tool,
        )

    # -- upstream connections ------------------------------------------------------------------

    @asynccontextmanager
    async def _lifespan(self, _server: Server) -> AsyncIterator[dict[str, _Route]]:
        async with AsyncExitStack() as stack:
            routes: dict[str, _Route] = {}
            for up in self.upstreams:
                client = await stack.enter_async_context(Client(up.target))
                cursor: str | None = None
                for _ in range(MAX_LIST_PAGES):
                    page = await client.list_tools(cursor=cursor)
                    for tool in page.tools:
                        if tool.name in routes:
                            raise ValueError(
                                f"tool {tool.name!r} is offered by both "
                                f"{routes[tool.name].upstream!r} and {up.name!r}"
                            )
                        routes[tool.name] = _Route(up.name, client, tool)
                    cursor = page.next_cursor
                    if cursor is None:
                        break
            yield routes

    # -- decisions -----------------------------------------------------------------------------

    def _verify(self, tool: str, spec: ToolSpec, accounts: list[str]) -> Any:
        """identity.verify once per named account (or once with None). Raises on any failure."""
        now = self.clock() if self.clock else None
        principal = None
        for account in accounts or [None]:
            principal = self.verify(
                self._token,
                tool=tool,
                account=account,
                now=now,
                writes=spec.action != "read",
                **self.bind,
            )
        return principal

    def _case_accounts(self, principal: Any) -> list[str]:
        token_accounts = getattr(principal, "accounts", None)
        if token_accounts is None and self.case_accounts is None:
            return []
        if token_accounts is None:
            return sorted(self.case_accounts or ())
        token_set = frozenset(map(str, token_accounts))
        if self.case_accounts is None:
            return sorted(token_set)
        return sorted(token_set & self.case_accounts)

    def spec_for(self, tool: str, args: Mapping[str, Any] | None = None) -> ToolSpec:
        """The call's ToolSpec. Memory tools are resolved per call from their arguments (the
        layer decides the ToolGroup, ``core.memory.memory_tool_spec``); an unknown or missing
        layer gives no group, so Cedar denies it. Other tools come from the catalog."""
        if tool in MEMORY_TOOLS:
            return memory_tool_spec(tool, args or {})
        return tool_spec(tool, self.catalog)

    def visible(self, tool: str) -> bool:
        """False when this principal can never use ``tool`` (hidden from tools/list). A memory
        tool is visible when any of its layers is allowed. ``always_list`` tools are always
        listed (calls to them are still checked)."""
        if tool in self.always_list:
            return True
        if tool in MEMORY_TOOLS:
            specs = memory_tool_specs_all_layers(tool)
        else:
            specs = [tool_spec(tool, self.catalog)]
        for spec in specs:
            try:
                principal = self._verify(tool, spec, [])
            except Exception:
                continue
            decision = self.engine.evaluate(
                principal,
                spec.action,
                spec.resource(tool),
                {"case_accounts": [], "accounts": [], "args_contain_pii": False},
            )
            if decision.allow:
                return True
        return False

    @staticmethod
    def _named_accounts(spec: ToolSpec, args: Mapping[str, Any]) -> list[str]:
        out: list[str] = []
        for key in spec.account_args:
            val = args.get(key)
            if val is not None and str(val) not in out:
                out.append(str(val))
        return out

    def check(self, tool: str, args: Mapping[str, Any]) -> dict[str, Any]:
        """Decide one call: ``{allow, principal, policy_reasons, explanations}``."""
        spec = self.spec_for(tool, args)
        accounts = self._named_accounts(spec, args)
        try:
            principal = self._verify(tool, spec, accounts)
        except Exception as exc:  # AuthzError or anything else: fail closed
            reason = _reason_of(exc)
            return {
                "allow": False,
                "principal": self._who(),
                "policy_reasons": [f"identity:{reason}"],
                "explanations": [f"the capability token does not allow this call ({reason})"],
            }
        case_accounts = self._case_accounts(principal)
        context = {
            "case_accounts": case_accounts,
            "accounts": accounts,
            "args_contain_pii": bool(pii_markers(args)),
        }
        decision = self.engine.evaluate(principal, spec.action, spec.resource(tool), context)
        return {
            "allow": decision.allow,
            "principal": principal,
            "policy_reasons": list(decision.reasons),
            "explanations": self.engine.explain(decision.reasons),
            "case_accounts": case_accounts,
        }

    def filter_result(
        self, tool: str, result: types.CallToolResult, case_accounts: Iterable[str]
    ) -> tuple[types.CallToolResult, int]:
        """Apply case-scope filtering to an allowed call's result: (result for the model,
        records dropped). A filterable result the gateway cannot parse is withheld."""
        spec = tool_spec(tool, self.catalog)
        if not spec.filter_results or result.is_error:
            return result, 0
        payload = _payload_of(result)
        if payload is None:
            return _text_result("result could not be checked against the case scope; withheld"), 0
        new, dropped = filter_payload(payload, frozenset(map(str, case_accounts)))
        if not dropped:
            return result, 0
        return _json_result(new, bool(result.is_error), result.meta), dropped

    def _who(self) -> Any:
        """Best-effort principal for auditing a call whose token failed verification."""
        if self.inspect is None:
            return None
        try:
            return self.inspect(self._token)
        except Exception:
            return None

    def _event(
        self,
        tool: str,
        args: Any,
        verdict: Mapping[str, Any],
        result: Any,
        filtered_out: int | None = None,
    ) -> dict[str, Any]:
        p = verdict.get("principal")
        event = tool_call_event(
            case_id=getattr(p, "case_id", None),
            agent_id=getattr(p, "agent_id", None),
            chain=[str(x) for x in (getattr(p, "chain", None) or ())],
            tool=tool,
            args=args,
            decision="allow" if verdict["allow"] else "deny",
            policy_reasons=verdict["policy_reasons"],
            result=result,
            digest_key=self.digest_key,
            role=getattr(p, "role", None),
            filtered_out=filtered_out,
        )
        return event

    def result_digest(self, result: types.CallToolResult) -> str:
        return _audit_digest(self._result_payload(result), key=self.digest_key)

    @staticmethod
    def _result_payload(result: types.CallToolResult) -> dict[str, Any]:
        return result.model_dump(mode="json", by_alias=True, exclude_none=True)

    # -- MCP handlers --------------------------------------------------------------------------

    async def _on_list_tools(self, ctx, params) -> types.ListToolsResult:
        routes: dict[str, _Route] = ctx.lifespan_context
        return types.ListToolsResult(
            tools=[r.tool for name, r in routes.items() if self.visible(name)]
        )

    async def _on_call_tool(self, ctx, params: types.CallToolRequestParams):
        routes: dict[str, _Route] = ctx.lifespan_context
        tool = params.name
        args = {k: v for k, v in (params.arguments or {}).items() if k not in TOKEN_ARG_KEYS}
        route = routes.get(tool)
        if route is None:
            verdict = {
                "allow": False,
                "principal": self._who(),
                "policy_reasons": ["unknown-tool"],
                "explanations": ["no upstream server offers this tool"],
            }
        else:
            verdict = self.check(tool, args)

        if not verdict["allow"]:
            try:
                self.audit.append(self._event(tool, args, verdict, None))
            except Exception as exc:
                print(f"aml gateway: audit append failed: {exc!r}", file=sys.stderr)
            return deny_result(tool, verdict["policy_reasons"], verdict["explanations"])

        try:
            result = await route.client.call_tool(tool, args)
        except Exception as exc:
            result = _text_result(f"upstream error: {type(exc).__name__}")
        result, dropped = self.filter_result(tool, result, verdict.get("case_accounts") or ())
        try:
            event = self._event(tool, args, verdict, self._result_payload(result), dropped)
            self.audit.append(event)
        except Exception as exc:  # no audit record -> the result is not released
            print(f"aml gateway: audit append failed: {exc!r}", file=sys.stderr)
            return _text_result("audit log unavailable; result withheld by the gateway")
        return result

    # -- running -------------------------------------------------------------------------------

    async def run_stdio(self) -> None:
        async with stdio_server() as (read_stream, write_stream):
            await self.server.run(
                read_stream, write_stream, self.server.create_initialization_options()
            )


# ---- CLI ---------------------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="AML MCP policy gateway (stdio). Upstream server command after '--'.",
        usage="%(prog)s --audit PATH [options] [--upstream CMD]... [-- UPSTREAM COMMAND ...]",
    )
    tok = p.add_mutually_exclusive_group()
    tok.add_argument("--token-file", type=Path, help="file holding the capability token")
    tok.add_argument(
        "--token", help=f"capability token (visible in ps; prefer ${TOKEN_ENV} or --token-file)"
    )
    p.add_argument("--audit", required=True, type=Path, help="hash-chained audit log (JSONL)")
    p.add_argument(
        "--case-accounts",
        type=Path,
        help="the case's '<bank>:<account>' ids: a case.json (open_case), a JSON list, or one "
        "per line",
    )
    p.add_argument(
        "--agent-id",
        required=True,
        help="the agent this gateway serves; a token held by any other agent is rejected",
    )
    p.add_argument("--case-id", help="bind the connection: the token must be for this case")
    p.add_argument("--key-dir", type=Path, help="identity key dir (default data/keys/)")
    p.add_argument(
        "--allow-unsigned-hops",
        action="store_true",
        help="accept delegation hops not signed by the delegating agent (default: reject)",
    )
    p.add_argument(
        "--digest-key-file",
        type=Path,
        help=f"HMAC key for audit digests (or ${DIGEST_KEY_ENV}); default: <key-dir>/"
        "audit_digest.key, created on first use",
    )
    p.add_argument(
        "--upstream",
        action="append",
        default=[],
        metavar="CMD",
        help="an upstream MCP server command line (shell-quoted); repeatable",
    )
    p.add_argument("--policies", type=Path, help="policy dir (default: repo policies/)")
    p.add_argument(
        "--always-list",
        action="append",
        default=[],
        metavar="TOOL",
        help="injection benchmark only: list this upstream tool even if the principal may never "
        "use it (calls are still checked, denied and audited); repeatable",
    )
    argv = list(sys.argv[1:] if argv is None else argv)
    rest: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, rest = argv[:i], argv[i + 1 :]
    ns = p.parse_args(argv)
    ns.commands = [shlex.split(c) for c in ns.upstream] + ([rest] if rest else [])
    if not ns.commands:
        p.error("give at least one upstream server (after '--' or with --upstream)")
    return ns


def read_token(ns: argparse.Namespace) -> str:
    if ns.token_file:
        token = ns.token_file.read_text(encoding="utf-8").strip()
    elif ns.token:
        token = ns.token
    else:
        token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        raise SystemExit(f"no capability token: set ${TOKEN_ENV}, --token-file or --token")
    return token


def read_case_accounts(path: Path | None) -> list[str] | None:
    if path is None:
        return None
    text = path.read_text(encoding="utf-8").strip()
    if text.startswith("["):
        return [str(a) for a in json.loads(text)]
    if text.startswith("{"):  # a case.json written by aml_triage.case.open_case
        return [str(a) for a in json.loads(text)["accounts"]]
    return [line.strip() for line in text.splitlines() if line.strip()]


def read_digest_key(ns: argparse.Namespace, key_dir: Path | None = None) -> bytes:
    """``--digest-key-file``, else ``$AML_AUDIT_DIGEST_KEY``, else ``<key_dir>/audit_digest.key``
    (created with mode 0600 on first use). Digests are therefore always keyed."""
    if ns.digest_key_file:
        key = ns.digest_key_file.read_bytes().strip()
        if not key:
            raise SystemExit(f"{ns.digest_key_file} is empty")
        return key
    env = os.environ.get(DIGEST_KEY_ENV, "")
    if env:
        return env.encode("utf-8")
    from aml_triage.core.identity import DEFAULT_KEY_DIR

    return load_or_create_digest_key(
        (key_dir or ns.key_dir or DEFAULT_KEY_DIR) / "audit_digest.key"
    )


def upstreams_from_commands(commands: list[list[str]]) -> list[Upstream]:
    """Upstreams get the MCP SDK's minimal default environment (PATH, HOME, ...), so the token
    and any other secrets in the gateway's environment do not reach them."""
    return [
        Upstream(f"upstream{i}", StdioServerParameters(command=cmd[0], args=cmd[1:]))
        for i, cmd in enumerate(commands)
    ]


def main(
    argv: list[str] | None = None,
    *,
    verify: Verifier | None = None,
    inspect: Callable[[str], Any] | None = None,
    audit: AuditSink | None = None,
) -> None:
    """CLI entry point. ``verify``/``inspect``/``audit`` default to core.identity / core.audit."""
    import anyio

    ns = parse_args(argv)
    token = read_token(ns)
    if verify is None:
        from aml_triage.core import identity

        authority = identity.Authority(
            ns.key_dir or identity.DEFAULT_KEY_DIR,
            require_signed_hops=not ns.allow_unsigned_hops,
        )
        verify, inspect = authority.verify, authority.inspect
    if audit is None:
        from aml_triage.core.audit import AuditLog

        audit = AuditLog(ns.audit)
    bind = {"agent_id": ns.agent_id, **({"case_id": ns.case_id} if ns.case_id else {})}
    gw = Gateway(
        upstreams_from_commands(ns.commands),
        token,
        verify=verify,
        audit=audit,
        engine=PolicyEngine(ns.policies) if ns.policies else default_engine(),
        case_accounts=read_case_accounts(ns.case_accounts),
        bind=bind,
        inspect=inspect,
        digest_key=read_digest_key(ns),
        always_list=ns.always_list,
    )
    print(f"aml gateway: {len(gw.upstreams)} upstream(s), audit={ns.audit}", file=sys.stderr)
    anyio.run(gw.run_stdio)


if __name__ == "__main__":
    main()
