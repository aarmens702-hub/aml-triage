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
ISSUE_KEYS = ("id", "severity", "raised_by", "text", "rounds")
# report_updated.obligations: the duty check's status and counts (the bundle's case.obligations
# shape, scripts/export_case.py); lists are capped, ids are rule cites and account aliases only.
OBLIGATION_KEYS = (
    "ran",
    "duties_checked",
    "status",
    "decision",
    "open_duties",
    "needs_human_count",
    "n_data_warnings",
    "n_alert_party_duties",
    "n_duties",
    "duties",
    "needs_human",
    "data_warnings",
    "not_evaluated",
)
DUTY_KEYS = (
    "duty",
    "cite",
    "party",
    "party_role",
    "alert_party",
    "covers_alert",
    "n_tx",
    "transaction_ids",
    "total_cad",
    "deadline",
)
NEEDS_HUMAN_KEYS = ("kind", "reason", "n_items", "n_tx", "covers_alert")
DATA_WARNING_KEYS = ("kind", "reason", "n_tx")
MAX_DUTIES = 40
# The orchestrator's one-call gateway hops (assistant/orchestrator.py): each makes one tool
# call and is done, so the audit-tail mapping closes it after that call.
ONE_CALL_HOPS = frozenset(
    {
        "case_lead:duty-check",
        "case_lead:low-priority",
        "case_lead:vendor-screen",
        "case_lead:triage-read",
    }
)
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
        "obligations",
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
    if "open_issues" in p:
        p["open_issues"] = dedupe_issues(p["open_issues"])
    if "obligations" in p:
        p["obligations"] = clean_obligations(p["obligations"])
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


def dedupe_issues(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Identical open-issue texts merged (the latest kept, rounds unioned), as in the bundle."""
    merged: dict[str, dict[str, Any]] = {}
    for i in issues:
        key = " ".join(str(i.get("text") or "").split()).lower()
        old = merged.pop(key, None)
        rounds = {r for r in _list(i.get("rounds")) if isinstance(r, int)}
        if old is not None:
            rounds |= set(old.get("rounds") or [])
        out = {**i}
        if rounds:
            out["rounds"] = sorted(rounds)
        merged[key] = out
    return list(merged.values())


def clean_obligations(o: Any) -> dict[str, Any] | None:
    """The allow-listed duty-check block of ``report_updated`` (None when not a dict)."""
    if not isinstance(o, Mapping):
        return None
    out = _pick(o, OBLIGATION_KEYS)
    if "duties" in out:
        out["duties"] = [_pick(d, DUTY_KEYS) for d in _list(out["duties"])[:MAX_DUTIES]]
        for d in out["duties"]:
            if "transaction_ids" in d:
                d["transaction_ids"] = [
                    t for t in _list(d["transaction_ids"])[:20] if isinstance(t, int)
                ]
    if "needs_human" in out:
        out["needs_human"] = [_pick(n, NEEDS_HUMAN_KEYS) for n in _list(out["needs_human"])]
    if "data_warnings" in out:
        out["data_warnings"] = [_pick(w, DATA_WARNING_KEYS) for w in _list(out["data_warnings"])]
    if "not_evaluated" in out:
        out["not_evaluated"] = [str(x)[:64] for x in _list(out["not_evaluated"])]
    for k in ("needs_human", "data_warnings"):
        for row in out.get(k) or []:
            if "reason" in row:
                row["reason"] = _short(row["reason"], 300)
    return out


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
    ``tool_call`` (no args: the audit log stores digests only), followed by ``agent_finished``
    for the orchestrator's one-call hops (``ONE_CALL_HOPS``: no later record would close them).
    Unknown kinds give nothing.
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
                "role": rec.get("role") or (re.split(r"[:/@#]", str(to), maxsplit=1)[0]),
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
        agent_id = rec.get("agent_id") or (chain[-1] if chain else "unknown")
        out = [
            {
                "type": "tool_call",
                "agent_id": agent_id,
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
        if agent_id in ONE_CALL_HOPS:  # its one call is its whole run: close it
            ok = decision == "allow"
            out.append(
                {
                    "type": "agent_finished",
                    "agent_id": agent_id,
                    "chain": chain,
                    "status": "OK" if ok else "ERROR",
                }
            )
        return out
    return []
