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
DUTY_KEYS = ("id", "cite", "duty", "transaction_ids", "total_cad", "deadline")
ITEM_KEYS = ("kind", "reason", "transaction_ids", "source")
MAX_ITEMS = 50
MAX_IDS = 200
NOT_CHECKED_NOTE = (
    "Reporting duties are NOT checked for this case; do not state that there is no reporting duty."
)


def _ids(v: Any) -> list[int]:
    out: list[int] = []
    for x in v if isinstance(v, list) else []:
        if isinstance(x, int) and not isinstance(x, bool):
            out.append(x)
        elif isinstance(x, str) and x.isdigit():
            out.append(int(x))
    return out[:MAX_IDS]


def _short(v: Any, n: int = 300) -> str | None:
    if v is None:
        return None
    s = str(v)
    return s if len(s) <= n else s[: n - 1] + "…"


def _duty(d: Mapping[str, Any]) -> dict[str, Any]:
    total = d.get("total_cad")
    return {
        "id": str(d.get("id")),
        "cite": str(d.get("cite") or f"rule:{d.get('id')}"),
        "duty": _short(d.get("duty"), 32),
        "transaction_ids": _ids(d.get("transaction_ids")),
        "total_cad": total if isinstance(total, int | float | str) else None,
        "deadline": _short(d.get("deadline"), 40),
    }


def _item(n: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": _short(n.get("kind"), 64),
        "reason": _short(n.get("reason")),
        "transaction_ids": _ids(n.get("transaction_ids")),
        "source": _short(n.get("source"), 32),
    }


def summarise(
    payload: Mapping[str, Any] | None,
    *,
    error: str | None = None,
    decision: str | None = None,
    audit_seq: int | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """The duty check from one ``reporting_obligations`` result (``payload``: the tool's JSON),
    or from its failure (``error``: an error or denial text; ``payload`` None)."""
    p = payload if isinstance(payload, Mapping) else {}
    ok = error is None and bool(p) and "error" not in p
    duties = [_duty(d) for d in p.get("duties") or [] if isinstance(d, Mapping)] if ok else []
    needs: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if ok:
        for n in p.get("needs_human") or []:
            if isinstance(n, Mapping):
                (warnings if n.get("kind") in DATA_WARNING_KINDS else needs).append(_item(n))
        for n in p.get("data_warnings") or []:
            if isinstance(n, Mapping):
                warnings.append(_item(n))
    prov = p.get("provenance") if isinstance(p.get("provenance"), Mapping) else {}
    checked = ok and p.get("duties_checked", True) is True
    if not ok and error is None:
        error = _short(p.get("message") or p.get("error") or "no result")
    return {
        "ran": ok,
        "duties_checked": checked,
        "status": _short(p.get("status"), 40) if ok else None,
        "open_duties": len(duties),
        "needs_human_count": len(needs),
        "n_data_warnings": len(warnings),
        "duties": duties[:MAX_ITEMS],
        "needs_human": needs[:MAX_ITEMS],
        "data_warnings": warnings[:MAX_ITEMS],
        "not_evaluated": [
            {k: _short(x.get(k), 64) for k in ("rule", "id", "reason", "kind") if k in x}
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


def not_run(reason: str) -> dict[str, Any]:
    """A duty check that never reached the tool (no case, raw failure, crash)."""
    return summarise(None, error=reason)


def blocking(check: Mapping[str, Any] | None) -> str | None:
    """Why the duty check forbids ``low_priority_for_review`` (None = it does not)."""
    if not check or not check.get("duties_checked"):
        return "duties_not_checked"
    if check.get("open_duties") or check.get("needs_human_count"):
        return "reporting_duties"
    return None


def supports_no_duty(check: Mapping[str, Any] | None) -> bool:
    """May a draft say there is no reporting duty? Only when the check ran and found no duty and
    nothing that needs a human (data warnings do not count, decision 1)."""
    return blocking(check) is None


def duty_ids(check: Mapping[str, Any] | None) -> set[str]:
    if not check or not check.get("duties_checked"):
        return set()
    return {str(d["id"]) for d in check.get("duties") or []}


def writer_view(check: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the report writer is given (code output; it cites duties as ``rule:<id>``)."""
    if not check or not check.get("duties_checked"):
        return {"duties_checked": False, "note": NOT_CHECKED_NOTE}
    return {
        "duties_checked": True,
        "status": check.get("status"),
        "duties": [{k: d.get(k) for k in DUTY_KEYS} for d in check.get("duties") or []],
        "needs_human": [
            {"kind": n.get("kind"), "transaction_ids": n.get("transaction_ids")}
            for n in check.get("needs_human") or []
        ],
        "data_warnings": [
            {"kind": n.get("kind"), "n_transactions": len(n.get("transaction_ids") or [])}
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
            {k: d.get(k) for k in ("id", "duty", "transaction_ids", "total_cad")}
            for d in check.get("duties") or []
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
        "n_data_warnings": int(c.get("n_data_warnings") or 0),
        "duty_ids": sorted(duty_ids(c)),
    }
