"""The `mailo-events/1` contract (docs/workspace-app.md): types, allow-lists and the cleaner.

Every event a runner emits goes through :func:`clean_payload` before the service stamps the
envelope and fans it out, so the stream holds only allow-listed fields, no label keys, no raw
alert id (the HI-Small ``edge_id``) and only the two draft recommendations.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

SCHEMA = "mailo-events/1"

# Emitted by the service itself; a runner that sends one of these has it refused.
SERVICE_TYPES = frozenset(
    {
        "run_queued",
        "run_started",
        "run_finished",
        "run_error",
        "review_requested",  # via RunContext.wait_for_review
        "review_recorded",
    }
)
TERMINAL_TYPES = frozenset({"run_finished", "run_error"})

STEPS = (
    "open_case",
    "triage",
    "investigate",
    "obligations",
    "draft",
    "check",
    "verify",
    "revise",
    "vendor_screen",
    "failsafe",
    "recommend",
    "human_review",
    "finalize",
)

FORBIDDEN_KEYS = frozenset(
    {
        "is_laundering",
        "laundering",
        "label",
        "labels",
        "ground_truth",
        "true_typology",
        "typology_true",
        "true_label",
        "edge_id",
        "alert_id",
        "from_id",
        "to_id",
        "pattern_id",
    }
)
RECOMMENDATIONS = ("escalate_for_review", "low_priority_for_review")
REC_ALIASES = {
    "escalate": "escalate_for_review",
    "escalate_for_review": "escalate_for_review",
    "low_priority": "low_priority_for_review",
    "low-priority": "low_priority_for_review",
    "low_priority_for_review": "low_priority_for_review",
}
REVIEW_DECISIONS = ("accept", "escalate", "low_priority", "skip")
ARG_KEYS = (
    "account",
    "counterparty",
    "direction",
    "tx_id",
    "limit",
    "before_tx_id",
    "evidence_id",
    "case_id",
)
RECORD_KEYS = (
    "tx_id",
    "timestamp",
    "from_account",
    "to_account",
    "amount_paid",
    "payment_currency",
    "amount_received",
    "receiving_currency",
    "payment_format",
)
TOKEN_KEYS = ("tools", "read_only", "expires_at", "hop_signed", "n_accounts")
ALERT_KEYS = (
    "tx_id",
    "timestamp",
    "from_account",
    "to_account",
    "amount",
    "currency",
    "payment_format",
)
TRIAGE_KEYS = (
    "detector_score",
    "reranker_score",
    "percentile",
    "rank",
    "of",
    "detector_model",
    "reranker_model",
    "calibrated_probability",
    "reasons",
)
TYPOLOGY_KEYS = ("name", "confidence", "named_by", "verifier_name", "verifier_agrees", "views")
ISSUE_KEYS = ("id", "severity", "raised_by", "text")
CHECK_KEYS = ("tx_id", "status", "fields_checked", "mismatches")
VERIFIER_KEYS = ("checked_by", "n_pass", "n_fail", "n_unchecked")

# Top-level payload fields per event type (the envelope is added separately).
FIELDS: dict[str, tuple[str, ...]] = {
    "run_queued": ("position", "alert_tx"),
    "run_started": ("alert_tx", "review", "runner", "replay_of"),
    "case_opened": ("case_id", "case"),
    "step_started": ("step", "visit", "attempt", "epoch"),
    "step_finished": ("step", "visit", "attempt", "status", "commit"),
    "agent_started": ("agent_id", "role", "parent", "chain", "purpose", "token"),
    "agent_finished": ("agent_id", "chain", "status"),
    "tool_call": (
        "agent_id",
        "tool",
        "decision",
        "rule",
        "policy_reasons",
        "denial",
        "chain",
        "args",
        "returned_tx_ids",
        "returned_accounts",
        "records",
        "truncated",
        "audit_seq",
        "is_error",
        "duration_ms",
    ),
    "report_updated": (
        "narrative_md",
        "citations",
        "typology",
        "recommendation",
        "open_issues",
        "checks",
        "verifier",
    ),
    "review_requested": (
        "recommendation",
        "recommendation_source",
        "n_open_issues",
        "review_mode",
        "options",
    ),
    "review_recorded": ("decision", "approver", "signed"),
    "run_finished": ("status", "recommendation", "case_file"),
    "run_error": ("message", "step"),
}
REQUIRED: dict[str, tuple[str, ...]] = {
    "run_started": ("alert_tx", "review", "runner"),
    "case_opened": ("case_id",),
    "step_started": ("step",),
    "step_finished": ("step",),
    "agent_started": ("agent_id",),
    "agent_finished": ("agent_id",),
    "tool_call": ("agent_id", "tool", "decision"),
    "review_requested": ("recommendation",),
    "review_recorded": ("decision",),
    "run_finished": ("status",),
    "run_error": ("message",),
}
EVENT_TYPES = frozenset(FIELDS)
MAX_TEXT = 20_000  # narrative cap
MAX_MESSAGE = 300
_PATH_RE = re.compile(r"(/[\w.@~-]+){2,}")


class EventError(ValueError):
    """A runner event that cannot be published (unknown type, missing required field)."""


def safe_recommendation(raw: Any) -> str:
    if not raw:
        return "escalate_for_review"
    return REC_ALIASES.get(str(raw).strip().lower(), "escalate_for_review")


def _pick(d: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(d, Mapping):
        return {}
    return {k: d[k] for k in keys if k in d}


def strip_forbidden(obj: Any) -> Any:
    """Drop label / label-leaking keys at any depth."""
    if isinstance(obj, Mapping):
        return {
            str(k): strip_forbidden(v)
            for k, v in obj.items()
            if str(k).lower() not in FORBIDDEN_KEYS
        }
    if isinstance(obj, list | tuple):
        return [strip_forbidden(v) for v in obj]
    return obj


def mask_alert_id(obj: Any, alert_id: int | None) -> Any:
    """Mask the run's internal alert id (an ``edge_id``) inside every string."""
    if alert_id is None:
        return obj
    pat = re.compile(rf"(?<![\d:]){int(alert_id)}(?!\d)")

    def walk(o: Any) -> Any:
        if isinstance(o, Mapping):
            return {walk(str(k)): walk(v) for k, v in o.items()}
        if isinstance(o, list | tuple):
            return [walk(v) for v in o]
        if isinstance(o, str):
            return pat.sub("[id]", o)
        return o

    return walk(obj)


def _list(v: Any) -> list:
    return list(v) if isinstance(v, list | tuple) else []


def _short(text: Any, n: int) -> str:
    s = str(text or "")
    s = _PATH_RE.sub("<path>", s)
    return s if len(s) <= n else s[: n - 1] + "…"


def _clean_fields(etype: str, p: dict[str, Any]) -> dict[str, Any]:
    if "token" in p:
        p["token"] = _pick(p["token"], TOKEN_KEYS)
    if "args" in p:
        p["args"] = {
            k: v
            for k, v in _pick(p["args"], ARG_KEYS).items()
            if v is None or isinstance(v, int | float | str)
        }
    if "records" in p:
        p["records"] = [_pick(r, RECORD_KEYS) for r in _list(p["records"])]
    if "denial" in p:
        p["denial"] = [_pick(d, ("rule", "reason")) for d in _list(p["denial"])] or None
    if "case" in p:
        c = p["case"] if isinstance(p["case"], Mapping) else {}
        case: dict[str, Any] = {}
        if "alert" in c:
            case["alert"] = _pick(c["alert"], ALERT_KEYS)
        if "accounts" in c:
            case["accounts"] = [str(a) for a in _list(c["accounts"])]
        if "triage" in c:
            case["triage"] = _pick(c["triage"], TRIAGE_KEYS)
        p["case"] = case
    if "typology" in p:
        p["typology"] = _pick(p["typology"], TYPOLOGY_KEYS)
    if "open_issues" in p:
        p["open_issues"] = [
            _pick(i, ISSUE_KEYS) if isinstance(i, Mapping) else {"text": str(i)}
            for i in _list(p["open_issues"])
        ]
    if "checks" in p:
        p["checks"] = [_pick(c, CHECK_KEYS) for c in _list(p["checks"])]
    if "verifier" in p:
        p["verifier"] = _pick(p["verifier"], VERIFIER_KEYS)
    if "recommendation" in p:
        p["recommendation"] = safe_recommendation(p["recommendation"])
    if "narrative_md" in p:
        p["narrative_md"] = str(p["narrative_md"] or "")[:MAX_TEXT]
    if "options" in p:
        p["options"] = [o for o in _list(p["options"]) if o in REVIEW_DECISIONS]
    if etype == "review_recorded" and p.get("decision") not in REVIEW_DECISIONS:
        raise EventError(f"review decision must be one of {REVIEW_DECISIONS}")
    if etype == "tool_call":
        if p.get("decision") not in ("allow", "deny"):
            raise EventError("tool_call decision must be 'allow' or 'deny'")
        if p["decision"] == "deny" and not p.get("rule"):
            reasons = _list(p.get("policy_reasons")) or [
                d.get("rule") for d in (p.get("denial") or []) if d.get("rule")
            ]
            p["rule"] = reasons[0] if reasons else "default-deny"
        if p["decision"] == "allow":
            p["rule"] = None
    if etype == "run_error":
        p["message"] = _short(p.get("message"), MAX_MESSAGE)
    return p


def clean_payload(
    payload: Mapping[str, Any], *, alert_id: int | None = None, from_runner: bool = True
) -> dict[str, Any]:
    """Return the publishable payload (``type`` + allow-listed fields), or raise EventError."""
    if not isinstance(payload, Mapping):
        raise EventError("an event must be a dict")
    etype = payload.get("type")
    if etype not in EVENT_TYPES:
        raise EventError(f"unknown event type {etype!r}")
    if from_runner and etype in SERVICE_TYPES:
        raise EventError(f"{etype} is emitted by the service, not the runner")
    p = strip_forbidden(_pick(payload, FIELDS[etype]))
    missing = [k for k in REQUIRED.get(etype, ()) if p.get(k) in (None, "")]
    if missing:
        raise EventError(f"{etype} is missing {missing}")
    p = _clean_fields(etype, p)
    p = mask_alert_id(p, alert_id)
    return {"type": etype, **p}


def find_forbidden(obj: Any, path: str = "$") -> list[str]:
    """Paths of forbidden keys anywhere in ``obj`` (used by tests and the bundle check)."""
    out: list[str] = []
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if str(k).lower() in FORBIDDEN_KEYS:
                out.append(f"{path}.{k}")
            out.extend(find_forbidden(v, f"{path}.{k}"))
    elif isinstance(obj, list | tuple):
        for i, v in enumerate(obj):
            out.extend(find_forbidden(v, f"{path}[{i}]"))
    return out


# ---- converters ---------------------------------------------------------------------------------


def from_audit_record(
    rec: Mapping[str, Any], policies: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Map one hash-chained audit record (core/audit.py, workflow graph_step) to runner events.

    ``graph_step`` -> ``step_started``; ``delegation`` -> ``agent_started``; ``tool_call`` ->
    ``tool_call`` (no args: the audit log stores digests only). Unknown kinds give nothing.
    """
    kind = rec.get("type")
    if kind == "graph_step":
        return [
            {
                "type": "step_started",
                "step": rec.get("node"),
                "visit": rec.get("visit"),
                "attempt": rec.get("attempt"),
                "epoch": rec.get("epoch"),
            }
        ]
    if kind == "delegation":
        chain = _list(rec.get("chain"))
        if len(chain) == 2 and chain[0] == chain[1]:
            chain = chain[:1]
        to = rec.get("to") or (chain[-1] if chain else None)
        return [
            {
                "type": "agent_started",
                "agent_id": to,
                "role": to,
                "parent": rec.get("from") if rec.get("from") != to else None,
                "chain": chain,
                "purpose": rec.get("purpose"),
                "token": {
                    "tools": _list(rec.get("tools")),
                    "read_only": rec.get("read_only"),
                    "expires_at": rec.get("expires_at"),
                },
            }
        ]
    if kind == "tool_call":
        chain = _list(rec.get("chain"))
        if len(chain) == 2 and chain[0] == chain[1]:
            chain = chain[:1]
        decision = "deny" if rec.get("decision") == "deny" else "allow"
        reasons = [str(r) for r in _list(rec.get("policy_reasons"))]
        pol = policies or {}
        return [
            {
                "type": "tool_call",
                "agent_id": rec.get("agent_id") or (chain[-1] if chain else "unknown"),
                "tool": rec.get("tool") or "unknown",
                "decision": decision,
                "policy_reasons": reasons,
                "denial": [{"rule": r, "reason": pol.get(r, "")} for r in reasons]
                if decision == "deny"
                else None,
                "chain": chain,
                "audit_seq": rec.get("seq"),
            }
        ]
    return []
