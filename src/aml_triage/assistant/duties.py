"""The mandatory reporting-duties step: the typed result and what each party sees of it.

The orchestrator calls ``reporting_obligations`` (agent/obligations_server.py,
docs/obligations-tool.md) once per lead span, through its own gateway with a narrow token, before
the first draft (or after the lead, if it never asks for one). ``summarise`` turns the tool result
(or its failure) into one typed dict, the *duty check*, which is stored as a handoff and drives:

- the fail-safe (``blocking``): open duties, items that need a human, or a check that did not run
  escalate the case;
- the citation checker: a "no reporting duty" sentence fails unless the check ran and found no duty
  and nothing that needs a human; ``rule:<id>`` citations must name a duty of this check;
- the report: the full check, including ``data_warnings``.

Relevance (lead decision 2026-12-29, docs/obligations-tool.md): every duty and judgement group is
``alert_party`` (it concerns the alert's sender or receiver) or ``case`` (routine reporting for
other case accounts, not this alert's decision). ``open_duties`` and ``needs_human_count`` (what
``blocking`` and the Cedar case facts read) count ``alert_party`` only; ``case_set_open_duties`` and
``case_set_needs_human`` are informational. A duty or item without a known relevance (an older
server) counts as ``alert_party``: fail-safe, it blocks. The writer gets every alert-party duty
and only a summary of the others (count and CAD by duty type, the top 5 by amount).

Decision 1 (docs/sprints/2026-12-29-wiring.md): only real open duties and real judgement items
(``window_straddle`` and the like) block ``low_priority_for_review``. Missing-data items
(``eftr_international_unknown``, ``scope_incomplete``) are ``data_warnings``: they are reported and
never block. The tool returns them separately; if an older server still lists them under
``needs_human``, they are moved here so the rule holds either way.

Every value here is code output (the Lean checker and the tool), never agent text.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# needs_human kinds that are missing data, not judgement (decision 1)
DATA_WARNING_KINDS = frozenset({"eftr_international_unknown", "scope_incomplete"})
ALERT_PARTY = "alert_party"
CASE_SET = "case"
DUTY_KEYS = ("id", "cite", "duty", "relevance", "n_transactions", "transaction_ids", "total_cad",
             "deadline")  # fmt: skip
ITEM_KEYS = ("kind", "reason", "relevance", "transaction_ids", "source")
MAX_ITEMS = 50  # needs_human groups and data warnings kept in the check
MAX_ALERT_DUTIES = 200
MAX_CASE_IDS = 2000  # case-set duty ids kept so a cited one is recognised (never shown to agents)
TOP_CASE = 5
MAX_IDS = 200
MAX_GROUP_IDS = 10
WRITER_DUTY_IDS = 20
NOT_CHECKED_NOTE = (
    "Reporting duties are NOT checked for this case; do not state that there is no reporting duty."
)
CASE_SET_NOTE = (
    "Routine large-cash / large virtual currency reporting for other case accounts (not this "
    "alert's decision). Never blocks; summarise them in one sentence, do not list them."
)


def _ids(v: Any, cap: int = MAX_IDS) -> list[int]:
    out: list[int] = []
    for x in v if isinstance(v, list) else []:
        if isinstance(x, int) and not isinstance(x, bool):
            out.append(x)
        elif isinstance(x, str) and x.isdigit():
            out.append(int(x))
    return out[:cap]


def _n(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _short(v: Any, n: int = 300) -> str | None:
    if v is None:
        return None
    s = str(v)
    return s if len(s) <= n else s[: n - 1] + "…"


def _rel(v: Any) -> str:
    """Unknown or missing relevance counts as the alert's (fail-safe: it blocks)."""
    return CASE_SET if v == CASE_SET else ALERT_PARTY


def _cad(v: Any) -> Any:
    return v if isinstance(v, int | float | str) and not isinstance(v, bool) else None


def _duty(d: Mapping[str, Any]) -> dict[str, Any]:
    ids = d.get("transaction_ids")
    n = d.get("n_transactions")
    return {
        "id": str(d.get("id")),
        "cite": str(d.get("cite") or f"rule:{d.get('id')}"),
        "duty": _short(d.get("duty"), 32),
        "relevance": _rel(d.get("relevance")),
        "n_transactions": _n(n) if n is not None else len(ids if isinstance(ids, list) else []),
        "transaction_ids": _ids(ids),
        "total_cad": _cad(d.get("total_cad")),
        "deadline": _short(d.get("deadline"), 40),
    }


def _party(v: Any) -> dict[str, str] | None:
    if not isinstance(v, Mapping):
        return None
    keys = ("basis", "account", "conductor", "beneficiary")
    return {k: str(_short(v[k], 80)) for k in keys if v.get(k) is not None}


def _item(n: Mapping[str, Any]) -> dict[str, Any]:
    ids = n.get("transaction_ids")
    w = n.get("window") if isinstance(n.get("window"), Mapping) else None
    return {
        "kind": _short(n.get("kind"), 64),
        "reason": _short(n.get("reason")),
        "relevance": _rel(n.get("relevance")),
        "party": _party(n.get("party")),
        "n_items": _n(n.get("n_items")) or 1,
        "n_transactions": _n(n.get("n_transactions")) or len(ids if isinstance(ids, list) else []),
        "total_cad": _cad(n.get("total_cad")),
        "window": {k: _short(w.get(k), 20) for k in ("first", "last")} if w else None,
        "transaction_ids": _ids(ids, MAX_GROUP_IDS),
        "source": _short(n.get("source"), 32),
    }


def _by_duty(summary: Any, rel: str, duties: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """{duty type: {count, total_cad}} for one relevance: the tool's summary (true counts) when
    it has one, else counted from the listed duties."""
    s = summary.get(rel) if isinstance(summary, Mapping) else None
    per = s.get("by_duty") if isinstance(s, Mapping) else None
    if isinstance(per, Mapping):
        return {
            str(_short(k, 32)): {"count": _n(v.get("count")), "total_cad": _cad(v.get("total_cad"))}
            for k, v in per.items()
            if isinstance(v, Mapping)
        }
    out: dict[str, dict[str, Any]] = {}
    for d in duties:
        if d["relevance"] == rel:
            p = out.setdefault(str(d["duty"]), {"count": 0, "total_cad": None})
            p["count"] += 1
    return out


def summarise(
    payload: Mapping[str, Any] | None,
    *,
    error: str | None = None,
    decision: str | None = None,
    audit_seq: int | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """The duty check from one ``reporting_obligations`` result (``payload``: the tool's JSON),
    or from its failure (``error``: an error or denial text; ``payload`` None).

    Counts: a relevance-aware payload (it has ``case_set_open_duties``) gives the true counts
    even when its lists are capped; the check never counts fewer than it lists. An older payload
    is counted from its lists, every entry as ``alert_party``."""
    p = payload if isinstance(payload, Mapping) else {}
    ok = error is None and bool(p) and "error" not in p
    new = ok and "case_set_open_duties" in p
    duties = [_duty(d) for d in p.get("duties") or [] if isinstance(d, Mapping)] if ok else []
    summary = p.get("duty_summary") if ok else None
    case_top = (
        (summary or {}).get(CASE_SET, {}).get("top") if isinstance(summary, Mapping) else None
    )
    top = [_duty(d) for d in case_top or [] if isinstance(d, Mapping)]
    for d in top:
        d["relevance"] = CASE_SET
    alert = [d for d in duties if d["relevance"] == ALERT_PARTY]
    case = sorted(
        {d["id"]: d for d in [*top, *(d for d in duties if d["relevance"] == CASE_SET)]}.values(),
        key=lambda d: -_num(d["total_cad"]),
    )
    needs: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if ok:
        for n in p.get("needs_human") or []:
            if isinstance(n, Mapping):
                (warnings if n.get("kind") in DATA_WARNING_KINDS else needs).append(_item(n))
        for n in p.get("data_warnings") or []:
            if isinstance(n, Mapping):
                warnings.append(_item(n))
    needs.sort(key=lambda n: n["relevance"] != ALERT_PARTY)  # stable: the tool's order within
    alert_needs = [n for n in needs if n["relevance"] == ALERT_PARTY]
    open_duties = max(_n(p.get("open_duties")) if new else 0, len(alert))
    needs_human = max(_n(p.get("needs_human_count")) if new else 0, len(alert_needs))
    case_duties = max(_n(p.get("case_set_open_duties")) if new else 0, len(case))
    case_needs = max(_n(p.get("case_set_needs_human")) if new else 0, len(needs) - len(alert_needs))
    prov = p.get("provenance") if isinstance(p.get("provenance"), Mapping) else {}
    checked = ok and p.get("duties_checked", True) is True
    if not ok and error is None:
        error = _short(p.get("message") or p.get("error") or "no result")
    return {
        "ran": ok,
        "duties_checked": checked,
        "status": _short(p.get("status"), 40) if ok else None,
        # what blocks low priority and feeds the Cedar case facts: the alert parties only
        "open_duties": open_duties,
        "needs_human_count": needs_human,
        # informational, never blocking: other in-case accounts
        "case_set_open_duties": case_duties,
        "case_set_needs_human": case_needs,
        "total_open_duties": open_duties + case_duties,
        "needs_human_items": max(_n(p.get("needs_human_items")) if new else 0, len(needs)),
        "n_data_warnings": len(warnings),
        "duty_counts": {
            ALERT_PARTY: _by_duty(summary, ALERT_PARTY, alert),
            CASE_SET: _by_duty(summary, CASE_SET, case),
        },
        "duties": alert[:MAX_ALERT_DUTIES],
        "case_set_top": [
            {k: d[k] for k in DUTY_KEYS} | {"transaction_ids": d["transaction_ids"][:MAX_GROUP_IDS]}
            for d in case[:TOP_CASE]
        ],  # fmt: skip
        "case_set_duty_ids": sorted(
            {d["id"] for d in case}
            | {str(i) for i in (p.get("case_set_duty_ids") or []) if isinstance(i, str)}
        )[:MAX_CASE_IDS],
        "needs_human": needs[:MAX_ITEMS],
        "data_warnings": warnings[:MAX_ITEMS],
        "not_evaluated": [
            {k: _short(x.get(k), 64) for k in ("rule", "id", "reason", "kind", "duty") if k in x}
            for x in (p.get("not_evaluated") or [])
            if isinstance(x, Mapping)
        ][:MAX_ITEMS]
        if ok
        else [],
        "input_sha256": _short(prov.get("input_sha256"), 80),
        "checker_sha256": _short(prov.get("checker_sha256"), 80),
        "amlrules_version": _short(prov.get("amlrules_version"), 40),
        "error": None if ok else _short(error),
        "decision": decision,
        "audit_seq": audit_seq,
        "agent_id": agent_id,
    }


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def not_run(reason: str) -> dict[str, Any]:
    """A duty check that never reached the tool (no case, raw failure, crash)."""
    return summarise(None, error=reason)


def blocking(check: Mapping[str, Any] | None) -> str | None:
    """Why the duty check forbids ``low_priority_for_review`` (None = it does not). Only the
    alert parties' duties and judgement groups count (case-set ones never block)."""
    if not check or not check.get("duties_checked"):
        return "duties_not_checked"
    if check.get("open_duties") or check.get("needs_human_count"):
        return "reporting_duties"
    return None


def supports_no_duty(check: Mapping[str, Any] | None) -> bool:
    """May a draft say there is no reporting duty (for the alert)? Only when the check ran and
    found no alert-party duty and nothing that needs a human (data warnings do not count,
    decision 1). The citation checker also requires such a sentence to name the alert when
    there are case-set duties (``case_set_count``)."""
    return blocking(check) is None


def case_set_count(check: Mapping[str, Any] | None) -> int:
    c = check or {}
    return _n(c.get("case_set_open_duties")) + _n(c.get("case_set_needs_human"))


def duty_ids(check: Mapping[str, Any] | None) -> set[str]:
    """Every duty id a draft may cite: the alert-party duties and the case-set ids the tool
    listed (the writer sees the top ones; an analyst may have seen more)."""
    if not check or not check.get("duties_checked"):
        return set()
    ids = {str(d["id"]) for d in check.get("duties") or []}
    ids |= {str(d["id"]) for d in check.get("case_set_top") or []}
    return ids | {str(i) for i in check.get("case_set_duty_ids") or []}


def duty_totals(check: Mapping[str, Any] | None) -> dict[str, float]:
    """Duty id -> its CAD total, for every listed duty that has one (a sentence citing the rule
    may state the duty's total; the checker compares it with this)."""
    if not check or not check.get("duties_checked"):
        return {}
    out: dict[str, float] = {}
    for d in [*(check.get("duties") or []), *(check.get("case_set_top") or [])]:
        try:
            out[str(d["id"])] = float(str(d.get("total_cad")).replace(",", ""))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def alert_duty_ids(check: Mapping[str, Any] | None) -> set[str]:
    """The duties a draft must state (claims-first ``duty_omitted``): the alert parties' ones.
    Case-set duties are summarised, not listed."""
    if not check or not check.get("duties_checked"):
        return set()
    return {str(d["id"]) for d in check.get("duties") or [] if d.get("relevance") != CASE_SET}


def stated_counts(check: Mapping[str, Any] | None) -> dict[str, set[int]]:
    """The counts a narrative may state, for the citation checker's count rule: per duty type
    (``LCTR`` ...) and for ``duties`` (any type): the alert-party count, the case-set count and
    their sum; ``needs_human``: the same for judgement groups, plus the raw item count."""
    c = check or {}
    counts = c.get("duty_counts") if isinstance(c.get("duty_counts"), Mapping) else {}
    a = counts.get(ALERT_PARTY) or {}
    o = counts.get(CASE_SET) or {}
    out: dict[str, set[int]] = {}
    for t in set(a) | set(o):
        x, y = _n((a.get(t) or {}).get("count")), _n((o.get(t) or {}).get("count"))
        out[t.upper()] = {x, y, x + y}
    x, y = _n(c.get("open_duties")), _n(c.get("case_set_open_duties"))
    out["duties"] = {x, y, x + y}
    x, y = _n(c.get("needs_human_count")), _n(c.get("case_set_needs_human"))
    out["needs_human"] = {x, y, x + y, _n(c.get("needs_human_items"))}
    return out


def case_set_only_counts(check: Mapping[str, Any] | None) -> dict[str, set[int]]:
    """The duty counts that can only be the other case accounts' (per type and for ``duties``):
    a sentence stating one summarises routine reporting and needs no rule:<id>. A count that
    equals the alert parties' count is not in it."""
    c = check or {}
    counts = c.get("duty_counts") if isinstance(c.get("duty_counts"), Mapping) else {}
    a = counts.get(ALERT_PARTY) or {}
    o = counts.get(CASE_SET) or {}
    out: dict[str, set[int]] = {}
    for t in o:
        x, y = _n((a.get(t) or {}).get("count")), _n((o.get(t) or {}).get("count"))
        out[t.upper()] = {y} if y and y != x else set()
    x, y = _n(c.get("open_duties")), _n(c.get("case_set_open_duties"))
    out["duties"] = {y} if y and y != x else set()
    return out


def summary_sentence(check: Mapping[str, Any] | None) -> str | None:
    """A code-built sentence for the case-set duties, safe to copy (its counts are the check's
    and it cites the largest one), or None when there are none."""
    c = check or {}
    if not c.get("duties_checked") or not _n(c.get("case_set_open_duties")):
        return None
    per = (c.get("duty_counts") or {}).get(CASE_SET) or {}
    parts = [f"{_n(v.get('count'))} {t}" for t, v in sorted(per.items()) if _n(v.get("count"))]
    top = (c.get("case_set_top") or [{}])[0]
    what = " and ".join(parts) if parts else str(_n(c.get("case_set_open_duties")))
    cite = f"; the largest is {top['cite']}" if top.get("cite") else ""
    return (
        f"The duty check also found {what} duties on other case accounts, routine reporting "
        f"that is not this alert's decision{cite}."
    )


def _group_view(n: Mapping[str, Any]) -> dict[str, Any]:
    return {
        k: n.get(k)
        for k in (
            "kind",
            "relevance",
            "party",
            "n_transactions",
            "total_cad",
            "window",
            "transaction_ids",
        )  # fmt: skip
    }


def writer_view(check: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the report writer is given (code output; it cites duties as ``rule:<id>``): every
    alert-party duty, the case-set duties as counts plus the top 5, judgement groups."""
    if not check or not check.get("duties_checked"):
        return {"duties_checked": False, "note": NOT_CHECKED_NOTE}
    return {
        "duties_checked": True,
        "status": check.get("status"),
        "counts": {
            "alert_party_duties": check.get("open_duties"),
            "case_set_duties": check.get("case_set_open_duties"),
            "alert_party_needs_human": check.get("needs_human_count"),
            "case_set_needs_human": check.get("case_set_needs_human"),
        },
        "duties": [
            {k: d.get(k) for k in DUTY_KEYS}
            | {"transaction_ids": (d.get("transaction_ids") or [])[:WRITER_DUTY_IDS]}
            for d in check.get("duties") or []
        ],
        "case_set_summary": {
            "by_duty": (check.get("duty_counts") or {}).get(CASE_SET) or {},
            "top": list(check.get("case_set_top") or []),
            "summary_sentence": summary_sentence(check),
            "note": CASE_SET_NOTE,
        },
        "needs_human": [_group_view(n) for n in check.get("needs_human") or []],
        "data_warnings": [
            {"kind": n.get("kind"), "n_transactions": n.get("n_transactions")}
            for n in check.get("data_warnings") or []
        ],
        "note": "Filing is a human action. Data warnings are limits of the data, not duties.",
    }


def verifier_view(check: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the verifier is given: the duty facts only (code output, no agent text, no triage)."""
    if not check or not check.get("duties_checked"):
        return {"duties_checked": False}
    return {
        "duties_checked": True,
        "duties": [
            {
                k: d.get(k)
                for k in (
                    "id",
                    "duty",
                    "relevance",
                    "n_transactions",
                    "transaction_ids",
                    "total_cad",
                )
            }  # fmt: skip
            for d in check.get("duties") or []
        ],
        "case_set_open_duties": check.get("case_set_open_duties"),
        "case_set_by_duty": (check.get("duty_counts") or {}).get(CASE_SET) or {},
        "case_set_top": [
            {k: d.get(k) for k in ("id", "duty", "total_cad")}
            for d in check.get("case_set_top") or []
        ],
        "needs_human_kinds": sorted({str(n.get("kind")) for n in check.get("needs_human") or []}),
        "data_warning_kinds": sorted(
            {str(n.get("kind")) for n in check.get("data_warnings") or []}
        ),
    }


def lead_view(check: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the case lead sees (typed counts and ids, in the writer's delegation result)."""
    c = check or {}
    return {
        "duties_checked": bool(c.get("duties_checked")),
        "open_duties": int(c.get("open_duties") or 0),
        "needs_human": int(c.get("needs_human_count") or 0),
        "case_set_open_duties": int(c.get("case_set_open_duties") or 0),
        "case_set_needs_human": int(c.get("case_set_needs_human") or 0),
        "n_data_warnings": int(c.get("n_data_warnings") or 0),
        "duty_ids": sorted(alert_duty_ids(c)),
    }
