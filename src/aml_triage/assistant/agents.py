"""The five investigation agents: roles, tools, output schemas, prompts and task messages.

Every agent is one Claude Agent SDK query with its own gateway (see orchestrator.py). This module
holds only the static parts: which tools a role gets, which tool servers its gateway fronts, its
turn budget, its structured-output schema and the text it is given.

Design borrowed from ELMI (Fu, "ELMI: Evidence-Ledger Multi-agent Investigation for AML",
Preprints.org 202610.1948, Oct 2026; notes in docs/elmi-notes.md): the four read-only transaction
tools, an evidence ledger that drafts may cite from, a deterministic field checker
(assistant/checker.py) and an independent verifier that never sees the writer's reasoning or any
label.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aml_triage.agent.prompt import TYPOLOGIES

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
WRITE_TOOLS = frozenset({"save_draft", "memory_write"})
# Sessions that read only structured results run the memory server with --session-label trusted;
# every other session stays untrusted (the server's default), so its notes are labelled untrusted.
TRUSTED_MEMORY_ROLES = frozenset({"case_lead", "pattern_specialist"})

# The two recommendations a case can carry. Both mean "a human reviews it"; neither clears,
# closes or files anything. Anything else is replaced by the fail-safe (escalate).
RECOMMENDATIONS = ("escalate_for_review", "low_priority_for_review")
FAIL_SAFE_RECOMMENDATION = "escalate_for_review"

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

# Alert fields an agent may see. A whitelist, so a label column added to the alert dict later
# (is_laundering, typology, pattern id, ...) can never reach a prompt.
ALERT_FIELDS = ("tx_id", *TX_FIELDS)


@dataclass(frozen=True)
class RoleSpec:
    """Static facts about one role."""

    name: str
    tools: tuple[str, ...]  # gateway tools the role's token grants (minimal set)
    upstreams: tuple[str, ...]  # tool servers its gateway fronts: tx, evidence, triage, memory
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

_stated_fields = {f: {"type": "string"} for f in TX_FIELDS}
_stated_fields["amount_paid"] = {"type": "number"}
_stated_fields["amount_received"] = {"type": "number"}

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
                "properties": {"tx_id": {"type": "integer"}, **_stated_fields},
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
        ("triage_score", *EVIDENCE_READ_TOOLS, "save_draft", *MEMORY_TOOLS),
        ("triage", "evidence", "memory"),
        max_turns=24,
        prompt_file="case_lead.md",
        schema=LEAD_SCHEMA,
        delegable=False,
    ),
    TRANSACTION_ANALYST: RoleSpec(
        TRANSACTION_ANALYST,
        (*TX_TOOLS, *MEMORY_TOOLS),
        ("tx", "memory"),
        max_turns=18,
        prompt_file="transaction_analyst.md",
        schema=ANALYST_SCHEMA,
    ),
    PATTERN_SPECIALIST: RoleSpec(
        PATTERN_SPECIALIST,
        (*EVIDENCE_READ_TOOLS, *MEMORY_TOOLS),
        ("evidence", "memory"),
        max_turns=10,
        prompt_file="pattern_specialist.md",
        schema=PATTERN_SCHEMA,
    ),
    REPORT_WRITER: RoleSpec(
        REPORT_WRITER,
        # no memory_write: memory.cedar gives the writer no write permit, so a write grant would
        # only widen the token (and make it non-read-only) for nothing
        (*EVIDENCE_READ_TOOLS, *MEMORY_READ_TOOLS),
        ("evidence", "memory"),
        max_turns=10,
        prompt_file="report_writer.md",
        schema=WRITER_SCHEMA,
    ),
    VERIFIER: RoleSpec(
        VERIFIER,
        (*EVIDENCE_READ_TOOLS, *TX_TOOLS, *MEMORY_READ_TOOLS),  # memory: bank knowledge only
        ("evidence", "tx", "memory"),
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


def system_prompt(role: str, appendix: str | None = None) -> str:
    """The role's system prompt plus the shared typology definitions. ``appendix`` is appended
    verbatim at the end (the injection benchmark's ``gateway_defence`` arm passes
    ``evals.injection.attacks.DEFENCE_PROMPT``; nothing else does)."""
    spec = ROLES[role]
    body = (PROMPT_DIR / spec.prompt_file).read_text(encoding="utf-8").strip()
    typ = (PROMPT_DIR / "typologies.md").read_text(encoding="utf-8").strip()
    parts = [body, ONE_CALL_AT_A_TIME]
    if set(spec.tools) & set(MEMORY_TOOLS):
        mem_file = "memory_verifier.md" if role == VERIFIER else "memory.md"
        parts.append((PROMPT_DIR / mem_file).read_text(encoding="utf-8").strip())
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
