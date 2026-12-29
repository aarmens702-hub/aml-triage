"""``reporting_obligations`` for one case: past-only, case-scoped transactions -> AmlRules checker
-> duties, ``needs_human`` items, ``data_warnings`` and coverage notes.

``needs_human`` (decision 1, docs/sprints/2026-12-29-wiring.md) holds only judgement items that
can change a duty: the checker's ``window_straddle``, ``exemption_relied_on`` and
``directive_high_risk``. They block ``low_priority_for_review``. Missing-data items
(``eftr_international_unknown``: HI-Small has no countries; ``scope_incomplete``: cash or Bitcoin
across the case boundary) go to ``data_warnings``: stated in the report, never blocking.

Scope matches the gateway's case filter (``core/gateway.py``, ``filter_payload``): a transaction
is checked only when **both** its accounts are in the case, and only when its timestamp is at or
before the case cutoff (the alert time; the same past-only view as the transaction tools). Cash
and virtual-currency transactions with one side outside the case are counted, never listed, and
raise a ``scope_incomplete`` item, because a duty on an in-case account could rest on them.
"""

from __future__ import annotations

import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from aml_triage.agent.store import TxStore
from aml_triage.case import Case
from aml_triage.rules.checker import (
    WINDOW_MINUTES,
    CheckerConfig,
    CheckerError,
    build_input,
    run_checker,
)
from aml_triage.rules.mapping import (
    CASH,
    EFT,
    OTHER,
    VIRTUAL_CURRENCY,
    Calendar,
    RateTable,
    RulesTxn,
    cents_to_cad,
    day_from_number,
    day_number,
    is_eft_candidate,
    map_record,
    minutes_to_dt,
)

MAX_LISTED_IDS = 50
# The checker is quadratic in its input (docs/fintrac-rules.md: ~1.7 s for 3,000 transactions).
# Real HI-Small cases send ~100-200 rows; refuse (duties NOT checked) rather than run for minutes.
DEFAULT_MAX_CHECKER_TRANSACTIONS = 5000
_LOCK = threading.RLock()  # one DuckDB connection, sync tools run in worker threads
DISCLAIMER = (
    "Canadian FINTRAC reporting rules applied to synthetic IBM AML data as a demonstration. "
    "Amounts are converted with an illustrative rate table implied by the synthetic data (not "
    "Bank of Canada rates). This tool states what the modelled rules require; it files nothing. "
    "Filing, and every needs_human item, is a human decision."
)
EFTR_REF = (
    "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/eft-dt/eft-dt-eng"
)
DIRECTIVE_REF = "https://fintrac-canafe.canada.ca/obligations/directives-eng"
STR_REF = (
    "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/str-dod/str-dod-eng"
)
LEAN_REF = "docs/fintrac-rules.md"

# Columns read from the past-only ``tx`` view (raw amounts: the agent-facing records round
# amounts to 2 decimals, which would zero out small Bitcoin amounts).
_COLS = (
    "tx_id, timestamp, from_bank, from_account, to_bank, to_account, amount_paid, "
    "payment_currency, amount_received, receiving_currency, payment_format"
)


class CaseTooLarge(CheckerError):
    pass


@dataclass
class CaseTransactions:
    records: list[dict[str, Any]]  # in-scope rows, raw amounts, accounts as "<bank>:<account>"
    excluded_cash_vc: int  # cash / VC rows with exactly one account in the case
    by_format: dict[str, int] = field(default_factory=dict)


def _fmt_ts(v: Any) -> str:
    return v.strftime("%Y-%m-%d %H:%M") if isinstance(v, datetime) else str(v)


def load_case_transactions(store: TxStore, accounts: frozenset[str]) -> CaseTransactions:
    """In-case transactions at or before the store's cutoff (both accounts in ``accounts``)."""
    pairs = sorted(tuple(a.split(":", 1)) for a in accounts if a.count(":") == 1)
    con = store.con
    with _LOCK:
        con.execute("CREATE OR REPLACE TEMP TABLE ob_case_acc (bank VARCHAR, acct VARCHAR)")
        if pairs:
            con.executemany("INSERT INTO ob_case_acc VALUES (?, ?)", pairs)
        try:
            cur = con.execute(
                f"""
                SELECT {_COLS} FROM tx
                WHERE EXISTS (SELECT 1 FROM ob_case_acc c
                              WHERE c.bank = tx.from_bank AND c.acct = tx.from_account)
                  AND EXISTS (SELECT 1 FROM ob_case_acc c
                              WHERE c.bank = tx.to_bank AND c.acct = tx.to_account)
                ORDER BY timestamp, tx_id
                """
            )
            names = [d[0] for d in cur.description]
            rows = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]
            (excluded,) = con.execute(
                """
                SELECT count(*) FROM tx
                WHERE payment_format IN ('Cash', 'Bitcoin')
                  AND (EXISTS (SELECT 1 FROM ob_case_acc c
                               WHERE c.bank = tx.from_bank AND c.acct = tx.from_account)
                       <> EXISTS (SELECT 1 FROM ob_case_acc c
                                  WHERE c.bank = tx.to_bank AND c.acct = tx.to_account))
                """
            ).fetchone()
        finally:
            con.execute("DROP TABLE IF EXISTS ob_case_acc")
    recs = [
        {
            "tx_id": int(r["tx_id"]),
            "timestamp": _fmt_ts(r["timestamp"]),
            "from_account": f"{r['from_bank']}:{r['from_account']}",
            "to_account": f"{r['to_bank']}:{r['to_account']}",
            "amount_paid": r["amount_paid"],
            "payment_currency": r["payment_currency"],
            "amount_received": r["amount_received"],
            "receiving_currency": r["receiving_currency"],
            "payment_format": r["payment_format"],
        }
        for r in rows
    ]
    return CaseTransactions(
        records=recs,
        excluded_cash_vc=int(excluded or 0),
        by_format=dict(sorted(Counter(r["payment_format"] for r in recs).items())),
    )


def _record_out(rec: dict[str, Any], t: RulesTxn) -> dict[str, Any]:
    """A cited transaction as returned to the agent (both accounts kept for the case filter)."""
    return {
        "tx_id": rec["tx_id"],
        "timestamp": rec["timestamp"],
        "from_account": rec["from_account"],
        "to_account": rec["to_account"],
        "amount_received": rec["amount_received"],
        "receiving_currency": rec["receiving_currency"],
        "payment_format": rec["payment_format"],
        "kind": t.kind,
        "cad_cents": t.cents,
        "cad": cents_to_cad(t.cents),
    }


def _ids(xs: list[Any]) -> list[int]:
    return [int(x) for x in xs]


def _window_out(w: dict[str, Any] | None) -> dict[str, Any] | None:
    if not w:
        return None
    start, end = int(w["start_minute"]), int(w["end_minute"])
    return {
        "index": w.get("index"),
        "start": minutes_to_dt(start).strftime("%Y-%m-%d %H:%M"),
        "end_exclusive": minutes_to_dt(end).strftime("%Y-%m-%d %H:%M"),
        "start_minute": start,
        "end_minute": end,
    }


def _duty_out(ob: dict[str, Any], theorems: list[str]) -> dict[str, Any]:
    deadline = ob.get("deadline_date")
    if deadline is None and ob.get("deadline_day") is not None:
        deadline = day_from_number(int(ob["deadline_day"])).isoformat()
    receipt = ob.get("receipt_date")
    if receipt is None and ob.get("receipt_day") is not None:
        receipt = day_from_number(int(ob["receipt_day"])).isoformat()
    return {
        "id": ob["id"],
        "cite": f"rule:{ob['id']}",
        "duty": ob["duty"],
        "transaction_ids": _ids(ob["transaction_ids"]),
        "n_transactions": len(ob["transaction_ids"]),
        "total_cents": int(ob["total_cents"]),
        "total_cad": cents_to_cad(int(ob["total_cents"])),
        "single_transaction": bool(ob.get("single_transaction", len(ob["transaction_ids"]) == 1)),
        "aggregation": list(ob.get("aggregation") or []),
        "window": _window_out(ob.get("window")),
        "receipt_date": receipt,
        "deadline": deadline,
        "deadline_rule": ob.get("deadline_rule"),
        "rule_refs": [r for r in (ob.get("rule_ref"), LEAN_REF) if r],
        "theorems": theorems,
    }


def _needs_out(item: dict[str, Any]) -> dict[str, Any]:
    out = {
        "kind": item.get("kind"),
        "reason": item.get("reason"),
        "transaction_ids": _ids(item.get("transaction_ids") or []),
        "rule_refs": [r for r in (item.get("rule_ref"),) if r],
        "source": "amlrules",
    }
    if item.get("total_cents") is not None:
        out["total_cents"] = int(item["total_cents"])
        out["total_cad"] = cents_to_cad(int(item["total_cents"]))
    return out


def _eftr_unavailable(recs: list[dict[str, Any]], txns: dict[int, RulesTxn]) -> dict | None:
    cands = [r["tx_id"] for r in recs if is_eft_candidate(r["payment_format"])]
    if not cands:
        return None
    ranked = sorted(cands, key=lambda i: (-txns[i].cents, i))
    return {
        "kind": "eftr_international_unknown",
        "reason": "data_unavailable",
        "detail": (
            f"{len(cands)} in-case Wire/ACH transfer(s). An EFTR is due for an international "
            "EFT of $10,000 or more (single or 24-hour aggregate), but HI-Small has no countries, "
            "so whether any is international is unknown. Establish the destination/origin "
            "country before deciding; largest CAD amounts listed first."
        ),
        "n_transactions": len(cands),
        "transaction_ids": ranked[:MAX_LISTED_IDS],
        "truncated": len(cands) > MAX_LISTED_IDS,
        "rule_refs": [EFTR_REF],
        "source": "tool",
    }


def _scope_incomplete(n: int) -> dict | None:
    if not n:
        return None
    return {
        "kind": "scope_incomplete",
        "reason": "out_of_case_counterparty",
        "detail": (
            f"{n} cash or Bitcoin transaction(s) at or before the alert time link an in-case "
            "account to an account outside the case. They are outside this case's scope and were "
            "not checked, so a large cash or virtual currency duty resting on them would not "
            "appear above. Widen the case or check them through the normal process."
        ),
        "n_transactions": int(n),
        "transaction_ids": [],
        "rule_refs": [],
        "source": "tool",
    }


NOT_EVALUATED = (
    {
        "duty": "IRAN_DIRECTIVE",
        "reason": "data_unavailable",
        "detail": (
            "The Iran ministerial directive requires reporting every transaction from or bound "
            "for Iran at any amount. HI-Small has no countries, so it cannot be evaluated. Not a "
            "needs_human item: it applies to every transaction in the dataset, not to this case."
        ),
        "rule_refs": [DIRECTIVE_REF],
    },
    {
        "duty": "STR",
        "reason": "judgement",
        "detail": (
            "Suspicious transaction reports rest on reasonable grounds to suspect, which no rule "
            "can decide. There is no monetary threshold. The analyst decides."
        ),
        "rule_refs": [STR_REF],
    },
)


def reporting_obligations(
    case: Case,
    store: TxStore,
    rates: RateTable,
    calendar: Calendar,
    *,
    checker: Path | str | None = None,
    window_start_minute: int = 0,
    timeout: float = 60.0,
    max_checker_transactions: int = DEFAULT_MAX_CHECKER_TRANSACTIONS,
) -> dict[str, Any]:
    """Compute the case's reporting obligations through the Lean checker.

    Raises :class:`aml_triage.rules.checker.CheckerError` when the checker is missing or fails;
    the caller must then treat duties as *unchecked*, never as "none".
    """
    if store.cutoff is None or store.cutoff != case.cutoff:
        raise ValueError("the store must be past-only at the case cutoff")
    ct = load_case_transactions(store, case.accounts)
    txns = {r["tx_id"]: map_record(r, rates) for r in ct.records}
    cfg = CheckerConfig(
        window_start_minute=int(window_start_minute) % WINDOW_MINUTES,
        holidays=tuple(sorted(day_number(d) for d in calendar.holidays)),
        weekends_non_working=True,
    )
    # Kind ``other`` with no directive country can give no obligation and no needs_human item
    # (Lean: other_never_reported; directive and exemption items need a country or a duty kind),
    # so it is not sent. This keeps the quadratic checker on the rows that matter.
    relevant = [t for t in txns.values() if t.kind != OTHER or t.iran_linked]
    if len(relevant) > max_checker_transactions:
        raise CaseTooLarge(
            f"{len(relevant)} cash / virtual currency / EFT transactions in this case, above the "
            f"checker limit of {max_checker_transactions} (the checker is quadratic); split the "
            "case or raise --max-transactions"
        )
    payload = build_input(relevant, cfg)
    run = run_checker(payload, checker, timeout=timeout)
    out = run.output
    theorems = list(out.get("theorems") or [])

    duties = [_duty_out(ob, theorems) for ob in out["obligations"]]
    duties.sort(key=lambda d: (d["duty"], (d["window"] or {}).get("start_minute", 0), d["id"]))
    needs = [_needs_out(i) for i in out["needs_human"]]
    warnings = [
        w
        for w in (_eftr_unavailable(ct.records, txns), _scope_incomplete(ct.excluded_cash_vc))
        if w
    ]

    cited: set[int] = set()
    for d in duties:
        cited.update(d["transaction_ids"])
    for n in needs + warnings:
        cited.update(n["transaction_ids"])
    by_id = {r["tx_id"]: r for r in ct.records}
    records = [_record_out(by_id[i], txns[i]) for i in sorted(cited)]

    kinds = Counter(t.kind for t in txns.values())
    status = "obligations_found" if duties else "no_obligation_found"
    return {
        "case_id": case.case_id,
        "as_of": case.cutoff.isoformat(sep=" "),
        "status": status,
        "duties_checked": True,
        "open_duties": len(duties),
        "needs_human_count": len(needs),
        "data_warnings_count": len(warnings),
        "duties": duties,
        "needs_human": needs,
        "data_warnings": warnings,
        "not_evaluated": [dict(x) for x in NOT_EVALUATED],
        "scope": {
            "rule": "both accounts in the case, timestamp at or before the alert time",
            "accounts": len(case.accounts),
            "transactions_checked": len(txns),
            "by_kind": {k: int(kinds.get(k, 0)) for k in (CASH, VIRTUAL_CURRENCY, EFT, OTHER)},
            "sent_to_checker": len(relevant),
            "by_payment_format": ct.by_format,
            "excluded_cash_or_bitcoin_one_side_out_of_case": ct.excluded_cash_vc,
        },
        "transactions": records,
        "provenance": {
            "checker": "AmlRules (compiled Lean)",
            "checker_path": run.checker,
            "checker_sha256": run.checker_sha256,
            "amlrules_version": out.get("amlrules_version"),
            "theorems": theorems,
            "input_sha256": run.input_sha256,
            "checker_ms": run.ms,
            "window_start_minute": cfg.window_start_minute,
            "rate_table": {"id": rates.id, "sha256": rates.sha256, "illustrative": True},
            "calendar": {"id": calendar.id, "sha256": calendar.sha256, "illustrative": True},
            "mapping": "docs/obligations-tool.md#field-mapping",
        },
        "disclaimer": DISCLAIMER,
    }
