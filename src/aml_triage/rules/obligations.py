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

Relevance and presentation (2026-12-29, after real cases with 534 duties / 1,688 straddle items):
every duty and judgement item is marked ``relevance``: ``alert_party`` when it concerns the
alert's sender or receiver, else ``case`` (another in-case account; routine large-cash
reporting, not this alert's decision). ``open_duties`` and ``needs_human_count`` (the Cedar case
facts) count ``alert_party`` only; ``case_set_open_duties`` / ``case_set_needs_human`` are
informational and never block. Lean's overlapping ``window_straddle`` items are grouped per party
(pair or account) into one judgement group each; ``needs_human_count`` counts groups,
``needs_human_items`` the raw Lean items. Lists are bounded; counts are always the true ones.
The rules and the certificate checks are unchanged: grouping and ranking run on checked output.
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
ALERT_PARTY = "alert_party"
CASE_SET = "case"
RELEVANCE_RULE = (
    "alert_party: a duty aggregated on (or containing) the alert's sender or receiver as "
    "conductor or beneficiary; a needs_human group with any transaction to or from an alert "
    "party. case: every other in-case duty or group (routine reporting for other case accounts, "
    "not this alert's decision; never blocks). Unknown alert parties: everything is alert_party."
)
CASE_SET_NOTE = (
    "Routine large-cash / large virtual currency reporting for other case accounts (not this "
    "alert's decision). Counted, never blocking; summarise them, do not list them."
)
# Bounds of the detailed result (the counts are always the true ones)
DETAILED_MAX_ALERT_DUTIES = 200
DETAILED_MAX_CASE_DUTIES = 100
DETAILED_MAX_GROUPS = 100
MAX_CASE_DUTY_IDS = 2000  # ids only, so a cited case-set duty is recognised (detailed format)
DETAILED_MAX_TX = 300  # cited transaction records returned (alert tx and alert-party first)
GROUP_EXAMPLE_IDS = 10  # example tx ids per needs_human group, largest CAD first
TOP_CASE_DUTIES = 5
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


def _duty_out(ob: dict[str, Any]) -> dict[str, Any]:
    """One checked obligation (the theorem names are in ``provenance``, once)."""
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


def alert_parties(case: Case) -> frozenset[str] | None:
    """The alert's sender and receiver (``<bank>:<account>``), or None when unknown (then every
    item is ``alert_party``: fail-safe, low priority stays blocked)."""
    a = case.alert if isinstance(case.alert, dict) else {}
    ps = frozenset(str(a[k]) for k in ("from_account", "to_account") if a.get(k))
    return ps or None


def _touches(ids: list[int], txns: dict[int, RulesTxn], parties: frozenset[str]) -> bool:
    return any(
        t.conductor in parties or t.beneficiary in parties or t.on_behalf_of in parties
        for t in (txns[i] for i in ids if i in txns)
    )


def duty_relevance(
    d: dict[str, Any],
    txns: dict[int, RulesTxn],
    parties: frozenset[str] | None,
    alert_tx: int | None,
) -> str:
    """``alert_party`` when the duty is aggregated on an alert party (its ``basis:party`` keys)
    or holds the alert transaction; ``case`` otherwise. A duty without usable aggregation keys
    falls back to "any transaction involves an alert party"."""
    if parties is None or (alert_tx is not None and alert_tx in d["transaction_ids"]):
        return ALERT_PARTY
    agg = [a.split(":", 1)[1] for a in d.get("aggregation") or [] if ":" in str(a)]
    if agg:
        return ALERT_PARTY if any(a in parties for a in agg) else CASE_SET
    return ALERT_PARTY if _touches(d["transaction_ids"], txns, parties) else CASE_SET


def _party_of(ids: list[int], txns: dict[int, RulesTxn]) -> dict[str, str] | None:
    cs = {txns[i].conductor for i in ids if i in txns}
    bs = {txns[i].beneficiary for i in ids if i in txns}
    if len(cs) == 1 and len(bs) == 1:
        return {"basis": "pair", "conductor": next(iter(cs)), "beneficiary": next(iter(bs))}
    if len(cs) == 1:
        return {"basis": "conductor", "account": next(iter(cs))}
    if len(bs) == 1:
        return {"basis": "beneficiary", "account": next(iter(bs))}
    return None


def group_needs_human(
    items: list[dict[str, Any]], txns: dict[int, RulesTxn], parties: frozenset[str] | None
) -> list[dict[str, Any]]:
    """One judgement group per (kind, party): Lean emits one ``window_straddle`` item per
    counted transaction's 24-hour interval, so one busy account gives hundreds of overlapping
    items that are one question for a person. Straddles are grouped by the party they share (the
    conductor-beneficiary pair, else the shared account); every other item is its own group.
    Each group has the true tx count and CAD total, the time span and at most
    ``GROUP_EXAMPLE_IDS`` example ids (largest first). Alert-party groups come first."""
    groups: dict[tuple, dict[str, Any]] = {}
    for n in items:
        ids = list(n["transaction_ids"])
        party = _party_of(ids, txns) if ids else None
        if n["kind"] == "window_straddle" and party is not None:
            key: tuple = (n["kind"], tuple(sorted(party.items())))
        else:
            key = (n["kind"], tuple(ids), n.get("reason"))
        g = groups.setdefault(
            key,
            {"kind": n["kind"], "reason": n.get("reason"), "rule_refs": n.get("rule_refs") or [],
             "party": party, "n_items": 0, "ids": set()},
        )  # fmt: skip
        g["n_items"] += 1
        g["ids"].update(ids)
    out = []
    for g in groups.values():
        ids = sorted(g.pop("ids"), key=lambda i: (-txns[i].cents, i))
        total = sum(txns[i].cents for i in ids)
        ts = [txns[i].ts for i in ids]
        rel = ALERT_PARTY if parties is None or _touches(ids, txns, parties) else CASE_SET
        out.append(
            {
                "kind": g["kind"],
                "reason": g["reason"],
                "relevance": rel,
                "party": g["party"],
                "n_items": g["n_items"],
                "n_transactions": len(ids),
                "total_cents": total,
                "total_cad": cents_to_cad(total),
                "window": {
                    "first": minutes_to_dt(min(ts)).strftime("%Y-%m-%d %H:%M"),
                    "last": minutes_to_dt(max(ts)).strftime("%Y-%m-%d %H:%M"),
                }
                if ts
                else None,
                "transaction_ids": ids[:GROUP_EXAMPLE_IDS],
                "truncated": len(ids) > GROUP_EXAMPLE_IDS,
                "rule_refs": g["rule_refs"],
                "source": "amlrules",
            }
        )
    out.sort(key=lambda g: (g["relevance"] != ALERT_PARTY, -g["total_cents"], g["kind"]))
    return out


def rank_records(
    ids: set[int],
    txns: dict[int, RulesTxn],
    alert_tx: int | None,
    alert_items: list[dict[str, Any]],
) -> list[int]:
    """Order cited ids for a bounded ``transactions`` list: the alert transaction, then ids of
    alert-party duties and groups, then the rest; largest CAD first within each."""
    alert_ids = {i for x in alert_items for i in x["transaction_ids"]}
    return sorted(ids, key=lambda i: (i != alert_tx, i not in alert_ids, -txns[i].cents, i))


def compact_duty(d: dict[str, Any], n_ids: int = GROUP_EXAMPLE_IDS) -> dict[str, Any]:
    """A case-set duty in a summary's top list (ids capped, count kept)."""
    return {
        "id": d["id"],
        "cite": d["cite"],
        "duty": d["duty"],
        "relevance": d["relevance"],
        "total_cad": d["total_cad"],
        "deadline": d["deadline"],
        "n_transactions": d["n_transactions"],
        "transaction_ids": d["transaction_ids"][:n_ids],
    }


def duty_summary(duties: list[dict[str, Any]]) -> dict[str, Any]:
    """Count and CAD total by duty type for each relevance, plus the top case-set duties."""
    out: dict[str, Any] = {}
    for rel in (ALERT_PARTY, CASE_SET):
        ds = [d for d in duties if d["relevance"] == rel]
        per: dict[str, dict[str, Any]] = {}
        for d in ds:
            p = per.setdefault(d["duty"], {"count": 0, "total_cents": 0})
            p["count"] += 1
            p["total_cents"] += d["total_cents"]
        for p in per.values():
            p["total_cad"] = cents_to_cad(p["total_cents"])
        out[rel] = {"count": len(ds), "by_duty": dict(sorted(per.items()))}
    case = sorted(
        (d for d in duties if d["relevance"] == CASE_SET),
        key=lambda d: (-d["total_cents"], d["id"]),
    )
    out[CASE_SET]["top"] = [compact_duty(d) for d in case[:TOP_CASE_DUTIES]]
    out[CASE_SET]["note"] = CASE_SET_NOTE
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

    parties = alert_parties(case)
    alert_tx = case.alert.get("tx_id") if isinstance(case.alert, dict) else None
    alert_tx = (
        int(alert_tx) if isinstance(alert_tx, int | str) and str(alert_tx).isdigit() else None
    )
    duties = [_duty_out(ob) for ob in out["obligations"]]
    for d in duties:
        d["relevance"] = duty_relevance(d, txns, parties, alert_tx)
    duties.sort(key=lambda d: (d["duty"], (d["window"] or {}).get("start_minute", 0), d["id"]))
    alert_duties = [d for d in duties if d["relevance"] == ALERT_PARTY]
    case_duties = sorted(
        (d for d in duties if d["relevance"] == CASE_SET),
        key=lambda d: (-d["total_cents"], d["id"]),
    )
    raw_needs = [_needs_out(i) for i in out["needs_human"]]
    groups = group_needs_human(raw_needs, txns, parties)
    alert_groups = [g for g in groups if g["relevance"] == ALERT_PARTY]
    warnings = [
        w
        for w in (_eftr_unavailable(ct.records, txns), _scope_incomplete(ct.excluded_cash_vc))
        if w
    ]
    listed = alert_duties[:DETAILED_MAX_ALERT_DUTIES] + case_duties[:DETAILED_MAX_CASE_DUTIES]
    listed_groups = groups[:DETAILED_MAX_GROUPS]

    cited: set[int] = set()
    for d in listed:
        cited.update(d["transaction_ids"])
    for n in listed_groups + warnings:
        cited.update(n["transaction_ids"])
    by_id = {r["tx_id"]: r for r in ct.records}
    keep = rank_records(cited, txns, alert_tx, [*alert_duties, *alert_groups])[:DETAILED_MAX_TX]
    records = [_record_out(by_id[i], txns[i]) for i in sorted(keep)]

    kinds = Counter(t.kind for t in txns.values())
    status = "obligations_found" if duties else "no_obligation_found"  # any relevance
    return {
        "case_id": case.case_id,
        "as_of": case.cutoff.isoformat(sep=" "),
        "status": status,
        "duties_checked": True,
        # Cedar case facts: the alert parties' duties and judgement groups only (lead decision
        # 2026-12-29); case-set counts are informational and never block
        "open_duties": len(alert_duties),
        "needs_human_count": len(alert_groups),
        "case_set_open_duties": len(case_duties),
        "case_set_needs_human": len(groups) - len(alert_groups),
        "total_open_duties": len(duties),
        "needs_human_items": len(raw_needs),
        "data_warnings_count": len(warnings),
        "alert_tx_id": alert_tx,
        "alert_parties": sorted(parties) if parties else None,
        "relevance_rule": RELEVANCE_RULE,
        "duty_summary": duty_summary(duties),
        "duties": listed,
        "duties_listed": len(listed),
        "duties_omitted": len(duties) - len(listed),
        "case_set_duty_ids": sorted(d["id"] for d in case_duties)[:MAX_CASE_DUTY_IDS],
        "needs_human": listed_groups,
        "needs_human_omitted": len(groups) - len(listed_groups),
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
        "transactions_omitted": len(cited) - len(records),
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
