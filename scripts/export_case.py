"""Bundle one orchestrator case folder into a single `case-bundle.json` for the dashboard (ui/).

    uv run python scripts/export_case.py outputs/cases/<case_id>
    uv run python scripts/export_case.py outputs/cases/<case_id> \\
        --out ui/public/cases/<case_id>.json --index ui/public/cases/index.json \\
        [--tx data/processed/agent_tx.parquet] [--expected-head <hash>]

The bundle schema (`mailo-case-bundle/1`) and the case-folder contract are in docs/dashboard.md.
This file is the adapter between the orchestrator's (still moving) output and the UI: it reads
loosely (several key spellings, missing files are fine) and writes one strict shape.

Privacy rules, enforced here and checked by tests/test_export_case.py:
- Only allow-listed fields are copied. Accounts appear only as the opaque `<bank>:<account>` ids
  the agents saw. Raw tool arguments are copied only for allow-listed keys (no free-text queries).
- Accounts are aliases (agent/store.py, `40912377:acct3f9a2b4c5d6e`): a real (non-fixture) bundle
  that holds a raw HI-Small id (`0211050:8088DAF40`, numbered in generation order, a weak label
  leak) is refused. Case folders opened before aliasing need `--legacy-raw-accounts`.
- Never labels: no `is_laundering`, ground-truth typology, `edge_id` or `alert_id` (edge_id is a
  label leak in HI-Small, see docs/agent-harness.md). A final scan refuses to write a bundle that
  contains any forbidden key.
- The recommendation is only ever `escalate_for_review` or `low_priority_for_review`. Anything
  else is shown as `escalate_for_review` and raises an open issue.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

REPO = Path(__file__).resolve().parents[1]
SCHEMA = "mailo-case-bundle/1"

RECOMMENDATIONS = ("escalate_for_review", "low_priority_for_review")
REC_ALIASES = {
    "escalate": "escalate_for_review",
    "escalate_for_review": "escalate_for_review",
    "low_priority": "low_priority_for_review",
    "low-priority": "low_priority_for_review",
    "low_priority_for_review": "low_priority_for_review",
}

# Keys that must never appear anywhere in a bundle (labels and label-leaking ids).
FORBIDDEN_KEYS = frozenset(
    {
        "is_laundering",
        "laundering",
        "label",
        "labels",
        "ground_truth",
        "true_typology",
        "typology_true",
        "true_label",
        "edge_id",
        "alert_id",
        "from_id",
        "to_id",
        "pattern_id",
    }
)
# Tool arguments copied into the bundle. Free text (e.g. web_search `query`) is never copied.
ARG_KEYS = (
    "account",
    "counterparty",
    "direction",
    "tx_id",
    "limit",
    "before_tx_id",
    "evidence_id",
    "case_id",
)
TX_NUM = ("amount_paid", "amount_received")
# The transaction server's tools: the ledger logs their calls (one line per successful call).
TX_TOOLS = frozenset({"account_summary", "list_transactions", "counterparties", "get_transaction"})
TX_STR = ("payment_currency", "receiving_currency", "payment_format")
CITE_RE = re.compile(r"\[tx:(\d+)\]")
IDENTITY_REASONS = {
    "expired": "the capability token has expired",
    "tool_not_allowed": "the capability token does not grant this tool",
    "account_not_allowed": "the capability token does not grant this account",
    "read_only": "the capability token is read-only",
    "agent_mismatch": "the token belongs to another agent",
    "case_mismatch": "the token was minted for another case",
}


# ------------------------------------------------------------------------------------------
# reading


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: expected a JSON object")
    return data


def _load_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn line; the audit verifier reports it for the audit log
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _first(d: dict, *keys: str, default: Any = None) -> Any:
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return default


def _float(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _int(v: Any) -> int | None:
    try:
        return None if v is None or isinstance(v, bool) else int(v)
    except (TypeError, ValueError):
        return None


def _ms(v: Any) -> float | None:
    """Epoch milliseconds from ns / ms / s numbers or an ISO-8601 string."""
    if v is None:
        return None
    if isinstance(v, int | float):
        if v > 1e17:
            return v / 1e6
        if v > 1e11:
            return float(v)
        return v * 1000.0
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp() * 1000.0


def _iso(ms: float | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat().replace("+00:00", "Z")


def _list(v: Any) -> list:
    if v is None:
        return []
    if isinstance(v, str):
        try:
            parsed = json.loads(v)
            return parsed if isinstance(parsed, list) else [v]
        except json.JSONDecodeError:
            return [v]
    return list(v) if isinstance(v, list | tuple) else [v]


def _chain(v: Any) -> list[str]:
    """A token chain as a list, with the lead's self-hop (`[case_lead, case_lead]`) collapsed."""
    out: list[str] = []
    for c in _list(v):
        c = str(c)
        if not out or out[-1] != c:
            out.append(c)
    return out


def _signed(v: Any) -> bool | None:
    """`token.hop_signed` arrives as a bool, a list of bools, or that list as a JSON string."""
    if v is None or isinstance(v, bool):
        return v
    vals = _list(v)
    return all(x is True for x in vals) if vals else None


def role_of(agent_id: str | None) -> str | None:
    """Same rule as core/policy.py: the agent id up to the first ':', '/', '@' or '#'."""
    if not agent_id:
        return None
    return re.split(r"[:/@#]", agent_id, maxsplit=1)[0]


def parse_policies(policies_dir: Path | None) -> dict[str, str]:
    """{rule id: plain-language reason} from the @id / @reason annotations in policies/*.cedar."""
    out = {"default-deny": "no policy permits this call (default deny)"}
    if policies_dir is None or not policies_dir.is_dir():
        return out
    pat = re.compile(r'@id\("([^"]+)"\)\s*@reason\("([^"]*)"\)')
    for f in sorted(policies_dir.glob("*.cedar")):
        for rid, reason in pat.findall(f.read_text()):
            out[rid] = reason
    return out


def _reason_text(rule: str, policies: dict[str, str]) -> str:
    if rule in policies:
        return policies[rule]
    if rule.startswith("identity:"):
        code = rule.split(":", 1)[1]
        return "capability token check failed: " + IDENTITY_REASONS.get(code, code)
    return "denied by the policy gateway"


# ------------------------------------------------------------------------------------------
# transactions


def norm_tx(rec: Any) -> dict | None:
    """One transaction in bundle form, from an agent_tx row or an already-combined record."""
    if not isinstance(rec, dict):
        return None
    tx_id = _int(_first(rec, "tx_id", "id"))
    if tx_id is None:
        return None

    def acct(side: str) -> str | None:
        combined = rec.get(side)
        if isinstance(combined, str) and combined:
            return combined
        bank, acc = rec.get(f"{side}_bank"), rec.get(f"{side}_account")
        if bank is None or acc is None:
            return None
        return f"{bank}:{acc}"

    out = {
        "tx_id": tx_id,
        "timestamp": None if rec.get("timestamp") is None else str(rec["timestamp"]),
        "from": acct("from"),
        "to": acct("to"),
    }
    for k in TX_NUM:
        out[k] = _float(rec.get(k))
    for k in TX_STR:
        out[k] = None if rec.get(k) is None else str(rec[k])
    return out


def _records_of(line: dict) -> list[dict]:
    recs = _first(line, "records", "transactions")
    if recs is None and isinstance(line.get("result"), dict):
        recs = _first(line["result"], "records", "transactions")
    return [r for r in _list(recs) if isinstance(r, dict)]


def hydrate_from_parquet(path: Path, tx_ids: set[int]) -> dict[int, dict]:
    """Look up retrieved tx ids in agent_tx.parquet (the label-free agent view only)."""
    if not tx_ids:
        return {}
    import duckdb

    con = duckdb.connect()
    desc = con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]).fetchall()
    cols = {r[0] for r in desc}
    leaked = cols & FORBIDDEN_KEYS
    if leaked:
        raise ValueError(f"{path.name} has label columns {sorted(leaked)}; use agent_tx.parquet")
    want = [
        "tx_id",
        "timestamp",
        "from_bank",
        "from_account",
        "to_bank",
        "to_account",
        *TX_NUM,
        *TX_STR,
    ]
    sel = ", ".join(c for c in want if c in cols)
    ids = sorted(tx_ids)
    rows = con.execute(
        f"SELECT {sel} FROM read_parquet(?) WHERE tx_id IN (SELECT unnest(?))", [str(path), ids]
    ).fetchall()
    names = [c for c in want if c in cols]
    out = {}
    for row in rows:
        t = norm_tx(dict(zip(names, row, strict=True)))
        if t:
            out[t["tx_id"]] = t
    return out


# ------------------------------------------------------------------------------------------
# audit


def audit_summary(
    path: Path, expected_head: str | None, head_seq: int | None = None
) -> tuple[dict, list[dict]]:
    if not path.exists():
        return (
            {
                "present": False,
                "verified": False,
                "n_events": 0,
                "head_seq": None,
                "head_hash": None,
                "expected_head": expected_head,
                "anchor_seq": head_seq,
                "n_after_anchor": 0,
                "first_bad_seq": None,
                "reason": "no audit.jsonl in the case folder",
                "n_allow": 0,
                "n_deny": 0,
            },
            [],
        )
    try:
        from aml_triage.core.audit import verify
    except ImportError:  # run outside the venv: use the repo's src/
        sys.path.insert(0, str(REPO / "src"))
        from aml_triage.core.audit import verify

    res = verify(path, expected_head=expected_head, head_seq=head_seq)
    records = _load_jsonl(path)
    last = records[-1] if records else {}
    last_seq = _int(last.get("seq"))
    n_after = max(0, last_seq - head_seq) if res.ok and head_seq and last_seq else 0
    calls = [r for r in records if r.get("type") == "tool_call"]
    return (
        {
            "present": True,
            "verified": bool(res.ok),
            "n_events": len(records),
            "head_seq": _int(last.get("seq")),
            "head_hash": last.get("hash"),
            "expected_head": expected_head,
            "anchor_seq": head_seq,
            # records appended after the anchored head (e.g. the final workflow step record)
            "n_after_anchor": n_after,
            "first_bad_seq": res.first_bad_seq,
            "reason": res.reason,
            "n_allow": sum(r.get("decision") == "allow" for r in calls),
            "n_deny": sum(r.get("decision") == "deny" for r in calls),
        },
        records,
    )


# ------------------------------------------------------------------------------------------
# trace


def _find_span_files(case_dir: Path) -> list[Path]:
    files = [case_dir / n for n in ("spans.jsonl", "traces.jsonl", "trace.jsonl")]
    files += sorted(case_dir.glob("*.spans.jsonl"))
    if (case_dir / "spans").is_dir():
        files += sorted((case_dir / "spans").glob("*.jsonl"))
    return [f for f in files if f.exists()]


def _attr(span: dict, *keys: str) -> Any:
    return _first(span.get("attributes") or {}, *keys)


def _span_kind(span: dict) -> str | None:
    kind = _attr(span, "aml.kind")
    if kind:
        return str(kind)
    name = str(span.get("name", ""))
    if _attr(span, "tool.name", "tool"):
        return "tool_call"
    if name == "agent_run" or name.startswith("agent:") or name.startswith("agent_run"):
        return "agent_run"
    return None


def _token(span: dict) -> dict:
    accounts = _attr(span, "token.accounts")
    return {
        "tools": [str(t) for t in _list(_attr(span, "token.tools", "tools"))],
        "read_only": _attr(span, "token.read_only", "read_only"),
        "expires_at": _attr(span, "token.expires_at", "expires_at"),
        "hop_signed": _signed(_attr(span, "token.hop_signed", "hop_signed")),
        "n_accounts": len(accounts) if isinstance(accounts, list) else _int(accounts),
    }


def _token_from_hop(hop: dict, n_accounts: int | None) -> dict:
    """report.json `hops[]` (token id, chain, tools, read-only, expiry; never the token itself)."""
    return {
        "tools": [str(t) for t in _list(hop.get("tools"))],
        "read_only": hop.get("read_only") if isinstance(hop.get("read_only"), bool) else None,
        "expires_at": hop.get("expires_at"),
        "hop_signed": _signed(hop.get("hop_signed")),
        "n_accounts": n_accounts,
    }


def _empty_token() -> dict:
    return {
        "tools": [],
        "read_only": None,
        "expires_at": None,
        "hop_signed": None,
        "n_accounts": None,
    }


def build_agents(
    spans: list[dict],
    audit_calls: list[dict],
    hops: list[dict] | None = None,
    n_case_accounts: int | None = None,
    audit_delegations: list[dict] | None = None,
) -> dict[str, dict]:
    """Agents from the spans, plus agents seen only in the audit log (the orchestrator's
    one-call hops such as ``case_lead:duty-check``, and every agent of a run without spans).
    An audit-only agent starts at its delegation record (else its first call) and ends at its
    last call, so a finished case never shows it as still running."""
    agents: dict[str, dict] = {}
    by_sid: dict[Any, dict] = {s.get("span_id"): s for s in spans if s.get("span_id")}
    agent_sids: dict[Any, str] = {}
    for s in spans:
        if _span_kind(s) != "agent_run":
            continue
        aid = _attr(s, "agent.id", "agent_id") or str(s.get("name", "")).removeprefix("agent:")
        agent_sids[s.get("span_id")] = aid
        ok = _attr(s, "ok")
        status = (s.get("status") or {}).get("code") or "UNSET"
        if isinstance(ok, bool) and status in ("UNSET", "OK"):
            status = "OK" if ok else "ERROR"
        run = (_ms(s.get("start_time_unix_nano")), _ms(s.get("end_time_unix_nano")), status)
        if aid in agents:  # another run of the same agent (writer revision, verify round 2)
            a = agents[aid]
            a["_runs"].append(run)
            starts = [r[0] for r in a["_runs"] if r[0] is not None]
            ends = [r[1] for r in a["_runs"] if r[1] is not None]
            a["start_ms"] = min(starts) if starts else None
            a["end_ms"] = max(ends) if ends else None
            if status == "ERROR":
                a["status"] = "ERROR"
            continue
        agents[aid] = {
            "_runs": [run],
            "agent_id": aid,
            "role": _attr(s, "agent.role", "role") or role_of(aid),
            "parent": _attr(s, "agent.parent", "delegated_by") or None,
            "chain": _chain(_attr(s, "agent.chain", "chain")),
            "token": _token(s),
            "start_ms": _ms(s.get("start_time_unix_nano")),
            "end_ms": _ms(s.get("end_time_unix_nano")),
            "status": status,
            "_parent_sid": s.get("parent_span_id"),
        }
    for a in agents.values():  # parent: attribute, else the nearest agent_run up the span tree,
        sid, seen = a["_parent_sid"], set()  # through delegation and MCP spans
        while not a["parent"] and sid and sid not in seen:
            seen.add(sid)
            if sid in agent_sids and agent_sids[sid] != a["agent_id"]:
                a["parent"] = agent_sids[sid]
            sid = (by_sid.get(sid) or {}).get("parent_span_id")
        if not a["parent"] and len(a["chain"]) > 1 and a["chain"][-1] == a["agent_id"]:
            a["parent"] = a["chain"][-2]  # else the token chain says who delegated
    from_spans = set(agents)
    for r in audit_calls:  # agents seen only in the audit log
        chain = _chain(r.get("chain"))
        aid = r.get("agent_id")
        if aid and aid not in agents:
            agents[aid] = {
                "agent_id": aid,
                "role": role_of(aid),
                "parent": chain[-2] if len(chain) > 1 else None,
                "chain": chain,
                "token": _empty_token(),
                "start_ms": None,
                "end_ms": None,
                "status": "UNSET",
                "_parent_sid": None,
            }
    for aid, a in agents.items():
        if aid in from_spans:
            continue
        calls = [_ms(r.get("ts")) for r in audit_calls if r.get("agent_id") == aid]
        calls = [t for t in calls if t is not None]
        starts = [
            _ms(d.get("ts"))
            for d in audit_delegations or []
            if d.get("to") == aid and _ms(d.get("ts")) is not None
        ]
        start = min(starts) if starts else (min(calls) if calls else None)
        if start is None:
            continue
        a["start_ms"] = start
        a["end_ms"] = max([start, *calls])
        allowed = any(r.get("decision") == "allow" for r in audit_calls if r.get("agent_id") == aid)
        # a one-call hop (`case_lead:<purpose>`) whose only call was denied did not do its job
        a["status"] = "ERROR" if ":" in aid and not allowed else "OK"
    for hop in hops or []:  # token details the spans did not carry (older runs)
        a = agents.get(str(hop.get("agent_id") or hop.get("role") or ""))
        if a is None or not isinstance(hop, dict):
            continue
        t = _token_from_hop(hop, n_case_accounts)
        for k, v in t.items():
            if a["token"].get(k) in (None, []) and v not in (None, []):
                a["token"][k] = v
        if not a["chain"]:
            a["chain"] = _chain(hop.get("chain"))
    for a in agents.values():
        if not a["chain"]:
            chain, cur, seen = [], a["agent_id"], set()
            while cur and cur not in seen:
                seen.add(cur)
                chain.insert(0, cur)
                cur = agents.get(cur, {}).get("parent")
            a["chain"] = chain
        a.pop("_parent_sid", None)
    return agents


def _match_ledger(
    lines: list[dict], calls: list[dict], by_seq: dict[Any, dict]
) -> list[dict | None]:
    """The tool-call event each ledger line belongs to (or None).

    1. A line's `audit_seq` names its audit record directly.
    2. Else, when spans say which calls failed (`is_error`), lines go in order to the calls that
       did not fail: the tool server logs only successful calls.
    3. Else (audit log only), the server's own `seq` counts every call it received, failed ones
       included, so line `seq` k is the k-th call in audit order, if the tools agree.
    4. Else, in order by tool name.
    """
    out: list[dict | None] = [by_seq.get(_int(x.get("audit_seq"))) for x in lines]
    if all(o is not None for o in out):
        return out
    rest = [i for i, o in enumerate(out) if o is None]
    used = {id(o) for o in out if o is not None}
    free = [e for e in calls if id(e) not in used]
    if any(e.get("is_error") is not None for e in free):
        free = [e for e in free if not e.get("is_error")]
    else:
        ordered = sorted(free, key=lambda e: (e.get("audit_seq") is None, e.get("audit_seq") or 0))
        seqs = [_int(lines[i].get("seq")) for i in rest]
        if all(q is not None and 1 <= q <= len(ordered) for q in seqs) and all(
            ordered[q - 1]["tool"] == lines[i].get("tool") for i, q in zip(rest, seqs, strict=True)
        ):
            for i, q in zip(rest, seqs, strict=True):
                out[i] = ordered[q - 1]
            for q in set(range(1, max(seqs, default=0))) - set(seqs):
                if ordered[q - 1].get("is_error") is None:  # the server saw it, logged no result
                    ordered[q - 1]["is_error"] = True
            return out
    taken: set[int] = set()
    for i in rest:
        hit = next(
            (e for e in free if id(e) not in taken and e["tool"] == lines[i].get("tool")), None
        )
        if hit is not None:
            taken.add(id(hit))
        out[i] = hit
    return out


def build_events(
    spans: list[dict],
    audit_records: list[dict],
    ledgers: list[tuple[str, list[dict]]],
    agents: dict[str, dict],
    policies: dict[str, str],
) -> tuple[list[dict], float]:
    """Timeline events sorted by time, with `t_ms` relative to the first one; also that t0."""
    audit_calls = {r.get("seq"): r for r in audit_records if r.get("type") == "tool_call"}
    events: list[dict] = []
    used = set()

    def from_audit(ev: dict, rec: dict) -> None:
        for k_ev, k_rec in (("agent_id", "agent_id"), ("tool", "tool"), ("decision", "decision")):
            if ev.get(k_ev) is not None and rec.get(k_rec) != ev[k_ev]:
                ev["audit_match"] = "mismatch"
            ev[k_ev] = rec.get(k_rec)
        ev["policy_reasons"] = [str(x) for x in _list(rec.get("policy_reasons"))]
        ev["chain"] = _chain(rec.get("chain"))
        ev["audit_seq"] = rec.get("seq")
        used.add(rec.get("seq"))

    for s in spans:
        if _span_kind(s) != "tool_call":
            continue
        ev = {
            "kind": "tool_call",
            "t": _ms(s.get("start_time_unix_nano")),
            "duration_ms": None,
            "agent_id": _attr(s, "agent.id", "agent_id"),
            "tool": _attr(s, "tool.name", "tool"),
            "decision": _attr(s, "decision", "policy.decision"),
            "policy_reasons": [str(x) for x in _list(_attr(s, "policy.reasons", "policy_reasons"))],
            "chain": [],
            "audit_seq": None,
            "audit_match": "missing",
            "is_error": _attr(s, "is_error", "error")
            if isinstance(_attr(s, "is_error", "error"), bool)
            else None,
        }
        t1 = _ms(s.get("end_time_unix_nano"))
        if ev["t"] is not None and t1 is not None:
            ev["duration_ms"] = round(t1 - ev["t"], 1)
        rec = audit_calls.get(_int(_attr(s, "audit.seq", "audit_seq")))
        if rec is not None:
            ev["audit_match"] = "ok"
            from_audit(ev, rec)
        events.append(ev)

    for seq, rec in audit_calls.items():  # audit records no span pointed at
        if seq in used:
            continue
        ev = {
            "kind": "tool_call",
            "t": _ms(rec.get("ts")),
            "duration_ms": None,
            "agent_id": None,
            "tool": None,
            "decision": None,
            "audit_match": "audit_only",
            "is_error": None,
        }
        from_audit(ev, rec)
        events.append(ev)

    for ev in events:
        if not ev["chain"]:
            ev["chain"] = list(agents.get(ev["agent_id"], {}).get("chain") or [ev["agent_id"]])
        ev["decision"] = "allow" if ev["decision"] == "allow" else "deny"
        ev["denial"] = (
            None
            if ev["decision"] == "allow"
            else [
                {"rule": r, "reason": _reason_text(r, policies)}
                for r in (ev["policy_reasons"] or ["default-deny"])
            ]
        )
        ev.update({"args": {}, "returned_tx_ids": [], "returned_accounts": [], "truncated": None})

    # Attach ledger lines (what an allowed call returned) to the tool-call events.
    events.sort(key=lambda e: (e["t"] is None, e["t"] or 0, e.get("audit_seq") or 0))
    by_seq = {e["audit_seq"]: e for e in events if e.get("audit_seq") is not None}
    taken: set[int] = set()
    for agent_key, lines in ledgers:
        tools = TX_TOOLS | {str(x.get("tool")) for x in lines}
        mine = [
            e
            for e in events
            if e["decision"] == "allow"
            and e["tool"] in tools
            and (e["agent_id"] == agent_key or role_of(e["agent_id"]) == agent_key)
            and id(e) not in taken
        ]
        for line, target in zip(lines, _match_ledger(lines, mine, by_seq), strict=True):
            if target is None or id(target) in taken:
                continue
            taken.add(id(target))
            args = line.get("args") if isinstance(line.get("args"), dict) else {}
            target["args"] = {k: args[k] for k in ARG_KEYS if k in args}
            target["returned_tx_ids"] = [
                x for x in map(_int, _list(line.get("returned_tx_ids"))) if x is not None
            ]
            target["returned_accounts"] = [str(a) for a in _list(line.get("returned_accounts"))]
            target["truncated"] = line.get("truncated")
            target["_records"] = _records_of(line)

    # Delegation and agent end markers, one pair per run of each agent.
    for a in agents.values():
        for start, end, status in a.get("_runs") or [(a["start_ms"], a["end_ms"], a["status"])]:
            if start is not None:
                events.append(
                    {
                        "kind": "delegation" if a["parent"] else "agent_start",
                        "t": start,
                        "agent_id": a["parent"] or a["agent_id"],
                        "target": a["agent_id"],
                        "chain": a["chain"],
                        "token": a["token"],
                    }
                )
            if end is not None:
                events.append(
                    {
                        "kind": "agent_end",
                        "t": end,
                        "agent_id": a["agent_id"],
                        "chain": a["chain"],
                        "status": status,
                    }
                )

    order = {"agent_start": 0, "delegation": 1, "tool_call": 2, "agent_end": 3}
    events.sort(
        key=lambda e: (e["t"] is None, e["t"] or 0, order[e["kind"]], e.get("audit_seq") or 0)
    )
    t0 = next((e["t"] for e in events if e["t"] is not None), 0.0)
    for i, e in enumerate(events):
        e["idx"] = i
        e["t_ms"] = None if e["t"] is None else round(e.pop("t") - t0, 1)
        e.pop("t", None)
    return events, t0


# ------------------------------------------------------------------------------------------
# report


def _norm_rec(raw: Any) -> tuple[str, str | None]:
    key = str(raw or "").strip().lower()
    rec = REC_ALIASES.get(key)
    if rec:
        return rec, None
    return "escalate_for_review", (
        f"The case recommended '{raw}', which the dashboard does not show. Agents only draft; "
        "it is shown as escalate_for_review for a person to decide."
    )


def _norm_issue(i: int, raw: Any) -> dict:
    if isinstance(raw, str):
        raw = {"text": raw}
    raw = raw if isinstance(raw, dict) else {"text": str(raw)}
    sev = str(_first(raw, "severity", default="medium")).lower()
    return {
        "id": str(_first(raw, "id", default=f"OI-{i}")),
        "severity": sev if sev in ("high", "medium", "low") else "medium",
        "raised_by": _first(raw, "raised_by", "agent", "agent_id"),
        "text": str(_first(raw, "text", "issue", "description", default="")),
    }


def _issue_key(text: str) -> str:
    return " ".join(str(text).split()).lower()


def _round_issue_texts(rnd: dict) -> set[str]:
    out = set()
    for i in _list(rnd.get("issues")):
        t = i if isinstance(i, str) else (i.get("text") if isinstance(i, dict) else None)
        if t:
            out.add(_issue_key(t))
    return out


TYPOLOGY_ISSUE_RE = re.compile(r"judged the typology as '([^']*)'")


def _issue_rounds(text: str, raw: Any, report: dict) -> set[int]:
    """The checker / verifier rounds an open issue was raised in: an explicit ``round`` on the
    issue, the rounds whose issue list has the same text (after the ``citation check: `` /
    ``verifier: `` prefix), or for a blind typology disagreement the verifier rounds that
    named that typology."""
    rounds: set[int] = set()
    if isinstance(raw, dict):
        for r in _list(_first(raw, "rounds", "round")):
            if _int(r) is not None:
                rounds.add(_int(r))
    m = TYPOLOGY_ISSUE_RE.search(text)
    if text.startswith("verifier:") and m:
        for v in _list(report.get("verifications")):
            if isinstance(v, dict) and v.get("typology") == m.group(1) and _int(v.get("round")):
                rounds.add(_int(v.get("round")))
        return rounds
    body = text.split(": ", 1)[1] if text.startswith(("citation check: ", "verifier: ")) else text
    body = _issue_key(body)
    for key in ("checks", "verifications"):
        for rnd in _list(report.get(key)):
            if isinstance(rnd, dict) and _int(rnd.get("round")) and body in _round_issue_texts(rnd):
                rounds.add(_int(rnd.get("round")))
    return rounds


def dedupe_issues(raw_issues: list, report: dict) -> list[dict]:
    """One open issue per distinct text. The orchestrator copies its open issues into the
    verification block (and a re-run round can raise the same one again), so identical texts
    are merged: the latest copy is kept, with the rounds it was raised in (``rounds``). Ids the
    source did not set are numbered after the merge."""
    merged: dict[str, tuple[dict, bool]] = {}
    for raw in raw_issues:
        issue = _norm_issue(0, raw)
        key = _issue_key(issue["text"])
        rounds = _issue_rounds(issue["text"], raw, report)
        old = merged.pop(key, None)
        if old is not None:
            rounds |= set(old[0].get("rounds") or [])
        issue["rounds"] = sorted(rounds)
        merged[key] = (issue, isinstance(raw, dict) and raw.get("id") is not None)
    out = []
    for n, (issue, explicit_id) in enumerate(merged.values(), 1):
        if not explicit_id:
            issue["id"] = f"OI-{n}"
        if not issue["rounds"]:
            issue.pop("rounds")
        out.append(issue)
    return out


# ------------------------------------------------------------------------------------------
# duty check, vendor screening, low-priority gate, session taint (report.json, 2026-12-29)

# An account alias as the agents see it (agent/store.py): 8-digit bank, `acct` + 12 hex.
ALIAS_RE = re.compile(r"(?<![0-9A-Za-z])[0-9]{8}:acct[0-9a-f]{12}(?![0-9A-Za-z])")
PATH_RE = re.compile(r"(/[\w.@~-]+){2,}")
WORD_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
MAX_DUTIES = 40  # duties shown per case (alert-party duties first); the counts cover them all
MAX_DUTY_TX = 20


def _word(v: Any) -> str | None:
    """A short identifier-like string (status, kind, rule id), else None."""
    s = None if v is None else str(v)
    return s if s and WORD_RE.match(s) else None


def _text(v: Any, n: int = 300) -> str | None:
    """Free text written by code (reasons, errors), with server paths masked."""
    if v is None or isinstance(v, dict | list):
        return None
    s = PATH_RE.sub("<path>", str(v)).strip()
    return (s if len(s) <= n else s[: n - 1] + "…") or None


def _ids(v: Any) -> list[int]:
    return [i for i in (_int(x) for x in _list(v)) if i is not None]


def _norm_obligations(raw: Any, alert_parties: set, alert_tx: int | None) -> dict | None:
    """The orchestrator's duty check (assistant/duties.py summary): status and counts, the
    duties with the alert's own parties first (capped), the need-a-human items grouped by kind
    and reason, and the data warnings. No input/checker digests (they are not for the UI)."""
    if not isinstance(raw, dict) or not raw:
        return None
    duties = []
    for d in _list(raw.get("duties")):
        if not isinstance(d, dict):
            continue
        did = str(d.get("id") or "")
        m = ALIAS_RE.search(did)
        party = m.group(0) if m else None
        head = did[: m.start()].rstrip(":").split(":") if m else []
        txs = _ids(d.get("transaction_ids"))
        duties.append(
            {
                "duty": _word(d.get("duty")),
                "cite": _word(d.get("cite")),
                "party": party,
                "party_role": _word(head[-1]) if len(head) >= 3 else None,
                "alert_party": party is not None and party in alert_parties,
                "covers_alert": alert_tx is not None and alert_tx in txs,
                "n_tx": len(txs),
                "transaction_ids": txs[:MAX_DUTY_TX],
                "total_cad": _float(d.get("total_cad")),
                "deadline": _word(d.get("deadline")),
            }
        )
    duties.sort(key=lambda d: (not d["alert_party"], not d["covers_alert"]))
    groups: dict[tuple, dict] = {}
    for n in _list(raw.get("needs_human")):
        if not isinstance(n, dict):
            continue
        key = (_word(n.get("kind")), _text(n.get("reason")))
        g = groups.setdefault(
            key,
            {"kind": key[0], "reason": key[1], "n_items": 0, "_tx": set(), "covers_alert": False},
        )
        txs = _ids(n.get("transaction_ids"))
        # the duty check groups straddles per party: n_items / n_transactions are the true
        # sizes, transaction_ids only examples
        g["n_items"] += max(1, _int(n.get("n_items")) or 1)
        g["_n_tx"] = g.get("_n_tx", 0) + (_int(n.get("n_transactions")) or 0)
        g["_tx"].update(txs)
        g["covers_alert"] = g["covers_alert"] or (alert_tx is not None and alert_tx in txs)
    needs_human = []
    for g in groups.values():
        n_listed = len(g.pop("_tx"))
        g["n_tx"] = max(n_listed, g.pop("_n_tx", 0))
        needs_human.append(g)
    warnings = [
        {
            "kind": _word(w.get("kind")),
            "reason": _text(w.get("reason")),
            "n_tx": len(_ids(w.get("transaction_ids"))),
        }
        for w in _list(raw.get("data_warnings"))
        if isinstance(w, dict)
    ]
    not_eval = sorted(
        {
            r
            for r in (
                _word(x.get("reason")) if isinstance(x, dict) else _word(x)
                for x in _list(raw.get("not_evaluated"))
            )
            if r
        }
    )
    decision = raw.get("decision")
    return {
        "ran": raw.get("ran") is True,
        "duties_checked": raw.get("duties_checked") is True,
        "status": _word(raw.get("status")),
        "decision": decision if decision in ("allow", "deny") else None,
        "open_duties": _int(raw.get("open_duties"))
        if _int(raw.get("open_duties")) is not None
        else len(duties),
        "needs_human_count": _int(_first(raw, "needs_human_count"))
        if _int(_first(raw, "needs_human_count")) is not None
        else len(_list(raw.get("needs_human"))),
        "n_data_warnings": _int(raw.get("n_data_warnings"))
        if _int(raw.get("n_data_warnings")) is not None
        else len(warnings),
        "n_alert_party_duties": sum(d["alert_party"] for d in duties),
        # informational: duties / judgement items on other case accounts (never block)
        "case_set_open_duties": _int(raw.get("case_set_open_duties")),
        "case_set_needs_human": _int(raw.get("case_set_needs_human")),
        "n_duties": len(duties),
        "duties": duties[:MAX_DUTIES],
        "needs_human": needs_human,
        "data_warnings": warnings,
        "not_evaluated": not_eval,
        "error": _text(raw.get("error"), 200),
        "rules_version": _word(raw.get("amlrules_version")),
    }


def _norm_vendor(raw: Any) -> dict | None:
    """Outside vendor screening (docs/a2a.md): status, counts and per-party hit flags. The
    vendor's trust tag is copied as `trust` (the bundle never carries a `label` key)."""
    if not isinstance(raw, dict) or not raw:
        return None
    results = []
    for r in _list(raw.get("results")):
        if not isinstance(r, dict) or not isinstance(r.get("hit"), bool):
            continue
        acct = r.get("account")
        results.append(
            {
                "account": acct if isinstance(acct, str) and ALIAS_RE.fullmatch(acct) else None,
                "hit": r["hit"],
                "matches": [
                    {k: _word(m.get(k)) for k in ("list", "category")}
                    for m in _list(r.get("matches"))[:10]
                    if isinstance(m, dict)
                ],
            }
        )
    trust = raw.get("label")
    return {
        "status": _word(raw.get("status")),
        "trust": trust if trust in ("untrusted", "trusted") else None,
        "origin": _word(raw.get("origin")),
        "n_parties": _int(raw.get("n_parties")),
        "n_screened": _int(raw.get("n_screened")),
        "n_hits": _int(raw.get("n_hits")),
        "n_errors": len(_list(raw.get("errors"))),
        "results": results,
        "data_warnings": [
            {"kind": _word(w.get("kind")), "reason": _text(w.get("reason"), 200)}
            for w in _list(raw.get("data_warnings"))
            if isinstance(w, dict)
        ],
    }


def _norm_gate(raw: Any) -> dict | None:
    """The gateway's low-priority gate (policies/low-priority.cedar): asked only when the draft
    recommendation was low priority. Allowed or denied, and the first deciding rule."""
    if not isinstance(raw, dict) or not raw:
        return None
    reasons = [r for r in (_word(x) for x in _list(raw.get("policy_reasons"))) if r]
    allowed = raw.get("allowed") is True
    decision = raw.get("decision")
    return {
        "ran": raw.get("ran") is True,
        "allowed": allowed,
        "decision": decision if decision in ("allow", "deny") else None,
        "rule": reasons[0] if reasons else None,
        "policy_reasons": reasons,
        "source": _text(raw.get("source"), 120),
    }


def _norm_taint(raw: Any) -> list[dict]:
    """Per agent session: tainted or clean, why it started tainted (`launch`) and what tainted
    it during the run (`sources`)."""
    out = []
    for t in _list(raw):
        if not isinstance(t, dict) or not _word(t.get("agent_id")):
            continue
        out.append(
            {
                "agent_id": _word(t.get("agent_id")),
                "role": _word(t.get("role")),
                "purpose": _word(t.get("purpose")),
                "tainted": t.get("tainted") is True,
                "launch": [
                    w for w in (_word(x) or _text(x, 80) for x in _list(t.get("launch"))) if w
                ],
                "sources": [w for w in (_word(x) for x in _list(t.get("sources"))) if w],
            }
        )
    return out


def _norm_models(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if _word(k) and _word(v)}


def _norm_check(raw: dict) -> dict | None:
    tx_id = _int(_first(raw, "tx_id", "id"))
    if tx_id is None:
        return None
    status = _first(raw, "status", "result")
    if status is None and isinstance(raw.get("ok"), bool):
        status = "pass" if raw["ok"] else "fail"
    status = str(status or "unchecked").lower()
    status = {"ok": "pass", "passed": "pass", "failed": "fail"}.get(status, status)
    mism = []
    for m in _list(raw.get("mismatches")):
        if isinstance(m, dict):
            mism.append(
                {k: None if m.get(k) is None else str(m[k]) for k in ("field", "cited", "record")}
            )
        else:
            mism.append({"field": str(m), "cited": None, "record": None})
    out = {
        "tx_id": tx_id,
        "status": status if status in ("pass", "fail") else "unchecked",
        "fields_checked": [str(f) for f in _list(raw.get("fields_checked"))],
        "mismatches": mism,
    }
    if "claims" in raw:  # claims-first: the claim ids resting on this record
        out["claims"] = [i for i in (_int(x) for x in _list(raw.get("claims"))) if i is not None]
    return out


CLAIM_KINDS = ("flow", "pattern", "duty", "triage", "judgement", "entity")
CLAIM_TAINT = ("memo_text", "model_output", "writer_judgement")


def _norm_claims(report: dict) -> list[dict]:
    """Claims-first drafts (docs/claims.md): the typed claim records (no claim text), with
    code status, verifier verdict, code-computed taint and the opinion / model-output flag."""
    out = []
    for c in _list(report.get("claims")):
        if not isinstance(c, dict) or _int(c.get("id")) is None:
            continue
        out.append(
            {
                "id": _int(c.get("id")),
                "kind": c.get("kind") if c.get("kind") in CLAIM_KINDS else None,
                "status": str(c.get("status") or "fail")[:16],
                "verdict": None if c.get("verdict") is None else str(c.get("verdict"))[:32],
                "verdict_reason": None
                if c.get("verdict_reason") is None
                else str(c.get("verdict_reason"))[:64],
                "taint": [t for t in _list(c.get("taint")) if t in CLAIM_TAINT],
                "flag": c.get("flag")
                if c.get("flag") in ("model_output", "analyst_opinion")
                else None,
                "tx_ids": [i for i in (_int(x) for x in _list(c.get("tx_ids"))) if i is not None],
                "issues": [str(k)[:64] for k in _list(c.get("issues"))],
            }
        )
    return out


# ------------------------------------------------------------------------------------------
# bundle


def _checks_from_rounds(report: dict, cited: list[int]) -> tuple[list[dict], list[str]]:
    """Per-citation results from report.json's last `checks` (deterministic checker) and
    `verifications` (independent verifier) rounds, for runs written before `verification`.

    A citation passes only if every round present covered it with no issue naming it, fails if an
    issue names it, and is otherwise left unchecked."""
    rounds = []
    for key, name, ids_key in (
        ("checks", "deterministic_checker", "cited_ids"),
        ("verifications", "verifier", "checked_tx_ids"),
    ):
        rs = [r for r in _list(report.get(key)) if isinstance(r, dict)]
        if rs:
            rounds.append((name, rs[-1], ids_key))
    if not rounds:
        return [], []
    out = []
    for tid in cited:
        named = re.compile(rf"(?<!\d){tid}(?!\d)")
        status = "pass"
        for _name, r, ids_key in rounds:
            covered = {_int(x) for x in _list(r.get(ids_key))}
            if any(named.search(json.dumps(i)) for i in _list(r.get("issues"))):
                status = "fail"
                break
            if tid not in covered:
                status = "unchecked"
        out.append({"tx_id": tid, "status": status, "fields_checked": [], "mismatches": []})
    return out, [name for name, _r, _k in rounds]


def _check_clean(obj: Any, path: str = "$") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in FORBIDDEN_KEYS:
                raise ValueError(f"forbidden key {k!r} at {path}")
            _check_clean(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _check_clean(v, f"{path}[{i}]")


# A raw HI-Small account key: 3-7 digit bank code, ':' and a 9-hex account number.
RAW_ACCOUNT_RE = re.compile(r"(?<![0-9A-Za-z])[0-9]{3,7}:[0-9A-F]{9}(?![0-9A-Za-z])")
ACCOUNT_FIELDS = ("from", "to", "from_account", "to_account", "account", "id")


def _check_aliased(bundle: dict) -> None:
    """Refuse a real bundle with any raw account id, or a graph account that is not an alias."""
    from aml_triage.agent.store import is_alias

    def walk(x: Any, path: str) -> None:
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, f"{path}.{k}")
        elif isinstance(x, list):
            for i, v in enumerate(x):
                walk(v, f"{path}[{i}]")
        elif isinstance(x, str) and RAW_ACCOUNT_RE.search(x):
            raise ValueError(
                f"raw account id at {path}: this case predates account aliasing; reopen it on "
                "the aliased agent view, or export with --legacy-raw-accounts"
            )

    walk(bundle, "$")
    for a in (bundle.get("graph") or {}).get("accounts") or []:
        if not is_alias(a.get("id")):
            raise ValueError(f"graph account {a.get('id')!r} is not an account alias")


def public_case_id(case_id: str, alert_id: int | None, alert_tx: int | None) -> str:
    """The orchestrator names cases `case-<alert_id>-<stamp>-<hex>`, and `alert_id` is the alert's
    `edge_id` (a label leak, docs/agent-harness.md). Swap it for the opaque alert `tx_id`."""
    if alert_id is None:
        return case_id
    pat = re.compile(rf"(?<!\d){alert_id}(?!\d)")
    if not pat.search(case_id):
        return case_id
    return pat.sub(f"tx{alert_tx}" if alert_tx is not None else "x", case_id)


def _check_no_alert_id(obj: Any, alert_id: int | None) -> None:
    """Refuse a bundle with the alert_id in any string (tx citations like `tx:123` excepted)."""
    if alert_id is None:
        return
    pat = re.compile(rf"(?<![\d:]){alert_id}(?!\d)")

    def walk(o: Any, path: str) -> None:
        if isinstance(o, dict):
            for k, v in o.items():
                walk(str(k), f"{path}.<key>")
                walk(v, f"{path}.{k}")
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, f"{path}[{i}]")
        elif isinstance(o, str) and pat.search(o):
            raise ValueError(f"alert_id {alert_id} (an edge_id, a label leak) appears at {path}")

    walk(obj, "$")


def build_bundle(
    case_dir: Path | str,
    *,
    tx_parquet: Path | None = None,
    policies_dir: Path | None = REPO / "policies",
    expected_head: str | None = None,
    fixture: bool | None = None,
    legacy_raw_accounts: bool = False,
) -> dict:
    """``legacy_raw_accounts`` exports a case folder opened before account aliasing (its ids
    are raw); otherwise a non-fixture bundle with a raw account id is refused."""
    case_dir = Path(case_dir)
    if not case_dir.is_dir():
        raise FileNotFoundError(f"not a case folder: {case_dir}")
    case = _load_json(case_dir / "case.json")
    report = _load_json(case_dir / "report.json")
    verification = report.get("verification") or _load_json(case_dir / "verification.json")
    policies = parse_policies(policies_dir)
    issues_extra: list[str] = []

    # audit
    if expected_head is None:
        head_file = case_dir / "audit.head"
        expected_head = (head_file.read_text().strip() or None) if head_file.exists() else None
        expected_head = expected_head or case.get("audit_head")
    head_seq: int | None = None
    if expected_head is None:  # the orchestrator records the head it wrote in report.json
        head = (report.get("audit") or {}).get("head")
        if isinstance(head, list | tuple) and len(head) == 2 and isinstance(head[1], str):
            expected_head = head[1]
            head_seq = _int(head[0])
        elif isinstance(head, str):
            expected_head = head
    audit, audit_records = audit_summary(case_dir / "audit.jsonl", expected_head, head_seq)

    # trace
    spans = [s for f in _find_span_files(case_dir) for s in _load_jsonl(f)]
    # Evidence ledgers (ledger/<agent>.jsonl) and the verifier's own query ledgers
    # (runs/<agent>_ledger_<n>.jsonl: not evidence, but what it retrieved). One group per file and
    # agent; the start line (server paths) is dropped.
    ledger_files = (
        sorted((case_dir / "ledger").glob("*.jsonl")) if (case_dir / "ledger").is_dir() else []
    )
    run_ledgers = sorted(
        (case_dir / "runs").glob("*_ledger_*.jsonl") if (case_dir / "runs").is_dir() else [],
        key=lambda f: (f.stem.rsplit("_ledger_", 1)[0], _int(f.stem.rsplit("_", 1)[-1]) or 0),
    )
    ledgers: list[tuple[str, list[dict]]] = []
    for f in [*ledger_files, *run_ledgers]:
        stem = unquote(f.stem)
        default_key = stem.rsplit("_ledger_", 1)[0] if f in run_ledgers else stem
        groups: dict[str, list[dict]] = {}
        for line in _load_jsonl(f):
            if line.get("event") == "start":
                continue
            groups.setdefault(str(line.get("agent_id") or default_key), []).append(line)
        ledgers += list(groups.items())
    audit_calls = [r for r in audit_records if r.get("type") == "tool_call"]
    case_accounts = [str(a) for a in _list(_first(case, "accounts", "case_accounts"))]
    agents = build_agents(
        spans,
        audit_calls,
        hops=[h for h in _list(report.get("hops")) if isinstance(h, dict)],
        n_case_accounts=len(case_accounts) or None,
        audit_delegations=[r for r in audit_records if r.get("type") == "delegation"],
    )
    events, t0 = build_events(spans, audit_records, ledgers, agents, policies)

    # transactions: what the tools returned, plus the alert
    txs: dict[int, dict] = {}
    first_seen: dict[int, int] = {}
    retrieved_by: dict[int, set[str]] = {}
    for e in events:
        for rec in e.pop("_records", []) or []:
            t = norm_tx(rec)
            if t and t["tx_id"] not in txs:
                txs[t["tx_id"]] = t
        for tid in e.get("returned_tx_ids") or []:
            first_seen.setdefault(tid, e["idx"])
            retrieved_by.setdefault(tid, set()).add(e["agent_id"])

    alert_raw = case.get("alert") or {}
    alert_tx = _int(_first(alert_raw, "tx_id"))
    missing = (set(first_seen) | ({alert_tx} if alert_tx else set())) - set(txs)
    if missing and tx_parquet is not None:
        txs.update(hydrate_from_parquet(Path(tx_parquet), missing))
    alert_amount = _float(_first(alert_raw, "amount", "amount_paid"))
    alert_ccy = _first(alert_raw, "currency", "payment_currency")
    if alert_tx and alert_tx not in txs:
        txs[alert_tx] = norm_tx(
            {
                "tx_id": alert_tx,
                "timestamp": alert_raw.get("timestamp"),
                "from": alert_raw.get("from_account"),
                "to": alert_raw.get("to_account"),
                "amount_paid": alert_amount,
                "payment_currency": alert_ccy,
                "amount_received": _first(alert_raw, "amount_received", "amount"),
                "receiving_currency": _first(alert_raw, "receiving_currency", "currency"),
                "payment_format": alert_raw.get("payment_format"),
            }
        )
    for tid in first_seen:
        txs.setdefault(tid, norm_tx({"tx_id": tid}))

    narrative = _first(report, "narrative_md", "narrative")
    if narrative is None and (case_dir / "report.md").exists():
        narrative = (case_dir / "report.md").read_text()
    narrative = narrative or ""
    cited = [x for x in map(_int, _list(report.get("citations"))) if x is not None]
    for m in CITE_RE.findall(narrative):
        if int(m) not in cited:
            cited.append(int(m))
    not_retrieved = [t for t in cited if t not in first_seen and t != alert_tx]
    if not_retrieved:
        issues_extra.append(
            "Cited but never returned by any tool: "
            + ", ".join(f"[tx:{t}]" for t in not_retrieved)
            + ". The writer may cite only evidence in the ledger."
        )

    transactions = []
    for tid, t in sorted(txs.items(), key=lambda kv: (kv[1].get("timestamp") or "", kv[0])):
        transactions.append(
            {
                **t,
                "retrieved_by": sorted(a for a in retrieved_by.get(tid, set()) if a),
                "first_seen_event": first_seen.get(tid),
                "cited": tid in cited,
                "is_alert": tid == alert_tx,
            }
        )
    # Counterparty aggregates: `counterparties(account)` returns accounts, not transactions. Each
    # (queried account, counterparty) pair becomes one undirected link, first seen at that call.
    # The UI hides a link once a drawn transaction joins the same two accounts.
    links: dict[tuple[str, str], dict] = {}
    for e in events:
        if e["kind"] != "tool_call" or not e.get("returned_accounts") or e.get("returned_tx_ids"):
            continue  # calls that returned transactions are drawn as those transactions
        src = (e.get("args") or {}).get("account")
        if not isinstance(src, str):
            continue
        for cp in e["returned_accounts"]:
            if cp == src:
                continue
            key = (src, cp)
            if key not in links:
                links[key] = {
                    "id": f"cp-{len(links) + 1}",
                    "from": src,
                    "to": cp,
                    "kind": "counterparty",
                    "first_seen_event": e["idx"],
                    "retrieved_by": [],
                }
            if e["agent_id"] and e["agent_id"] not in links[key]["retrieved_by"]:
                links[key]["retrieved_by"].append(e["agent_id"])

    acct_ids: dict[str, int] = {a: 0 for a in case_accounts}
    for t in transactions:
        for side in ("from", "to"):
            if t[side]:
                acct_ids[t[side]] = acct_ids.get(t[side], 0) + 1
    for lk in links.values():
        for side in ("from", "to"):
            acct_ids.setdefault(lk[side], 0)
    alert_parties = {alert_raw.get("from_account"), alert_raw.get("to_account")}
    accounts = [
        {"id": a, "in_case": a in case_accounts, "alert_party": a in alert_parties, "n_tx": n}
        for a, n in acct_ids.items()
    ]

    rec, rec_issue = _norm_rec(_first(report, "recommendation", default=case.get("recommendation")))
    if rec_issue:
        issues_extra.append(rec_issue)

    typ_raw = _first(report, "typology", default=case.get("typology"))
    typ_raw = typ_raw if isinstance(typ_raw, dict) else {"name": typ_raw}
    tcheck = (verification or {}).get("typology_check") or {}
    views_raw = (
        report.get("typology_views") if isinstance(report.get("typology_views"), dict) else {}
    )
    agrees = _first(tcheck, "agrees", default=report.get("typology_agreed_by_verifier"))
    typology = {
        "name": _first(typ_raw, "name", "typology", "label"),
        "confidence": _float(
            _first(typ_raw, "confidence", default=report.get("typology_confidence"))
        ),
        "named_by": _first(typ_raw, "named_by", "agent"),
        "verifier_name": _first(
            tcheck, "name", "typology", "label", default=views_raw.get("verifier")
        ),
        "verifier_agrees": agrees if isinstance(agrees, bool) else None,
        # each agent's own call (the verifier's is blind: it never sees the draft's typology)
        "views": {
            str(k): str(v) for k, v in views_raw.items() if isinstance(v, str) and k != "draft"
        },
    }

    checks = [
        c
        for c in (
            _norm_check(r)
            for r in _list((verification or {}).get("citations"))
            if isinstance(r, dict)
        )
        if c
    ]
    if not checks:  # older runs: no per-citation table, only the checker/verifier rounds
        checks, derived_by = _checks_from_rounds(report, cited)
        if derived_by and not (verification or {}).get("checked_by"):
            verification = {**(verification or {}), "checked_by": derived_by}
    checked = {c["tx_id"] for c in checks}
    checks += [
        {"tx_id": t, "status": "unchecked", "fields_checked": [], "mismatches": []}
        for t in cited
        if t not in checked
    ]

    raw_issues = [
        *_list(report.get("open_issues")),
        *_list(case.get("open_issues")),
        *_list((verification or {}).get("open_issues")),
    ]
    open_issues = dedupe_issues(raw_issues, report)
    for text in issues_extra:
        open_issues.append(
            {
                "id": f"EX-{len(open_issues) + 1}",
                "severity": "high",
                "raised_by": "exporter",
                "text": text,
            }
        )

    triage_raw = case.get("triage") or report.get("triage") or _load_json(case_dir / "triage.json")
    triage = {
        "detector_score": _float(_first(triage_raw, "detector_score", "detector")),
        "reranker_score": _float(_first(triage_raw, "reranker_score", "reranker")),
        "percentile": _float(_first(triage_raw, "percentile", "reranker_percentile")),
        "rank": _int(triage_raw.get("rank")),
        "of": _int(_first(triage_raw, "of", "n_alerts")),
        "detector_model": _first(
            triage_raw, "detector_model", "detector_name", default="XGBoost detector"
        ),
        "reranker_model": _first(
            triage_raw, "reranker_model", "reranker_name", default="XGBoost re-ranker"
        ),
    }
    if isinstance(triage_raw.get("detector"), str):
        triage["detector_model"] = triage_raw["detector"]
    if isinstance(triage_raw.get("reranker"), str):
        triage["reranker_model"] = triage_raw["reranker"]

    raw_case_id = str(
        _first(case, "case_id", default=_first(report, "case_id", default=case_dir.name))
    )
    alert_id = _int(_first(case, "alert_id", default=report.get("alert_id")))
    if alert_id is None:
        alert_id = _int((case.get("alert") or {}).get("alert_id"))
    case_id = public_case_id(raw_case_id, alert_id, alert_tx)
    is_fixture = bool(case.get("fixture")) if fixture is None else fixture
    totals = report.get("totals") if isinstance(report.get("totals"), dict) else {}
    run = {
        "model": report.get("model") if isinstance(report.get("model"), str) else None,
        "n_agent_runs": _int(totals.get("n_agent_runs")),
        "wall_s": _float(totals.get("wall_s")),
        "revised": report.get("revised") if isinstance(report.get("revised"), bool) else None,
    }
    denied_rules = sorted({d["rule"] for e in events if e.get("denial") for d in e["denial"]})
    bundle = {
        "schema": SCHEMA,
        "generated_at": _iso(datetime.now(UTC).timestamp() * 1000),
        "fixture": is_fixture,
        "case": {
            "case_id": case_id,
            "created_at": case.get("created_at"),
            "note": case.get("note") if is_fixture else None,
            "alert": {
                "tx_id": alert_tx,
                "timestamp": None
                if alert_raw.get("timestamp") is None
                else str(alert_raw["timestamp"]),
                "from_account": alert_raw.get("from_account"),
                "to_account": alert_raw.get("to_account"),
                "amount": alert_amount,
                "currency": alert_ccy,
                "payment_format": alert_raw.get("payment_format"),
            },
            "accounts": case_accounts,
            "triage": triage,
            "recommendation": rec,
            "typology": typology,
            "open_issues": open_issues,
            "run": run,
            # the workflow's own checks (report.json, 2026-12-29); null/empty for older runs
            "obligations": _norm_obligations(report.get("obligations"), alert_parties, alert_tx),
            "vendor_screening": _norm_vendor(report.get("vendor_screening")),
            "low_priority_gate": _norm_gate(report.get("low_priority_gate")),
            "session_taint": _norm_taint(report.get("session_taint")),
            "models": _norm_models(report.get("models")),
        },
        "graph": {
            "accounts": accounts,
            "transactions": transactions,
            "links": list(links.values()),
        },
        "trace": {
            "agents": sorted(
                agents.values(), key=lambda a: (a["start_ms"] is None, a["start_ms"] or 0)
            ),
            "events": events,
        },
        "report": {
            "narrative_md": narrative,
            "citations": cited,
            "checks": checks,
            **(
                {"claims": _norm_claims(report)}
                if report.get("draft_mode") == "claims" or _list(report.get("claims"))
                else {}
            ),
            "verifier": {
                "checked_by": (verification or {}).get("checked_by"),
                "n_pass": sum(c["status"] == "pass" for c in checks),
                "n_fail": sum(c["status"] == "fail" for c in checks),
                "n_unchecked": sum(c["status"] == "unchecked" for c in checks),
            },
        },
        "audit": audit,
        "policies": {**policies, **{r: _reason_text(r, policies) for r in denied_rules}},
    }
    for a in bundle["trace"]["agents"]:  # times relative to the first trace event, like t_ms
        a.pop("_runs", None)
        for k in ("start_ms", "end_ms"):
            a[k] = None if a[k] is None else round(a[k] - t0, 1)
    _check_clean(bundle)
    _check_no_alert_id(bundle, alert_id)
    if not is_fixture and not legacy_raw_accounts:
        _check_aliased(bundle)
    return bundle


def update_index(
    index_path: Path, bundle_path: Path, bundle: dict, *, default: bool = False
) -> None:
    index_path = Path(index_path)
    entries = json.loads(index_path.read_text()) if index_path.exists() else []
    if isinstance(entries, dict):
        entries = entries.get("cases", [])
    try:
        rel = bundle_path.resolve().relative_to(index_path.resolve().parent).as_posix()
    except ValueError:
        rel = bundle_path.name
    entry = {
        "case_id": bundle["case"]["case_id"],
        "file": rel,
        "fixture": bundle["fixture"],
        "recommendation": bundle["case"]["recommendation"],
        "typology": bundle["case"]["typology"]["name"],
        "alert_tx": bundle["case"]["alert"]["tx_id"],
        "generated_at": bundle["generated_at"],
    }
    old = next((e for e in entries if e.get("case_id") == entry["case_id"]), None)
    if default:
        entry["default"] = True
        for e in entries:
            e.pop("default", None)
    elif old and old.get("default"):
        entry["default"] = True  # re-exporting keeps the landing case
    entries = [e if e is not old else entry for e in entries] if old else [*entries, entry]
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(json.dumps({"cases": entries}, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("case_dir", type=Path)
    p.add_argument("--out", type=Path, help="default: <case_dir>/case-bundle.json")
    p.add_argument(
        "--tx",
        type=Path,
        help="agent_tx.parquet, to fill in retrieved tx fields the ledger does not carry",
    )
    p.add_argument("--policies", type=Path, default=REPO / "policies")
    p.add_argument(
        "--expected-head",
        help="audit head hash stored elsewhere (default: "
        "<case_dir>/audit.head or case.json audit_head)",
    )
    p.add_argument("--index", type=Path, help="also add/replace this case in an index.json")
    p.add_argument(
        "--default",
        action="store_true",
        help="with --index: make this the case the dashboard opens first",
    )
    p.add_argument(
        "--fixture",
        action="store_true",
        default=None,
        help="mark the bundle as a synthetic fixture",
    )
    p.add_argument(
        "--legacy-raw-accounts",
        action="store_true",
        help="export a case opened before account aliasing (raw ids; dashboard only)",
    )
    args = p.parse_args(argv)

    bundle = build_bundle(
        args.case_dir,
        tx_parquet=args.tx,
        policies_dir=args.policies,
        expected_head=args.expected_head,
        fixture=args.fixture,
        legacy_raw_accounts=args.legacy_raw_accounts,
    )
    out = args.out or args.case_dir / "case-bundle.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(bundle, indent=1, ensure_ascii=False) + "\n")
    if args.index:
        update_index(args.index, out, bundle, default=args.default)
    a = bundle["audit"]
    n_deny = sum(
        e["kind"] == "tool_call" and e["decision"] == "deny" for e in bundle["trace"]["events"]
    )
    print(
        f"wrote {out}: {len(bundle['graph']['transactions'])} transactions, "
        f"{len(bundle['trace']['events'])} trace events ({n_deny} denied), "
        f"audit {'verified' if a['verified'] else 'NOT verified'} ({a['n_events']} events)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
