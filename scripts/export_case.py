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


def audit_summary(path: Path, expected_head: str | None) -> tuple[dict, list[dict]]:
    if not path.exists():
        return (
            {
                "present": False,
                "verified": False,
                "n_events": 0,
                "head_seq": None,
                "head_hash": None,
                "expected_head": expected_head,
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

    res = verify(path, expected_head=expected_head)
    records = _load_jsonl(path)
    last = records[-1] if records else {}
    calls = [r for r in records if r.get("type") == "tool_call"]
    return (
        {
            "present": True,
            "verified": bool(res.ok),
            "n_events": len(records),
            "head_seq": _int(last.get("seq")),
            "head_hash": last.get("hash"),
            "expected_head": expected_head,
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
        "tools": [str(t) for t in _list(_attr(span, "token.tools"))],
        "read_only": _attr(span, "token.read_only"),
        "expires_at": _attr(span, "token.expires_at"),
        "hop_signed": _attr(span, "token.hop_signed"),
        "n_accounts": len(accounts) if isinstance(accounts, list) else _int(accounts),
    }


def build_agents(spans: list[dict], audit_calls: list[dict]) -> dict[str, dict]:
    agents: dict[str, dict] = {}
    by_sid = {}
    for s in spans:
        if _span_kind(s) != "agent_run":
            continue
        aid = _attr(s, "agent.id", "agent_id") or str(s.get("name", "")).removeprefix("agent:")
        by_sid[s.get("span_id")] = aid
        agents[aid] = {
            "agent_id": aid,
            "role": _attr(s, "agent.role") or role_of(aid),
            "parent": _attr(s, "agent.parent", "delegated_by") or None,
            "chain": [str(c) for c in _list(_attr(s, "agent.chain", "chain"))],
            "token": _token(s),
            "start_ms": _ms(s.get("start_time_unix_nano")),
            "end_ms": _ms(s.get("end_time_unix_nano")),
            "status": (s.get("status") or {}).get("code") or "UNSET",
            "_parent_sid": s.get("parent_span_id"),
        }
    for a in agents.values():  # parent from the span tree when no attribute says it
        if not a["parent"] and a["_parent_sid"] in by_sid:
            a["parent"] = by_sid[a["_parent_sid"]]
    for r in audit_calls:  # agents seen only in the audit log
        chain = [str(c) for c in _list(r.get("chain"))]
        aid = r.get("agent_id")
        if aid and aid not in agents:
            agents[aid] = {
                "agent_id": aid,
                "role": role_of(aid),
                "parent": chain[-2] if len(chain) > 1 else None,
                "chain": chain,
                "token": {
                    "tools": [],
                    "read_only": None,
                    "expires_at": None,
                    "hop_signed": None,
                    "n_accounts": None,
                },
                "start_ms": None,
                "end_ms": None,
                "status": "UNSET",
                "_parent_sid": None,
            }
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


def build_events(
    spans: list[dict],
    audit_records: list[dict],
    ledgers: dict[str, list[dict]],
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
        ev["chain"] = [str(x) for x in _list(rec.get("chain"))]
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
    for agent_key, lines in ledgers.items():
        queue = [
            e
            for e in events
            if e["decision"] == "allow"
            and (e["agent_id"] == agent_key or role_of(e["agent_id"]) == agent_key)
        ]
        taken: set[int] = set()
        for line in lines:
            target = by_seq.get(_int(line.get("audit_seq")))
            if target is None:
                target = next(
                    (e for e in queue if id(e) not in taken and e["tool"] == line.get("tool")),
                    None,
                )
            if target is None:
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

    # Delegation and agent end markers from the agent runs.
    for a in agents.values():
        if a["start_ms"] is not None:
            events.append(
                {
                    "kind": "delegation" if a["parent"] else "agent_start",
                    "t": a["start_ms"],
                    "agent_id": a["parent"] or a["agent_id"],
                    "target": a["agent_id"],
                    "chain": a["chain"],
                    "token": a["token"],
                }
            )
        if a["end_ms"] is not None:
            events.append(
                {
                    "kind": "agent_end",
                    "t": a["end_ms"],
                    "agent_id": a["agent_id"],
                    "chain": a["chain"],
                    "status": a["status"],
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
    return {
        "tx_id": tx_id,
        "status": status if status in ("pass", "fail") else "unchecked",
        "fields_checked": [str(f) for f in _list(raw.get("fields_checked"))],
        "mismatches": mism,
    }


# ------------------------------------------------------------------------------------------
# bundle


def _check_clean(obj: Any, path: str = "$") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in FORBIDDEN_KEYS:
                raise ValueError(f"forbidden key {k!r} at {path}")
            _check_clean(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _check_clean(v, f"{path}[{i}]")


def build_bundle(
    case_dir: Path | str,
    *,
    tx_parquet: Path | None = None,
    policies_dir: Path | None = REPO / "policies",
    expected_head: str | None = None,
    fixture: bool | None = None,
) -> dict:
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
    audit, audit_records = audit_summary(case_dir / "audit.jsonl", expected_head)

    # trace
    spans = [s for f in _find_span_files(case_dir) for s in _load_jsonl(f)]
    ledgers: dict[str, list[dict]] = {}
    if (case_dir / "ledger").is_dir():
        for f in sorted((case_dir / "ledger").glob("*.jsonl")):
            for line in _load_jsonl(f):
                if line.get("event") == "start":
                    continue
                key = str(line.get("agent_id") or unquote(f.stem))
                ledgers.setdefault(key, []).append(line)
    audit_calls = [r for r in audit_records if r.get("type") == "tool_call"]
    agents = build_agents(spans, audit_calls)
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
    if alert_tx and alert_tx not in txs:
        txs[alert_tx] = norm_tx(
            {
                "tx_id": alert_tx,
                "timestamp": alert_raw.get("timestamp"),
                "from": alert_raw.get("from_account"),
                "to": alert_raw.get("to_account"),
                "amount_paid": alert_raw.get("amount"),
                "payment_currency": alert_raw.get("currency"),
                "amount_received": alert_raw.get("amount"),
                "receiving_currency": alert_raw.get("currency"),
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

    case_accounts = [str(a) for a in _list(_first(case, "accounts", "case_accounts"))]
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
    acct_ids: dict[str, int] = {a: 0 for a in case_accounts}
    for t in transactions:
        for side in ("from", "to"):
            if t[side]:
                acct_ids[t[side]] = acct_ids.get(t[side], 0) + 1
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
    typology = {
        "name": _first(typ_raw, "name", "typology", "label"),
        "confidence": _float(typ_raw.get("confidence")),
        "named_by": _first(typ_raw, "named_by", "agent"),
        "verifier_name": _first(tcheck, "name", "typology", "label"),
        "verifier_agrees": tcheck.get("agrees") if isinstance(tcheck.get("agrees"), bool) else None,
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
    open_issues = [_norm_issue(i, r) for i, r in enumerate(raw_issues, 1)]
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
        "percentile": _float(triage_raw.get("percentile")),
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

    case_id = str(_first(case, "case_id", default=_first(report, "case_id", default=case_dir.name)))
    is_fixture = bool(case.get("fixture")) if fixture is None else fixture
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
                "amount": _float(alert_raw.get("amount")),
                "currency": alert_raw.get("currency"),
                "payment_format": alert_raw.get("payment_format"),
            },
            "accounts": case_accounts,
            "triage": triage,
            "recommendation": rec,
            "typology": typology,
            "open_issues": open_issues,
        },
        "graph": {"accounts": accounts, "transactions": transactions},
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
        for k in ("start_ms", "end_ms"):
            a[k] = None if a[k] is None else round(a[k] - t0, 1)
    _check_clean(bundle)
    return bundle


def update_index(index_path: Path, bundle_path: Path, bundle: dict) -> None:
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
        "generated_at": bundle["generated_at"],
    }
    entries = [e for e in entries if e.get("case_id") != entry["case_id"]] + [entry]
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
        "--fixture",
        action="store_true",
        default=None,
        help="mark the bundle as a synthetic fixture",
    )
    args = p.parse_args(argv)

    bundle = build_bundle(
        args.case_dir,
        tx_parquet=args.tx,
        policies_dir=args.policies,
        expected_head=args.expected_head,
        fixture=args.fixture,
    )
    out = args.out or args.case_dir / "case-bundle.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(bundle, indent=1, ensure_ascii=False) + "\n")
    if args.index:
        update_index(args.index, out, bundle)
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
