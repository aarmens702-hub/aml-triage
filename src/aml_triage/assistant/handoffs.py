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
