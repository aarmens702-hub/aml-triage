"""Write a SYNTHETIC fixture case folder in the shape the orchestrator is expected to produce.

FIXTURE / SYNTHETIC DATA. Every account id, amount and agent step below is made up by hand for
the dashboard demo and the export tests. Nothing here comes from the IBM AML data or a real run.

Layout written to <out_dir>/<case_id>/ (see docs/dashboard.md, "Case folder the exporter reads"):

    case.json            alert, case account set, triage scores
    report.json          recommendation, typology, narrative, citations, verifier results, issues
    report.md            the narrative as Markdown
    audit.jsonl          hash-chained audit log, written with aml_triage.core.audit.AuditLog
    audit.head           expected head hash, stored apart from the log
    ledger/<agent>.jsonl evidence ledger per agent (tool server log, with returned records)
    spans.jsonl          OpenTelemetry spans in core/tracing.py's JSONL format

Usage:
    uv run python ui/fixtures/make_fixture_case.py ui/fixtures
"""

# ruff: noqa: E501  (the hand-written fixture tables below are kept one row per line)
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aml_triage.core.audit import AuditLog, tool_call_event

CASE_ID = "case-fixture-001"
T0 = datetime(2026, 12, 13, 15, 0, 0, tzinfo=UTC)  # run start (synthetic)
DIGEST_KEY = b"fixture-digest-key"

# --- synthetic accounts -------------------------------------------------------------------
S = "0118:80A11C2F0"  # source of funds
M1, M2, M3, M4 = "0213:80B3D4410", "0302:80C77E1A0", "0213:80D0F9B20", "0451:80E2A6C70"
C = "0070:81F4B0D30"  # collector (alert receiver)
X = "0099:8104E7A50"  # counterparty outside the case account set
P = "0118:80A99B110"  # earlier payer into S, outside the case account set
CASE_ACCOUNTS = [S, M1, M2, M3, M4, C]

USD, EUR = "US Dollar", "Euro"


def tx(tx_id, ts, frm, to, amt, cur=USD, amt_r=None, cur_r=None, fmt="ACH"):
    fb, fa = frm.split(":")
    tb, ta = to.split(":")
    return {
        "tx_id": tx_id,
        "timestamp": ts,
        "from_bank": fb,
        "from_account": fa,
        "to_bank": tb,
        "to_account": ta,
        "amount_paid": amt,
        "payment_currency": cur,
        "amount_received": amt if amt_r is None else amt_r,
        "receiving_currency": cur if cur_r is None else cur_r,
        "payment_format": fmt,
    }


TXS = {
    t["tx_id"]: t
    for t in [
        tx(5118002, "2022-09-02 09:14:00", P, S, 48200.0, fmt="Wire"),
        tx(5119004, "2022-09-03 11:40:00", C, X, 2100.0, fmt="Credit Card"),
        tx(5119870, "2022-09-04 17:30:00", X, C, 1500.0, EUR, 1612.4, USD, fmt="Wire"),
        tx(5120100, "2022-09-05 10:02:00", S, M1, 9800.0),
        tx(5120101, "2022-09-05 10:02:00", S, M2, 9750.0),
        tx(5120102, "2022-09-05 10:03:00", S, M3, 9900.0),
        tx(5120103, "2022-09-05 10:03:00", S, M4, 9850.0),
        tx(5121540, "2022-09-06 14:20:00", M1, C, 9700.0),
        tx(5121541, "2022-09-06 14:21:00", M2, C, 9650.0),
        tx(5121548, "2022-09-06 14:27:00", M3, C, 9800.0),
        tx(5121702, "2022-09-06 16:05:00", M4, C, 9750.0),
    ]
}
ALERT_TX = 5121702
CITED = [5121702, 5121540, 5121541, 5121548, 5120100, 5120101, 5120102, 5120103]

ANALYST_TOOLS = ["account_summary", "list_transactions", "counterparties", "get_transaction"]
# fmt: off
# (agent, parent, start_s, end_s, tools granted on the hop)
AGENTS = [
    ("case_lead",           None,        0.0, 96.0, ["triage_score", "list_evidence", "get_evidence", "save_draft"]),
    ("transaction_analyst", "case_lead", 3.0, 47.0, ANALYST_TOOLS),
    ("news_agent",          "case_lead", 20.0, 31.0, ["web_search", "news_fetch"]),
    ("pattern_specialist",  "case_lead", 49.0, 60.0, ["list_evidence", "get_evidence"]),
    ("report_writer",       "case_lead", 61.0, 78.0, ["list_evidence", "get_evidence"]),
    ("verifier",            "case_lead", 79.0, 92.0, ["get_evidence", "get_transaction"]),
]
# (t_s, agent, tool, args, decision, reasons, returned tx ids, returned accounts)
CALLS = [
    (1.2,  "case_lead", "triage_score", {"tx_id": ALERT_TX}, "allow", ["role-case-lead-read"], [], []),
    (4.1,  "transaction_analyst", "get_transaction", {"tx_id": ALERT_TX}, "allow", ["role-transaction-analyst"], [ALERT_TX], []),
    (6.0,  "transaction_analyst", "account_summary", {"account": C}, "allow", ["role-transaction-analyst"], [], []),
    (9.4,  "transaction_analyst", "list_transactions", {"account": C, "direction": "in"}, "allow", ["role-transaction-analyst"], [5121702, 5121548, 5121541, 5121540, 5119870], [M4, M3, M2, M1, X]),
    (13.0, "transaction_analyst", "counterparties", {"account": C, "direction": "both"}, "allow", ["role-transaction-analyst"], [], [M4, M3, M2, M1, X]),
    (16.2, "transaction_analyst", "account_summary", {"account": X}, "deny", ["case-scope"], [], []),
    (21.0, "news_agent", "web_search", {"query": f"{C} fraud"}, "deny", ["no-pii-to-external"], [], []),
    (24.5, "news_agent", "web_search", {"query": "payroll structuring shell company news"}, "allow", ["role-news-agent"], [], []),
    (26.0, "transaction_analyst", "list_transactions", {"account": M4, "direction": "in"}, "allow", ["role-transaction-analyst"], [5120103], [S]),
    (30.3, "transaction_analyst", "list_transactions", {"account": S, "direction": "out"}, "allow", ["role-transaction-analyst"], [5120103, 5120102, 5120101, 5120100], [M4, M3, M2, M1]),
    (35.8, "transaction_analyst", "list_transactions", {"account": S, "direction": "in"}, "allow", ["role-transaction-analyst"], [5118002], [P]),
    (41.0, "transaction_analyst", "list_transactions", {"account": C, "direction": "out"}, "allow", ["role-transaction-analyst"], [5119004], [X]),
    (51.0, "pattern_specialist", "list_evidence", {}, "allow", ["role-pattern-specialist"], [], []),
    (55.5, "pattern_specialist", "get_evidence", {"evidence_id": "ev-analyst"}, "allow", ["role-pattern-specialist"], [], []),
    (63.0, "report_writer", "get_evidence", {"evidence_id": "ev-analyst"}, "allow", ["role-writer"], [], []),
    (70.2, "report_writer", "get_transaction", {"tx_id": 5121548}, "deny", ["default-deny"], [], []),
    (81.0, "verifier", "get_transaction", {"tx_id": 5121702}, "allow", ["role-verifier"], [5121702], []),
    (82.4, "verifier", "get_transaction", {"tx_id": 5121540}, "allow", ["role-verifier"], [5121540], []),
    (83.7, "verifier", "get_transaction", {"tx_id": 5121541}, "allow", ["role-verifier"], [5121541], []),
    (85.0, "verifier", "get_transaction", {"tx_id": 5121548}, "allow", ["role-verifier"], [5121548], []),
    (86.2, "verifier", "get_evidence", {"evidence_id": "ev-analyst"}, "allow", ["role-verifier"], [5120100, 5120101, 5120102, 5120103], []),
    (93.5, "case_lead", "save_draft", {"case_id": CASE_ID}, "allow", ["role-case-lead-draft"], [], []),
]
# fmt: on

NARRATIVE = f"""## Summary

**Synthetic fixture case.** Account {C} received four ACH payments of USD 9,650 to 9,750 from four
different accounts within two hours on 2022-09-06 [tx:5121540] [tx:5121541] [tx:5121548]
[tx:{ALERT_TX}]. The day before, each of those four senders had received a payment of a similar
size from one account, {S} [tx:5120100] [tx:5120101] [tx:5120102] [tx:5120103].

## Pattern

The funds left one account, split across four intermediaries, and came back together at {C}
within about 30 hours. Every leg was below USD 10,000. This matches a **scatter-gather**
pattern. The intermediaries kept almost all of each payment (USD 50 to 200 less went out than
came in).

## Evidence notes

- The third gathering payment was USD 9,850 [tx:5121548].
- {C} also had small two-way activity with {X}, an account outside this case. Its history was
  not retrieved (access outside the case account set was denied).
- {S} was funded by a single USD 48,200 wire four days before the split.

## Recommendation

Escalate for review by an analyst. The pattern, the timing and the amounts kept below the
reporting threshold together justify a closer look. This is a draft; a person decides.
"""

REPORT = {
    "case_id": CASE_ID,
    "recommendation": "escalate_for_review",
    "typology": {"name": "scatter-gather", "confidence": 0.82, "named_by": "pattern_specialist"},
    "citations": CITED,
    "verification": {
        "checked_by": "verifier",
        "citations": [
            {"tx_id": t, "status": "pass", "fields_checked": ["from", "to", "amount", "time"]}
            for t in CITED
            if t != 5121548
        ]
        + [
            {
                "tx_id": 5121548,
                "status": "fail",
                "fields_checked": ["from", "to", "amount", "time"],
                "mismatches": [{"field": "amount", "cited": "USD 9,850", "record": "USD 9,800"}],
            }
        ],
        "typology_check": {"name": "scatter-gather", "agrees": True, "blind": True},
    },
    "open_issues": [
        {
            "id": "OI-1",
            "severity": "high",
            "raised_by": "verifier",
            "text": "Citation [tx:5121548]: the narrative says USD 9,850 but the record says "
            "USD 9,800. The writer must correct it before review.",
        },
        {
            "id": "OI-2",
            "severity": "medium",
            "raised_by": "transaction_analyst",
            "text": f"Counterparty {X} is outside the case account set, so its history was not "
            "retrieved (case-scope denial). An analyst can widen the scope if it matters.",
        },
    ],
}

CASE = {
    "case_id": CASE_ID,
    "fixture": True,
    "note": "SYNTHETIC FIXTURE: hand-made data for the dashboard demo, not a real run.",
    "created_at": T0.isoformat().replace("+00:00", "Z"),
    "alert": {
        "alert_id": 987654,  # edge_id-like id: the exporter must drop it (label leak in HI-Small)
        "tx_id": ALERT_TX,
        "timestamp": TXS[ALERT_TX]["timestamp"],
        "from_account": M4,
        "to_account": C,
        "amount": 9750.0,
        "currency": USD,
        "payment_format": "ACH",
    },
    "accounts": CASE_ACCOUNTS,
    "triage": {
        "detector_score": 0.913,
        "reranker_score": 0.968,
        "percentile": 99.2,
        "rank": 14,
        "of": 1830,
        "detector": "XGBoost detector",
        "reranker": "XGBoost re-ranker",
    },
}


def _hex(seed: str, n: int) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[:n]


def _ns(t_s: float) -> int:
    return int((T0 + timedelta(seconds=t_s)).timestamp() * 1e9)


def _span(name, sid, parent, start_s, end_s, attrs, status="OK"):
    return {
        "name": name,
        "trace_id": _hex(CASE_ID, 32),
        "span_id": sid,
        "parent_span_id": parent,
        "kind": "INTERNAL",
        "start_time_unix_nano": _ns(start_s),
        "end_time_unix_nano": _ns(end_s),
        "status": {"code": status, "description": None},
        "attributes": attrs,
        "events": [],
        "links": [],
        "resource": {"service.name": "aml-orchestrator"},
        "scope": {"name": "aml_triage", "version": None},
    }


def chain_of(agent: str) -> list[str]:
    parent = {a: p for a, p, *_ in AGENTS}
    out = [agent]
    while parent[out[0]]:
        out.insert(0, parent[out[0]])
    return out


def write_case(out_dir: Path) -> Path:
    case_dir = Path(out_dir) / CASE_ID
    if case_dir.exists():
        shutil.rmtree(case_dir)
    (case_dir / "ledger").mkdir(parents=True)

    (case_dir / "case.json").write_text(json.dumps(CASE, indent=2) + "\n")
    (case_dir / "report.json").write_text(json.dumps(REPORT, indent=2) + "\n")
    (case_dir / "report.md").write_text(NARRATIVE)

    spans: list[dict] = []
    agent_sid = {a: _hex(f"agent:{a}", 16) for a, *_ in AGENTS}
    for agent, parent, s0, s1, tools in AGENTS:
        expires = (T0 + timedelta(seconds=s0, minutes=60 if parent is None else 20)).isoformat()
        spans.append(
            _span(
                "agent_run",
                agent_sid[agent],
                agent_sid[parent] if parent else None,
                s0,
                s1,
                {
                    "aml.kind": "agent_run",
                    "agent.id": agent,
                    "agent.parent": parent or "",
                    "agent.chain": json.dumps(chain_of(agent)),
                    "case.id": CASE_ID,
                    "token.tools": tools,
                    "token.read_only": agent not in ("case_lead",),
                    "token.expires_at": expires.replace("+00:00", "Z"),
                    "token.hop_signed": parent is not None,
                    "token.accounts": len(CASE_ACCOUNTS),
                },
            )
        )

    log = AuditLog(case_dir / "audit.jsonl")
    ledgers: dict[str, list[dict]] = {}
    for i, (t, agent, tool, args, decision, reasons, tx_ids, accts) in enumerate(CALLS, 1):
        result = {"tx_ids": tx_ids} if decision == "allow" else None
        log.append(
            tool_call_event(
                case_id=CASE_ID,
                agent_id=agent,
                chain=chain_of(agent),
                tool=tool,
                args=args,
                decision=decision,
                policy_reasons=reasons,
                result=result,
                digest_key=DIGEST_KEY,
            )
        )
        spans.append(
            _span(
                "tool_call",
                _hex(f"call:{i}", 16),
                agent_sid[agent],
                t,
                t + 0.35,
                {
                    "aml.kind": "tool_call",
                    "agent.id": agent,
                    "tool.name": tool,
                    "decision": decision,
                    "policy.reasons": reasons,
                    "audit.seq": i,
                },
                status="OK" if decision == "allow" else "ERROR",
            )
        )
        if decision == "allow":
            ledgers.setdefault(agent, []).append(
                {
                    "seq": len(ledgers.get(agent, [])) + 1,
                    "time": (T0 + timedelta(seconds=t)).isoformat().replace("+00:00", "Z"),
                    "tool": tool,
                    "args": args,
                    "returned_tx_ids": tx_ids,
                    "returned_accounts": accts,
                    "records": [TXS[x] for x in tx_ids],
                    "truncated": False,
                    "audit_seq": i,
                    "ms": 120.0,
                }
            )
    _, head = log.head()
    (case_dir / "audit.head").write_text(head + "\n")

    for agent, lines in ledgers.items():
        start = {"seq": 0, "event": "start", "cutoff": TXS[ALERT_TX]["timestamp"], "tx": "/abs/x"}
        body = [start, *lines] if agent == "transaction_analyst" else lines
        (case_dir / "ledger" / f"{agent}.jsonl").write_text(
            "".join(json.dumps(x) + "\n" for x in body)
        )
    spans.sort(key=lambda s: s["end_time_unix_nano"])  # exporters write spans as they end
    (case_dir / "spans.jsonl").write_text("".join(json.dumps(s) + "\n" for s in spans))
    return case_dir


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent
    print(write_case(target))
