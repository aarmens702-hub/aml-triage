"""Cedar policy decisions for the MCP gateway (our rebuild of AgentCore Policy).

The gateway (``core/gateway.py``) asks this module one question per tool call: may this agent
run this tool with these arguments? The answer comes from Cedar (``cedarpy``, the Rust engine's
Python bindings) evaluating the policies in ``policies/*.cedar`` against
``policies/schema.cedarschema``, outside the model.

Entities built per request:

- ``Agent::"<agent_id>"`` with ``role`` (the token's signed role, ``""`` if none), ``case_id``,
  ``chain`` (agent ids) and ``read_only``;
- ``Tool::"<name>"`` with ``tags``, a child of one ``ToolGroup`` per group in its spec;
- ``Case::"<case_id>"`` with ``accounts`` (the case's account set) and the four case facts
  (``duties_checked``, ``open_duties``, ``needs_human``, ``triage_percentile``; ``CaseFacts``);
- ``Account::"<bank>:<account>"`` for every case account and every account the call names;
- for a workspace call (``ws_read`` / ``ws_write``), a second request whose resource is
  ``File::"<case_id>/<rel>"`` (``evaluate_file``; attributes from ``core.workspace``). Both the
  Tool request and the File request must allow.

The request context also carries ``session`` (``{tainted, sources}``), the gateway session's taint.
Both the case facts and the session are computed by the gateway (core/gateway.py), never by an
agent. When a caller passes neither, the session is untainted and the facts are "not checked"
(``CaseFacts.unchecked()``), which blocks ``recommend_low_priority``.

Cedar is default-deny and forbid beats permit. Two safety rules sit on top:

- every policy must carry a unique ``@id`` (that id is what ``Decision.reasons`` reports);
- any Cedar evaluation error denies the request, because Cedar skips a policy that errors and a
  skipped *forbid* would otherwise fail open.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import cedarpy

POLICY_DIR = Path(__file__).resolve().parents[3] / "policies"
SCHEMA_FILE = "schema.cedarschema"
DEFAULT_DENY = "default-deny"
EVALUATION_ERROR = "evaluation-error"
ACTIONS = (
    "read",
    "write_draft",
    "close_alert",
    "file_report",
    "send_external",
    "recommend_low_priority",
)
LOW_PRIORITY_ACTION = "recommend_low_priority"
# Triage percentile at or above which a case cannot be low priority (policies/low-priority.cedar,
# the same value as assistant.agents.FAILSAFE_TRIAGE_PERCENTILE).
LOW_PRIORITY_TRIAGE_BLOCK = 90
# Used for an unknown triage percentile: unknown is treated as top of the queue (fail closed).
UNKNOWN_TRIAGE_PERCENTILE = 100
CEDAR_LONG_MAX = 2**63 - 1


class PrincipalLike(Protocol):
    """What policy.py reads from ``identity.Principal``."""

    agent_id: str
    case_id: str
    accounts: Sequence[str] | None
    read_only: bool
    chain: Sequence[Any]
    role: str | None


@dataclass(frozen=True)
class ToolSpec:
    """Policy-relevant facts about one tool. MCP tool schemas carry none of these."""

    action: str
    groups: tuple[str, ...]
    tags: tuple[str, ...] = ()
    account_args: tuple[str, ...] = ()  # argument names whose values are '<bank>:<account>'
    # The result holds transaction / counterparty records: the gateway drops the ones that name
    # an account outside the case before the model sees them.
    filter_results: bool = False

    def resource(self, name: str) -> dict[str, Any]:
        return {"id": name, "groups": list(self.groups), "tags": list(self.tags)}


# The tool catalog: every registered non-memory tool (memory v1 and v2 tools are resolved per
# call by the gateway, core.memory). A tool missing from it gets no group, so no permit matches it
# and Cedar denies it.
TOOL_CATALOG: dict[str, ToolSpec] = {
    # transaction tool server (agent/server.py)
    "account_summary": ToolSpec("read", ("transaction",), account_args=("account",)),
    "list_transactions": ToolSpec(
        "read", ("transaction",), account_args=("account", "counterparty"), filter_results=True
    ),
    "counterparties": ToolSpec(
        "read", ("transaction",), account_args=("account",), filter_results=True
    ),
    "get_transaction": ToolSpec("read", ("transaction",), filter_results=True),
    # evidence server (agent/evidence_server.py)
    "list_evidence": ToolSpec("read", ("evidence",), filter_results=True),
    "get_evidence": ToolSpec("read", ("evidence",), filter_results=True),
    "save_draft": ToolSpec("write_draft", ("drafts",)),
    # triage server (agent/triage_server.py)
    "triage_score": ToolSpec("read", ("triage",)),
    # reporting-obligations server (agent/obligations_server.py): FINTRAC duties from the Lean
    # AmlRules checker. Every record in transactions[] is in-case already; the filter is a second
    # layer.
    "reporting_obligations": ToolSpec("read", ("obligations",), filter_results=True),
    # analytics server (agent/analytics_server.py): code-derived, read-only, case-scoped. Each
    # takes at most one account argument (a single string, so case-scope checks it as is).
    # "analytics_patterns" marks the three shape tools the pattern specialist may also read.
    "case_timeline": ToolSpec(
        "read", ("analytics", "analytics_patterns"), account_args=("account",)
    ),
    "flow_summary": ToolSpec("read", ("analytics", "analytics_patterns"), account_args=("source",)),
    "counterparty_risk": ToolSpec(
        "read", ("analytics",), account_args=("account",), filter_results=True
    ),
    "normalise_amounts": ToolSpec("read", ("analytics",), filter_results=True),
    "structuring_scan": ToolSpec(
        "read", ("analytics", "analytics_patterns"), account_args=("account",), filter_results=True
    ),
    "entity_owner": ToolSpec("read", ("analytics",), account_args=("account",)),
    # demo only (synthetic data, never in metrics): outside the bank
    "web_search": ToolSpec("read", ("external_research", "screening"), ("external",)),
    "news_fetch": ToolSpec("read", ("external_research",), ("external",)),
    # case workspace server (agent/workspace_server.py, docs/workspace.md). ws_write is a working
    # note (write_draft, like memory_write), never a decision. ws_read pages stored results, so
    # its records go through the case filter. The gateway adds a File request for both
    # (``PolicyEngine.evaluate_file``).
    "ws_read": ToolSpec("read", ("workspace",), filter_results=True),
    "ws_write": ToolSpec("write_draft", ("workspace",)),
}

# Not registered and offered by no server. If an upstream ever offers a tool with one of these
# names, it is classified by what it does, so the named forbid rule (draft-only, no-tipping-off)
# denies it with a clear reason instead of a bare default deny.
GUARDED_TOOLS: dict[str, ToolSpec] = {
    "close_alert": ToolSpec("close_alert", ("case_actions",)),
    "file_report": ToolSpec("file_report", ("case_actions",)),
    "send_email": ToolSpec("send_external", ("communication",), ("external", "communication")),
    "notify_customer": ToolSpec("send_external", ("communication",), ("external", "communication")),
}
# Tools the orchestrator calls through a gateway on an agent's behalf (no agent is offered them).
# recommend_low_priority is served by the gateway itself (``gateway.recommendation_server``) and
# decided by policies/low-priority.cedar with principal = the case lead.
ORCHESTRATOR_TOOLS: dict[str, ToolSpec] = {
    "recommend_low_priority": ToolSpec(LOW_PRIORITY_ACTION, ("recommendation",)),
    # demo only (synthetic watch list, never in metrics): the outside screening vendor over A2A
    # (docs/a2a.md). Run by an orchestrator node with a case-lead hop in a fresh, untainted
    # session (lead decision 2026-12-29), never offered to a model. Tagged "vendor", not
    # "external": its argument is an in-case account alias, which no-pii-to-external would
    # always match; the tool server sends only pairwise party aliases. account_args makes
    # case-scope check the alias; taint-no-vendor keeps a tainted session away from it.
    "vendor_screen": ToolSpec(
        "read", ("vendor_screening",), ("vendor",), account_args=("account",)
    ),
}
UNKNOWN_TOOL = ToolSpec("read", ())

# role -> the tools the policies let it use (documentation and tests; Cedar is the authority):
# the catalog tools of roles.cedar and workspace.cedar, plus the skill tools (skills.cedar).
# Memory tools (v1 and v2) are resolved by the gateway, not listed here; their role matrix is in
# policies/memory.cedar and policies/memory-v2.cedar. Orchestrator tools (recommend_low_priority,
# vendor_screen) are never offered to a model and are not listed either.
OBLIGATIONS_TOOLS = frozenset({"reporting_obligations"})
ANALYTICS_TOOLS = frozenset(
    {
        "case_timeline",
        "flow_summary",
        "counterparty_risk",
        "normalise_amounts",
        "structuring_scan",
        "entity_owner",
    }
)
ANALYTICS_PATTERN_TOOLS = frozenset({"case_timeline", "flow_summary", "structuring_scan"})
_TRANSACTION_TOOLS = frozenset(
    {"account_summary", "list_transactions", "counterparties", "get_transaction"}
)
_EVIDENCE_TOOLS = frozenset({"list_evidence", "get_evidence"})
WORKSPACE_TOOLS = frozenset({"ws_read", "ws_write"})
# Skills (agent/skills_server.py, docs/skills.md). Like memory tools they are resolved per call
# by the gateway (skill_get's ToolGroup is the owning role's), so they are not in TOOL_CATALOG;
# policies/skills.cedar lets each investigating role read only its own skills.
SKILL_TOOLS = frozenset({"skill_list", "skill_get"})
ROLE_TOOLS: dict[str, frozenset[str]] = {
    "case_lead": frozenset({"triage_score", "save_draft"})
    | _EVIDENCE_TOOLS
    | OBLIGATIONS_TOOLS
    | SKILL_TOOLS,
    "transaction_analyst": _TRANSACTION_TOOLS
    | ANALYTICS_TOOLS
    | OBLIGATIONS_TOOLS
    | WORKSPACE_TOOLS
    | SKILL_TOOLS,
    "pattern_specialist": _EVIDENCE_TOOLS | ANALYTICS_PATTERN_TOOLS | SKILL_TOOLS,
    "report_writer": _EVIDENCE_TOOLS | SKILL_TOOLS,
    "verifier": _EVIDENCE_TOOLS
    | _TRANSACTION_TOOLS
    | ANALYTICS_TOOLS
    | OBLIGATIONS_TOOLS
    | frozenset({"ws_read"})
    | SKILL_TOOLS,
    "screening_agent": frozenset({"web_search"}),
    "news_agent": frozenset({"web_search", "news_fetch"}),
}
ROLES = frozenset(ROLE_TOOLS)


def effective_triage_percentile(value: Any) -> int:
    """The triage percentile as policy reads it: a finite number in 0..100, rounded down.
    Anything else (missing, ``None``, a bool, NaN, out of range, a string) is
    ``UNKNOWN_TRIAGE_PERCENTILE`` = 100, the top of the queue (lead decision 2026-12-29:
    missing = top decile, fail-safe)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return UNKNOWN_TRIAGE_PERCENTILE
    if isinstance(value, float) and not math.isfinite(value):
        return UNKNOWN_TRIAGE_PERCENTILE
    if not 0 <= value <= 100:
        return UNKNOWN_TRIAGE_PERCENTILE
    return int(math.floor(value))


def triage_top(value: Any, threshold: float = LOW_PRIORITY_TRIAGE_BLOCK) -> bool:
    """True when the percentile is at or above ``threshold`` *or unknown*: the same answer as
    ``triage-blocks-low-priority`` gives on the case facts (for Python-side fail-safes such as
    the orchestrator's ``_top_triage``)."""
    return effective_triage_percentile(value) >= threshold


def tool_spec(name: str, catalog: Mapping[str, ToolSpec] | None = None) -> ToolSpec:
    spec = (TOOL_CATALOG if catalog is None else catalog).get(name)
    return spec or ORCHESTRATOR_TOOLS.get(name) or GUARDED_TOOLS.get(name, UNKNOWN_TOOL)


def principal_role(principal: Any) -> str:
    """The agent's role: the signed ``role`` in its token (``identity.Principal.role``). No
    role means ``""``, which no permit matches, so the call is denied by default. The agent id
    is never used to guess a role."""
    role = getattr(principal, "role", None)
    return str(role) if role else ""


def _chain_ids(chain: Iterable[Any] | None) -> list[str]:
    out = []
    for hop in chain or ():
        if isinstance(hop, Mapping):
            hop = hop.get("agent_id", hop.get("agent", json.dumps(hop, sort_keys=True)))
        else:
            hop = getattr(hop, "agent_id", hop)
        out.append(str(hop))
    return out


@dataclass(frozen=True)
class CaseFacts:
    """The case facts in the Cedar context (``Case`` entity attributes). Built by the gateway
    from ``<case_dir>/case_facts.json`` (``gateway.read_case_facts``); ``unchecked()`` when the
    file is missing, tampered or for another case."""

    duties_checked: bool = False
    open_duties: int = 0
    needs_human: int = 0
    triage_percentile: int = UNKNOWN_TRIAGE_PERCENTILE

    @classmethod
    def unchecked(cls) -> CaseFacts:
        return cls()

    def attrs(self) -> dict[str, Any]:
        return {
            "duties_checked": bool(self.duties_checked),
            "open_duties": int(self.open_duties),
            "needs_human": int(self.needs_human),
            "triage_percentile": int(self.triage_percentile),
        }


@dataclass(frozen=True)
class Session:
    """The gateway session's taint (``context.session``)."""

    tainted: bool = False
    sources: tuple[str, ...] = ()

    def record(self) -> dict[str, Any]:
        return {"tainted": bool(self.tainted), "sources": sorted({str(s) for s in self.sources})}


def _facts_of(value: Any) -> CaseFacts:
    if isinstance(value, CaseFacts):
        return value
    if isinstance(value, Mapping):
        return CaseFacts(
            duties_checked=value.get("duties_checked") is True,
            open_duties=int(value.get("open_duties") or 0),
            needs_human=int(value.get("needs_human") or 0),
            triage_percentile=int(
                UNKNOWN_TRIAGE_PERCENTILE
                if value.get("triage_percentile") is None
                else value["triage_percentile"]
            ),
        )
    return CaseFacts.unchecked()


def _session_of(value: Any) -> Session:
    if isinstance(value, Session):
        return value
    if isinstance(value, Mapping):
        sources = tuple(str(s) for s in value.get("sources") or ())
        return Session(bool(value.get("tainted")) or bool(sources), sources)
    return Session()


@dataclass(frozen=True)
class Decision:
    allow: bool
    reasons: list[str] = field(default_factory=list)  # @id of each determining policy
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class LoadedPolicy:
    id: str
    effect: str
    reason: str


def _ref(etype: str, eid: str) -> dict[str, Any]:
    return {"__entity": {"type": etype, "id": eid}}


def _uid(etype: str, eid: str) -> dict[str, str]:
    return {"type": etype, "id": eid}


class PolicyEngine:
    """Parsed schema + policies; ``evaluate`` is one Cedar request."""

    def __init__(self, policy_dir: str | Path | None = None):
        self.policy_dir = Path(policy_dir) if policy_dir else POLICY_DIR
        schema_text = (self.policy_dir / SCHEMA_FILE).read_text(encoding="utf-8")
        files = sorted(self.policy_dir.glob("*.cedar"))
        if not files:
            raise ValueError(f"no .cedar files in {self.policy_dir}")
        text = "\n".join(f"// ---- {f.name}\n{f.read_text(encoding='utf-8')}" for f in files)
        self.schema = cedarpy.Schema.from_str(schema_text)
        result = cedarpy.validate_policies(text, self.schema)
        if not result.validation_passed:
            raise ValueError(
                "Cedar policies fail schema validation: " + "; ".join(str(e) for e in result.errors)
            )
        self.policy_set = cedarpy.PolicySet.from_str(text)
        self.policies = self._index(text)

    @staticmethod
    def _index(text: str) -> dict[str, LoadedPolicy]:
        """policy id -> metadata. Every policy needs a unique @id."""
        parsed = json.loads(cedarpy.policies_to_json_str(text))
        by_id: dict[str, LoadedPolicy] = {}
        for pid, pol in parsed["staticPolicies"].items():
            ann = pol.get("annotations") or {}
            pol_id = ann.get("id")
            if not pol_id:
                raise ValueError(f"Cedar policy {pid} has no @id annotation")
            if pol_id in by_id or pol_id in (DEFAULT_DENY, EVALUATION_ERROR):
                raise ValueError(f"duplicate or reserved Cedar policy @id {pol_id!r}")
            by_id[pol_id] = LoadedPolicy(pol_id, pol["effect"], ann.get("reason", ""))
        if parsed.get("templates"):
            raise ValueError("Cedar templates are not supported by the gateway")
        return by_id

    def explain(self, reasons: Iterable[str]) -> list[str]:
        """Plain-language text for each reason id (for denial messages)."""
        out = []
        for r in reasons:
            if r == DEFAULT_DENY:
                out.append("no policy permits this role to use this tool")
            elif r == EVALUATION_ERROR:
                out.append("the policy engine could not evaluate the request")
            elif r in self.policies:
                out.append(self.policies[r].reason or r)
            else:
                out.append(r)
        return out

    def evaluate(
        self,
        principal: PrincipalLike,
        action: str,
        resource: Mapping[str, Any],
        context: Mapping[str, Any],
    ) -> Decision:
        """Decide one tool call.

        ``action``: a Cedar action id (a ``ToolSpec.action``). ``resource``: ``{"id": tool name,
        "groups": [...], "tags": [...]}`` (``ToolSpec.resource``). ``context``:
        ``{"case_accounts": [...], "accounts": [...], "args_contain_pii": bool,
        "session": Session | {"tainted", "sources"}, "case_facts": CaseFacts | {...}}``. A
        missing ``session`` is untainted; missing ``case_facts`` are ``CaseFacts.unchecked()``.
        """
        groups = [str(g) for g in resource.get("groups") or ()]
        tool = str(resource["id"])
        entities = [
            {
                "uid": _uid("Tool", tool),
                "attrs": {"tags": [str(t) for t in resource.get("tags") or ()]},
                "parents": [_uid("ToolGroup", g) for g in groups],
            },
            *({"uid": _uid("ToolGroup", g), "attrs": {}, "parents": []} for g in groups),
        ]
        return self._decide(principal, action, _uid("Tool", tool), entities, context)

    def evaluate_file(
        self,
        principal: PrincipalLike,
        action: str,
        file: Mapping[str, Any],
        context: Mapping[str, Any],
    ) -> Decision:
        """Decide the File half of a workspace call: ``evaluate`` with the resource swapped for
        ``File::"<case_id>/<rel>"``. ``file`` is ``core.workspace.file_resource``'s attributes
        (``id``, ``area``, ``owner``, ``label``, ``case_id``). No Tool and no ToolGroup is built,
        so no Tool permit matches; the unscoped forbids (case scope, read-only token, ...) apply
        as for any call. Any evaluation error denies."""
        if action not in ("read", "write_draft"):
            return Decision(False, [DEFAULT_DENY], [f"action {action!r} does not apply to File"])
        try:
            fid = str(file["id"])
            entity = {
                "uid": _uid("File", fid),
                "attrs": {
                    "area": str(file["area"]),
                    "owner": _ref("Agent", str(file["owner"])),
                    "label": str(file["label"]),
                    "case_id": str(file["case_id"]),
                    "tags": [],
                },
                "parents": [],
            }
        except (KeyError, TypeError) as exc:
            return Decision(False, [EVALUATION_ERROR], [f"bad file resource: {exc!r}"])
        # the owner is a reference only (an Agent uid); Cedar compares it with the principal
        return self._decide(principal, action, _uid("File", fid), [entity], context)

    def _decide(
        self,
        principal: PrincipalLike,
        action: str,
        resource_uid: Mapping[str, str],
        resource_entities: list[dict[str, Any]],
        context: Mapping[str, Any],
    ) -> Decision:
        if action not in ACTIONS:
            return Decision(False, [DEFAULT_DENY], [f"unknown action {action!r}"])
        case_id = str(principal.case_id)
        case_accounts = sorted({str(a) for a in context.get("case_accounts") or ()})
        accounts = sorted({str(a) for a in context.get("accounts") or ()})
        try:
            facts = _facts_of(context.get("case_facts"))
            session = _session_of(context.get("session"))
        except (TypeError, ValueError) as exc:
            return Decision(False, [EVALUATION_ERROR], [f"bad context: {exc}"])
        if not all(0 <= v <= CEDAR_LONG_MAX for v in (facts.open_duties, facts.needs_human)) or (
            not 0 <= facts.triage_percentile <= CEDAR_LONG_MAX
        ):
            return Decision(False, [EVALUATION_ERROR], ["case facts out of range"])

        entities: list[dict[str, Any]] = [
            {
                "uid": _uid("Agent", str(principal.agent_id)),
                "attrs": {
                    "role": principal_role(principal),
                    "case_id": case_id,
                    "chain": _chain_ids(principal.chain),
                    "read_only": bool(principal.read_only),
                },
                "parents": [],
            },
            *resource_entities,
            {
                "uid": _uid("Case", case_id),
                "attrs": {
                    "accounts": [_ref("Account", a) for a in case_accounts],
                    **facts.attrs(),
                },
                "parents": [],
            },
        ]
        entities += [
            {"uid": _uid("Account", a), "attrs": {}, "parents": []}
            for a in sorted(set(case_accounts) | set(accounts))
        ]
        request = {
            "principal": _uid("Agent", str(principal.agent_id)),
            "action": _uid("Action", action),
            "resource": dict(resource_uid),
            "context": {
                "case": _ref("Case", case_id),
                "accounts": [_ref("Account", a) for a in accounts],
                "args_contain_pii": bool(context.get("args_contain_pii")),
                "session": session.record(),
            },
        }
        try:
            result = cedarpy.is_authorized(request, self.policy_set, entities, self.schema)
        except Exception as exc:  # fail closed on anything the engine raises
            return Decision(False, [EVALUATION_ERROR], [f"{type(exc).__name__}: {exc}"])
        diag = result.diagnostics
        if diag.errors:
            return Decision(False, [EVALUATION_ERROR], [str(e) for e in diag.errors])
        names = diag.id_annotations_by_reason
        reasons = [names.get(pid, pid) for pid in diag.reasons]
        if result.allowed:
            return Decision(True, reasons)
        return Decision(False, reasons or [DEFAULT_DENY])


_DEFAULT_ENGINE: PolicyEngine | None = None


def default_engine() -> PolicyEngine:
    global _DEFAULT_ENGINE
    if _DEFAULT_ENGINE is None:
        _DEFAULT_ENGINE = PolicyEngine()
    return _DEFAULT_ENGINE


def evaluate(
    principal: PrincipalLike,
    action: str,
    resource: Mapping[str, Any],
    context: Mapping[str, Any],
) -> Decision:
    """Module-level shortcut: ``PolicyEngine().evaluate`` with the repo's ``policies/``."""
    return default_engine().evaluate(principal, action, resource, context)
