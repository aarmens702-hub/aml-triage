"""Analyst decisions on case files (docs/workspace-app.md).

The agents only draft a recommendation; the analyst's own call is recorded here, one
hash-chained log for the workspace (``core.audit.AuditLog``), so a decision cannot be edited
or dropped without the chain showing it. Each record names the case, the decision, the analyst
and the agents' draft recommendation it agrees or disagrees with. Nothing here files a report.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from aml_triage.core import audit as audit_mod

# escalate: send on for a filing decision; no_further_action: the analyst found nothing to act
# on; assign: the analyst takes the case; note: a comment only
DECISIONS = ("escalate", "no_further_action", "assign", "note")
FINAL = ("escalate", "no_further_action")
ANALYST_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,64}$")
MAX_NOTE = 2000


class DecisionLog:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._log = audit_mod.AuditLog(self.path)

    def record(
        self,
        case_id: str,
        *,
        decision: Any,
        analyst: Any,
        note: Any = "",
        alert_tx: int | None = None,
        draft_recommendation: str | None = None,
    ) -> dict[str, Any]:
        """Validate and append one decision; returns the case's state after it.
        Raises ValueError on a bad decision, analyst id or note."""
        if decision not in DECISIONS:
            raise ValueError(f"decision must be one of {', '.join(DECISIONS)}")
        analyst = str(analyst or "").strip()
        if not ANALYST_RE.match(analyst):
            raise ValueError("analyst must be 1-64 letters, digits or _.:@-")
        note = "" if note is None else str(note)
        if len(note) > MAX_NOTE:
            raise ValueError(f"note is longer than {MAX_NOTE} characters")
        if decision == "note" and not note.strip():
            raise ValueError("a note needs text")
        self._log.append(
            {
                "type": "analyst_decision",
                "case_id": case_id,
                "alert_tx": alert_tx,
                "decision": decision,
                "analyst": analyst,
                "note": note,
                "draft_recommendation": draft_recommendation,
            }
        )
        return self.state(case_id)

    def records(self, case_id: str | None = None) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text().splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") == "analyst_decision" and (
                case_id is None or rec.get("case_id") == case_id
            ):
                out.append(rec)
        return out

    def state(self, case_id: str) -> dict[str, Any]:
        return _fold(self.records(case_id))

    def states(self) -> dict[str, dict[str, Any]]:
        by: dict[str, list[dict[str, Any]]] = {}
        for r in self.records():
            by.setdefault(str(r.get("case_id")), []).append(r)
        return {cid: _fold(rs) for cid, rs in by.items()}

    def states_by_alert(self) -> dict[int, dict[str, Any]]:
        """The same states keyed by alert tx (a queue row knows its alert, not always its case)."""
        by: dict[int, list[dict[str, Any]]] = {}
        for r in self.records():
            if isinstance(r.get("alert_tx"), int):
                by.setdefault(r["alert_tx"], []).append(r)
        return {tx: _fold(rs) for tx, rs in by.items()}

    def verified(self) -> bool:
        return not self.path.exists() or self._log.verify().ok


def _fold(records: list[dict[str, Any]]) -> dict[str, Any]:
    """The latest final decision and the latest assignee."""
    decision = assignee = None
    for r in records:
        if r.get("decision") in FINAL:
            decision = {
                k: r.get(k) for k in ("decision", "analyst", "ts", "note", "draft_recommendation")
            }
        elif r.get("decision") == "assign":
            assignee = r.get("analyst")
    return {"decision": decision, "assignee": assignee, "n_records": len(records)}
