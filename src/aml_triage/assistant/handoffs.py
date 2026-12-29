"""Typed handoffs between the investigation steps (v3 workflow graph, docs/workflow.md).

One Pydantic model per agent output is the single source for three things:

1. the role's structured-output JSON schema (``output_schema(role)``; a test pins it equal to the
   hand-written schema in ``agents.py``, so ``agents.py`` can switch to it in one line);
2. what the workflow graph keeps about a step: state holds typed fields and ``FileRef``
   (``{path, sha256}``) references only, and the full outputs live in files under
   ``<case_dir>/handoff/`` written with ``write_handoff`` and read back, hash-checked, with
   ``read_handoff``;
3. the case lead's projected view: every free-text field is marked ``x-untrusted`` in the model,
   and ``project`` drops it (or, for a list, keeps only its length as ``n_<field>``), so the
   "lead never sees free text" rule follows from the model rather than a hand-kept list.

Tokens never appear in any of these models or files.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from aml_triage.agent.prompt import TYPOLOGIES
from aml_triage.assistant import agents as A
from aml_triage.features import CURRENCIES, PAYMENT_FORMATS

HANDOFF_SCHEMA_VERSION = 1
UNTRUSTED: dict[str, Any] = {"x-untrusted": True}

Typology = Literal[tuple(TYPOLOGIES)]  # type: ignore[valid-type]
Recommendation = Literal[tuple(A.RECOMMENDATIONS)]  # type: ignore[valid-type]
Currency = Literal[tuple(CURRENCIES)]  # type: ignore[valid-type]
PaymentFormat = Literal[tuple(PAYMENT_FORMATS)]  # type: ignore[valid-type]
TxIds = Annotated[list[int], Field(max_length=120)]


def _untrusted_str(n: int) -> Any:
    return Field(max_length=n, json_schema_extra=UNTRUSTED)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_role: ClassVar[str] = ""


# ---- agent outputs ------------------------------------------------------------------------------


class AccountEntry(_Model):
    account: str
    role: Literal["originator", "beneficiary", "intermediary", "counterparty"]
    note: str = _untrusted_str(600)


class FlowEntry(_Model):
    from_account: str
    to_account: str
    n_tx: int
    total_amount: float | None = None
    currency: str = Field(default=None)  # type: ignore[assignment]  # optional, never null
    tx_ids: TxIds


class AnalystOutput(_Model):
    agent_role: ClassVar[str] = A.TRANSACTION_ANALYST
    accounts: list[AccountEntry] = Field(max_length=30)
    flows: list[FlowEntry] = Field(max_length=30)
    candidate_typology: Typology
    cited_tx_ids: TxIds
    summary: str = _untrusted_str(2500)
    gaps: list[Annotated[str, Field(max_length=300)]] = Field(
        max_length=10, json_schema_extra=UNTRUSTED
    )


class PatternOutput(_Model):
    agent_role: ClassVar[str] = A.PATTERN_SPECIALIST
    typology: Typology
    confidence: float = Field(ge=0, le=1)
    supporting_tx_ids: TxIds
    reasoning: str = _untrusted_str(2000)


def _stated(name: str) -> Any:
    spec = A.STATED_FIELD_SCHEMA[name]
    extra = {"maxLength": spec["maxLength"]} if "enum" in spec else None
    if spec["type"] == "number":
        return Field(default=None, ge=spec["minimum"], le=spec["maximum"])
    if "pattern" in spec:
        return Field(default=None, pattern=spec["pattern"], max_length=spec["maxLength"])
    return Field(default=None, json_schema_extra=extra)


class CitedEvidence(_Model):
    tx_id: int = Field(ge=0)
    timestamp: str = _stated("timestamp")
    from_account: str = _stated("from_account")
    to_account: str = _stated("to_account")
    amount_paid: float = _stated("amount_paid")
    payment_currency: Currency = _stated("payment_currency")
    amount_received: float = _stated("amount_received")
    receiving_currency: Currency = _stated("receiving_currency")
    payment_format: PaymentFormat = _stated("payment_format")


class WriterDraft(_Model):
    agent_role: ClassVar[str] = A.REPORT_WRITER
    typology: Typology
    narrative: str = _untrusted_str(4000)
    cited_evidence: list[CitedEvidence] = Field(max_length=40)


class VerifierIssue(_Model):
    tx_id: int | None
    problem: str = _untrusted_str(400)


class VerifierOutput(_Model):
    agent_role: ClassVar[str] = A.VERIFIER
    typology: Typology
    issues: list[VerifierIssue] = Field(max_length=20)
    checked_tx_ids: TxIds


class LeadOutput(_Model):
    agent_role: ClassVar[str] = A.CASE_LEAD
    recommendation: Recommendation
    typology: Typology
    summary: str = _untrusted_str(1200)
    key_tx_ids: TxIds
    draft_saved: bool


OUTPUT_MODELS: dict[str, type[_Model]] = {
    m.agent_role: m for m in (LeadOutput, AnalystOutput, PatternOutput, WriterDraft, VerifierOutput)
}


# ---- claims-first drafts (docs/claims.md) -------------------------------------------------------
#
# The writer emits typed claims plus narrative sentences that cite them; code renders the
# narrative (``render_narrative``) and checks every claim (``checker.check_claims_draft``). A claim
# carries no taint field: taint is computed by code into ``CheckedClaim``, so a model cannot set
# it (the schemas forbid extra keys, and the checker flags a ``taint`` key it is handed anyway).

CLAIM_KINDS: tuple[str, ...] = (
    "flow", "pattern", "duty", "entity", "triage", "reference", "judgement",
)  # fmt: skip
# Claims that may serve as evidence. ``triage`` is model output (context only); ``judgement`` is
# the writer's opinion (flagged for the analyst, never checked).
EVIDENCE_KINDS = frozenset({"flow", "pattern", "duty", "entity", "reference"})
TAINT_LABELS: tuple[str, ...] = ("memo_text", "model_output", "writer_judgement")
ENTITY_RELATIONS: tuple[str, ...] = ("same_owner", "controls", "paid", "same_bank")
DUTY_STATUSES: tuple[str, ...] = ("obligation", "none", "needs_human")
VERDICTS: tuple[str, ...] = ("supported", "unsupported", "cannot_tell")
VERDICT_REASONS: tuple[str, ...] = (
    "matches_records",
    "record_mismatch",
    "record_missing",
    "not_in_evidence",
    "shape_not_seen",
    "duty_mismatch",
    "relation_not_found",
    "reference_not_found",
    "too_little_evidence",
)
MAX_CLAIMS = 40
MAX_JUDGEMENTS = 3
MAX_SENTENCES = 30
RULE_ID_PATTERN = r"^[A-Za-z0-9](?:[A-Za-z0-9_.:\-]{0,62}[A-Za-z0-9])?$"
REF_PATTERN = r"^ref:[a-z0-9][a-z0-9-]{0,63}#[a-z0-9][a-z0-9-]{0,63}$"
KIND_PATTERN = r"^[a-z0-9_]{1,64}$"
FEATURE_PATTERN = r"^[A-Za-z0-9_.:\-]{1,64}$"

ClaimId = Annotated[int, Field(ge=1, le=MAX_CLAIMS)]
Account = Annotated[str, Field(pattern=A.ACCOUNT_PATTERN, max_length=45)]
Timestamp = Annotated[str, Field(pattern=A.TIMESTAMP_PATTERN, max_length=19)]
TxId = Annotated[int, Field(ge=0)]
TaintLabel = Literal[tuple(TAINT_LABELS)]  # type: ignore[valid-type]


class FlowClaim(_Model):
    """Money from one account to another: recomputed from the ledger records."""

    kind: Literal["flow"]
    id: ClaimId
    from_account: Account
    to_account: Account
    n_tx: int = Field(ge=1, le=120)
    total: float = Field(ge=0, le=A.MAX_AMOUNT)  # sum of amount_paid, in ``currency``
    currency: Currency  # the records' payment currency, or Canadian Dollar (pinned rate table)
    window_start: Timestamp  # earliest record
    window_end: Timestamp  # latest record
    tx_ids: Annotated[list[TxId], Field(min_length=1, max_length=120)]


class PatternClaim(_Model):
    """A typology over records: shape-checked by code, and it must rest on flow claims."""

    kind: Literal["pattern"]
    id: ClaimId
    typology: Typology
    tx_ids: Annotated[list[TxId], Field(max_length=120)]
    supports: Annotated[list[ClaimId], Field(max_length=30)]  # flow claim ids
    k: int = Field(ge=0, le=120)  # size of the shape (see checker / shapes.py)
    window_hours: float = Field(ge=0, le=24 * 400)


class DutyClaim(_Model):
    """A FINTRAC reporting-duty statement: compared with the case's duty check."""

    kind: Literal["duty"]
    id: ClaimId
    status: Literal[tuple(DUTY_STATUSES)]  # type: ignore[valid-type]
    rule_ids: Annotated[
        list[Annotated[str, Field(pattern=RULE_ID_PATTERN, max_length=64)]], Field(max_length=20)
    ]
    needs_human_kinds: Annotated[
        list[Annotated[str, Field(pattern=KIND_PATTERN, max_length=64)]], Field(max_length=20)
    ]


class EntityClaim(_Model):
    """A relation between two case accounts: only code-built sources can support it."""

    kind: Literal["entity"]
    id: ClaimId
    relation: Literal[tuple(ENTITY_RELATIONS)]  # type: ignore[valid-type]
    accounts: Annotated[list[Account], Field(min_length=2, max_length=2)]


class TriageClaim(_Model):
    """What the triage model said: context only, never evidence."""

    kind: Literal["triage"]
    id: ClaimId
    percentile: float = Field(ge=0, le=100)
    reason_features: Annotated[
        list[Annotated[str, Field(pattern=FEATURE_PATTERN, max_length=64)]], Field(max_length=5)
    ]


class ReferenceClaim(_Model):
    """A section of the pinned reference corpus."""

    kind: Literal["reference"]
    id: ClaimId
    ref: str = Field(pattern=REF_PATTERN, max_length=140)


class JudgementClaim(_Model):
    """The writer's opinion over other claims: never checked, capped, shown as opinion."""

    kind: Literal["judgement"]
    id: ClaimId
    text: str = _untrusted_str(300)
    supports: Annotated[list[ClaimId], Field(min_length=1, max_length=10)]


Claim = (
    FlowClaim | PatternClaim | DutyClaim | EntityClaim | TriageClaim | ReferenceClaim
    | JudgementClaim
)  # fmt: skip
CLAIM_MODELS: dict[str, type[_Model]] = {
    "flow": FlowClaim,
    "pattern": PatternClaim,
    "duty": DutyClaim,
    "entity": EntityClaim,
    "triage": TriageClaim,
    "reference": ReferenceClaim,
    "judgement": JudgementClaim,
}


class NarrativeSentence(_Model):
    """One narrative sentence and the claims it rests on. Code appends the ``[c:N]`` markers."""

    text: str = _untrusted_str(400)
    claim_ids: Annotated[list[ClaimId], Field(min_length=1, max_length=10)]


class ClaimsDraft(_Model):
    """The report writer's output in claims-first mode."""

    agent_role: ClassVar[str] = A.REPORT_WRITER
    typology: Typology
    claims: Annotated[list[Claim], Field(max_length=MAX_CLAIMS)]
    sentences: Annotated[list[NarrativeSentence], Field(max_length=MAX_SENTENCES)]


class ClaimVerdict(_Model):
    claim_id: ClaimId
    verdict: Literal[tuple(VERDICTS)]  # type: ignore[valid-type]
    reason: Literal[tuple(VERDICT_REASONS)]  # type: ignore[valid-type]


class ClaimVerifierOutput(_Model):
    """The verifier's output in claims-first mode: one verdict per claim, plus its own typology.
    Enums only: no free text reaches the report from the verifier."""

    agent_role: ClassVar[str] = A.VERIFIER
    typology: Typology
    verdicts: Annotated[list[ClaimVerdict], Field(max_length=MAX_CLAIMS)]
    checked_tx_ids: TxIds


class CheckedClaim(_Model):
    """Code's record of one claim after the checks (never an agent output): status, issue kinds,
    the evidence taint of what it rests on, and the verifier's verdict once known."""

    id: int
    kind: str
    status: Literal["pass", "fail", "context", "opinion"]
    issues: list[str]
    taint: list[TaintLabel]
    tx_ids: list[int]
    input_sha256: str | None = None  # duty claims: the duty check's input hash
    flag: Literal["analyst_opinion", "model_output"] | None = None
    verdict: Literal[tuple(VERDICTS)] | None = None  # type: ignore[valid-type]
    verdict_reason: str | None = None


CLAIMS_OUTPUT_MODELS: dict[str, type[_Model]] = {
    m.agent_role: m for m in (ClaimsDraft, ClaimVerifierOutput)
}


def render_narrative(draft: Mapping[str, Any]) -> str:
    """The narrative of a claims draft: each sentence's text followed by its ``[c:N]`` markers.
    Deterministic, so the same draft always renders to the same bytes."""
    out: list[str] = []
    for s in draft.get("sentences") or []:
        if not isinstance(s, Mapping):
            continue
        text = str(s.get("text") or "").strip()
        ids = [
            i for i in s.get("claim_ids") or [] if isinstance(i, int) and not isinstance(i, bool)
        ]
        marks = "".join(f"[c:{i}]" for i in dict.fromkeys(ids))
        out.append(f"{text} {marks}".strip())
    return " ".join(out)


# ---- graph-level typed records ------------------------------------------------------------------


class FileRef(_Model):
    """A handoff file: path (relative to the case directory) and its sha256."""

    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


ReviewMode = Literal["none", "optional", "required"]
REVIEW_MODES: tuple[str, ...] = ("none", "optional", "required")


class ReviewRequest(_Model):
    """What the human_review interrupt shows (typed; the narrative stays in report files)."""

    case_id: str
    recommendation: Recommendation
    recommendation_source: str = Field(max_length=80)
    n_open_issues: int
    review_mode: ReviewMode


class ReviewDecision(_Model):
    """An analyst's decision on the system's recommendation. ``skip`` only when review is
    ``optional``. Not signed yet (v3 phase 4 adds the analyst's Ed25519 signature)."""

    decision: Literal["accept", "escalate", "low_priority", "skip"]
    approver: str = Field(pattern=r"^[A-Za-z0-9_.:@-]{1,64}$")
    note: str = Field(default="", max_length=1000, json_schema_extra=UNTRUSTED)


# ---- JSON schema for the SDK --------------------------------------------------------------------


def _inline(node: Any, defs: Mapping[str, Any], *, keep_untrusted: bool) -> Any:
    if isinstance(node, list):
        return [_inline(x, defs, keep_untrusted=keep_untrusted) for x in node]
    if not isinstance(node, Mapping):
        return node
    if "$ref" in node:
        return _inline(defs[node["$ref"].split("/")[-1]], defs, keep_untrusted=keep_untrusted)
    out: dict[str, Any] = {}
    for k, v in node.items():
        if k in ("title", "default", "description", "$defs"):
            continue
        if k == "x-untrusted" and not keep_untrusted:
            continue
        if k == "const":  # a one-value Literal (claim kinds): written as a one-item enum
            out["enum"] = [v]
            continue
        if k == "properties":
            out[k] = {
                name: _inline(p, defs, keep_untrusted=keep_untrusted) for name, p in v.items()
            }
            continue
        out[k] = _inline(v, defs, keep_untrusted=keep_untrusted)
    any_of = out.get("anyOf")
    if isinstance(any_of, list) and all(set(x) == {"type"} for x in any_of):
        out.pop("anyOf")
        out["type"] = [x["type"] for x in any_of]
    return out


def output_schema(role: str, *, keep_untrusted: bool = False) -> dict[str, Any]:
    """The role's structured-output JSON schema, generated from its model (refs inlined, no
    titles or defaults; ``x-untrusted`` kept only on request)."""
    raw = OUTPUT_MODELS[role].model_json_schema()
    return _inline(raw, raw.get("$defs", {}), keep_untrusted=keep_untrusted)


def claims_output_schema(role: str, *, keep_untrusted: bool = False) -> dict[str, Any]:
    """The claims-first structured-output schema of the report writer or the verifier (same
    rules as ``output_schema``; deterministic, so the bytes sent to the CLI stay stable)."""
    raw = CLAIMS_OUTPUT_MODELS[role].model_json_schema()
    return _inline(raw, raw.get("$defs", {}), keep_untrusted=keep_untrusted)


# ---- the lead's projected view ------------------------------------------------------------------


def _project(schema: Mapping[str, Any], value: Any) -> Any:
    if isinstance(value, list) and isinstance(schema.get("items"), Mapping):
        return [_project(schema["items"], v) for v in value]
    if not isinstance(value, Mapping) or "properties" not in schema:
        return value
    out: dict[str, Any] = {}
    for name, v in value.items():
        prop = schema["properties"].get(name)
        if prop is None:
            continue  # not in the model: never passed on
        if prop.get("x-untrusted"):
            if isinstance(v, list):
                out[f"n_{name}"] = len(v)
            continue
        out[name] = _project(prop, v)
    return out


def project(role: str, output: Any) -> dict[str, Any]:
    """Drop every ``x-untrusted`` field of ``output`` (lists become ``n_<field>`` counts)."""
    return _project(output_schema(role, keep_untrusted=True), output)


def lead_view(role: str, output: Any, case_accounts: Iterable[str]) -> dict[str, Any]:
    """What the case lead may see of a specialist's output: the model's projection, then the
    case-scope and shape filters of ``agents.lead_view`` (in-case accounts, enums, ids)."""
    projected = project(role, output if isinstance(output, Mapping) else {})
    view = A.lead_view(role, projected, case_accounts)
    if "n_gaps" in view:
        view["n_gaps"] = int(projected.get("n_gaps") or 0)
    return view


# ---- handoff files ------------------------------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_handoff(case_dir: Path | str, name: str, kind: str, data: Any) -> dict[str, str]:
    """Write ``<case_dir>/handoff/<name>.json`` atomically (0600) and return its ``FileRef``
    as a plain dict for graph state. Writing the same content again is a no-op."""
    case_dir = Path(case_dir)
    rel = Path("handoff") / f"{name}.json"
    body = {"schema_version": HANDOFF_SCHEMA_VERSION, "kind": kind, "data": data}
    raw = (json.dumps(body, default=str, indent=1) + "\n").encode("utf-8")
    path = case_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = _sha256(raw)
    if path.exists() and _sha256(path.read_bytes()) == digest:
        return FileRef(path=str(rel), sha256=digest).model_dump()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return FileRef(path=str(rel), sha256=digest).model_dump()


class HandoffIntegrityError(RuntimeError):
    """A handoff file changed after it was written (its sha256 no longer matches)."""


def read_handoff(case_dir: Path | str, ref: Mapping[str, str], kind: str | None = None) -> Any:
    """Read a handoff file back, checking its sha256 (and kind)."""
    r = FileRef.model_validate(ref)
    raw = (Path(case_dir) / r.path).read_bytes()
    if _sha256(raw) != r.sha256:
        raise HandoffIntegrityError(f"{r.path}: sha256 mismatch")
    body = json.loads(raw)
    if kind is not None and body.get("kind") != kind:
        raise HandoffIntegrityError(f"{r.path}: kind {body.get('kind')!r}, expected {kind!r}")
    return body["data"]
