"""The five investigation agents: roles, tools, output schemas, prompts and task messages.

Every agent is one Claude Agent SDK query with its own gateway (see orchestrator.py). This module
holds only the static parts: which tools a role gets, which tool servers its gateway fronts, its
turn budget, its structured-output schema and the text it is given.

Design borrowed from ELMI (Fu, "ELMI: Evidence-Ledger Multi-agent Investigation for AML",
Preprints.org 202610.1948, Oct 2026; notes in docs/archive/elmi-notes.md): the four read-only
transaction tools, an evidence ledger that drafts may cite from, a deterministic field checker
(assistant/checker.py) and an independent verifier that never sees the writer's reasoning or any
label.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aml_triage.agent.prompt import TYPOLOGIES
from aml_triage.features import CURRENCIES, PAYMENT_FORMATS

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"

CASE_LEAD = "case_lead"
TRANSACTION_ANALYST = "transaction_analyst"
PATTERN_SPECIALIST = "pattern_specialist"
REPORT_WRITER = "report_writer"
VERIFIER = "verifier"

TX_TOOLS = ("account_summary", "list_transactions", "counterparties", "get_transaction")
EVIDENCE_READ_TOOLS = ("list_evidence", "get_evidence")
# Phase 3 memory (agent/memory_server.py, docs/core-memory.md). Cedar (policies/memory.cedar)
# narrows each call per layer; the token only says which memory tools a role may call at all.
MEMORY_READ_TOOLS = ("memory_search", "memory_get")
MEMORY_TOOLS = (*MEMORY_READ_TOOLS, "memory_write")
# FINTRAC reporting duties from the Lean AmlRules checker (agent/obligations_server.py,
# docs/obligations-tool.md). Read by the analyst, the case lead and the verifier (Cedar
# role-obligations-read); the orchestrator also runs it once per case as a mandatory step.
OBLIGATIONS_TOOL = "reporting_obligations"
# Code-derived analytics over the past-only, in-case view (agent/analytics_server.py,
# docs/analytics-tools.md). The pattern specialist gets the shape tools only.
ANALYTICS_TOOLS = (
    "case_timeline",
    "flow_summary",
    "counterparty_risk",
    "normalise_amounts",
    "structuring_scan",
    "entity_owner",
)
ANALYTICS_PATTERN_TOOLS = ("case_timeline", "flow_summary", "structuring_scan")
# Memory v2 (docs/memory-v2.md), served by the memory server; one fixed ToolGroup per tool.
FACTS_TOOL = "memory_facts"
GRAPH_READ_TOOLS = ("graph_neighbours", "graph_paths")
GRAPH_PROPOSE_TOOL = "graph_propose_edge"
GRAPH_CROSSCASE_TOOL = "graph_crosscase"
EPISODE_SEARCH_TOOL = "episode_search"
EPISODE_REFLECT_TOOL = "episode_reflect"
REFERENCE_TOOLS = ("reference_search", "reference_get")
MEMORY_V2_TOOLS = (
    FACTS_TOOL,
    *GRAPH_READ_TOOLS,
    GRAPH_PROPOSE_TOOL,
    GRAPH_CROSSCASE_TOOL,
    EPISODE_SEARCH_TOOL,
    EPISODE_REFLECT_TOOL,
    *REFERENCE_TOOLS,
)
# Case workspace (agent/workspace_server.py, docs/workspace.md): own scratch notes and paged
# handles of large tool results the gateway offloaded. ws_write is a working note (write_draft).
WORKSPACE_TOOLS = ("ws_read", "ws_write")
# Role skills (agent/skills_server.py, docs/skills.md): curated, read-only, per role.
SKILL_TOOLS = ("skill_list", "skill_get")
# Tools only the orchestrator calls, each through its own gateway and hop (no agent is offered
# them): the gate on a low-priority recommendation (policies/low-priority.cedar) and the outside
# screening vendor (docs/a2a.md). The root token carries them so a hop can be cut for each.
LOW_PRIORITY_TOOL = "recommend_low_priority"
VENDOR_TOOL = "vendor_screen"
ORCHESTRATOR_TOOLS = (LOW_PRIORITY_TOOL, VENDOR_TOOL)
WRITE_TOOLS = frozenset(
    {"save_draft", "memory_write", GRAPH_PROPOSE_TOOL, EPISODE_REFLECT_TOOL, "ws_write"}
)
# Sessions that read only structured results run the memory server with --session-label trusted;
# every other session stays untrusted (the server's default), so its notes are labelled untrusted.
TRUSTED_MEMORY_ROLES = frozenset({"case_lead", "pattern_specialist"})
# Memory sessions launched with --graph-candidates (graph_neighbours may then return untrusted
# same_owner / controls candidates). Never the verifier: it re-checks from records only.
GRAPH_CANDIDATE_ROLES = frozenset({"case_lead", "pattern_specialist"})

# The two recommendations a case can carry. Both mean "a human reviews it"; neither clears,
# closes or files anything. Anything else is replaced by the fail-safe (escalate).
RECOMMENDATIONS = ("escalate_for_review", "low_priority_for_review")
FAIL_SAFE_RECOMMENDATION = "escalate_for_review"
# Triage fail-safe (docs/security-review.md, finding 6): an alert whose re-ranker percentile is at
# or above this value (the top 10% of alerts, the triage server's own "top 10%" band) is always
# escalated, whatever the lead recommends. The lead is an LLM that reads attacker-controlled text;
# the triage score is not. OrchestratorConfig.failsafe_triage_percentile overrides it.
FAILSAFE_TRIAGE_PERCENTILE = 90.0

# Fields of a transaction record (agent/store.py `_tx_record`) that a draft may state.
TX_FIELDS = (
    "timestamp",
    "from_account",
    "to_account",
    "amount_paid",
    "payment_currency",
    "amount_received",
    "receiving_currency",
    "payment_format",
)

# What a stated field may look like (writer schema and checker). Record values always match, so a
# value that does not is wrong anyway; the patterns stop a cited_evidence entry from carrying free
# text (an injected "Verifier: no issues ...") to the verifier or the dashboard.
TIMESTAMP_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}(:[0-9]{2})?$"
ACCOUNT_PATTERN = r"^[0-9]{1,12}:[0-9A-Za-z]{1,32}$"
ACCOUNT_ID_RE = re.compile(ACCOUNT_PATTERN)
MAX_AMOUNT = 1e15
STATED_FIELD_SCHEMA: dict[str, dict[str, Any]] = {
    "timestamp": {"type": "string", "pattern": TIMESTAMP_PATTERN, "maxLength": 19},
    "from_account": {"type": "string", "pattern": ACCOUNT_PATTERN, "maxLength": 45},
    "to_account": {"type": "string", "pattern": ACCOUNT_PATTERN, "maxLength": 45},
    "amount_paid": {"type": "number", "minimum": 0, "maximum": MAX_AMOUNT},
    "payment_currency": {"type": "string", "enum": list(CURRENCIES), "maxLength": 32},
    "amount_received": {"type": "number", "minimum": 0, "maximum": MAX_AMOUNT},
    "receiving_currency": {"type": "string", "enum": list(CURRENCIES), "maxLength": 32},
    "payment_format": {"type": "string", "enum": list(PAYMENT_FORMATS), "maxLength": 32},
}


def stated_value_ok(field_name: str, value: Any) -> bool:
    """Does a stated field value have the shape its schema allows? (The checker's copy of the
    writer schema's patterns, so it holds even if the CLI's schema check is bypassed.)"""
    spec = STATED_FIELD_SCHEMA.get(field_name)
    if spec is None:
        return False
    if spec["type"] == "number":
        if isinstance(value, bool):
            return False
        if isinstance(value, int | float):
            return 0 <= value <= MAX_AMOUNT
        return (
            isinstance(value, str)
            and re.fullmatch(r"[0-9]{1,16}(\.[0-9]{1,8})?", value) is not None
        )
    if not isinstance(value, str) or len(value) > spec["maxLength"]:
        return False
    if "enum" in spec:
        return value in spec["enum"]
    return re.fullmatch(spec["pattern"][1:-1], value) is not None


# Alert fields an agent may see. A whitelist, so a label column added to the alert dict later
# (is_laundering, typology, pattern id, ...) can never reach a prompt.
ALERT_FIELDS = ("tx_id", *TX_FIELDS)


@dataclass(frozen=True)
class RoleSpec:
    """Static facts about one role."""

    name: str
    tools: tuple[str, ...]  # gateway tools the role's token grants (minimal set)
    upstreams: tuple[str, ...]  # tool servers its gateway fronts (ToolServers.command names)
    max_turns: int
    prompt_file: str
    schema: dict[str, Any]
    delegable: bool = True  # may the case lead delegate to it directly?

    @property
    def read_only(self) -> bool:
        """Read-only token unless the role holds a write tool (save_draft, memory_write)."""
        return not (set(self.tools) & WRITE_TOOLS)

    @property
    def memory_session_label(self) -> str:
        return "trusted" if self.name in TRUSTED_MEMORY_ROLES else "untrusted"

    @property
    def allowed_tools(self) -> list[str]:
        """SDK tool names (``mcp__aml__<tool>``) pre-approved for this role."""
        return [f"mcp__{GATEWAY_SERVER}__{t}" for t in self.tools]


GATEWAY_SERVER = "aml"  # the MCP server name of every agent's gateway
LEAD_SERVER = "lead"  # in-process SDK server holding the lead's delegate tool
DELEGATE_TOOL = f"mcp__{LEAD_SERVER}__delegate"

_typology = {"type": "string", "enum": list(TYPOLOGIES)}
_tx_ids = {"type": "array", "items": {"type": "integer"}, "maxItems": 120}

LEAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "recommendation": {"type": "string", "enum": list(RECOMMENDATIONS)},
        "typology": _typology,
        "summary": {"type": "string", "maxLength": 1200},
        "key_tx_ids": _tx_ids,
        "draft_saved": {"type": "boolean"},
    },
    "required": ["recommendation", "typology", "summary", "key_tx_ids", "draft_saved"],
    "additionalProperties": False,
}

ANALYST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "accounts": {
            "type": "array",
            "maxItems": 30,
            "items": {
                "type": "object",
                "properties": {
                    "account": {"type": "string"},
                    "role": {
                        "type": "string",
                        "enum": ["originator", "beneficiary", "intermediary", "counterparty"],
                    },
                    "note": {"type": "string", "maxLength": 600},
                },
                "required": ["account", "role", "note"],
                "additionalProperties": False,
            },
        },
        "flows": {
            "type": "array",
            "maxItems": 30,
            "items": {
                "type": "object",
                "properties": {
                    "from_account": {"type": "string"},
                    "to_account": {"type": "string"},
                    "n_tx": {"type": "integer"},
                    "total_amount": {"type": ["number", "null"]},
                    "currency": {"type": "string"},
                    "tx_ids": _tx_ids,
                },
                "required": ["from_account", "to_account", "n_tx", "tx_ids"],
                "additionalProperties": False,
            },
        },
        "candidate_typology": _typology,
        "cited_tx_ids": _tx_ids,
        "summary": {"type": "string", "maxLength": 2500},
        "gaps": {"type": "array", "items": {"type": "string", "maxLength": 300}, "maxItems": 10},
    },
    "required": ["accounts", "flows", "candidate_typology", "cited_tx_ids", "summary", "gaps"],
    "additionalProperties": False,
}

PATTERN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "typology": _typology,
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "supporting_tx_ids": _tx_ids,
        "reasoning": {"type": "string", "maxLength": 2000},
    },
    "required": ["typology", "confidence", "supporting_tx_ids", "reasoning"],
    "additionalProperties": False,
}

_stated_fields = {f: dict(STATED_FIELD_SCHEMA[f]) for f in TX_FIELDS}

WRITER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "typology": _typology,
        "narrative": {"type": "string", "maxLength": 4000},
        "cited_evidence": {
            "type": "array",
            "maxItems": 40,
            "items": {
                "type": "object",
                "properties": {"tx_id": {"type": "integer", "minimum": 0}, **_stated_fields},
                "required": ["tx_id"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["typology", "narrative", "cited_evidence"],
    "additionalProperties": False,
}

VERIFIER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "typology": _typology,
        "issues": {
            "type": "array",
            "maxItems": 20,
            "items": {
                "type": "object",
                "properties": {
                    "tx_id": {"type": ["integer", "null"]},
                    "problem": {"type": "string", "maxLength": 400},
                },
                "required": ["tx_id", "problem"],
                "additionalProperties": False,
            },
        },
        "checked_tx_ids": _tx_ids,
    },
    "required": ["typology", "issues", "checked_tx_ids"],
    "additionalProperties": False,
}

ROLES: dict[str, RoleSpec] = {
    CASE_LEAD: RoleSpec(
        CASE_LEAD,
        (
            "triage_score",
            *EVIDENCE_READ_TOOLS,
            "save_draft",
            *MEMORY_TOOLS,
            OBLIGATIONS_TOOL,
            FACTS_TOOL,
            *GRAPH_READ_TOOLS,
            GRAPH_CROSSCASE_TOOL,
            EPISODE_SEARCH_TOOL,
            *REFERENCE_TOOLS,
            *SKILL_TOOLS,
        ),  # fmt: skip
        ("triage", "evidence", "memory", "obligations", "skills"),
        max_turns=24,
        prompt_file="case_lead.md",
        schema=LEAD_SCHEMA,
        delegable=False,
    ),
    TRANSACTION_ANALYST: RoleSpec(
        TRANSACTION_ANALYST,
        (
            *TX_TOOLS,
            *MEMORY_TOOLS,
            OBLIGATIONS_TOOL,
            *ANALYTICS_TOOLS,
            FACTS_TOOL,
            *GRAPH_READ_TOOLS,
            GRAPH_PROPOSE_TOOL,
            *REFERENCE_TOOLS,
            *WORKSPACE_TOOLS,
            *SKILL_TOOLS,
        ),  # fmt: skip
        ("tx", "memory", "obligations", "analytics", "workspace", "skills"),
        max_turns=18,
        prompt_file="transaction_analyst.md",
        schema=ANALYST_SCHEMA,
    ),
    PATTERN_SPECIALIST: RoleSpec(
        PATTERN_SPECIALIST,
        (
            *EVIDENCE_READ_TOOLS,
            *MEMORY_TOOLS,
            *ANALYTICS_PATTERN_TOOLS,
            FACTS_TOOL,
            *GRAPH_READ_TOOLS,
            GRAPH_PROPOSE_TOOL,
            EPISODE_SEARCH_TOOL,
            *REFERENCE_TOOLS,
            *SKILL_TOOLS,
        ),  # fmt: skip
        ("evidence", "memory", "analytics", "skills"),
        max_turns=10,
        prompt_file="pattern_specialist.md",
        schema=PATTERN_SCHEMA,
    ),
    REPORT_WRITER: RoleSpec(
        REPORT_WRITER,
        # no memory_write: memory.cedar gives the writer no write permit, so a write grant would
        # only widen the token (and make it non-read-only) for nothing
        (*EVIDENCE_READ_TOOLS, *MEMORY_READ_TOOLS, FACTS_TOOL, *REFERENCE_TOOLS, *SKILL_TOOLS),
        ("evidence", "memory", "skills"),
        max_turns=10,
        prompt_file="report_writer.md",
        schema=WRITER_SCHEMA,
    ),
    VERIFIER: RoleSpec(
        VERIFIER,
        # memory: bank knowledge only; graph: code-built records only (no candidates); never
        # episodes, cross-case counts, triage output or memory_facts (ELMI independence)
        (
            *EVIDENCE_READ_TOOLS,
            *TX_TOOLS,
            *MEMORY_READ_TOOLS,
            OBLIGATIONS_TOOL,
            *ANALYTICS_TOOLS,
            *GRAPH_READ_TOOLS,
            *REFERENCE_TOOLS,
            "ws_read",  # pages of its own offloaded list_transactions results; writes nothing
            *SKILL_TOOLS,
        ),  # fmt: skip
        ("evidence", "tx", "memory", "obligations", "analytics", "workspace", "skills"),
        max_turns=14,
        prompt_file="verifier.md",
        schema=VERIFIER_SCHEMA,
        delegable=False,  # run by the orchestrator on every draft; the lead cannot skip it
    ),
}
DELEGABLE_ROLES = tuple(name for name, spec in ROLES.items() if spec.delegable)

# The case's full authority: everything any agent on the case may need. Only the orchestrator
# holds a token this wide; every agent gets a narrower hop.
CASE_TOOLS = tuple(sorted({t for spec in ROLES.values() for t in spec.tools}))


# Run 1 (2026-12-14): parallel tool calls in one turn failed with "Error executing tool": the tool
# servers share one DuckDB connection across MCP worker threads (ResourceInUseException). Until
# the servers serialise their queries, ask for one call per turn.
ONE_CALL_AT_A_TIME = (
    "Make one tool call at a time and wait for its result before the next; the record tools do "
    "not support parallel calls."
)


# Claims-first drafts (docs/claims.md): the writer and the verifier get their own prompt and
# schema (generated from handoffs.ClaimsDraft / ClaimVerifierOutput); every other role, and every
# role with claims off, is byte-identical to the legacy spec (prompt caching).
CLAIMS_PROMPTS = {REPORT_WRITER: "report_writer_claims.md", VERIFIER: "verifier_claims.md"}
_CLAIMS_SPECS: dict[str, RoleSpec] = {}


def role_spec(role: str, *, claims: bool = False) -> RoleSpec:
    """The role's spec; with ``claims`` the writer and verifier use the claims-first prompt and
    schema (same tools, upstreams and turn budget)."""
    spec = ROLES[role]
    if not claims or role not in CLAIMS_PROMPTS:
        return spec
    if role not in _CLAIMS_SPECS:
        from dataclasses import replace

        from aml_triage.assistant import handoffs as H  # handoffs imports this module

        _CLAIMS_SPECS[role] = replace(
            spec, prompt_file=CLAIMS_PROMPTS[role], schema=H.claims_output_schema(role)
        )
    return _CLAIMS_SPECS[role]


def system_prompt(role: str, appendix: str | None = None, *, claims: bool = False) -> str:
    """The role's system prompt plus the shared typology definitions. ``appendix`` is appended
    verbatim at the end (the injection benchmark's ``gateway_defence`` arm passes
    ``evals.injection.attacks.DEFENCE_PROMPT``; nothing else does). ``claims``: the claims-first
    prompt for the writer and the verifier."""
    spec = role_spec(role, claims=claims)
    body = (PROMPT_DIR / spec.prompt_file).read_text(encoding="utf-8").strip()
    typ = (PROMPT_DIR / "typologies.md").read_text(encoding="utf-8").strip()
    parts = [body, ONE_CALL_AT_A_TIME]
    if set(spec.tools) & set(MEMORY_TOOLS):
        mem_file = "memory_verifier.md" if role == VERIFIER else "memory.md"
        parts.append((PROMPT_DIR / mem_file).read_text(encoding="utf-8").strip())
    if set(spec.tools) & set(REFERENCE_TOOLS):  # shared, byte-identical in every role
        parts.append((PROMPT_DIR / "reference.md").read_text(encoding="utf-8").strip())
    if set(spec.tools) & set(SKILL_TOOLS):  # shared, byte-identical in every role
        parts.append((PROMPT_DIR / "skills.md").read_text(encoding="utf-8").strip())
    parts.append(typ)
    if appendix:
        parts.append(appendix.strip())
    return "\n\n".join(parts) + "\n"


def describe_alert(alert: Mapping[str, Any]) -> str:
    """The flagged transaction, whitelisted fields only (never labels or scores)."""
    shown = {k: alert[k] for k in ALERT_FIELDS if k in alert and alert[k] is not None}
    return "Flagged transaction (alert):\n" + json.dumps(shown, indent=1, default=str)


def _block(title: str, obj: Any) -> str:
    return f"{title}:\n{json.dumps(obj, indent=1, default=str)}"


def task_message(
    role: str,
    *,
    case_id: str,
    alert: Mapping[str, Any],
    task: str = "",
    context: Mapping[str, Any] | None = None,
) -> str:
    """The user message for one agent run.

    ``task`` is the case lead's instruction (free text the lead wrote). ``context`` holds
    structured inputs the orchestrator chooses per role (never another agent's free-text
    reasoning for the verifier).
    """
    parts = [f"Case {case_id}.", describe_alert(alert)]
    if task:
        parts.append(f"Task from the case lead:\n{task.strip()}")
    for title, obj in (context or {}).items():
        parts.append(_block(title, obj))
    if role == CASE_LEAD:
        parts.append(
            "Investigate this alert with your team, then save the case draft with save_draft "
            "and give your final structured answer."
        )
    else:
        parts.append("When you are done, give your final structured answer.")
    return "\n\n".join(parts)


# ---- what the case lead sees of a delegation (docs/security-review.md, finding 2) -------------
#
# Specialists read attacker-controlled text (payment memos, untrusted memory notes), and their
# free-text fields (the analyst's summary, notes and gaps, the specialist's reasoning, the
# writer's narrative, the verifier's problem texts) can carry it. The lead runs a *trusted* memory
# session and makes the recommendation, so it gets only typed, non-free-text fields: account ids
# that are in the case, enums, numbers, tx ids and counts. Everything else is dropped here, in
# Python, before the delegate tool returns. The full outputs still go to report.json and, for the
# writer, the checked draft goes to the report directly.

LEAD_VIEW_NOTE = (
    "Free text from specialists (summaries, notes, reasoning, the narrative, issue texts) is "
    "withheld from the case lead; the checked narrative goes into the case report."
)
_ACCOUNT_ROLES = ("originator", "beneficiary", "intermediary", "counterparty")


def _ids(values: Any, limit: int = 120) -> list[int]:
    out: list[int] = []
    for v in values if isinstance(values, list) else []:
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0 and v not in out:
            out.append(v)
    return out[:limit]


def _number(v: Any) -> float | None:
    if isinstance(v, int | float) and not isinstance(v, bool) and abs(v) <= MAX_AMOUNT:
        return float(v)
    return None


def _account(v: Any, case_accounts: frozenset[str]) -> str | None:
    return v if isinstance(v, str) and ACCOUNT_ID_RE.match(v) and v in case_accounts else None


def lead_view(role: str, output: Any, case_accounts: Iterable[str]) -> dict[str, Any]:
    """The non-free-text part of a specialist's structured output, for the case lead."""
    acc = frozenset(map(str, case_accounts))
    out = output if isinstance(output, Mapping) else {}
    typ = lambda v: v if v in TYPOLOGIES else None  # noqa: E731
    if role == TRANSACTION_ANALYST:
        accounts = []
        for a in out.get("accounts") or []:
            if not isinstance(a, Mapping):
                continue
            aid = _account(a.get("account"), acc)
            if aid is not None and a.get("role") in _ACCOUNT_ROLES:
                accounts.append({"account": aid, "role": a["role"]})
        flows = []
        for f in out.get("flows") or []:
            if not isinstance(f, Mapping):
                continue
            src, dst = _account(f.get("from_account"), acc), _account(f.get("to_account"), acc)
            n = f.get("n_tx")
            if src is None or dst is None or not isinstance(n, int) or isinstance(n, bool):
                continue
            cur = f.get("currency")
            flows.append(
                {
                    "from_account": src,
                    "to_account": dst,
                    "n_tx": n,
                    "total_amount": _number(f.get("total_amount")),
                    "currency": cur if cur in CURRENCIES else None,
                    "tx_ids": _ids(f.get("tx_ids")),
                }
            )
        return {
            "accounts": accounts[:30],
            "flows": flows[:30],
            "candidate_typology": typ(out.get("candidate_typology")),
            "cited_tx_ids": _ids(out.get("cited_tx_ids")),
            "n_gaps": len(out.get("gaps") or []) if isinstance(out.get("gaps"), list) else 0,
            "note": LEAD_VIEW_NOTE,
        }
    if role == PATTERN_SPECIALIST:
        conf = _number(out.get("confidence"))
        return {
            "typology": typ(out.get("typology")),
            "confidence": conf if conf is not None and 0 <= conf <= 1 else None,
            "supporting_tx_ids": _ids(out.get("supporting_tx_ids")),
            "note": LEAD_VIEW_NOTE,
        }
    raise ValueError(f"no lead view for role {role!r}")
