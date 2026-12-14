"""Deterministic citation checker (no model).

ELMI's design (Fu 2026, docs/elmi-notes.md): a draft may cite only records in the evidence ledger,
and every field it states about a cited record must match that record. This module checks both in
plain Python, so a writer that invents an id or misquotes an amount is caught regardless of what
any model thinks.

Inputs:
- the writer's structured draft (``agents.WRITER_SCHEMA``): ``narrative`` with ``[tx:ID]``
  citations and ``cited_evidence`` entries ``{tx_id, <stated fields>}``;
- ``ledger_ids``: tx ids the case's tools actually returned (plus the alert's own tx id);
- ``lookup(tx_id)``: the true record (``agent/store.py`` shape) or None.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from aml_triage.agent.prompt import TYPOLOGIES
from aml_triage.assistant.agents import TX_FIELDS

CITE_RE = re.compile(r"\[tx:(\d+)\]")
# Anything that looks like an attempt at a citation but is not exactly [tx:<digits>].
LOOSE_CITE_RE = re.compile(r"\[\s*tx\s*[:#]?\s*([^\]]*)\]", re.I)
NUMERIC_FIELDS = frozenset({"amount_paid", "amount_received"})

Lookup = Callable[[int], Mapping[str, Any] | None]


@dataclass(frozen=True)
class Issue:
    kind: str  # not_in_ledger | not_found | field_mismatch | malformed_citation |
    #            cited_without_fields | unknown_field | bad_typology | no_citations
    tx_id: int | None = None
    field: str | None = None
    stated: Any = None
    actual: Any = None

    def describe(self) -> str:
        if self.kind == "not_in_ledger":
            return f"[tx:{self.tx_id}] is cited but is not in the evidence ledger"
        if self.kind == "not_found":
            return f"[tx:{self.tx_id}] does not exist (or is after the alert time)"
        if self.kind == "field_mismatch":
            return (
                f"[tx:{self.tx_id}] {self.field}: the draft states {self.stated!r} but the "
                f"record has {self.actual!r}"
            )
        if self.kind == "malformed_citation":
            return f"malformed citation {self.stated!r}: cite as [tx:ID] with a numeric id"
        if self.kind == "cited_without_fields":
            return f"[tx:{self.tx_id}] is cited in the narrative but missing from cited_evidence"
        if self.kind == "unknown_field":
            return f"[tx:{self.tx_id}] states an unknown field {self.field!r}"
        if self.kind == "bad_typology":
            return f"typology {self.stated!r} is not one of the allowed labels"
        if self.kind == "no_citations":
            return "the narrative cites no evidence"
        return self.kind


@dataclass
class CheckResult:
    ok: bool
    issues: list[Issue] = field(default_factory=list)
    narrative_ids: list[int] = field(default_factory=list)
    cited_ids: list[int] = field(default_factory=list)
    n_fields_checked: int = 0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["issues"] = [{**asdict(i), "text": i.describe()} for i in self.issues]
        return d

    def messages(self) -> list[str]:
        return [i.describe() for i in self.issues]


def _same(field_name: str, stated: Any, actual: Any) -> bool:
    if field_name in NUMERIC_FIELDS:
        try:
            s, a = float(stated), float(actual)
        except (TypeError, ValueError):
            return False
        return math.isclose(s, a, rel_tol=1e-6, abs_tol=0.01)
    return str(stated).strip() == str(actual).strip()


def narrative_citations(text: str) -> tuple[list[int], list[str]]:
    """(well-formed ids in order of first use, malformed citation strings)."""
    ids: list[int] = []
    for m in CITE_RE.finditer(text or ""):
        i = int(m.group(1))
        if i not in ids:
            ids.append(i)
    bad = [
        m.group(0) for m in LOOSE_CITE_RE.finditer(text or "") if not CITE_RE.fullmatch(m.group(0))
    ]
    return ids, bad


def check_draft(draft: Mapping[str, Any], ledger_ids: Iterable[int], lookup: Lookup) -> CheckResult:
    """Check a writer draft. ``ok`` is True only with no issues at all."""
    ledger = {int(i) for i in ledger_ids}
    issues: list[Issue] = []
    narrative = str(draft.get("narrative") or "")
    nar_ids, malformed = narrative_citations(narrative)
    issues += [Issue("malformed_citation", stated=s) for s in malformed]

    typology = draft.get("typology")
    if typology not in TYPOLOGIES:
        issues.append(Issue("bad_typology", stated=typology))

    entries: dict[int, Mapping[str, Any]] = {}
    for e in draft.get("cited_evidence") or []:
        try:
            entries[int(e["tx_id"])] = e
        except (KeyError, TypeError, ValueError):
            issues.append(Issue("malformed_citation", stated=json.dumps(e, default=str)))

    if not nar_ids:
        issues.append(Issue("no_citations"))
    for i in nar_ids:
        if i not in entries:
            issues.append(Issue("cited_without_fields", tx_id=i))

    n_fields = 0
    all_ids = list(dict.fromkeys([*nar_ids, *entries]))
    for i in all_ids:
        if i not in ledger:
            issues.append(Issue("not_in_ledger", tx_id=i))
            continue
        record = lookup(i)
        if record is None:
            issues.append(Issue("not_found", tx_id=i))
            continue
        for k, stated in (entries.get(i) or {}).items():
            if k == "tx_id" or stated is None:
                continue
            if k not in TX_FIELDS:
                issues.append(Issue("unknown_field", tx_id=i, field=k, stated=stated))
                continue
            n_fields += 1
            actual = record.get(k)
            if not _same(k, stated, actual):
                issues.append(
                    Issue("field_mismatch", tx_id=i, field=k, stated=stated, actual=actual)
                )
    return CheckResult(
        ok=not issues,
        issues=issues,
        narrative_ids=nar_ids,
        cited_ids=list(entries),
        n_fields_checked=n_fields,
    )


def ledger_tx_ids(*paths: Path | str, extra: Iterable[int] = ()) -> set[int]:
    """Every tx id any tool call returned, from transaction-server ledgers (``--log`` JSONL:
    one line per call with ``returned_tx_ids``). Missing files count as empty."""
    out = {int(i) for i in extra}
    for p in paths:
        p = Path(p)
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            for i in rec.get("returned_tx_ids") or ():
                out.add(int(i))
    return out
