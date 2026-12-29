"""Deterministic citation checker (no model).

ELMI's design (Fu 2026, docs/archive/elmi-notes.md): a draft may cite only records in the
evidence ledger, and every field it states about a cited record must match that record. This
module checks both in plain Python, so a writer that invents an id or misquotes an amount is caught
regardless of what any model thinks.

Inputs:
- the writer's structured draft (``agents.WRITER_SCHEMA``): ``narrative`` with ``[tx:ID]``
  citations and ``cited_evidence`` entries ``{tx_id, <stated fields>}``;
- ``ledger_ids``: tx ids the case's tools actually returned (plus the alert's own tx id);
- ``lookup(tx_id)``: the true record (``agent/store.py`` shape) or None;
- ``duties``: the case's duty check (``assistant/duties.py``), or None when it never ran;
- ``references``: the reference store (``core.reference_store.ReferenceStore``: its
  ``check_citations``), or None when no index is available.

Besides the ledger checks, three claim rules (the wiring round, docs/workflow.md):

- a sentence saying there is no reporting duty fails unless the duty check ran and found no duty
  and nothing that needs a human (``unsupported_no_duty_claim``); a sentence saying something is
  reportable needs a ``rule:<id>`` citation (``duty_claim_without_rule``), and every ``rule:<id>``
  must be a duty of this case's check (``unknown_rule``);
- every ``ref:<doc>#<section>`` must resolve in the pinned reference corpus (``unknown_reference``;
  ``unchecked_reference`` when no index is available);
- model output is never evidence: a sentence that cites a record, a rule or a reference may not
  lean on triage scores, model reasons, the calibrated probability or similar alerts
  (``model_output_as_evidence``), and a bracketed citation of them is refused
  (``model_output_citation``). Uncited context sentences may mention them.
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
from aml_triage.assistant import duties as D
from aml_triage.assistant.agents import TX_FIELDS, stated_value_ok

# ASCII digits only: ``\d`` would accept Arabic-Indic or fullwidth digits, which int() parses
# but a human reads differently (docs/security-review.md, finding 11).
CITE_RE = re.compile(r"\[tx:([0-9]+)\]")
# Anything that looks like an attempt at a citation but is not exactly [tx:<digits>].
LOOSE_CITE_RE = re.compile(r"\[\s*tx\s*[:#]?\s*([^\]]*)\]", re.I)
NUMERIC_FIELDS = frozenset({"amount_paid", "amount_received"})

Lookup = Callable[[int], Mapping[str, Any] | None]

# ---- narrative cross-check (finding 5): a deterministic, documented heuristic ----------------
#
# The narrative is split into sentences (at . ! ? followed by whitespace, and at line breaks;
# not after common abbreviations such as e.g., i.e., etc., approx., vs.).
# In every sentence that holds at least one well-formed [tx:ID] citation of a record in the
# evidence, two kinds of facts are checked against the records cited *in that sentence*:
#
# - account ids (``<digits>:<alnum>``): each must be the from_account or to_account of one of
#   those records (case-insensitive);
# - amounts: numbers written with a decimal point or thousands commas (9500.0, 9,500, 18,900.50),
#   or next to a currency marker ($, USD, EUR, GBP, "US Dollar"...). Each must equal, after
#   rounding to the precision written, the amount_paid or amount_received of one cited record,
#   or the sum or the mean of those amounts over the records cited in the sentence.
#
# Dates and times, citation ids, account ids, percentages and numbers followed by a scale word
# (k, m, million, thousand, bn, billion) are not treated as amounts. Bare integers without a
# currency marker ("three payments", "15 transactions") are not checked. Sentences without a
# citation are not checked. A fact that fails becomes a ``narrative_mismatch`` issue on the first
# id cited in the sentence.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
# abbreviations whose dot does not end a sentence ("cheques of 63,720.28 (e.g. [tx:1]) ...")
_ABBREV = re.compile(r"\b(e\.g|i\.e|etc|approx|vs|cf|incl|esp|ca|no|nos|resp)\.", re.I)
_PROSE_ACCOUNT = re.compile(r"(?<![0-9A-Za-z])[0-9]{3,}:[0-9A-Za-z]{3,}(?![0-9A-Za-z])")
_DATETIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2})?)?"
    r"|(?<![0-9])[0-9]{1,2}:[0-9]{2}(?![0-9])"
)
_SCALE = r"(?:\s*(?:%|percent\b|k\b|m\b|mn\b|million\b|thousand\b|bn\b|billion\b))"
_DECIMAL_AMOUNT = re.compile(
    rf"(?<![0-9A-Za-z.,])([0-9]{{1,3}}(?:,[0-9]{{3}})+(?:\.[0-9]+)?|[0-9]+\.[0-9]+)(?![0-9]){_SCALE}?",
    re.I,
)
_CURRENCY_WORDS = (
    r"USD|EUR|GBP|CAD|AUD|CHF|JPY|CNY|INR|BRL|MXN|RUB|SAR|ILS|BTC|"
    r"US Dollars?|Euros?|UK Pounds?|Yen|Yuan|Rupees?|Rubles?|Shekels?|Bitcoins?|"
    r"Canadian Dollars?|Australian Dollars?|Swiss Francs?|Mexican Pesos?|Brazil Reals?|"
    r"Saudi Riyals?|dollars?"
)
_CURRENCY_AMOUNT = re.compile(
    rf"(?:[$\u20ac\u00a3]|\b(?:{_CURRENCY_WORDS})\b)\s?([0-9]+)(?![0-9.,])"
    rf"|(?<![0-9A-Za-z.,])([0-9]+)\s?(?:{_CURRENCY_WORDS})\b",
    re.I,
)


def _amounts_in(sentence: str) -> list[tuple[str, float, int]]:
    """(as written, value, decimals written) for each amount in a sentence (see above)."""
    s = CITE_RE.sub(" ", sentence)
    s = _PROSE_ACCOUNT.sub(" ", s)
    s = _DATETIME.sub(" ", s)
    out: list[tuple[str, float, int]] = []
    spans: list[tuple[int, int]] = []
    for m in _DECIMAL_AMOUNT.finditer(s):
        spans.append(m.span(1))
        if m.group(0) != m.group(1):  # a percentage or a scaled number: not an amount
            continue
        raw = m.group(1)
        dec = len(raw.split(".", 1)[1]) if "." in raw else 0
        out.append((raw, float(raw.replace(",", "")), dec))
    for m in _CURRENCY_AMOUNT.finditer(s):
        g = 1 if m.group(1) is not None else 2
        if any(a <= m.start(g) < b for a, b in spans):
            continue
        raw = m.group(g)
        out.append((raw, float(raw), 0))
    return out


def _amount_matches(value: float, decimals: int, candidates: list[float]) -> bool:
    tol = max(0.01, 0.5 * 10 ** (-decimals))
    return any(
        abs(value - c) <= tol + 1e-9 or math.isclose(value, c, rel_tol=1e-6) for c in candidates
    )


def _prose_issues(narrative: str, records: Mapping[int, Mapping[str, Any]]) -> list[Issue]:
    issues: list[Issue] = []
    protected = _ABBREV.sub(lambda m: m.group(1).replace(".", "\u2024") + "\u2024", narrative)
    for sentence in _SENTENCE_SPLIT.split(protected):
        ids = [int(m.group(1)) for m in CITE_RE.finditer(sentence)]
        recs = [records[i] for i in dict.fromkeys(ids) if i in records]
        if not recs:
            continue
        first = ids[0]
        accounts = {
            str(r.get(k) or "").lower() for r in recs for k in ("from_account", "to_account")
        }
        for m in _PROSE_ACCOUNT.finditer(CITE_RE.sub(" ", sentence)):
            if m.group(0).lower() not in accounts:
                issues.append(Issue("narrative_mismatch", tx_id=first, field="account",
                                    stated=m.group(0)))  # fmt: skip
        candidates: list[float] = []
        for k in ("amount_paid", "amount_received"):
            vals = [float(r[k]) for r in recs if isinstance(r.get(k), int | float)]
            candidates += vals
            if len(vals) > 1:
                candidates += [sum(vals), sum(vals) / len(vals)]
        for raw, value, dec in _amounts_in(sentence):
            if not _amount_matches(value, dec, candidates):
                issues.append(Issue("narrative_mismatch", tx_id=first, field="amount", stated=raw))
    return issues


# ---- duty, reference and model-output claims (deterministic, documented patterns) -------------

RULE_RE = re.compile(r"\brule:([A-Za-z0-9](?:[A-Za-z0-9_.:\-]*[A-Za-z0-9])?)")
REF_RE = re.compile(r"\bref:[a-z0-9][a-z0-9-]{0,63}#[a-z0-9][a-z0-9-]{0,63}")
_DUTY_WORDS = (
    r"(?:LCTR|LVCTR|EFTR|STR|large[- ]cash(?:\s+transaction)?|large[- ]virtual[- ]currency)"
)
NO_DUTY_RE = re.compile(
    rf"""\bno\s+(?:FINTRAC\s+)?(?:reporting\s+)?(?:duty|duties|obligations?)\b
    |\bno\s+{_DUTY_WORDS}s?\s+(?:report\s+)?(?:is\s+|are\s+)?(?:required|due|needed|owed|triggered)
    |\bno\s+(?:report|filing)s?\s+(?:is\s+|are\s+)?(?:required|due|needed|triggered)
    |\b(?:not|non)[- ]reportable\b
    |\bnothing\s+(?:is\s+)?(?:to\s+)?report(?:able)?\b
    |\b(?:does|do|did)\s+not\s+(?:trigger|require)\s+(?:an?\s+|any\s+)?(?:FINTRAC\s+)?
        (?:reporting|report|{_DUTY_WORDS})
    |\b(?:is|are|was|were)\s+not\s+(?:subject\s+to\s+)?(?:reporting|reportable)\b""",
    re.I | re.X,
)
REPORTABLE_RE = re.compile(
    rf"""\b(?:is|are|was|were|becomes?)\s+reportable\b
    |\bmust\s+be\s+reported\b
    |\breporting\s+(?:duty|obligation)\s+(?:applies|arises|is\s+triggered)
    |\b{_DUTY_WORDS}\s+(?:is\s+|are\s+)?(?:required|due)\b
    |\btriggers?\s+(?:a|an)\s+{_DUTY_WORDS}""",
    re.I | re.X,
)
MODEL_OUTPUT_RE = re.compile(
    r"""\bp_laundering\b
    |\bcalibrated\s+(?:probability|p)\b
    |\bprobability\s+of\s+(?:money\s+)?laundering\b
    |\bSHAP\b
    |\btriage\s+(?:score|model|reason|system|rank|percentile)s?\b
    |\bre-?ranker\b
    |\bdetector\s+score\b
    |\bsimilar\s+(?:past\s+|earlier\s+)?alerts?\b
    |\bmodel\s+(?:output|reason|score|explanation)s?\b""",
    re.I | re.X,
)
MODEL_CITE_RE = re.compile(
    r"\[\s*(?:similar|triage|model|shap|score|reason|alert|p_laundering)\s*[:#][^\]]*\]", re.I
)


def _sentences(narrative: str) -> list[str]:
    protected = _ABBREV.sub(lambda m: m.group(1).replace(".", "․") + "․", narrative)
    return [x for x in _SENTENCE_SPLIT.split(protected) if x.strip()]


def claim_issues(
    narrative: str, duties: Mapping[str, Any] | None, references: Any = None
) -> list[Issue]:
    """The duty, reference and model-output rules (module doc) over one narrative."""
    issues: list[Issue] = []
    known_rules = D.duty_ids(duties)
    for m in RULE_RE.finditer(narrative):
        if m.group(1) not in known_rules:
            issues.append(Issue("unknown_rule", stated=f"rule:{m.group(1)}"))
    refs = list(dict.fromkeys(m.group(0) for m in REF_RE.finditer(narrative)))
    if refs:
        if references is None:
            issues += [Issue("unchecked_reference", stated=r) for r in refs]
        else:
            try:
                unknown = list(references.check_citations(narrative).get("unknown") or [])
            except Exception:  # an unreadable index fails closed
                unknown = refs
            issues += [Issue("unknown_reference", stated=r) for r in unknown]
    for m in MODEL_CITE_RE.finditer(narrative):
        issues.append(Issue("model_output_citation", stated=m.group(0)))
    for sentence in _sentences(narrative):
        no_duty = NO_DUTY_RE.search(sentence)
        if no_duty and not D.supports_no_duty(duties):
            issues.append(Issue("unsupported_no_duty_claim", stated=no_duty.group(0)))
        elif not no_duty and REPORTABLE_RE.search(sentence) and not RULE_RE.search(sentence):
            issues.append(
                Issue("duty_claim_without_rule", stated=REPORTABLE_RE.search(sentence).group(0))
            )
        cites = CITE_RE.search(sentence) or RULE_RE.search(sentence) or REF_RE.search(sentence)
        mo = MODEL_OUTPUT_RE.search(sentence)
        if cites and mo:
            issues.append(Issue("model_output_as_evidence", stated=mo.group(0)))
    return issues


@dataclass(frozen=True)
class Issue:
    kind: str  # not_in_ledger | not_found | field_mismatch | malformed_citation |
    #            cited_without_fields | unknown_field | bad_typology | no_citations |
    #            duplicate_citation | malformed_field | no_fields_stated | narrative_mismatch |
    #            unsupported_no_duty_claim | duty_claim_without_rule | unknown_rule |
    #            unknown_reference | unchecked_reference | model_output_as_evidence |
    #            model_output_citation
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
        if self.kind == "duplicate_citation":
            return f"[tx:{self.tx_id}] appears more than once in cited_evidence; list each id once"
        if self.kind == "malformed_field":
            return (
                f"[tx:{self.tx_id}] {self.field}: the stated value is not a well-formed "
                f"{self.field} (copy it exactly from the record)"
            )
        if self.kind == "no_fields_stated":
            return (
                f"[tx:{self.tx_id}] states no field in cited_evidence, so nothing about it was "
                "checked; state at least one field copied from the record"
            )
        if self.kind == "narrative_mismatch":
            return (
                f"the narrative sentence citing [tx:{self.tx_id}] states {self.field} "
                f"{self.stated!r}, which matches none of the records cited in that sentence "
                "(amount_paid, amount_received, or their total or average)"
            )
        if self.kind == "unsupported_no_duty_claim":
            return (
                f"the narrative says {self.stated!r}, but the reporting-duty check found duties "
                "or items that need a human, or did not run; state only what the duty check "
                "shows"
            )
        if self.kind == "duty_claim_without_rule":
            return (
                f"the narrative says {self.stated!r} without a rule:<id> citation; cite the duty "
                "from the duty check"
            )
        if self.kind == "unknown_rule":
            return f"{self.stated} is not a duty found by this case's reporting-duty check"
        if self.kind == "unknown_reference":
            return f"{self.stated} is not a section of the reference corpus"
        if self.kind == "unchecked_reference":
            return f"{self.stated} could not be checked (no reference index); remove it"
        if self.kind == "model_output_as_evidence":
            return (
                f"a sentence with a citation relies on model output ({self.stated!r}); triage "
                "scores, model reasons and similar alerts are leads, not evidence"
            )
        if self.kind == "model_output_citation":
            return f"{self.stated!r} cites model output; cite records as [tx:ID]"
        return self.kind


@dataclass
class CheckResult:
    ok: bool
    issues: list[Issue] = field(default_factory=list)
    narrative_ids: list[int] = field(default_factory=list)
    cited_ids: list[int] = field(default_factory=list)
    n_fields_checked: int = 0
    # {tx_id: [fields compared with the record]} for the first entry of each cited id
    checked_fields: dict[int, list[str]] = field(default_factory=dict)
    # what the independent verifier may see: one entry per id that was compared, holding only
    # the well-formed stated fields that were compared (never other writer text)
    verified_entries: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["issues"] = [{**asdict(i), "text": i.describe()} for i in self.issues]
        d["checked_fields"] = {str(k): v for k, v in self.checked_fields.items()}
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


def _tx_id(value: Any) -> int:
    """A cited tx id: a non-negative int, or a string of ASCII digits. Raises ValueError."""
    if isinstance(value, bool):
        raise ValueError("bool is not a tx id")
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value.strip()):
        return int(value.strip())
    raise ValueError(f"bad tx id {value!r}")


def check_draft(
    draft: Mapping[str, Any],
    ledger_ids: Iterable[int],
    lookup: Lookup,
    *,
    duties: Mapping[str, Any] | None = None,
    references: Any = None,
) -> CheckResult:
    """Check a writer draft. ``ok`` is True only with no issues at all. ``duties`` None means
    the duty check never ran (so a "no reporting duty" claim fails)."""
    ledger = {int(i) for i in ledger_ids}
    issues: list[Issue] = []
    narrative = str(draft.get("narrative") or "")
    nar_ids, malformed = narrative_citations(narrative)
    issues += [Issue("malformed_citation", stated=s) for s in malformed]

    typology = draft.get("typology")
    if typology not in TYPOLOGIES:
        issues.append(Issue("bad_typology", stated=typology))

    # The first entry per id is the one compared; any repeat is an issue (finding 1), never a
    # silent overwrite, and a string "5" collides with the int 5.
    entries: dict[int, Mapping[str, Any]] = {}
    for e in draft.get("cited_evidence") or []:
        try:
            i = _tx_id(e["tx_id"])
        except (KeyError, TypeError, ValueError):
            issues.append(Issue("malformed_citation", stated=json.dumps(e, default=str)))
            continue
        if i in entries:
            issues.append(Issue("duplicate_citation", tx_id=i))
            continue
        entries[i] = e

    if not nar_ids:
        issues.append(Issue("no_citations"))
    for i in nar_ids:
        if i not in entries:
            issues.append(Issue("cited_without_fields", tx_id=i))

    n_fields = 0
    checked: dict[int, list[str]] = {}
    verified: list[dict[str, Any]] = []
    records: dict[int, Mapping[str, Any]] = {}
    all_ids = list(dict.fromkeys([*nar_ids, *entries]))
    for i in all_ids:
        if i not in ledger:
            issues.append(Issue("not_in_ledger", tx_id=i))
            continue
        record = lookup(i)
        if record is None:
            issues.append(Issue("not_found", tx_id=i))
            continue
        records[i] = record
        if i not in entries:
            continue
        fields: list[str] = []
        shown: dict[str, Any] = {"tx_id": i}
        for k, stated in entries[i].items():
            if k == "tx_id" or stated is None:
                continue
            if k not in TX_FIELDS:
                issues.append(Issue("unknown_field", tx_id=i, field=k, stated=stated))
                continue
            if not stated_value_ok(k, stated):
                issues.append(Issue("malformed_field", tx_id=i, field=k, stated=stated))
                continue
            n_fields += 1
            fields.append(k)
            shown[k] = stated
            actual = record.get(k)
            if not _same(k, stated, actual):
                issues.append(
                    Issue("field_mismatch", tx_id=i, field=k, stated=stated, actual=actual)
                )
        checked[i] = sorted(fields)
        if not fields:  # finding 5: an entry with nothing checked is not a verified citation
            issues.append(Issue("no_fields_stated", tx_id=i))
        else:
            verified.append(shown)
    issues += _prose_issues(narrative, records)
    issues += claim_issues(narrative, duties, references)
    return CheckResult(
        ok=not issues,
        issues=issues,
        narrative_ids=nar_ids,
        cited_ids=list(entries),
        n_fields_checked=n_fields,
        checked_fields=checked,
        verified_entries=verified,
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
