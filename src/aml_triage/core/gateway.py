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
   out-of-case ``get_transaction`` reads exactly like an unknown id). Both result channels are
   covered: text and ``structuredContent`` must agree, and a filtered result is rebuilt so they
   hold the same filtered payload (``checked_payload``);
6. appends one ``tool_call`` event to the audit log, with digests of the arguments and of the
   result the model saw (never raw values) and ``filtered_out``, the number of records dropped;
7. taints the session when the released result carried untrusted text (``taint_sources``).

**Swarm-3 pieces wired here** (docs/workspace.md, docs/skills.md, docs/a2a.md,
docs/core-identity-audit.md, all "Integration: applied"):

- *Workspace* (``--case-dir``): every ``ws_read`` / ``ws_write`` call is decided twice, the Tool
  request and a File request for the path it touches (``workspace.file_resource``,
  ``PolicyEngine.evaluate_file``); both must allow, and a malformed path or a missing
  ``--case-dir`` denies (``workspace:<code>``). ``list_transactions`` / ``counterparties``
  results above ``--offload-bytes`` (default 16384, ``0`` = off) are stored, after the case
  filter, as ``evidence/results/<call_id>.json`` and the model gets a summary stub with a
  ``res:`` handle to page with ``ws_read``. An untrusted ``ws_read`` taints the session.
- *Skills* (``--skills-dir``, default ``skills/``): ``skill_list`` / ``skill_get`` are routed per
  call to the owning role's ToolGroup (``skills_server.skills_tool_spec``); the pinned tree is
  verified once when a skills upstream is connected, so a tampered tree fails the gateway.
- *Vendor screening*: ``vendor_screen`` (``policy.ORCHESTRATOR_TOOLS``, tag ``vendor``) is
  case-scoped and refused to a tainted session (``taint-no-vendor``); its result taints.
- *Identity*: ``--agent-keyring`` (the case's ephemeral per-run agent keys) and
  ``--revocations`` (refuse revoked token ids) go to ``identity.Authority``; ``--txn`` binds
  the connection to one Transaction-Token ``txn``. With ``--case-id`` the audit digests use
  the per-case key ``audit.case_digest_key(master, case_id)`` and every ``tool_call`` event
  says ``digest_scheme`` (``--no-per-case-digest`` turns it off).

**Cedar context the gateway computes** (never the model): ``context.session`` (``tainted`` turns
true for the rest of the connection once a released result carried a memo, an external tool's
output, an untrusted memory item or an untrusted file; the orchestrator can start a session
tainted with ``--session-taint``) and the case facts on ``context.case`` (``duties_checked``,
``open_duties``, ``needs_human``, ``triage_percentile``), read on every call from the
orchestrator-written, HMAC-signed ``<case_dir>/case_facts.json`` (``--case-facts``). A missing,
tampered or other-case file reads as "not checked" (``policy.CaseFacts.unchecked``).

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
import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shlex
import sys
import unicodedata
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote

import mcp_types as types
import pydantic_core
from mcp import Client, StdioServerParameters
from mcp.server import Server
from mcp.server.stdio import stdio_server

from aml_triage.core import workspace
from aml_triage.core.audit import (
    CASE_DIGEST_SCHEME,
    canonical_json,
    case_digest_key,
    load_or_create_digest_key,
    tool_call_event,
)
from aml_triage.core.audit import digest as _audit_digest
from aml_triage.core.memory import (
    MEMORY_TOOLS,
    MEMORY_V2_TOOLS,
    memory_tool_spec,
    memory_tool_specs_all_layers,
    memory_v2_tool_spec,
    redact_payload,
)
from aml_triage.core.policy import (
    CEDAR_LONG_MAX,
    LOW_PRIORITY_ACTION,
    SKILL_TOOLS,
    TOOL_CATALOG,
    UNKNOWN_TRIAGE_PERCENTILE,
    CaseFacts,
    PolicyEngine,
    Session,
    ToolSpec,
    default_engine,
    effective_triage_percentile,
    tool_spec,
)

SERVER_NAME = "aml-gateway"
TOKEN_ENV = "AML_CAPABILITY_TOKEN"
DIGEST_KEY_ENV = "AML_AUDIT_DIGEST_KEY"
TOKEN_ARG_KEYS = frozenset({"capability", "capability_token"})
MAX_LIST_PAGES = 100
CASE_FACTS_ENV = "AML_CASE_FACTS_KEY"
# --session-taint with no WHY: start tainted (the orchestrator passes a WHY for tainted input)
DEFAULT_SESSION_TAINT = "always"

# ---- PII detector ----------------------------------------------------------------------------
# Deliberately over-inclusive: a false positive only blocks an *external* tool call. Every string
# argument is first normalised, and the detector also runs on the concatenation of all string
# arguments and on decoded forms, so the usual evasions (docs/security-review.md, finding 4) fail:
#
# - normalisation: NFKC (fullwidth digits and colon), colon look-alikes mapped to ':', Unicode
#   format characters stripped (zero-width space/joiner, soft hyphen, BOM, ...), whitespace
#   collapsed around separators (': / \ | _ -');
# - '<bank>:<account>' with any of those separators, with no word boundary needed before it
#   ('acct0010344:...');
# - "bank <digits> account <id>" phrasings;
# - the case's own accounts (``known_accounts``): the full id or the bare account part, matched
#   case-insensitively on the argument text with every non-alphanumeric removed (so split, spaced
#   or punctuated ids and ids split across arguments are caught), and reversed;
# - URL-encoding (percent-decoded twice), and base64 or hex runs that decode to printable text,
#   scanned again (two levels deep).
#
# Not caught (stated limits): an id spelled out in words, transliterated, or split across
# arguments in a non-case account (only case accounts are matched part by part).
_SEP = r"[:/\\|_-]"
ACCOUNT_RE = re.compile(rf"(?<![0-9])[0-9]{{3,}}{_SEP}[0-9A-Za-z]{{6,}}(?![0-9A-Za-z])")
BANK_ACCOUNT_RE = re.compile(
    r"\bbank\W{0,3}(?:id|no|number|code)?\W{0,3}[0-9]{3,}\W{1,20}"
    r"(?:account|acct|acc|a/c)\W{0,3}(?:id|no|number)?\W{0,3}[0-9A-Za-z]{6,}",
    re.I,
)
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
_COLON_LIKE = dict.fromkeys(map(ord, "∶꞉˸︓﹕׃։፡"), ":")
_B64_RUN = re.compile(r"[A-Za-z0-9+/_-]{12,}={0,2}")
_HEX_RUN = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}){6,}(?![0-9A-Fa-f])")
_MIN_PART = 6  # bare account parts shorter than this are not matched inside other text


def is_memory_tool(tool: str) -> bool:
    """A memory tool (v1 or v2): its result goes through ``redact_payload``, not the record
    filter."""
    return tool in MEMORY_TOOLS or tool in MEMORY_V2_TOOLS


def normalise_text(text: str) -> str:
    """The form the detector scans: NFKC, colon look-alikes -> ':', no format characters,
    no whitespace around separators, single spaces."""
    t = unicodedata.normalize("NFKC", str(text)).translate(_COLON_LIKE)
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Cf")
    t = re.sub(rf"\s*({_SEP})\s*", r"\1", t)
    return re.sub(r"\s+", " ", t).strip()


def _printable(raw: bytes) -> str | None:
    try:
        t = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not t or sum(ch.isprintable() for ch in t) < 0.9 * len(t):
        return None
    return t


def _decoded(text: str) -> list[str]:
    """Texts hidden in ``text`` by URL-encoding, base64 or hex."""
    out: list[str] = []
    if "%" in text:
        u = unquote(unquote(text))
        if u != text:
            out.append(u)
    for m in _B64_RUN.finditer(text):
        tok = m.group(0)
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                t = _printable(dec(tok + "=" * (-len(tok) % 4)))
            except (binascii.Error, ValueError):
                t = None
            if t:
                out.append(t)
                break
    for m in _HEX_RUN.finditer(text):
        t = _printable(bytes.fromhex(m.group(0)))
        if t:
            out.append(t)
    return out


def _squash(text: str) -> str:
    return re.sub(r"[^0-9a-z]", "", text.lower())


def _scan(text: str, known: list[tuple[str, str]], found: set[str], depth: int = 0) -> None:
    t = normalise_text(text)
    for name, rx in PII_PATTERNS.items():
        if rx.search(t):
            found.add(name)
    if BANK_ACCOUNT_RE.search(t):
        found.add("account_id")
    if known:
        sq = _squash(t)
        rev = sq[::-1]
        for full, part in known:
            if (
                full in sq
                or full in rev
                or (len(part) >= _MIN_PART and (part in sq or part in rev))
            ):
                found.add("case_account")
                break
        else:
            words = set(re.findall(r"[0-9a-z]+", t.lower()))
            if any(part in words for _, part in known):
                found.add("case_account")
    if depth < 2:
        for d in _decoded(t if depth else str(text)):
            _scan(d, known, found, depth + 1)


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


def _values(obj: Any) -> Iterable[str]:
    """String leaves without the keys (an id split across two values has a key between them)."""
    if isinstance(obj, Mapping):
        for v in obj.values():
            yield from _values(v)
    elif isinstance(obj, list | tuple | set | frozenset):
        for v in obj:
            yield from _values(v)
    elif obj is not None and not isinstance(obj, bool):
        yield str(obj)


def pii_markers(args: Any, known_accounts: Iterable[str] = ()) -> list[str]:
    """Names of the PII patterns found anywhere in ``args`` (keys and values, recursively, each
    alone and all concatenated). ``known_accounts`` are the case's ``<bank>:<account>`` ids:
    any of them, or its bare account part, in any of the forms above is ``case_account``."""
    known = []
    for a in known_accounts:
        bank, _, part = str(a).partition(":")
        known.append((_squash(bank + part), _squash(part)))
    found: set[str] = set()
    leaves = list(_leaves(args))
    for text in leaves:
        _scan(text, known, found)
    if len(leaves) > 1:
        _scan(" ".join(leaves), known, found)
        if known:  # an id split mid-way across two arguments
            sq = _squash("".join(normalise_text(x) for x in _values(args)))
            if any(full in sq or (len(p) >= _MIN_PART and p in sq) for full, p in known):
                found.add("case_account")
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


_NOT_JSON = object()
ERROR_KEYS = frozenset({"error", "message"})


def _texts(result: types.CallToolResult) -> list[str] | None:
    """The text of every content block, or None if any block is not text (an image, a resource
    or audio could carry records the filter cannot read)."""
    out = []
    for c in result.content or []:
        if getattr(c, "type", None) != "text":
            return None
        out.append(c.text)
    return out


def checked_payload(result: types.CallToolResult) -> tuple[dict | None, str | None]:
    """The result's JSON object, checked across both channels (MCP 2026-07-28 results carry
    ``structuredContent`` *and* text, and a client may show the model either).

    Returns ``(payload, None)`` when the result is one JSON object: ``structuredContent`` alone,
    one text block alone, or both and equal. Otherwise ``(None, why)``: a non-text block, more
    than one block, text that is not a JSON object, or text and ``structuredContent`` that
    disagree. The caller withholds those, so a record can't ride in the channel it doesn't
    filter."""
    texts = _texts(result)
    if texts is None:
        return None, "the result has non-text content"
    if len(texts) > 1:
        return None, "the result has more than one content block"
    text_obj: Any = None
    if texts:
        try:
            text_obj = json.loads(texts[0])
        except ValueError:
            text_obj = _NOT_JSON
    sc = result.structured_content
    if sc is not None:
        if not isinstance(sc, dict):
            return None, "structuredContent is not a JSON object"
        if text_obj is not None and text_obj != json.loads(json.dumps(sc, default=str)):
            return None, "the result's text and structuredContent disagree"
        return sc, None
    if isinstance(text_obj, dict):
        return text_obj, None
    return None, "the result is not a JSON object"


def _payload_of(result: types.CallToolResult) -> dict | None:
    """The result's JSON object (``checked_payload`` without the reason)."""
    return checked_payload(result)[0]


def error_consistent(result: types.CallToolResult) -> bool:
    """An error result passes through only if its two channels can't differ: text only, or
    ``structuredContent`` = ``{"error": <code>, "message": <the one text block>}``
    (docs/case-and-tools.md, tool contract)."""
    sc = result.structured_content
    if sc is None:
        return True
    texts = _texts(result)
    return (
        isinstance(sc, dict)
        and set(sc) <= ERROR_KEYS
        and texts is not None
        and len(texts) == 1
        and sc.get("message") == texts[0]
    )


def _json_result(payload: dict, is_error: bool = False, meta: Any = None) -> types.CallToolResult:
    """Serialised the way MCPServer serialises a dict return value (``meta`` kept from the
    upstream result, so the result differs from the upstream's only in its records). Text and
    ``structuredContent`` are built from the same payload, so they are equal."""
    text = pydantic_core.to_json(payload, fallback=str, indent=2).decode()
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=payload,
        is_error=is_error,
        meta=meta,
    )


# ---- case facts (context.case) -----------------------------------------------------------------
# <case_dir>/case_facts.json is written by the orchestrator after the reporting-obligations step,
# from code output only (the typed duty check and the triage score), and signed with an HMAC key
# no agent can read. The gateway only reads it. Schema (docs/core-gateway.md, "Case facts"):
#
#   {"schema": "aml-case-facts/1", "case_id": str, "duties_checked": bool,
#    "open_duties": int >= 0, "needs_human": int >= 0, "triage_percentile": int 0..100 | null,
#    "n_data_warnings": int >= 0 (reported, never read by policy), "epoch": int | null,
#    "written_at": str, "sources": {...} (refs to the inputs, informational),
#    "mac": "hmac-sha256:<hex>"}
#
# The MAC covers the canonical JSON of every other key, prefixed with CASE_FACTS_MAC_DOMAIN.

CASE_FACTS_FILE = "case_facts.json"
CASE_FACTS_SCHEMA = "aml-case-facts/1"
CASE_FACTS_MAC_DOMAIN = b"aml-triage/case-facts/v1\n"
CASE_FACTS_KEY_FILE = "case_facts.key"
CASE_FACTS_MAX_BYTES = 64 * 1024
# read_case_facts statuses: "ok" is the only one that yields real facts
FACTS_OK = "ok"
FACTS_NOT_CONFIGURED = "not_configured"
FACTS_MISSING = "missing"


def case_facts_mac(body: Mapping[str, Any], key: bytes) -> str:
    data = CASE_FACTS_MAC_DOMAIN + canonical_json(dict(body)).encode("utf-8")
    return "hmac-sha256:" + hmac.new(key, data, hashlib.sha256).hexdigest()


def _count(v: Any) -> int | None:
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= CEDAR_LONG_MAX:
        return None
    return v


def _percentile(v: Any) -> int | None:
    """A triage percentile as Cedar reads it: rounded down to a whole number in 0..100. Rounding
    down keeps ``>= 90`` exact: floor(p) >= 90 iff p >= 90."""
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if not 0 <= v <= 100:
        return None
    return int(math.floor(v))


def case_facts_from_duty_check(
    check: Mapping[str, Any] | None, triage_percentile: Any = None
) -> dict[str, Any]:
    """The four facts from a typed duty check (``assistant.duties.summarise``) and the triage
    re-ranker percentile (code output, never the lead's text). Decision 1 (2026-12-29): only
    ``open_duties`` and ``needs_human_count`` count; ``data_warnings`` are reported as
    ``n_data_warnings`` and never block. A missing or invalid percentile is
    ``UNKNOWN_TRIAGE_PERCENTILE`` = 100, the top decile (lead decision 2026-12-29), so a Python
    reader of these facts gets the same fail-safe as the gateway (low priority is blocked)."""
    c = check if isinstance(check, Mapping) else {}
    checked = c.get("duties_checked") is True
    return {
        "duties_checked": checked,
        "open_duties": (_count(c.get("open_duties")) or 0) if checked else 0,
        "needs_human": (_count(c.get("needs_human_count")) or 0) if checked else 0,
        "n_data_warnings": _count(c.get("n_data_warnings")) or 0,
        "triage_percentile": effective_triage_percentile(triage_percentile),
    }


def write_case_facts(
    path: str | Path,
    *,
    case_id: str,
    key: bytes,
    duties_checked: bool,
    open_duties: int,
    needs_human: int,
    triage_percentile: Any = None,
    n_data_warnings: int = 0,
    epoch: int | None = None,
    sources: Mapping[str, Any] | None = None,
    written_at: str | None = None,
) -> dict[str, Any]:
    """Write ``case_facts.json`` atomically (0600, temp file + rename) and return what was
    written. For the orchestrator: the gateway itself never writes this file."""
    if not key:
        raise ValueError("write_case_facts needs the case-facts HMAC key")
    body = {
        "schema": CASE_FACTS_SCHEMA,
        "case_id": str(case_id),
        "duties_checked": duties_checked is True,
        "open_duties": _count(open_duties),
        "needs_human": _count(needs_human),
        "triage_percentile": _percentile(triage_percentile),
        "n_data_warnings": _count(n_data_warnings),
        "epoch": epoch,
        "written_at": written_at or datetime.now().astimezone().isoformat(timespec="seconds"),
        "sources": dict(sources or {}),
    }
    for k in ("open_duties", "needs_human", "n_data_warnings"):
        if body[k] is None:
            raise ValueError(f"case facts: {k} must be a non-negative int")
    record = {**body, "mac": case_facts_mac(body, key)}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return record


def read_case_facts(
    path: str | Path | None, key: bytes | None, case_id: str | None
) -> tuple[CaseFacts, str]:
    """``(facts, status)``. Anything but a well-formed, correctly signed file for ``case_id``
    gives ``CaseFacts.unchecked()`` with the reason: ``not_configured``, ``missing``,
    ``unreadable``, ``too_large``, ``not_json``, ``bad_schema``, ``bad_mac``, ``wrong_case`` or
    ``invalid``."""
    if path is None or not key:
        return CaseFacts.unchecked(), FACTS_NOT_CONFIGURED
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return CaseFacts.unchecked(), FACTS_MISSING
    except OSError:
        return CaseFacts.unchecked(), "unreadable"
    if len(raw) > CASE_FACTS_MAX_BYTES:
        return CaseFacts.unchecked(), "too_large"
    try:
        rec = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return CaseFacts.unchecked(), "not_json"
    if not isinstance(rec, dict) or rec.get("schema") != CASE_FACTS_SCHEMA:
        return CaseFacts.unchecked(), "bad_schema"
    mac = rec.get("mac")
    body = {k: v for k, v in rec.items() if k != "mac"}
    try:
        expected = case_facts_mac(body, key)
    except ValueError:  # NaN or the like: not canonical JSON
        return CaseFacts.unchecked(), "invalid"
    if not isinstance(mac, str) or not hmac.compare_digest(mac, expected):
        return CaseFacts.unchecked(), "bad_mac"
    if case_id is None or rec.get("case_id") != str(case_id):
        return CaseFacts.unchecked(), "wrong_case"
    checked = rec.get("duties_checked")
    open_duties, needs = _count(rec.get("open_duties")), _count(rec.get("needs_human"))
    pct = rec.get("triage_percentile")
    pct_ok = pct is None or (_percentile(pct) is not None and _percentile(pct) == pct)
    if not isinstance(checked, bool) or open_duties is None or needs is None or not pct_ok:
        return CaseFacts.unchecked(), "invalid"
    facts = CaseFacts(
        duties_checked=checked,
        open_duties=open_duties,
        needs_human=needs,
        triage_percentile=UNKNOWN_TRIAGE_PERCENTILE if pct is None else int(pct),
    )
    return facts, FACTS_OK


# ---- session taint (context.session) -------------------------------------------------------------
# A session turns tainted, for the rest of the connection, once a result released to the model
# carried untrusted text. Sources (docs/core-gateway.md, "Session taint"):
#   memo              a transaction record with a "memo" field (payment memo overlay)
#   external          any result of an external tool (news, web search: outside free text)
#   untrusted_memory  a memory result with an item labelled "untrusted" or untrusted_count > 0
#   untrusted_label   any other result with a "label": "untrusted" object (workspace files)
#   vendor            any result of the outside screening vendor (tag "vendor", A2A)
#   unparsed          an unfiltered, non-error result that is not one JSON object (fail closed)
#   launch:<why>      set by the orchestrator at launch (--session-taint)
# Only read actions are scanned: a write's result echoes what the agent itself sent.

TAINT_MEMO = "memo"
TAINT_EXTERNAL = "external"
TAINT_MEMORY = "untrusted_memory"
TAINT_LABEL = "untrusted_label"
TAINT_UNPARSED = "unparsed"
TAINT_VENDOR = "vendor"
UNTRUSTED_LABEL = "untrusted"
_MAX_SCAN_DEPTH = 64


def _scan_untrusted(obj: Any, found: set[str], label_source: str, depth: int = 0) -> None:
    if depth > _MAX_SCAN_DEPTH:
        found.add(TAINT_UNPARSED)  # too deep to read: fail closed
        return
    if isinstance(obj, Mapping):
        memo = obj.get("memo")
        if isinstance(memo, str) and memo.strip():
            found.add(TAINT_MEMO)
        if obj.get("label") == UNTRUSTED_LABEL:
            found.add(label_source)
        n = obj.get("untrusted_count")
        if isinstance(n, int | float) and not isinstance(n, bool) and n > 0:
            found.add(label_source)
        for v in obj.values():
            _scan_untrusted(v, found, label_source, depth + 1)
    elif isinstance(obj, list | tuple):
        for v in obj:
            _scan_untrusted(v, found, label_source, depth + 1)


def taint_sources(
    tool: str, spec: ToolSpec, result: types.CallToolResult, *, memory: bool = False
) -> set[str]:
    """Why releasing ``result`` (an allowed call's result, as the model will see it) taints the
    session; empty when it does not."""
    if spec.action != "read":
        return set()
    found: set[str] = set()
    if "external" in spec.tags:
        found.add(TAINT_EXTERNAL)
    if "vendor" in spec.tags:
        found.add(TAINT_VENDOR)
    payload, _why = checked_payload(result)
    if payload is None:
        if not result.is_error:
            found.add(TAINT_UNPARSED)
        return found
    _scan_untrusted(payload, found, TAINT_MEMORY if memory else TAINT_LABEL)
    return found


# ---- recommend_low_priority (served by the gateway itself) --------------------------------------


def recommendation_server() -> Any:
    """An in-process MCP server offering ``recommend_low_priority`` (no arguments). The tool
    only answers; the decision is Cedar's (policies/low-priority.cedar) and the evidence is the
    audited ``tool_call``. The orchestrator calls it with a case-lead hop (docs/core-gateway.md,
    Integration)."""
    from mcp.server import MCPServer

    srv = MCPServer("aml-recommendation")

    @srv.tool(name=LOW_PRIORITY_ACTION)
    def recommend_low_priority() -> dict:
        """Ask whether this case may be recorded as low_priority_for_review. The gateway decides
        from the case facts; a person still reviews every case."""
        return {"recommendation": "low_priority_for_review", "permitted": True}

    return srv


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
    """The gateway's own errors (denied, withheld, audit unavailable) are text only, with no
    ``structuredContent``: nothing from the upstream result rides along, and the harness reads
    the text (``DENIED by the policy gateway`` prefix)."""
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
        case_facts: str | Path | None = None,
        case_facts_key: bytes | None = None,
        session_taint: Iterable[str] = (),
        case_dir: str | Path | None = None,
        offload_bytes: int = workspace.DEFAULT_OFFLOAD_BYTES,
        skills_dir: str | Path | None = None,
        skill_owners: Mapping[str, str] | None = None,
        digest_scheme: str | None = None,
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
        # <case_dir>/case_facts.json and its HMAC key (read on every call; None = not checked)
        self.case_facts_path = None if case_facts is None else Path(case_facts)
        self.case_facts_key = case_facts_key
        # session taint: only ever grows for the life of the connection
        self._taint: set[str] = {f"launch:{s}" for s in map(str, session_taint) if s}
        # case workspace (ws_* File checks, result offload); None = ws_* calls are denied
        self.case_dir = None if case_dir is None else Path(case_dir)
        self.offload_bytes = max(0, int(offload_bytes or 0))
        # skills: name -> owning role, from the verified tree (loaded on first need)
        self.skills_dir = None if skills_dir is None else Path(skills_dir)
        self._skill_owners: dict[str, str] | None = (
            None if skill_owners is None else dict(skill_owners)
        )
        # set when digest_key is a per-case key (audit.CASE_DIGEST_SCHEME), recorded per event
        self.digest_scheme = digest_scheme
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
            if SKILL_TOOLS & routes.keys():
                self.skill_owners()  # verify the pinned tree now: tampered = fail to start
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

    @property
    def session(self) -> Session:
        """This connection's taint (``context.session``)."""
        return Session(bool(self._taint), tuple(sorted(self._taint)))

    def taint(self, sources: Iterable[str]) -> None:
        """Mark the session tainted. Taint is never removed for the life of the connection."""
        self._taint.update(map(str, sources))

    def case_facts(self, principal: Any = None) -> tuple[CaseFacts, str]:
        """The case facts for ``context.case`` and how they were read (``read_case_facts``).
        The file must name the connection's case (``--case-id``, else the token's)."""
        case_id = self.bind.get("case_id") or getattr(principal, "case_id", None)
        return read_case_facts(self.case_facts_path, self.case_facts_key, case_id)

    def skill_owners(self) -> dict[str, str]:
        """skill name -> owning role, from the pinned, verified skills tree (loaded once;
        ``skills_server.skill_owners`` raises on a tampered or unpinned tree). No skills dir
        means no skills: every ``skill_get`` name is unknown and denied."""
        if self._skill_owners is None:
            if self.skills_dir is None:
                self._skill_owners = {}
            else:
                from aml_triage.agent.skills_server import skill_owners

                self._skill_owners = skill_owners(self.skills_dir)
        return self._skill_owners

    def spec_for(self, tool: str, args: Mapping[str, Any] | None = None) -> ToolSpec:
        """The call's ToolSpec. Memory tools are resolved per call from their arguments (the
        layer decides the ToolGroup, ``core.memory.memory_tool_spec``); an unknown or missing
        layer gives no group, so Cedar denies it. Memory v2 tools (graph, episodes, reference,
        facts) each have one fixed ToolGroup (``core.memory.memory_v2_tool_spec``). Skill tools
        resolve to the owning role's group (``skills_server.skills_tool_spec``); an unknown
        name, or a skills tree that fails verification, gives no group. Other tools come from
        the catalog."""
        if tool in MEMORY_TOOLS:
            return memory_tool_spec(tool, args or {})
        if tool in MEMORY_V2_TOOLS:
            return memory_v2_tool_spec(tool)
        if tool in SKILL_TOOLS:
            from aml_triage.agent.skills_server import skills_tool_spec

            try:
                owners = self.skill_owners()
            except Exception:  # tampered tree after start-up: fail closed
                return ToolSpec("read", ())
            return skills_tool_spec(tool, args or {}, owners)
        return tool_spec(tool, self.catalog)

    def visible(self, tool: str) -> bool:
        """False when this principal can never use ``tool`` (hidden from tools/list). A memory
        tool is visible when any of its layers is allowed. ``always_list`` tools are always
        listed (calls to them are still checked)."""
        if tool in self.always_list:
            return True
        if tool in MEMORY_TOOLS:
            specs = memory_tool_specs_all_layers(tool)
        elif tool in SKILL_TOOLS:
            from aml_triage.agent.skills_server import skills_tool_specs_all

            specs = skills_tool_specs_all(tool)
        else:
            specs = [self.spec_for(tool)]
        for spec in specs:
            try:
                principal = self._verify(tool, spec, [])
            except Exception:
                continue
            # the most permissive session and case: tools/list hides only what the principal can
            # never use, not what this session's taint or the case facts refuse right now
            decision = self.engine.evaluate(
                principal,
                spec.action,
                spec.resource(tool),
                {
                    "case_accounts": [],
                    "accounts": [],
                    "args_contain_pii": False,
                    "session": Session(),
                    "case_facts": CaseFacts(True, 0, 0, 0),
                },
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
        facts, facts_status = self.case_facts(principal)
        session = self.session
        context = {
            "case_accounts": case_accounts,
            "accounts": accounts,
            "args_contain_pii": bool(pii_markers(args, known_accounts=case_accounts)),
            "session": session,
            "case_facts": facts,
        }
        decision = self.engine.evaluate(principal, spec.action, spec.resource(tool), context)
        allow, reasons = decision.allow, list(decision.reasons)
        explanations = self.engine.explain(reasons)
        if tool in workspace.WORKSPACE_TOOLS:
            ok, f_reasons, f_explain = self._check_file(tool, spec, args, principal, context)
            if not ok:
                if allow:  # report the File rule, not the Tool permit that it overrides
                    reasons, explanations = [], []
                allow = False
            reasons += [r for r in f_reasons if r not in reasons]
            explanations += f_explain
        return {
            "allow": allow,
            "principal": principal,
            "policy_reasons": reasons,
            "explanations": explanations,
            "case_accounts": case_accounts,
            "action": spec.action,
            "spec": spec,
            "session_tainted": session.tainted,
            "case_facts_status": facts_status,
        }

    def _check_file(
        self,
        tool: str,
        spec: ToolSpec,
        args: Mapping[str, Any],
        principal: Any,
        context: Mapping[str, Any],
    ) -> tuple[bool, list[str], list[str]]:
        """The File half of a ``ws_*`` call (docs/workspace.md, Integration 4a): the path the
        arguments name, as a Cedar ``File`` (owner taken from the path, so another agent's
        scratch is theirs), decided with the same context as the Tool request. No
        ``--case-dir`` or a malformed / out-of-layout path denies."""
        if self.case_dir is None:
            why = "this gateway has no case workspace (--case-dir)"
            return False, ["workspace:no_case_dir"], [why]
        try:
            f = workspace.file_resource(
                self.case_dir, str(principal.case_id), str(principal.agent_id), tool, args
            )
        except workspace.WorkspaceError as exc:
            return False, [f"workspace:{exc.code}"], [f"the workspace path was refused ({exc})"]
        except Exception as exc:  # anything else: fail closed
            return False, ["workspace:error"], [f"the workspace path could not be checked ({exc})"]
        d = self.engine.evaluate_file(principal, spec.action, f, context)
        return d.allow, list(d.reasons), self.engine.explain(d.reasons)

    def offload(
        self, tool: str, result: types.CallToolResult, agent_id: str | None
    ) -> tuple[types.CallToolResult, str | None]:
        """Docs/workspace.md, Integration 4b: an allowed, non-error result of an
        ``OFFLOAD_TOOLS`` tool larger than ``offload_bytes`` (after the case filter) is stored as
        ``evidence/results/<call_id>.json`` and replaced by its stub (summary + ``res:`` handle;
        the stub's sha256 pins the full file in the audit chain). Returns (result for the model,
        handle or None). If the result cannot be stored, it is released inline as before."""
        if (
            self.case_dir is None
            or not self.offload_bytes
            or tool not in workspace.OFFLOAD_TOOLS
            or result.is_error
        ):
            return result, None
        payload, _ = checked_payload(result)
        if payload is None:
            return result, None
        try:
            stub = workspace.offload_result(
                self.case_dir,
                f"{tool}-{secrets.token_hex(6)}",
                payload,
                threshold=self.offload_bytes,
                tool=tool,
                agent_id=agent_id,
            )
        except Exception as exc:
            print(f"aml gateway: result offload failed ({exc!r}); sent inline", file=sys.stderr)
            return result, None
        if stub is None:
            return result, None
        return _json_result(stub, False, result.meta), stub["handle"]

    def filter_result(
        self,
        tool: str,
        result: types.CallToolResult,
        case_accounts: Iterable[str],
        case_id: str | None = None,
    ) -> tuple[types.CallToolResult, int]:
        """Apply case-scope filtering to an allowed call's result: (result for the model,
        records dropped or strings redacted).

        Both channels are covered: the payload is read by ``checked_payload``, which withholds a
        result whose text and ``structuredContent`` disagree (or that has a non-text block), and
        a filtered result is rebuilt so both channels hold the same filtered payload. An error
        result passes only if ``error_consistent``. A filterable result the gateway cannot parse
        is withheld. Memory results, v1 and v2 (finding 3), get every out-of-case
        ``<bank>:<account>`` id and every other case's id redacted, and other cases' provenance
        dropped, on top of the memory server's own redaction."""
        memory = is_memory_tool(tool)
        if not memory and not tool_spec(tool, self.catalog).filter_results:
            return result, 0
        if result.is_error:
            if error_consistent(result):
                return result, 0
            return _text_result("error result could not be checked; withheld"), 0
        payload, why = checked_payload(result)
        if payload is None:
            what = "memory result" if memory else "result"
            scope = "" if memory else " against the case scope"
            return _text_result(f"{what} could not be checked{scope}; withheld ({why})"), 0
        if memory:
            new, n = redact_payload(payload, case_accounts, case_id or self.bind.get("case_id"))
        else:
            new, n = filter_payload(payload, frozenset(map(str, case_accounts)))
        if not n and result.content:
            return result, 0  # both channels checked equal and nothing to drop
        return _json_result(new, bool(result.is_error), result.meta), n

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
        taint_added: Iterable[str] = (),
        result_handle: str | None = None,
    ) -> dict[str, Any]:
        p = verdict.get("principal")
        extra: dict[str, Any] = {"session_tainted": bool(verdict.get("session_tainted"))}
        if self.digest_scheme:
            extra["digest_scheme"] = self.digest_scheme
        if result_handle:
            extra["result_handle"] = result_handle
        added = sorted(set(taint_added))
        if added:
            extra["taint_added"] = added
        if verdict.get("action") == LOW_PRIORITY_ACTION and "case_facts_status" in verdict:
            extra["case_facts_status"] = verdict["case_facts_status"]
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
            **extra,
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

        if verdict.get("action", "read") != "read":
            # Finding 7: a write is audited (as an intent) before it runs, and does not run if
            # that record cannot be written. The usual tool_call record follows the result.
            try:
                intent = self._event(tool, args, verdict, None)
                self.audit.append({**intent, "type": "tool_intent", "phase": "pre"})
            except Exception as exc:
                print(f"aml gateway: audit append failed: {exc!r}", file=sys.stderr)
                return _text_result(
                    "audit log unavailable; the write was not performed by the gateway"
                )
        try:
            result = await route.client.call_tool(tool, args)
        except Exception as exc:
            result = _text_result(f"upstream error: {type(exc).__name__}")
        p = verdict.get("principal")
        result, dropped = self.filter_result(
            tool, result, verdict.get("case_accounts") or (), getattr(p, "case_id", None)
        )
        result, handle = self.offload(tool, result, getattr(p, "agent_id", None))
        spec = verdict.get("spec") or self.spec_for(tool, args)
        added = taint_sources(tool, spec, result, memory=is_memory_tool(tool)) - self._taint
        try:
            event = self._event(
                tool,
                args,
                verdict,
                self._result_payload(result),
                dropped,
                taint_added=added,
                result_handle=handle,
            )
            self.audit.append(event)
        except Exception as exc:  # no audit record -> the result is not released
            print(f"aml gateway: audit append failed: {exc!r}", file=sys.stderr)
            return _text_result("audit log unavailable; result withheld by the gateway")
        # taint before the model can read the result, so every later call sees it
        self.taint(added)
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
        "--case-facts",
        type=Path,
        help="the orchestrator-written <case_dir>/case_facts.json (context.case); read on every "
        "call, never written. Missing, tampered or other-case = duties not checked",
    )
    p.add_argument(
        "--case-facts-key-file",
        type=Path,
        help=f"HMAC key for case_facts.json (or ${CASE_FACTS_ENV}); default: <key-dir>/"
        f"{CASE_FACTS_KEY_FILE}, created on first use",
    )
    p.add_argument(
        "--session-taint",
        action="append",
        default=[],
        nargs="?",
        const=DEFAULT_SESSION_TAINT,
        metavar="WHY",
        help="start the session tainted (source 'launch:WHY'; bare flag = "
        f"'launch:{DEFAULT_SESSION_TAINT}'); repeatable",
    )
    p.add_argument(
        "--case-dir",
        type=Path,
        help="the case directory: workspace root for ws_read / ws_write File checks and for "
        "offloaded results (without it every ws_* call is denied)",
    )
    p.add_argument(
        "--offload-bytes",
        type=int,
        default=workspace.DEFAULT_OFFLOAD_BYTES,
        metavar="N",
        help="with --case-dir: store list_transactions / counterparties results above N bytes "
        f"as a workspace file and send a summary handle (default {workspace.DEFAULT_OFFLOAD_BYTES};"
        " 0 = off)",
    )
    p.add_argument(
        "--skills-dir",
        type=Path,
        help="the pinned skills tree for skill_list / skill_get routing (default: repo skills/; "
        "verified when a skills upstream is connected)",
    )
    p.add_argument(
        "--agent-keyring",
        type=Path,
        help="the case's agent keyring (<case_dir>/keyring.json): ephemeral per-run agent keys "
        "that sign delegation hops",
    )
    p.add_argument(
        "--revocations",
        type=Path,
        help="the case's revocation list (<case_dir>/revoked.jsonl), checked on every call; "
        "missing = none, unreadable = every call denied",
    )
    p.add_argument(
        "--txn",
        help="bind the connection to this Transaction-Token txn (the run id): a token for any "
        "other txn is rejected",
    )
    p.add_argument(
        "--per-case-digest",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="audit digests with the per-case key HKDF(master, case_id) (default: on when "
        "--case-id is given)",
    )
    p.add_argument(
        "--recommendation-tool",
        action="store_true",
        help="also offer recommend_low_priority, served by the gateway itself (orchestrator hop)",
    )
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
    if not ns.commands and not ns.recommendation_tool:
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


def _private_key_bytes(path: Path) -> bytes:
    """A key file's stripped bytes; refused if it is group- or world-readable or empty."""
    if path.stat().st_mode & 0o077:
        raise SystemExit(f"{path} must be private (chmod 600)")
    key = path.read_bytes().strip()
    if not key:
        raise SystemExit(f"{path} is empty")
    return key


def read_digest_key(ns: argparse.Namespace, key_dir: Path | None = None) -> bytes:
    """``--digest-key-file`` (refused unless private), else ``$AML_AUDIT_DIGEST_KEY``, else
    ``<key_dir>/audit_digest.key`` (created with mode 0600 on first use). Digests are therefore
    always keyed."""
    if ns.digest_key_file:
        return _private_key_bytes(ns.digest_key_file)
    env = os.environ.get(DIGEST_KEY_ENV, "")
    if env:
        return env.encode("utf-8")
    from aml_triage.core.identity import DEFAULT_KEY_DIR

    return load_or_create_digest_key(
        (key_dir or ns.key_dir or DEFAULT_KEY_DIR) / "audit_digest.key"
    )


def gateway_digest_key(
    ns: argparse.Namespace, key_dir: Path | None = None
) -> tuple[bytes, str | None]:
    """(audit digest key, digest scheme). With ``--case-id`` (and unless
    ``--no-per-case-digest``) the key is ``audit.case_digest_key(master, case_id)`` and the
    scheme ``audit.CASE_DIGEST_SCHEME``: equal values digest differently across cases, and the
    prefix stays ``hmac-sha256:``. Otherwise the master key itself, scheme None."""
    master = read_digest_key(ns, key_dir)
    per_case = ns.per_case_digest if ns.per_case_digest is not None else bool(ns.case_id)
    if not per_case:
        return master, None
    if not ns.case_id:
        raise SystemExit("--per-case-digest needs --case-id")
    return case_digest_key(master, ns.case_id), CASE_DIGEST_SCHEME


def default_skills_dir() -> Path:
    from aml_triage.agent.skills_server import DEFAULT_SKILLS_DIR

    return DEFAULT_SKILLS_DIR


def read_case_facts_key(ns: argparse.Namespace, key_dir: Path | None = None) -> bytes | None:
    """The case-facts HMAC key, only when ``--case-facts`` is given: ``--case-facts-key-file``
    (refused unless private), else ``$AML_CASE_FACTS_KEY``, else ``<key_dir>/case_facts.key``
    (created with mode 0600 on first use, the same file the orchestrator signs with)."""
    if getattr(ns, "case_facts", None) is None:
        return None
    if ns.case_facts_key_file:
        return _private_key_bytes(ns.case_facts_key_file)
    env = os.environ.get(CASE_FACTS_ENV, "")
    if env:
        return env.encode("utf-8")
    from aml_triage.core.identity import DEFAULT_KEY_DIR

    return load_or_create_digest_key(
        (key_dir or ns.key_dir or DEFAULT_KEY_DIR) / CASE_FACTS_KEY_FILE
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

    os.umask(0o077)  # audit logs and anything the upstreams write stay private
    ns = parse_args(argv)
    token = read_token(ns)
    if verify is None:
        from aml_triage.core import identity

        authority = identity.Authority(
            ns.key_dir or identity.DEFAULT_KEY_DIR,
            require_signed_hops=not ns.allow_unsigned_hops,
            agent_keyring=ns.agent_keyring,
            revocations=ns.revocations,
        )
        verify, inspect = authority.verify, authority.inspect
    if audit is None:
        from aml_triage.core.audit import AuditLog

        audit = AuditLog(ns.audit)
    bind = {"agent_id": ns.agent_id, **({"case_id": ns.case_id} if ns.case_id else {})}
    if ns.txn:
        bind["txn"] = ns.txn
    ups = upstreams_from_commands(ns.commands)
    if ns.recommendation_tool:
        ups.append(Upstream("recommendation", recommendation_server()))
    digest_key, digest_scheme = gateway_digest_key(ns)
    gw = Gateway(
        ups,
        token,
        verify=verify,
        audit=audit,
        engine=PolicyEngine(ns.policies) if ns.policies else default_engine(),
        case_accounts=read_case_accounts(ns.case_accounts),
        bind=bind,
        inspect=inspect,
        digest_key=digest_key,
        digest_scheme=digest_scheme,
        always_list=ns.always_list,
        case_facts=ns.case_facts,
        case_facts_key=read_case_facts_key(ns),
        session_taint=ns.session_taint,
        case_dir=ns.case_dir,
        offload_bytes=ns.offload_bytes,
        skills_dir=ns.skills_dir or default_skills_dir(),
    )
    print(f"aml gateway: {len(gw.upstreams)} upstream(s), audit={ns.audit}", file=sys.stderr)
    anyio.run(gw.run_stdio)


if __name__ == "__main__":
    main()
