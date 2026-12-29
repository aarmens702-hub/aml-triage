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
  reportable (or states a positive number of duties) needs a ``rule:<id>`` citation
  (``duty_claim_without_rule``), every ``rule:<id>`` must be a duty of this case's check
  (``unknown_rule``), stated counts of duties or judgement groups must be the check's
  (``duty_count_mismatch``), and with duties on other case accounts a "no duty" sentence must say
  it is about the alert (``no_duty_ignores_case_set``);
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
from datetime import datetime
from pathlib import Path
from typing import Any

from aml_triage.agent.prompt import TYPOLOGIES
from aml_triage.assistant import duties as D
from aml_triage.assistant import handoffs as H
from aml_triage.assistant import shapes
from aml_triage.assistant.agents import TX_FIELDS, stated_value_ok

# ASCII digits only: ``\d`` would accept Arabic-Indic or fullwidth digits, which int() parses
# but a human reads differently (docs/security-review.md, finding 11).
CITE_RE = re.compile(r"\[tx:([0-9]+)\]")
# Anything that looks like an attempt at a citation but is not exactly [tx:<digits>].
LOOSE_CITE_RE = re.compile(r"\[\s*tx\s*[:#]?\s*([^\]]*)\]", re.I)
# A list of ids in one bracket, as in [tx:1, tx:2] or [tx:1; 2; 3]: unambiguous, so it is
# rewritten as one [tx:ID] per id before the checks instead of costing a revision round.
_CITE_LIST_RE = re.compile(r"\[\s*tx\s*:\s*([0-9]+(?:\s*[,;]\s*(?:tx\s*:\s*)?[0-9]+)+)\s*\]", re.I)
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
# Citation tokens ([tx:ID], rule:<id>, ref:<doc>#<section>) are blanked first: what is inside them
# is an id, not a stated account or amount.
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
# "16 SAR ACH transfers": a bare integer before a currency and a payment noun is a count
_PAYMENT_NOUN = (
    r"\s+(?:[A-Za-z-]+\s+)?(?:transfers?|payments?|transactions?|wires?|deposits?|"
    r"withdrawals?|cheques?|checks?|credits?|debits?|remittances?)\b"
)
_CURRENCY_AMOUNT = re.compile(
    rf"(?:[$\u20ac\u00a3]|\b(?:{_CURRENCY_WORDS})\b)\s?([0-9]+)(?![0-9.,])"
    rf"|(?<![0-9A-Za-z.,])([0-9]+)\s?(?:{_CURRENCY_WORDS})\b(?!{_PAYMENT_NOUN})",
    re.I,
)


# Citation tokens: [tx:ID], rule:<duty id> and ref:<doc>#<section>. Their insides are ids, never
# stated facts (a duty id such as rule:LCTR:19237:beneficiary:00752376:acct333e58bb9bdb holds a
# window index and the aggregation party), so they are blanked before accounts and amounts are
# read. Nothing is lost: rule ids are checked against the duty check (unknown_rule), ref ids
# against the reference corpus and tx ids against the ledger.
_TOKEN_RE = re.compile(
    r"\[tx:[0-9]+\]|\brule:[A-Za-z0-9][A-Za-z0-9_.:\-]*|\bref:[A-Za-z0-9][A-Za-z0-9_#.\-]*", re.I
)


def _strip_tokens(sentence: str) -> str:
    return _TOKEN_RE.sub(" ", sentence)


def _amounts_in(sentence: str, banks: frozenset[str] = frozenset()) -> list[tuple[str, float, int]]:
    """(as written, value, decimals written) for each amount in a sentence (see above). An
    integer written exactly as the bank of an account in ``banks`` is a short account name
    ("paid 14097756 CAD 3760.71"), not an amount."""
    s = _strip_tokens(sentence)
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
        if raw in banks:
            continue
        out.append((raw, float(raw), 0))
    return out


def _amount_matches(value: float, decimals: int, candidates: list[float]) -> bool:
    tol = max(0.01, 0.5 * 10 ** (-decimals))
    return any(
        abs(value - c) <= tol + 1e-9 or math.isclose(value, c, rel_tol=1e-6) for c in candidates
    )


def _fact_issues(
    sentence: str,
    recs: list[Mapping[str, Any]],
    *,
    tx_id: int | None,
    claim_id: int | None = None,
    extra_amounts: Iterable[float] = (),
    extra_accounts: Iterable[str] = (),
    banks: frozenset[str] = frozenset(),
) -> list[Issue]:
    """Account ids and amounts in one sentence vs the records it rests on (heuristic above).
    ``extra_*``: further values the sentence may state (a flow claim's recomputed total and its
    accounts, claims-first mode)."""
    issues: list[Issue] = []
    accounts = {str(r.get(k) or "").lower() for r in recs for k in ("from_account", "to_account")}
    accounts |= {str(a).lower() for a in extra_accounts}
    for m in _PROSE_ACCOUNT.finditer(_strip_tokens(sentence)):
        if m.group(0).lower() not in accounts:
            issues.append(Issue("narrative_mismatch", tx_id=tx_id, field="account",
                                stated=m.group(0), claim_id=claim_id))  # fmt: skip
    candidates: list[float] = []
    for k in ("amount_paid", "amount_received"):
        vals = [float(r[k]) for r in recs if isinstance(r.get(k), int | float)]
        candidates += vals
        if len(vals) > 1:
            candidates += [sum(vals), sum(vals) / len(vals)]
    candidates += [float(x) for x in extra_amounts]
    for raw, value, dec in _amounts_in(sentence, banks):
        if not _amount_matches(value, dec, candidates):
            issues.append(Issue("narrative_mismatch", tx_id=tx_id, field="amount", stated=raw,
                                claim_id=claim_id))  # fmt: skip
    return issues


def _sums(recs: list[Mapping[str, Any]]) -> list[float]:
    out: list[float] = []
    for k in ("amount_paid", "amount_received"):
        vals = [float(r[k]) for r in recs if isinstance(r.get(k), int | float)]
        if len(vals) > 1:
            out += [sum(vals), sum(vals) / len(vals)]
    return out


def _prose_issues(
    narrative: str,
    records: Mapping[int, Mapping[str, Any]],
    duties: Mapping[str, Any] | None = None,
) -> list[Issue]:
    """Per sentence (module doc). Also allowed: the total or mean of the records cited in one
    ``;`` clause of the sentence (a list of payees, each with its own total), and the CAD total
    of a duty whose rule:<id> the sentence cites (the duty check's figure, not the records')."""
    issues: list[Issue] = []
    totals = D.duty_totals(duties)
    banks = bank_ids(narrative)
    protected = _ABBREV.sub(lambda m: m.group(1).replace(".", "\u2024") + "\u2024", narrative)
    for sentence in _SENTENCE_SPLIT.split(protected):
        ids = [int(m.group(1)) for m in CITE_RE.finditer(sentence)]
        recs = [records[i] for i in dict.fromkeys(ids) if i in records]
        if not recs:
            continue
        extra: list[float] = []
        clauses = sentence.split(";")
        if len(clauses) > 1:
            for clause in clauses:
                cids = dict.fromkeys(int(m.group(1)) for m in CITE_RE.finditer(clause))
                extra += _sums([records[i] for i in cids if i in records])
        extra += [totals[m.group(1)] for m in RULE_RE.finditer(sentence) if m.group(1) in totals]
        issues += _fact_issues(sentence, recs, tx_id=ids[0], extra_amounts=extra, banks=banks)
    return issues


# ---- duty, reference and model-output claims (deterministic, documented patterns) -------------

RULE_RE = re.compile(r"\brule:([A-Za-z0-9](?:[A-Za-z0-9_.:\-]*[A-Za-z0-9])?)")
REF_RE = re.compile(r"\bref:[a-z0-9][a-z0-9-]{0,63}#[a-z0-9][a-z0-9-]{0,63}")
_DUTY_WORDS = (
    r"(?:LCTR|LVCTR|EFTR|STR|large[- ]cash(?:\s+transaction)?|large[- ]virtual[- ]currency)"
)
NO_DUTY_RE = re.compile(
    rf"""\bno\s+(?:FINTRAC\s+)?(?:reporting\s+)?(?:duty|duties|obligations?)\b
        (?![- ](?:check|checker|ids?|counts?|status|rules?)\b)  # "no duty id" names a thing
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
# Counts of duties and judgement groups stated in prose ("523 LCTR duties", "74 window_straddle
# groups"). Each must be one the duty check gives (``duties.stated_counts``): the alert parties'
# count, the other case accounts' count or their sum (for groups also the raw Lean item count). A
# sentence stating a positive duty count states an obligation, so it needs a rule:<id> too.
_COUNT = r"(?<![0-9A-Za-z.,:])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\s+"
_COUNT_ADJ = r"(?:(?:open|other|further|more|routine|separate|case[- ]set|alert[- ]party)\s+)*"
DUTY_COUNT_RE = re.compile(
    rf"""{_COUNT}{_COUNT_ADJ}(?:(LCTR|LVCTR|EFTR)s?\s+)?(?:reporting\s+)?
    (?:duties|duty|obligations?|(?<=[A-Z]\s)reports?)\b""",
    re.I | re.X,
)
NEEDS_COUNT_RE = re.compile(
    rf"""{_COUNT}{_COUNT_ADJ}(?:window[_ -]straddle|needs[_ -]human|judge?ment)\s+
    (?:items?|groups?)\b""",
    re.I | re.X,
)
_ALERT_WORD = re.compile(r"\balert\b", re.I)


_MONEY_BEFORE = re.compile(rf"(?:[$\u20ac\u00a3]|\b(?:{_CURRENCY_WORDS}))\s*$", re.I)


def _int(raw: str) -> int:
    return int(raw.replace(",", ""))


def _counts(
    rx: re.Pattern[str], s: str, banks: frozenset[str] = frozenset()
) -> list[re.Match[str]]:
    """Count phrases in ``s``, leaving out amounts ("the CAD 10,000 duty threshold") and bank
    ids ("the 91812370 window-straddle items")."""
    return [
        m
        for m in rx.finditer(s)
        if not _MONEY_BEFORE.search(s[: m.start(1)]) and m.group(1) not in banks
    ]


def _positive_duty_count(
    sentence: str, routine: Mapping[str, set[int]] | None = None
) -> re.Match[str] | None:
    """The first positive duty count in ``sentence``. ``routine`` (``D.case_set_only_counts``):
    counts that can only be the other case accounts', left out (a summary of routine
    reporting, checked by count_issues, needs no rule:<id>)."""
    s = _strip_tokens(sentence)
    routine = routine or {}

    def owed(m: re.Match[str]) -> bool:
        key = m.group(2).upper() if m.group(2) else "duties"
        return _int(m.group(1)) > 0 and _int(m.group(1)) not in routine.get(key, set())

    return next((m for m in _counts(DUTY_COUNT_RE, s) if owed(m)), None)


_BANK_IN_ID = re.compile(r"(?<![0-9])([0-9]{3,}):acct[0-9A-Za-z]+", re.I)


def bank_ids(text: str) -> frozenset[str]:
    """The bank part of every account id written in ``text``, inside rule ids too ("the
    91812370 window-straddle items" names a bank, it is not a count)."""
    banks = {m.group(0).split(":", 1)[0] for m in _PROSE_ACCOUNT.finditer(_strip_tokens(text))}
    return frozenset(banks | {m.group(1) for m in _BANK_IN_ID.finditer(text)})


def count_issues(
    sentence: str,
    duties: Mapping[str, Any] | None,
    claim_id: int | None = None,
    *,
    banks: frozenset[str] | None = None,
) -> list[Issue]:
    """Stated duty / judgement-group counts vs the duty check (``duty_count_mismatch``). A
    number written exactly as the bank of an account in ``banks`` (default: the sentence's) is
    not a count."""
    if not duties or not duties.get("duties_checked"):
        return []
    allowed = D.stated_counts(duties)
    banks = bank_ids(sentence) if banks is None else banks
    s = _strip_tokens(sentence)
    out: list[Issue] = []
    for m in _counts(DUTY_COUNT_RE, s, banks):
        key = m.group(2).upper() if m.group(2) else "duties"
        ok = allowed.get(key, {0})
        if _int(m.group(1)) not in ok:
            out.append(Issue("duty_count_mismatch", stated=m.group(0).strip(),
                             actual=sorted(ok), claim_id=claim_id))  # fmt: skip
    for m in _counts(NEEDS_COUNT_RE, s, banks):
        ok = allowed["needs_human"]
        if _int(m.group(1)) not in ok:
            out.append(Issue("duty_count_mismatch", stated=m.group(0).strip(),
                             actual=sorted(ok), claim_id=claim_id))  # fmt: skip
    return out


def _no_duty_issue(
    sentence: str, stated: str, duties: Mapping[str, Any] | None, claim_id: int | None = None
) -> Issue | None:
    """A "no duty" sentence: unsupported unless the check allows it; when the other case
    accounts have duties or groups, it must say it is about the alert."""
    if not D.supports_no_duty(duties):
        return Issue("unsupported_no_duty_claim", stated=stated, claim_id=claim_id)
    n = D.case_set_count(duties)
    if n and not _ALERT_WORD.search(sentence):
        return Issue("no_duty_ignores_case_set", stated=stated, actual=n, claim_id=claim_id)
    return None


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
    banks = bank_ids(narrative)
    routine = D.case_set_only_counts(duties) if duties and duties.get("duties_checked") else {}
    for sentence in _sentences(narrative):
        no_duty = NO_DUTY_RE.search(sentence)
        states = REPORTABLE_RE.search(sentence) or _positive_duty_count(sentence, routine)
        if no_duty:
            if (bad := _no_duty_issue(sentence, no_duty.group(0), duties)) is not None:
                issues.append(bad)
        elif states and not RULE_RE.search(sentence):
            issues.append(Issue("duty_claim_without_rule", stated=states.group(0).strip()))
        issues += count_issues(sentence, duties, banks=banks)
        cites = CITE_RE.search(sentence) or RULE_RE.search(sentence) or REF_RE.search(sentence)
        mo = MODEL_OUTPUT_RE.search(sentence)
        if cites and mo:
            issues.append(Issue("model_output_as_evidence", stated=mo.group(0)))
    return issues


# legacy (prose) issues with their own text, whose kind claims mode also uses with a claim id
_LEGACY_TEXT_KINDS = frozenset({"duty_claim_without_rule"})


@dataclass(frozen=True)
class Issue:
    kind: str  # not_in_ledger | not_found | field_mismatch | malformed_citation |
    #            cited_without_fields | unknown_field | bad_typology | no_citations |
    #            duplicate_citation | malformed_field | no_fields_stated | narrative_mismatch |
    #            unsupported_no_duty_claim | duty_claim_without_rule | unknown_rule |
    #            unknown_reference | unchecked_reference | model_output_as_evidence |
    #            model_output_citation | duty_count_mismatch | no_duty_ignores_case_set
    #            claims-first (CLAIM_ISSUE_TEXT): malformed_claim | duplicate_claim | ...
    tx_id: int | None = None
    field: str | None = None
    stated: Any = None
    actual: Any = None
    claim_id: int | None = None  # claims-first mode: the claim (or sentence's first claim)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if d["claim_id"] is None:  # legacy issues keep their old shape
            d.pop("claim_id")
        return {**d, "text": self.describe()}

    def describe(self) -> str:
        if self.kind in CLAIM_ISSUE_TEXT and not (
            self.claim_id is None and self.kind in _LEGACY_TEXT_KINDS
        ):
            return _describe_claim_issue(self)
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
                + (
                    "; cite in that same sentence every payment the amount covers, or remove "
                    "the amount"
                    if self.field == "amount"
                    else ""
                )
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
                "from the duty check (with many duties, summarise the counts as given and cite "
                "at least one rule id in the same sentence)"
            )
        if self.kind == "duty_count_mismatch":
            return (
                f"the narrative says {self.stated!r}, but the duty check's counts are "
                f"{self.actual} (the alert parties', the other case accounts', or both); copy "
                "the counts as given"
            )
        if self.kind == "no_duty_ignores_case_set":
            return (
                f"the narrative says {self.stated!r}, but the duty check found {self.actual} "
                "duties or items on other case accounts; say there is no duty for the alert "
                "parties and summarise the others"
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
    # ---- claims-first mode only (``check_claims_draft``); dropped from legacy ``to_dict``
    mode: str = "legacy"  # "legacy" | "claims"
    claims: list[dict[str, Any]] = field(default_factory=list)  # handoffs.CheckedClaim dicts
    # what the verifier may see: evidence claims rebuilt from their validated models
    # (pattern claims without their typology), never triage or judgement claims
    verifier_claims: list[dict[str, Any]] = field(default_factory=list)
    narrative: str | None = None  # rendered by code from the sentences

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["issues"] = [i.to_dict() for i in self.issues]
        d["checked_fields"] = {str(k): v for k, v in self.checked_fields.items()}
        if self.mode == "legacy":
            for k in ("mode", "claims", "verifier_claims", "narrative"):
                d.pop(k)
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


def split_citation_lists(text: str) -> str:
    """``[tx:1, tx:2]`` -> ``[tx:1] [tx:2]``; any other text is unchanged."""
    return _CITE_LIST_RE.sub(
        lambda m: " ".join(f"[tx:{i}]" for i in re.findall(r"[0-9]+", m.group(1))), text
    )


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
    issues += _prose_issues(narrative, records, duties)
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


# ---- claims-first drafts (docs/claims.md) ---------------------------------------------------
#
# The writer emits typed claims (``handoffs.ClaimsDraft``) and narrative sentences that cite
# them; code renders the narrative. Each claim kind has a deterministic check:
#
# - flow: every tx id in the evidence and existing; every record from_account -> to_account;
#   n_tx = number of ids; total = sum of amount_paid in the claim currency (the records' payment
#   currency, or Canadian Dollar through the pinned rate table); window_start / window_end = the
#   earliest / latest record (to the minute);
# - pattern: rests on flow claims (``supports``) that pass, and its tx ids are theirs; the records
#   form the typology's shape with size >= k within window_hours (``shapes.py``);
# - duty: compared with the case's duty check by rule id; obligations claimed are set-equal to the
#   duties found, a needs_human item needs a needs_human claim, and "none" fails if the check
#   found a duty or a needs_human item, or never ran;
# - entity: both accounts in the case; ``paid`` from ledger records, ``same_bank`` from the
#   account ids, ``same_owner`` / ``controls`` only from code-built sources (``EntityFacts``:
#   the entity_owner registry groups and trusted, active entity-graph edges; never candidates);
# - triage: equal to the triage_score result; context only, never evidence (not as a support,
#   not in a sentence with evidence claims);
# - reference: resolves in the pinned reference store (``ReferenceStore.check_citations``);
# - judgement: not checkable; at most 3, must support itself on other evidence claims, and is
#   flagged for the analyst as opinion.
#
# Sentences: each cites at least one existing claim and holds no citation markup of its own; the
# prose heuristic above runs on each against the records of the claims it cites; duty wording
# needs a matching duty claim; model-output wording is allowed only in a sentence that cites a
# triage claim and no evidence claim.
#
# Taint is computed here, never taken from the model: ``memo_text`` when a record the claim rests
# on carries payment-memo text (attacker-controlled), ``model_output`` for triage claims,
# ``writer_judgement`` for judgement claims (plus the taint of what they support).

CLAIM_CITE_RE = re.compile(r"\[\s*c\s*:\s*[^\]]*\]", re.I)
_INLINE_CITE_RE = re.compile(r"\[\s*(?:tx|c|rule|ref)\s*[:#]", re.I)
TS_TOLERANCE_H = 1 / 60

CLAIM_ISSUE_TEXT: dict[str, str] = {
    "malformed_claim": "claim {c} is not a well-formed {stated} claim ({actual})",
    "duplicate_claim": "claim id {c} is used more than once; give each claim its own id",
    "model_set_taint": "claim {c} sets 'taint'; taint is computed by code, leave it out",
    "no_claims": "the draft makes no claims",
    "no_sentences": "the draft has no narrative sentences",
    "uncited_sentence": "a narrative sentence cites no claim; cite at least one claim id",
    "malformed_sentence": "narrative sentence {stated} is not well formed",
    "unknown_claim": "a sentence or claim cites claim id {stated}, which does not exist",
    "citation_in_text": (
        "a sentence ({c}) writes its own citation {stated!r}; cite claims only through claim_ids"
    ),
    "flow_duplicate_tx": "flow claim {c} lists [tx:{tx}] more than once",
    "flow_account_mismatch": ("flow claim {c}: [tx:{tx}] {field} is {actual!r}, not {stated!r}"),
    "flow_count_mismatch": "flow claim {c}: n_tx is {stated} but it lists {actual} transactions",
    "flow_total_mismatch": (
        "flow claim {c}: total {stated} does not match the records ({actual} in the claim currency)"
    ),
    "flow_currency_mismatch": (
        "flow claim {c}: currency {stated!r} is not the records' payment currency ({actual}); use "
        "it, or Canadian Dollar"
    ),
    "flow_total_unchecked": (
        "flow claim {c}: the CAD total could not be checked (no rate table); state the records' "
        "own currency"
    ),
    "flow_window_mismatch": "flow claim {c}: {field} is {stated!r} but the records give {actual!r}",
    "pattern_without_flows": "pattern claim {c} names no flow claims in supports",
    "pattern_bad_support": "pattern claim {c}: support {stated} is not a flow claim",
    "pattern_on_failed_flow": (
        "pattern claim {c} rests on flow claim {stated}, which failed its check"
    ),
    "pattern_without_records": "pattern claim {c} lists no transactions",
    "pattern_tx_not_in_flows": (
        "pattern claim {c}: [tx:{tx}] is not in any flow claim it names in supports"
    ),
    "pattern_shape_mismatch": ("pattern claim {c}: the records do not show {stated} ({actual})"),
    "pattern_size_mismatch": ("pattern claim {c}: k is {stated} but the records show {actual}"),
    "pattern_window_mismatch": (
        "pattern claim {c}: window_hours is {stated} but the records span {actual} hours"
    ),
    "typology_without_pattern_claim": (
        "the draft's typology {stated!r} has no pattern claim of that typology"
    ),
    "duty_unchecked": (
        "duty claim {c}: the reporting-duty check did not run, so no duty statement can be "
        "checked; say only that duties are not checked"
    ),
    "duty_claim_without_rule": "duty claim {c} states an obligation without rule ids",
    "duty_status_conflict": "duty claim {c}: status {stated!r} cannot carry {actual}",
    "duty_omitted": "the duty check found {stated}, but no duty claim states it",
    "needs_human_omitted": (
        "the duty check has items that need a human ({stated}), but no needs_human duty claim"
    ),
    "unknown_needs_human": "duty claim {c}: {stated!r} is not a needs_human item of the duty check",
    "duty_sentence_without_claim": (
        "a sentence ({c}) talks about reporting duties ({stated!r}) without citing a matching "
        "duty claim"
    ),
    "entity_out_of_case": "entity claim {c}: {stated} is not a case account",
    "entity_unsupported": (
        "entity claim {c}: no code-built source shows {stated} between these accounts"
    ),
    "entity_unchecked": (
        "entity claim {c}: {stated} could not be checked (no entity registry or graph); remove it"
    ),
    "triage_unchecked": "triage claim {c}: there is no triage_score result to compare with",
    "triage_mismatch": "triage claim {c}: {field} {stated!r} is not the triage result ({actual!r})",
    "triage_as_evidence": (
        "claim {c} uses triage output as evidence; triage is context only, never a support"
    ),
    "too_many_judgements": "judgement claim {c}: at most 3 judgement claims are allowed",
    "judgement_bad_support": (
        "judgement claim {c}: support {stated} is not an existing evidence claim"
    ),
}


def _describe_claim_issue(i: Issue) -> str:
    c = f"[c:{i.claim_id}]" if i.claim_id is not None else "-"
    return CLAIM_ISSUE_TEXT[i.kind].format(
        c=c, tx=i.tx_id, field=i.field, stated=i.stated, actual=i.actual
    )


class EntityFacts:
    """Code-built entity sources for ``entity`` claims.

    ``owner_group``: case account -> opaque owner group (``analytics.entities.load_owner_groups``
    ``.group_of``), or None when no registry is available. ``trusted_edges``: active, trusted
    entity-graph edges (``EntityGraph.edges_of``; candidates and untrusted edges are dropped
    here even if passed), or None when no graph is available.
    """

    def __init__(
        self,
        owner_group: Mapping[str, str] | None = None,
        trusted_edges: Iterable[Mapping[str, Any]] | None = None,
    ):
        self.owner_group = dict(owner_group) if owner_group is not None else None
        self.edges: list[tuple[str, str, str]] | None = None
        if trusted_edges is not None:
            self.edges = [
                (str(e.get("kind")), str(e.get("src")), str(e.get("dst")))
                for e in trusted_edges
                if e.get("status") == "active" and e.get("label") == "trusted"
            ]

    def relation(self, relation: str, a: str, b: str) -> bool | None:
        """True / False when a code-built source decides it, None when none can."""
        edges = self.edges or []
        if relation == "same_owner":
            if any(k == "same_owner" and {s, d} == {a, b} for k, s, d in edges):
                return True
            g = self.owner_group
            if g is not None and a in g and b in g:
                return g[a] == g[b]
            return False if self.edges is not None and g is not None else None
        if relation == "controls":
            if any(k == "controls" and (s, d) == (a, b) for k, s, d in edges):
                return True
            return False if self.edges is not None else None
        if relation == "paid":
            if any(k == "paid" and (s, d) == (a, b) for k, s, d in edges):
                return True
            return None
        return None


def _ts_min(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v.replace(second=0, microsecond=0)
    try:
        return datetime.fromisoformat(str(v).strip().replace("T", " ")).replace(
            second=0, microsecond=0
        )
    except ValueError:
        return None


def _ts_text(d: datetime | None) -> str | None:
    return d.strftime("%Y-%m-%d %H:%M") if d is not None else None


def _close(stated: float, actual: float, n: int) -> bool:
    return math.isclose(stated, actual, rel_tol=1e-6, abs_tol=max(0.01, 0.005 * n))


def _taint(recs: Iterable[Mapping[str, Any]], memo_ids: frozenset[int]) -> set[str]:
    for r in recs:
        if r.get("memo") or r.get("tx_id") in memo_ids:
            return {"memo_text"}
    return set()


@dataclass
class _Claim:
    model: Any
    issues: list[Issue] = field(default_factory=list)
    records: list[Mapping[str, Any]] = field(default_factory=list)
    taint: set[str] = field(default_factory=set)
    total: float | None = None  # flow: recomputed total in the claim currency

    @property
    def kind(self) -> str:
        return self.model.kind

    @property
    def id(self) -> int:
        return self.model.id


class _ClaimChecker:
    def __init__(
        self, ledger, lookup, duties, references, triage, entities, memo_ids, rates, case_accounts
    ):
        self.ledger = ledger
        self.lookup = lookup
        self.duties = duties
        self.references = references
        self.triage = triage if isinstance(triage, Mapping) else None
        self.entities = entities
        self.memo_ids = memo_ids
        self.rates = rates
        self.case_accounts = case_accounts
        self.claims: dict[int, _Claim] = {}
        self._records: dict[int, Mapping[str, Any] | None] = {}

    def record(self, c: _Claim, i: int) -> Mapping[str, Any] | None:
        if i not in self.ledger:
            c.issues.append(Issue("not_in_ledger", tx_id=i, claim_id=c.id))
            return None
        if i not in self._records:
            self._records[i] = self.lookup(i)
        r = self._records[i]
        if r is None:
            c.issues.append(Issue("not_found", tx_id=i, claim_id=c.id))
        return r

    # -- per kind --------------------------------------------------------------------------------

    def flow(self, c: _Claim) -> None:
        m = c.model
        ids = list(dict.fromkeys(m.tx_ids))
        for i in {i for i in m.tx_ids if m.tx_ids.count(i) > 1}:
            c.issues.append(Issue("flow_duplicate_tx", tx_id=i, claim_id=m.id))
        recs = [r for i in ids if (r := self.record(c, i)) is not None]
        c.records = recs
        c.taint = _taint(recs, self.memo_ids)
        for r in recs:
            for k, stated in (("from_account", m.from_account), ("to_account", m.to_account)):
                if str(r.get(k)) != stated:
                    c.issues.append(
                        Issue(
                            "flow_account_mismatch",
                            tx_id=r.get("tx_id"),
                            field=k,
                            stated=stated,
                            actual=r.get(k),
                            claim_id=m.id,
                        )
                    )
        if m.n_tx != len(ids):
            c.issues.append(
                Issue("flow_count_mismatch", stated=m.n_tx, actual=len(ids), claim_id=m.id)
            )
        if len(recs) != len(ids) or not recs:
            return  # missing records are issues already; nothing more to recompute
        currencies = sorted({str(r.get("payment_currency")) for r in recs})
        if currencies == [m.currency]:
            c.total = round(sum(float(r.get("amount_paid") or 0) for r in recs), 2)
        elif m.currency == "Canadian Dollar" and self.rates is not None:
            try:
                cents = sum(
                    self.rates.to_cad_cents(r.get("amount_paid"), r.get("payment_currency"))
                    for r in recs
                )
                c.total = cents / 100
            except Exception:
                c.issues.append(Issue("flow_total_unchecked", claim_id=m.id))
        elif m.currency == "Canadian Dollar":
            c.issues.append(Issue("flow_total_unchecked", claim_id=m.id))
        else:
            c.issues.append(
                Issue(
                    "flow_currency_mismatch",
                    stated=m.currency,
                    actual=", ".join(currencies),
                    claim_id=m.id,
                )
            )
        if c.total is not None and not _close(m.total, c.total, len(recs)):
            c.issues.append(
                Issue("flow_total_mismatch", stated=m.total, actual=c.total, claim_id=m.id)
            )
        times = [t for r in recs if (t := _ts_min(r.get("timestamp"))) is not None]
        if times:
            for name, stated, actual in (
                ("window_start", m.window_start, min(times)),
                ("window_end", m.window_end, max(times)),
            ):
                if _ts_min(stated) != actual:
                    c.issues.append(
                        Issue(
                            "flow_window_mismatch",
                            field=name,
                            stated=stated,
                            actual=_ts_text(actual),
                            claim_id=m.id,
                        )
                    )

    def pattern(self, c: _Claim) -> None:
        m = c.model
        flows: list[_Claim] = []
        for s in m.supports:
            sc = self.claims.get(s)
            if sc is None or sc.kind != "flow":
                kind = "triage_as_evidence" if sc is not None and sc.kind == "triage" else None
                c.issues.append(Issue(kind or "pattern_bad_support", stated=s, claim_id=m.id))
                continue
            flows.append(sc)
            c.taint |= sc.taint
            if sc.issues:
                c.issues.append(Issue("pattern_on_failed_flow", stated=s, claim_id=m.id))
        if m.typology in shapes.NO_SHAPE:
            return
        if not m.supports:
            c.issues.append(Issue("pattern_without_flows", claim_id=m.id))
        if not m.tx_ids:
            c.issues.append(Issue("pattern_without_records", claim_id=m.id))
            return
        flow_tx = {i for f in flows for i in f.model.tx_ids}
        recs = []
        for i in dict.fromkeys(m.tx_ids):
            if i not in flow_tx:
                c.issues.append(Issue("pattern_tx_not_in_flows", tx_id=i, claim_id=m.id))
            r = self.record(c, i)
            if r is not None:
                recs.append(r)
        c.records = recs
        c.taint |= _taint(recs, self.memo_ids)
        if not recs:
            return
        shape = shapes.measure(
            m.typology, [(r.get("from_account"), r.get("to_account")) for r in recs]
        )
        if not shape.holds:
            c.issues.append(
                Issue(
                    "pattern_shape_mismatch", stated=m.typology, actual=shape.detail, claim_id=m.id
                )
            )
        elif m.k > shape.k:
            c.issues.append(
                Issue("pattern_size_mismatch", field="k", stated=m.k, actual=shape.k, claim_id=m.id)
            )
        times = [t for r in recs if (t := _ts_min(r.get("timestamp"))) is not None]
        if times:
            span = round((max(times) - min(times)).total_seconds() / 3600, 2)
            if span > m.window_hours + TS_TOLERANCE_H:
                c.issues.append(
                    Issue(
                        "pattern_window_mismatch",
                        field="window_hours",
                        stated=m.window_hours,
                        actual=span,
                        claim_id=m.id,
                    )
                )

    def duty(self, c: _Claim) -> None:
        m, d = c.model, self.duties
        if not d or not d.get("duties_checked"):
            kind = "unsupported_no_duty_claim" if m.status == "none" else "duty_unchecked"
            c.issues.append(Issue(kind, stated=f"duty status {m.status}", claim_id=m.id))
            return
        known = D.duty_ids(d)
        human_kinds = {str(n.get("kind")) for n in d.get("needs_human") or []}
        if m.status == "obligation":
            if not m.rule_ids:
                c.issues.append(Issue("duty_claim_without_rule", claim_id=m.id))
            for r in m.rule_ids:
                if r not in known:
                    c.issues.append(Issue("unknown_rule", stated=f"rule:{r}", claim_id=m.id))
            if m.needs_human_kinds:
                c.issues.append(
                    Issue(
                        "duty_status_conflict",
                        stated=m.status,
                        actual="needs_human_kinds",
                        claim_id=m.id,
                    )
                )
        elif m.status == "none":
            if not D.supports_no_duty(d):
                c.issues.append(
                    Issue("unsupported_no_duty_claim", stated="duty status none", claim_id=m.id)
                )
            if m.rule_ids or m.needs_human_kinds:
                c.issues.append(
                    Issue(
                        "duty_status_conflict",
                        stated=m.status,
                        actual="rule ids or needs_human kinds",
                        claim_id=m.id,
                    )
                )
        else:  # needs_human
            if not m.needs_human_kinds:
                c.issues.append(Issue("unknown_needs_human", stated="(none listed)", claim_id=m.id))
            for k in m.needs_human_kinds:
                if k not in human_kinds:
                    c.issues.append(Issue("unknown_needs_human", stated=k, claim_id=m.id))
            if m.rule_ids:
                c.issues.append(
                    Issue("duty_status_conflict", stated=m.status, actual="rule ids", claim_id=m.id)
                )

    def entity(self, c: _Claim) -> None:
        m = c.model
        a, b = m.accounts
        if self.case_accounts is not None:
            for x in (a, b):
                if x not in self.case_accounts:
                    c.issues.append(Issue("entity_out_of_case", stated=x, claim_id=m.id))
            if c.issues:
                return
        if a == b:
            c.issues.append(
                Issue("entity_unsupported", stated=f"{m.relation} (same account)", claim_id=m.id)
            )
            return
        verdict: bool | None
        if m.relation == "same_bank":
            verdict = a.split(":", 1)[0] == b.split(":", 1)[0]
        elif m.relation == "paid":
            recs = [
                r
                for i in sorted(self.ledger)
                if (r := self._lookup_cached(i)) is not None
                and r.get("from_account") == a
                and r.get("to_account") == b
            ]
            c.records = recs
            c.taint = _taint(recs, self.memo_ids)
            verdict = bool(recs) or (
                self.entities.relation("paid", a, b) if self.entities is not None else False
            )
        else:
            facts = self.entities
            verdict = facts.relation(m.relation, a, b) if facts is not None else None
        if verdict is None:
            c.issues.append(Issue("entity_unchecked", stated=m.relation, claim_id=m.id))
        elif not verdict:
            c.issues.append(Issue("entity_unsupported", stated=m.relation, claim_id=m.id))

    def _lookup_cached(self, i: int) -> Mapping[str, Any] | None:
        if i not in self._records:
            self._records[i] = self.lookup(i)
        return self._records[i]

    def triage_claim(self, c: _Claim) -> None:
        m, t = c.model, self.triage
        c.taint = {"model_output"}
        pct = t.get("reranker_percentile") if t is not None else None
        if t is None or isinstance(pct, bool) or not isinstance(pct, int | float):
            c.issues.append(Issue("triage_unchecked", claim_id=m.id))
            return
        if abs(float(pct) - m.percentile) > 0.5:
            c.issues.append(
                Issue(
                    "triage_mismatch",
                    field="percentile",
                    stated=m.percentile,
                    actual=round(float(pct), 2),
                    claim_id=m.id,
                )
            )
        features = {str(r.get("feature")) for r in t.get("reasons") or [] if isinstance(r, Mapping)}
        for f in m.reason_features:
            if f not in features:
                c.issues.append(
                    Issue(
                        "triage_mismatch",
                        field="reason_features",
                        stated=f,
                        actual=sorted(features),
                        claim_id=m.id,
                    )
                )

    def reference(self, c: _Claim) -> None:
        m = c.model
        if self.references is None:
            c.issues.append(Issue("unchecked_reference", stated=m.ref, claim_id=m.id))
            return
        try:
            res = self.references.check_citations(m.ref)
            unknown, resolved = list(res.get("unknown") or []), list(res.get("resolved") or [])
        except Exception:  # an unreadable index fails closed
            unknown, resolved = [m.ref], []
        if unknown or m.ref not in resolved:
            c.issues.append(Issue("unknown_reference", stated=m.ref, claim_id=m.id))

    def judgement(self, c: _Claim, n_before: int) -> None:
        m = c.model
        c.taint = {"writer_judgement"}
        if n_before >= H.MAX_JUDGEMENTS:
            c.issues.append(Issue("too_many_judgements", claim_id=m.id))
        for s in m.supports:
            sc = self.claims.get(s)
            if sc is not None and sc.kind == "triage":
                c.issues.append(Issue("triage_as_evidence", stated=s, claim_id=m.id))
            elif sc is None or sc.kind not in H.EVIDENCE_KINDS:
                c.issues.append(Issue("judgement_bad_support", stated=s, claim_id=m.id))
            else:
                c.taint |= sc.taint
        mo = MODEL_OUTPUT_RE.search(m.text) or MODEL_CITE_RE.search(m.text)
        if mo:
            c.issues.append(Issue("model_output_as_evidence", stated=mo.group(0), claim_id=m.id))
        no_duty = NO_DUTY_RE.search(m.text)
        if no_duty and not D.supports_no_duty(self.duties):
            c.issues.append(
                Issue("unsupported_no_duty_claim", stated=no_duty.group(0), claim_id=m.id)
            )
        if _INLINE_CITE_RE.search(m.text) or RULE_RE.search(m.text) or REF_RE.search(m.text):
            c.issues.append(Issue("citation_in_text", stated=m.text[:60], claim_id=m.id))


def _parse_claims(raw: Any) -> tuple[dict[int, Any], list[Issue]]:
    from pydantic import ValidationError

    out: dict[int, Any] = {}
    issues: list[Issue] = []
    for r in raw if isinstance(raw, list) else []:
        cid = r.get("id") if isinstance(r, Mapping) else None
        cid = cid if isinstance(cid, int) and not isinstance(cid, bool) else None
        if not isinstance(r, Mapping):
            issues.append(Issue("malformed_claim", stated="?", actual="not an object"))
            continue
        r = dict(r)
        if "taint" in r:  # taint is code output; a model-set value is dropped and flagged
            issues.append(Issue("model_set_taint", claim_id=cid))
            r.pop("taint")
        kind = r.get("kind")
        model = H.CLAIM_MODELS.get(kind) if isinstance(kind, str) else None
        if model is None:
            issues.append(
                Issue("malformed_claim", stated=str(kind)[:20], actual="unknown kind", claim_id=cid)
            )
            continue
        try:
            m = model.model_validate(r)
        except ValidationError as exc:
            where = ", ".join(sorted({str(e["loc"][0]) for e in exc.errors() if e.get("loc")}))
            issues.append(
                Issue(
                    "malformed_claim", stated=kind, actual=f"bad {where or 'fields'}", claim_id=cid
                )
            )
            continue
        if m.id in out:
            issues.append(Issue("duplicate_claim", claim_id=m.id))
            continue
        out[m.id] = m
    return out, issues


def verifier_claim_view(m: Any) -> dict[str, Any] | None:
    """What the verifier may see of one validated claim (None: never shown). Pattern claims go
    without their typology, so the verifier names the typology independently."""
    if m.kind not in H.EVIDENCE_KINDS:
        return None
    d = m.model_dump()
    if m.kind == "pattern":
        d.pop("typology")
    return d


_FLOW_FIELDS = ["amount_paid", "from_account", "payment_currency", "timestamp", "to_account"]
_PATTERN_FIELDS = ["from_account", "timestamp", "to_account"]


def check_claims_draft(
    draft: Mapping[str, Any],
    ledger_ids: Iterable[int],
    lookup: Lookup,
    *,
    duties: Mapping[str, Any] | None = None,
    references: Any = None,
    triage: Mapping[str, Any] | None = None,
    entities: EntityFacts | None = None,
    memo_ids: Iterable[int] = (),
    rates: Any = None,
    case_accounts: Iterable[str] | None = None,
) -> CheckResult:
    """Check a claims-first draft (``handoffs.ClaimsDraft``). ``ok`` is True only with no issues
    at all. ``duties`` None = the duty check never ran; ``triage`` = the triage_score result (None
    when not read); ``entities`` = code-built entity sources; ``memo_ids`` = ids whose records
    carry memo text (taint); ``rates`` = the pinned ``RateTable`` for CAD totals."""
    ck = _ClaimChecker(
        {int(i) for i in ledger_ids},
        lookup,
        duties,
        references,
        triage,
        entities,
        frozenset(int(i) for i in memo_ids),
        rates,
        frozenset(case_accounts) if case_accounts is not None else None,
    )
    issues: list[Issue] = []
    typology = draft.get("typology")
    if typology not in TYPOLOGIES:
        issues.append(Issue("bad_typology", stated=typology))
    models, parse_issues = _parse_claims(draft.get("claims"))
    issues += parse_issues
    ck.claims = {i: _Claim(m) for i, m in models.items()}
    # flows first (patterns rest on them), judgements last (they rest on everything else)
    order = sorted(
        ck.claims.values(), key=lambda c: (c.kind != "flow", c.kind == "judgement", c.id)
    )
    n_judgements = 0
    for c in order:
        if c.kind == "judgement":
            ck.judgement(c, n_judgements)
            n_judgements += 1
        else:
            {
                "flow": ck.flow,
                "pattern": ck.pattern,
                "duty": ck.duty,
                "entity": ck.entity,
                "triage": ck.triage_claim,
                "reference": ck.reference,
            }[c.kind](c)
    if not ck.claims:
        issues.append(Issue("no_claims"))
    if not any(c.kind == "flow" for c in ck.claims.values()):
        issues.append(Issue("no_citations"))

    # duties: claimed obligations set-equal to the duties found; needs_human items claimed
    if duties and duties.get("duties_checked"):
        claimed = {
            r
            for c in ck.claims.values()
            if c.kind == "duty" and c.model.status == "obligation"
            for r in c.model.rule_ids
        }
        for r in sorted(D.alert_duty_ids(duties) - claimed):  # case-set ones are summarised
            issues.append(Issue("duty_omitted", stated=f"rule:{r}"))
        if duties.get("needs_human_count") and not any(
            c.kind == "duty" and c.model.status == "needs_human" for c in ck.claims.values()
        ):
            kinds = sorted({str(n.get("kind")) for n in duties.get("needs_human") or []})
            issues.append(Issue("needs_human_omitted", stated=", ".join(kinds)))
    if (
        typology in TYPOLOGIES
        and typology not in shapes.NO_SHAPE
        and not any(
            c.kind == "pattern" and c.model.typology == typology for c in ck.claims.values()
        )
    ):
        issues.append(Issue("typology_without_pattern_claim", stated=typology))

    sentence_issues = _sentence_issues(draft.get("sentences"), ck, duties)
    for c in ck.claims.values():
        issues += c.issues
    issues += sentence_issues

    # code's per-claim records (with sentence issues attributed to the sentence's first claim)
    by_claim: dict[int, list[str]] = {}
    for i in issues:
        if i.claim_id is not None:
            by_claim.setdefault(i.claim_id, []).append(i.kind)
    checked: list[dict[str, Any]] = []
    verifier: list[dict[str, Any]] = []
    tx_fields: dict[int, set[str]] = {}
    for cid in sorted(ck.claims):
        c = ck.claims[cid]
        kinds = by_claim.get(cid, [])
        status = (
            "fail" if kinds else {"triage": "context", "judgement": "opinion"}.get(c.kind, "pass")
        )
        tx = [int(r.get("tx_id")) for r in c.records if r.get("tx_id") is not None]
        checked.append(
            H.CheckedClaim(
                id=cid,
                kind=c.kind,
                status=status,
                issues=kinds,
                taint=sorted(c.taint),
                tx_ids=tx,
                input_sha256=(duties or {}).get("input_sha256") if c.kind == "duty" else None,
                flag={"triage": "model_output", "judgement": "analyst_opinion"}.get(c.kind),
            ).model_dump()
        )
        if (v := verifier_claim_view(c.model)) is not None:
            verifier.append(v)
        if c.kind in ("flow", "pattern") and not kinds:
            for t in tx:
                tx_fields.setdefault(t, set()).update(
                    _FLOW_FIELDS if c.kind == "flow" else _PATTERN_FIELDS
                )
    cited = list(
        dict.fromkeys(i for c in checked if c["kind"] in ("flow", "pattern") for i in c["tx_ids"])
    )
    claimed_tx = list(
        dict.fromkeys(
            i for c in ck.claims.values() if c.kind in ("flow", "pattern") for i in c.model.tx_ids
        )
    )
    return CheckResult(
        ok=not issues,
        issues=issues,
        narrative_ids=claimed_tx,
        cited_ids=claimed_tx or cited,
        n_fields_checked=sum(len(v) for v in tx_fields.values()),
        checked_fields={t: sorted(v) for t, v in tx_fields.items()},
        verified_entries=[],
        mode="claims",
        claims=checked,
        verifier_claims=verifier,
        narrative=H.render_narrative(draft),
    )


def _sentence_issues(raw: Any, ck: _ClaimChecker, duties: Mapping[str, Any] | None) -> list[Issue]:
    from pydantic import ValidationError

    issues: list[Issue] = []
    sentences = raw if isinstance(raw, list) else []
    if not sentences:
        issues.append(Issue("no_sentences"))
    for n, s in enumerate(sentences, 1):
        try:
            m = H.NarrativeSentence.model_validate(s)
        except ValidationError:
            ids = s.get("claim_ids") if isinstance(s, Mapping) else None
            uncited = isinstance(s, Mapping) and not ids
            kind = "uncited_sentence" if uncited else "malformed_sentence"
            issues.append(Issue(kind, stated=n))
            continue
        text = m.text
        ids = list(dict.fromkeys(m.claim_ids))
        first = ids[0]
        for i in ids:
            if i not in ck.claims:
                issues.append(Issue("unknown_claim", stated=i, claim_id=first))
        cited = [ck.claims[i] for i in ids if i in ck.claims]
        kinds = {c.kind for c in cited}
        evidence = kinds & H.EVIDENCE_KINDS
        bad = (
            _INLINE_CITE_RE.search(text)
            or CLAIM_CITE_RE.search(text)
            or RULE_RE.search(text)
            or REF_RE.search(text)
            or LOOSE_CITE_RE.search(text)
        )
        if bad:
            issues.append(Issue("citation_in_text", stated=bad.group(0), claim_id=first))
        if "triage" in kinds and evidence:
            tid = next(c.id for c in cited if c.kind == "triage")
            issues.append(Issue("triage_as_evidence", stated=tid, claim_id=tid))
        mo = MODEL_OUTPUT_RE.search(text) or MODEL_CITE_RE.search(text)
        if mo and (evidence or "triage" not in kinds):
            issues.append(Issue("model_output_as_evidence", stated=mo.group(0), claim_id=first))
        no_duty = NO_DUTY_RE.search(text)
        duty_cl = [c.model for c in cited if c.kind == "duty"]
        if no_duty:
            if (bad := _no_duty_issue(text, no_duty.group(0), duties, first)) is not None:
                issues.append(bad)
            elif not any(d.status == "none" for d in duty_cl):
                issues.append(
                    Issue("duty_sentence_without_claim", stated=no_duty.group(0), claim_id=first)
                )
        elif (rep := REPORTABLE_RE.search(text)) and not any(
            d.status == "obligation" for d in duty_cl
        ):
            issues.append(Issue("duty_sentence_without_claim", stated=rep.group(0), claim_id=first))
        elif (cnt := _positive_duty_count(text)) and not duty_cl:
            # a count of duties (the case-set summary too) rests on a duty claim of any status;
            # the count itself is checked by count_issues
            issues.append(
                Issue("duty_sentence_without_claim", stated=cnt.group(0).strip(), claim_id=first)
            )
        issues += count_issues(text, duties, first)
        recs: dict[int, Mapping[str, Any]] = {}
        amounts: list[float] = []
        accounts: list[str] = []
        for c in cited:
            if c.kind in ("flow", "pattern", "entity"):
                for r in c.records:
                    recs.setdefault(int(r.get("tx_id")), r)
            if c.kind == "flow":
                accounts += [c.model.from_account, c.model.to_account]
                if c.total is not None:
                    amounts.append(c.total)
            if c.kind == "entity":
                accounts += list(c.model.accounts)
        if recs or accounts:
            issues += _fact_issues(
                text,
                list(recs.values()),
                tx_id=next(iter(recs), None),
                claim_id=first,
                extra_amounts=amounts,
                extra_accounts=accounts,
            )
    return issues


def _part(check: CheckResult | Mapping[str, Any], name: str) -> list[dict[str, Any]]:
    """``check.<name>`` of a CheckResult or of its ``to_dict()`` (handoff files, report)."""
    v = getattr(check, name) if isinstance(check, CheckResult) else check.get(name)
    return list(v or [])


def claim_verdicts(
    check: CheckResult | Mapping[str, Any], ver: Mapping[str, Any]
) -> dict[int, tuple[str, str]]:
    """The verifier's verdict per claim it was shown: (verdict, reason). The first verdict per id
    counts; a missing or malformed one is ``cannot_tell`` (``no_verdict`` / ``bad_verdict``)."""
    sent = [int(c["id"]) for c in _part(check, "verifier_claims")]
    got: dict[int, tuple[str, str]] = {}
    for v in ver.get("verdicts") or []:
        if not isinstance(v, Mapping):
            continue
        cid = v.get("claim_id")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid not in sent or cid in got:
            continue
        verdict, reason = v.get("verdict"), v.get("reason")
        if verdict in H.VERDICTS and reason in H.VERDICT_REASONS:
            got[cid] = (str(verdict), str(reason))
        else:
            got[cid] = ("cannot_tell", "bad_verdict")
    return {cid: got.get(cid, ("cannot_tell", "no_verdict")) for cid in sent}


def verdict_issues(
    check: CheckResult | Mapping[str, Any], ver: Mapping[str, Any]
) -> list[tuple[str, str]]:
    """(kind, text) open issues from per-claim verdicts: every ``unsupported`` claim, and
    ``cannot_tell`` on a pattern claim (docs/claims.md)."""
    kinds = {int(c["id"]): c["kind"] for c in _part(check, "claims")}
    out: list[tuple[str, str]] = []
    for cid, (verdict, reason) in claim_verdicts(check, ver).items():
        kind = kinds.get(cid, "?")
        if verdict == "unsupported":
            out.append(
                (
                    "claim_unsupported",
                    f"verifier: claim [c:{cid}] ({kind}) is unsupported ({reason})",
                )
            )
        elif verdict == "cannot_tell" and kind == "pattern":
            out.append(
                (
                    "pattern_cannot_tell",
                    f"verifier: cannot tell whether pattern claim [c:{cid}] holds ({reason})",
                )
            )
    return out


def claims_with_verdicts(
    check: CheckResult | Mapping[str, Any], ver: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    """The checked claims with the verifier's verdict merged in (report.json ``claims``)."""
    verdicts = claim_verdicts(check, ver) if ver and ver.get("ok") else {}
    out = []
    for c in _part(check, "claims"):
        v = verdicts.get(int(c["id"]))
        out.append({**c, "verdict": v[0] if v else None, "verdict_reason": v[1] if v else None})
    return out
