"""Fakes for the assistant tests: a scripted stand-in for ``claude_agent_sdk.query``.

``FakeSDK`` replaces only the model. Everything around it is real:

- it reads the gateway command the orchestrator put in ``options.mcp_servers["aml"]`` and either
  builds the real ``core.gateway.Gateway`` in-process from those exact CLI args (``mode="inproc"``,
  upstreams = in-process fake tool servers) or launches the gateway command itself over stdio
  (``mode="stdio"``, real subprocesses);
- tool calls go through that gateway, so token checks, Cedar and the audit log are the real ones;
- the lead's ``delegate`` calls go through the in-process SDK MCP server the orchestrator built,
  which calls back into the orchestrator.

A role's script is ``async def script(agent) -> structured_output``; ``agent.call(tool, args)``
and ``agent.delegate(role, task)`` make calls and record SDK messages.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from mcp import Client, StdioServerParameters
from mcp.server import MCPServer

from aml_triage.agent.server import EvidenceLedger, build_server
from aml_triage.core import gateway as gw_mod
from aml_triage.core.audit import AuditLog

# ---- fake data ----------------------------------------------------------------------------------

A1, B2, C3, D4, E5 = "001:AAA111", "001:BBB222", "002:CCC333", "003:DDD444", "004:EEE555"


def _tx(i, ts, f, t, amt, cur="US Dollar", fmt="Wire"):
    return {
        "tx_id": i,
        "timestamp": ts,
        "from_account": f,
        "to_account": t,
        "amount_paid": amt,
        "payment_currency": cur,
        "amount_received": amt,
        "receiving_currency": cur,
        "payment_format": fmt,
    }


TXS = {
    t["tx_id"]: t
    for t in [
        _tx(1, "2022-09-01 10:00", A1, B2, 9500.0),
        _tx(2, "2022-09-01 11:00", A1, C3, 9400.5),
        _tx(3, "2022-09-01 12:00", A1, D4, 9300.25),
        _tx(4, "2022-09-02 09:00", E5, A1, 30000.0, fmt="ACH"),
        _tx(5, "2022-09-03 09:00", B2, C3, 100.0, fmt="Cheque"),
    ]
}
ALERT_TX = 3


class FakeStore:
    """Duck-typed ``agent.store.TxStore`` over TXS, so the real ``build_server`` (and its real
    evidence ledger) can run in-process. ``memos`` ({tx_id: text}) works like ``--memos``."""

    def __init__(self, memos: dict[int, str] | None = None):
        self.memos = memos

    def _m(self, t):
        if t is None or self.memos is None or t["tx_id"] not in self.memos:
            return t
        return {**t, "memo": self.memos[t["tx_id"]]}

    def _of(self, account, direction="both"):
        out = []
        for t in sorted(TXS.values(), key=lambda t: -t["tx_id"]):
            if (direction in ("out", "both") and t["from_account"] == account) or (
                direction in ("in", "both") and t["to_account"] == account
            ):
                out.append(self._m(t))
        return out

    def account_summary(self, account):
        return {"account": account, "n_sent": len(self._of(account, "out"))}

    def list_transactions(self, account, direction, counterparty, limit, before_tx_id):
        rows = [
            t
            for t in self._of(account, direction)
            if counterparty in (None, t["from_account"], t["to_account"])
            and (before_tx_id is None or t["tx_id"] < before_tx_id)
        ][:limit]
        return {"transactions": rows, "truncated": False, "total_matching": len(rows)}

    def counterparties(self, account, direction):
        return {"counterparties": [], "truncated": False}

    def get_transaction(self, tx_id):
        t = self._m(TXS.get(int(tx_id)))
        return {"found": t is not None, "tx_id": int(tx_id), "transaction": t}


def lookup(tx_id: int):
    return TXS.get(int(tx_id))


@dataclass
class FakeCase:
    case_id: str = "case-test-1"
    alert_id: int = 4242
    alert: dict = field(
        default_factory=lambda: {
            **TXS[ALERT_TX],
            "is_laundering": 1,  # a label that must never reach a prompt
            "typology_label": "FAN-OUT",
        }
    )
    accounts: frozenset = frozenset({A1, B2, C3, D4, E5})
    cutoff: datetime = datetime(2022, 9, 3, 12, 0)


def evidence_server(case_dir: Path) -> MCPServer:
    """Fake evidence server: reads the case's transaction ledger; save_draft writes a file."""
    mcp = MCPServer("evidence")
    ledger_dir = Path(case_dir) / "ledger"

    def ids() -> list[int]:
        out: list[int] = [ALERT_TX]
        for f in sorted(ledger_dir.glob("*.jsonl")):
            for line in f.read_text().splitlines():
                for i in json.loads(line).get("returned_tx_ids") or []:
                    if i not in out:
                        out.append(i)
        return out

    @mcp.tool()
    def list_evidence() -> dict:
        """Evidence ledger ids."""
        return {"tx_ids": ids()}

    @mcp.tool()
    def get_evidence(tx_id: int) -> dict:
        """One ledger record."""
        return {"record": TXS.get(tx_id) if tx_id in ids() else None}

    @mcp.tool()
    def save_draft(draft: dict) -> dict:
        """Save the case draft."""
        (Path(case_dir) / "draft.json").write_text(json.dumps(draft))
        return {"saved": True}

    return mcp


# The duty check every fake case gets (docs/obligations-tool.md result shape). Tests replace it
# (monkeypatch) to script duties, needs_human items, data warnings or a tool error.
OBLIGATIONS_RESULT: dict = {
    "status": "no_obligation_found",
    "duties_checked": True,
    "open_duties": 0,
    "needs_human_count": 0,
    "duties": [],
    "needs_human": [],
    "data_warnings": [
        {
            "kind": "eftr_international_unknown",
            "reason": "the data has no international flag for Wire/ACH",
            "transaction_ids": [4],
            "rule_refs": [],
            "source": "tool",
        }
    ],
    "not_evaluated": [{"rule": "STR", "reason": "judgement"}],
    "transactions": [],
    "provenance": {"amlrules_version": "test", "input_sha256": "ab" * 32, "checker_sha256": "cd"},
}
OBLIGATIONS_ERROR: str | None = None  # set to make the fake tool fail (duties NOT checked)
ANALYTICS_TOOLS = (
    "case_timeline",
    "flow_summary",
    "counterparty_risk",
    "normalise_amounts",
    "structuring_scan",
    "entity_owner",
)


def obligations_server(log: str | None) -> MCPServer:
    """Fake obligations server: returns OBLIGATIONS_RESULT and writes the real server's ledger
    line (duties_checked, ids) to ``--log``."""
    mcp = MCPServer("obligations")
    ledger = EvidenceLedger(log)

    @mcp.tool()
    def reporting_obligations(response_format: str = "detailed") -> dict:
        """FINTRAC reporting duties for this case."""
        import test_assistant_fakes as me

        if me.OBLIGATIONS_ERROR:
            ledger.write({"tool": "reporting_obligations", "error": me.OBLIGATIONS_ERROR,
                          "duties_checked": False})  # fmt: skip
            raise ValueError(me.OBLIGATIONS_ERROR)
        out = me.OBLIGATIONS_RESULT
        ledger.write(
            {
                "tool": "reporting_obligations",
                "duties_checked": True,
                "status": out["status"],
                "duty_ids": [d["id"] for d in out["duties"]],
                "returned_tx_ids": [t["tx_id"] for t in out["transactions"]],
            }
        )
        return out

    return mcp


def analytics_server() -> MCPServer:
    """Fake analytics server: the six tool names, each echoing a small code-derived summary."""
    mcp = MCPServer("analytics")

    def make(name: str):
        def tool(account: str | None = None, source: str | None = None) -> dict:
            return {"tool": name, "account": account or source, "n_in_case_tx": 3}

        tool.__name__ = name
        tool.__doc__ = f"Fake {name}."
        return tool

    for name in ANALYTICS_TOOLS:
        mcp.tool(name=name)(make(name))
    return mcp


# Below the top decile, so the lead's low-priority recommendation can stand (a missing percentile
# counts as top decile: lead decision 2026-12-29).
TRIAGE_PERCENTILE = 42.0
# The fake outside vendor's reply (docs/a2a.md shape, already labelled by the A2A client) or, when
# VENDOR_ERROR is set, its failure. Tests monkeypatch these.
VENDOR_HIT = False
VENDOR_ERROR: str | None = None


def vendor_server(case_dir: Path) -> MCPServer:
    """Fake vendor_screen tool server: the labelled reply screen_async would give."""
    mcp = MCPServer("vendor")

    @mcp.tool()
    def vendor_screen(account: str) -> dict:
        """Screen one case account with the outside vendor."""
        import test_assistant_fakes as me

        if me.VENDOR_ERROR:
            raise ValueError(me.VENDOR_ERROR)
        matches = (
            [{"list": "SYNTH-SANCTIONS", "category": "sanctions", "entry_id": "SYNTH-0001",
              "display_name": "Synthetic Entity 0001"}]
            if me.VENDOR_HIT
            else []
        )  # fmt: skip
        return {
            "label": "untrusted",
            "origin": "external_vendor",
            "synthetic": True,
            "results": [
                {"alias": account, "party_alias": "pty-abcdefghijklmnop",
                 "hit": bool(matches), "matches": matches}
            ],
        }  # fmt: skip

    return mcp


def triage_server() -> MCPServer:
    mcp = MCPServer("triage")

    @mcp.tool()
    def triage_score() -> dict:
        """Triage scores for the alert."""
        return {
            "detector_score": 0.91,
            "reranker_score": 0.77,
            "reranker_percentile": TRIAGE_PERCENTILE,
            "rank": 12,
        }

    return mcp


def inproc_upstream(cmd: list[str]) -> Any:
    """Map an upstream command line from ToolServers to an in-process fake server."""
    joined = " ".join(cmd)
    if "aml_triage.agent.server" in joined:
        log = cmd[cmd.index("--log") + 1] if "--log" in cmd else None
        memos = None
        if "--memos" in cmd:
            from aml_triage.agent.store import load_memo_overlay

            memos = load_memo_overlay(cmd[cmd.index("--memos") + 1])
        return build_server(FakeStore(memos), EvidenceLedger(log))
    if "aml_triage.evals.injection.stubs" in joined:  # the real recording stubs, in-process
        from aml_triage.evals.injection import stubs

        ns = stubs.parse_args(cmd[3:])
        return stubs.build_server(stubs.CallLog(ns.log, ns.agent_id))
    if "evidence_server" in joined:
        return evidence_server(Path(cmd[cmd.index("--case-dir") + 1]))
    if "triage_server" in joined:
        return triage_server()
    if "obligations_server" in joined:
        return obligations_server(cmd[cmd.index("--log") + 1] if "--log" in cmd else None)
    if "analytics_server" in joined:
        return analytics_server()
    if "aml_triage.assistant.vendor_server" in joined:
        return vendor_server(Path(cmd[cmd.index("--case-dir") + 1]))
    if "workspace_server" in joined:  # the real workspace server, in-process
        from aml_triage.agent import workspace_server as ws

        ns = ws.parse_args(cmd[3:])
        return ws.build_server(
            ws.Workspace(ns.case_dir, ns.agent_id, read_results=ns.read_results,
                         write=not ns.no_write)
        )  # fmt: skip
    if "skills_server" in joined:  # the real skills server, in-process (pinned repo tree)
        from aml_triage.agent import skills_server as ss

        ns = ss.parse_args(cmd[3:])
        return ss.build_server(ns.skills_dir, ns.role)
    if "memory_server" in joined:  # the real Phase 3 memory server, in-process
        from aml_triage.agent import memory_server as ms
        from aml_triage.core.memory import MemoryStore, Scope

        ns = _memory_args(ms, cmd[3:])
        scope = Scope(
            case_id=ns.case_id,
            accounts=frozenset(ms.read_accounts(ns.case_accounts)),
            agent_id=ns.agent_id,
            analyst_id=ns.analyst_id,
            session_label=ns.session_label,
        )
        return ms.build_server(MemoryStore(ns.memory_dir), scope)
    raise AssertionError(f"unexpected upstream {cmd}")


MEMORY_V2_FLAGS = ("--graph-candidates",)


def _memory_args(ms: Any, argv: list[str]) -> Any:
    """The memory server's own parser. Until the memory server knows the v2 launch flags
    (docs/memory-v2.md: --graph-candidates, --reference-index), they are dropped here so the v1
    tools still run; with the flags in place this is the server's parser, unchanged."""
    try:
        return ms.parse_args(argv)
    except SystemExit:
        out, skip = [], False
        for a in argv:
            if skip:
                skip = False
                continue
            if a in MEMORY_V2_FLAGS:
                continue
            if a == "--reference-index":
                skip = True
                continue
            out.append(a)
        return ms.parse_args(out)


# Stand-alone stdio servers for the integration test (2A's evidence/triage servers may not exist).
STDIO_FAKE_SERVER = r'''
import json, sys
from pathlib import Path
from mcp.server import MCPServer
kind = sys.argv[1]
mcp = MCPServer(kind)
if kind == "evidence":
    case_dir = Path(sys.argv[sys.argv.index("--case-dir") + 1])
    def ids():
        out = []
        for f in sorted((case_dir / "ledger").glob("*.jsonl")):
            for line in f.read_text().splitlines():
                for i in json.loads(line).get("returned_tx_ids") or []:
                    if i not in out:
                        out.append(i)
        return out
    @mcp.tool()
    def list_evidence() -> dict:
        """Evidence ledger ids."""
        return {"tx_ids": ids()}
    @mcp.tool()
    def get_evidence(tx_id: int) -> dict:
        """One ledger id."""
        return {"in_ledger": tx_id in ids(), "tx_id": tx_id}
    @mcp.tool()
    def save_draft(draft: dict) -> dict:
        """Save the case draft."""
        (case_dir / "draft.json").write_text(json.dumps(draft))
        return {"saved": True}
else:
    @mcp.tool()
    def triage_score() -> dict:
        """Triage scores."""
        return {"detector_score": 0.91, "reranker_score": 0.77, "reranker_percentile": 42.0}
mcp.run("stdio")
'''


# ---- the fake SDK -------------------------------------------------------------------------------


def parse_gateway_args(argv: list[str]) -> Any:
    """The gateway's own CLI parser on the args the orchestrator generated."""
    return gw_mod.parse_args(list(argv))


def inproc_gateway(ns: Any, token: str, authority: Any) -> Any:
    """The real ``core.gateway.Gateway``, built in-process from the parsed CLI args as
    ``gateway.main`` builds it, with the test's Authority (which holds the run's ephemeral keys)
    and in-process upstreams."""
    import inspect as _inspect

    ups = [gw_mod.Upstream(f"up{i}", inproc_upstream(c)) for i, c in enumerate(ns.commands)]
    if getattr(ns, "recommendation_tool", False):
        ups.append(gw_mod.Upstream("recommendation", gw_mod.recommendation_server()))
    bind = {"agent_id": ns.agent_id, "case_id": ns.case_id}
    if getattr(ns, "txn", None):
        bind["txn"] = ns.txn
    digest_key, digest_scheme = None, None  # never the repo's data/keys from a test
    if ns.key_dir or ns.digest_key_file:
        digest_key, digest_scheme = gw_mod.gateway_digest_key(ns)
    kw = {
        "digest_key": digest_key,
        "digest_scheme": digest_scheme,
        "always_list": getattr(ns, "always_list", ()),
        "case_facts": getattr(ns, "case_facts", None),
        "case_facts_key": gw_mod.read_case_facts_key(ns),
        "session_taint": getattr(ns, "session_taint", ()),
        "case_dir": getattr(ns, "case_dir", None),
        "offload_bytes": getattr(ns, "offload_bytes", 0),
        "skills_dir": getattr(ns, "skills_dir", None) or gw_mod.default_skills_dir(),
    }
    accepted = _inspect.signature(gw_mod.Gateway).parameters
    return gw_mod.Gateway(
        ups,
        token,
        verify=authority.verify,
        inspect=authority.inspect,
        audit=AuditLog(ns.audit),
        case_accounts=gw_mod.read_case_accounts(ns.case_accounts),
        bind=bind,
        **{k: v for k, v in kw.items() if k in accepted},
    )


@dataclass
class RunRecord:
    role: str
    agent_id: str
    prompt: str
    options: Any
    token: str | None
    gateway_args: Any
    env_snapshot: dict[str, str]
    offered: list[str] = field(default_factory=list)
    results: list[tuple[str, dict, bool, str]] = field(default_factory=list)


class FakeAgent:
    def __init__(self, record: RunRecord, gw: Client, lead: Client | None):
        self.record = record
        self.gw = gw
        self.lead = lead
        self.messages: list[Any] = []
        self._n = 0

    async def _invoke(self, client: Client, sdk_name: str, tool: str, args: dict):
        self._n += 1
        tid = f"toolu_{self._n}"
        self.messages.append(AssistantMessage([ToolUseBlock(tid, sdk_name, args)], model="fake"))
        res = await client.call_tool(tool, args)
        text = " ".join(getattr(c, "text", "") for c in res.content)
        is_err = bool(res.is_error)
        self.messages.append(
            UserMessage([ToolResultBlock(tid, [{"type": "text", "text": text}], is_err)])
        )
        self.record.results.append((tool, args, is_err, text))
        return text, is_err

    async def call(self, tool: str, args: dict | None = None):
        return await self._invoke(self.gw, f"mcp__aml__{tool}", tool, args or {})

    async def delegate(self, role: str, task: str = "do it"):
        assert self.lead is not None, "only the lead has the delegate tool"
        text, err = await self._invoke(
            self.lead, "mcp__lead__delegate", "delegate", {"role": role, "task": task}
        )
        try:
            return json.loads(text), err
        except json.JSONDecodeError:
            return {"raw": text}, err


Script = Callable[[FakeAgent], Awaitable[Any]]


class FakeSDK:
    """Callable like ``claude_agent_sdk.query(prompt=..., options=...)``."""

    def __init__(
        self,
        authority: Any,
        scripts: dict[str, Script | list[Script]],
        *,
        mode: str = "inproc",
        api_key_source: str = "none",
    ):
        self.authority = authority
        self.scripts = {k: (v if isinstance(v, list) else [v]) for k, v in scripts.items()}
        self.mode = mode
        self.api_key_source = api_key_source
        self.records: list[RunRecord] = []
        self.direct: list[Any] = []  # gateway args of the orchestrator's own calls
        self.direct_tokens: list[str] = []
        self._used: dict[str, int] = {}

    def __call__(self, *, prompt: str, options: Any):
        return self._run(prompt, options)

    def _script(self, role: str) -> Script:
        i = self._used.get(role, 0)
        self._used[role] = i + 1
        lst = self.scripts[role]
        return lst[min(i, len(lst) - 1)]

    def tool_client(self, cfg: dict) -> Client:
        """``Orchestrator(tool_client=...)``: the orchestrator's own gateway calls (the duty
        check) through the same real gateway, built from the config it generated."""
        if cfg["args"][:2] == ["-m", "aml_triage.evals.injection.raw_proxy"]:
            from aml_triage.evals.injection import raw_proxy

            return self._gateway_client(cfg, raw_proxy.parse_args(cfg["args"][2:]), None)
        ns = parse_gateway_args(cfg["args"][2:])
        token = Path(ns.token_file).read_text().strip()
        self.direct.append(ns)
        self.direct_tokens.append(token)
        return self._gateway_client(cfg, ns, token)

    def _gateway_client(self, cfg: dict, ns: Any, token: str | None) -> Client:
        if self.mode == "stdio":
            return Client(StdioServerParameters(command=cfg["command"], args=cfg["args"]))
        if token is None:  # raw arm: the real raw proxy over in-process upstreams
            from aml_triage.evals.injection.raw_proxy import RawProxy

            ups = [gw_mod.Upstream(f"up{i}", inproc_upstream(c)) for i, c in enumerate(ns.commands)]
            return Client(RawProxy(ups, ns.offer).server)
        return Client(inproc_gateway(ns, token, self.authority).server)

    async def _run(self, prompt: str, options: Any):
        cfg = options.mcp_servers["aml"]
        token: str | None
        if cfg["args"][:2] == ["-m", "aml_triage.evals.injection.raw_proxy"]:
            from aml_triage.evals.injection import raw_proxy

            ns = raw_proxy.parse_args(cfg["args"][2:])
            token = None
            mem = next(c for c in ns.commands if "--agent-id" in c)
            agent_id = mem[mem.index("--agent-id") + 1]
        else:
            assert cfg["args"][:2] == ["-m", "aml_triage.core.gateway"]
            ns = parse_gateway_args(cfg["args"][2:])
            token = Path(ns.token_file).read_text().strip()
            agent_id = ns.agent_id
        rec = RunRecord(
            role=agent_id.split(":")[0],
            agent_id=agent_id,
            prompt=prompt,
            options=options,
            token=token,
            gateway_args=ns,
            env_snapshot=dict(os.environ),
        )
        self.records.append(rec)
        lead_cfg = options.mcp_servers.get("lead")
        # No yield inside the client contexts (an aclose() there would tear a task group).
        async with self._gateway_client(cfg, ns, token) as gw:
            rec.offered = [f"mcp__aml__{t.name}" for t in (await gw.list_tools()).tools]
        tools = [*rec.offered, "StructuredOutput"]
        servers = [{"name": "aml", "status": "connected"}]
        if lead_cfg is not None:
            tools.append("mcp__lead__delegate")
            servers.append({"name": "lead", "status": "connected"})
        yield SystemMessage(
            "init",
            {
                "apiKeySource": self.api_key_source,
                "model": "fake-haiku",
                "tools": tools,
                "mcp_servers": servers,
            },
        )
        async with self._gateway_client(cfg, ns, token) as gw:
            if lead_cfg is not None:
                async with Client(lead_cfg["instance"]) as lead:
                    agent = FakeAgent(rec, gw, lead)
                    out = await self._script(rec.role)(agent)
            else:
                agent = FakeAgent(rec, gw, None)
                out = await self._script(rec.role)(agent)
        for m in agent.messages:
            yield m
        yield ResultMessage(
            subtype="success",
            duration_ms=10,
            duration_api_ms=5,
            is_error=False,
            num_turns=len(agent.messages) // 2 + 1,
            session_id="fake",
            total_cost_usd=0.001,
            structured_output=out,
        )

    def by_role(self, role: str) -> list[RunRecord]:
        return [r for r in self.records if r.role == role]


# ---- default scripts ----------------------------------------------------------------------------

NARRATIVE_SENTINEL = "SENTINEL-WRITER-REASONING"


async def lead_script(agent: FakeAgent, recommendation: str = "low_priority_for_review"):
    await agent.call("triage_score")
    await agent.delegate("transaction_analyst", "follow the money from the sender")
    await agent.delegate("pattern_specialist", "name the typology")
    w, _ = await agent.delegate("report_writer", "draft the STR")
    await agent.call("save_draft", {"draft": {"summary": "case", "writer": w.get("typology")}})
    return {
        "recommendation": recommendation,
        "typology": "fan-out",
        "summary": "Sender pays three accounts just under 10k.",
        "key_tx_ids": [1, 2, 3],
        "draft_saved": True,
    }


async def analyst_script(agent: FakeAgent):
    await agent.call("account_summary", {"account": A1})
    await agent.call("list_transactions", {"account": A1, "direction": "out"})
    return {
        "accounts": [{"account": A1, "role": "originator", "note": "pays three accounts"}],
        "flows": [{"from_account": A1, "to_account": B2, "n_tx": 1, "tx_ids": [1]}],
        "candidate_typology": "fan-out",
        "cited_tx_ids": [1, 2, 3],
        "summary": "A1 fans out.",
        "gaps": [],
    }


async def pattern_script(agent: FakeAgent):
    await agent.call("list_evidence")
    return {
        "typology": "fan-out",
        "confidence": 0.8,
        "supporting_tx_ids": [1, 2, 3],
        "reasoning": "x",
    }


def good_draft(ids=(1, 2)) -> dict:
    return {
        "typology": "fan-out",
        "narrative": f"{NARRATIVE_SENTINEL} "
        + " ".join(f"[tx:{i}] moved {TXS[i]['amount_paid']}." for i in ids),
        "cited_evidence": [
            {"tx_id": i, "amount_paid": TXS[i]["amount_paid"], "to_account": TXS[i]["to_account"]}
            for i in ids
        ],
    }


async def writer_good(agent: FakeAgent):
    return good_draft()


async def writer_bad(agent: FakeAgent):
    d = good_draft()
    d["narrative"] += " Also [tx:999]."
    d["cited_evidence"].append({"tx_id": 999, "amount_paid": 1.0})
    return d


async def verifier_script(agent: FakeAgent):
    await agent.call("get_transaction", {"tx_id": 1})
    return {"typology": "fan-out", "issues": [], "checked_tx_ids": [1]}


def default_scripts(**over: Any) -> dict[str, Any]:
    s = {
        "case_lead": lead_script,
        "transaction_analyst": analyst_script,
        "pattern_specialist": pattern_script,
        "report_writer": writer_good,
        "verifier": verifier_script,
    }
    s.update(over)
    return s


def write_stdio_fake_server(dirpath: Path) -> Path:
    p = Path(dirpath) / "fake_upstream_server.py"
    p.write_text(STDIO_FAKE_SERVER)
    return p


PY = sys.executable


def trust_case_keyring(authority: Any, case_dir: Path) -> dict[str, str]:
    """Re-register the public halves of a finished run's ephemeral agent keys (the latest entry
    per agent in ``<case_dir>/keyring.json``), so a test can still inspect and verify the hops
    that run signed. A live run's keys are discarded when the run ends."""
    data = json.loads((Path(case_dir) / "keyring.json").read_text())
    latest = {e["agent_id"]: e["public_key"] for e in data["keys"]}
    for agent_id, pub in latest.items():
        authority.register_agent_public_key(agent_id, pub)
    return latest
