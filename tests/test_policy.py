"""Cedar policies: schema validation, @ids, and an allow/deny matrix for every policy."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field

import pytest

from aml_triage.core import policy
from aml_triage.core.policy import (
    DEFAULT_DENY,
    EVALUATION_ERROR,
    POLICY_DIR,
    TOOL_CATALOG,
    PolicyEngine,
    principal_role,
    tool_spec,
)

CASE = "case-7"
IN_CASE = "0211050:8088DAF40"
IN_CASE_2 = "0011174:800DD9E00"
OUT_OF_CASE = "0999999:80BADBAD0"

EXPECTED_IDS = {
    "draft-only",
    "case-scope",
    "no-pii-to-external",
    "no-tipping-off",
    "read-only-token",
    "role-transaction-analyst",
    "role-pattern-specialist",
    "role-report-writer",
    "role-verifier",
    "role-case-lead-read",
    "role-case-lead-draft",
    "role-screening-agent",
    "role-news-agent",
    "role-obligations-read",
    "role-analytics",
    "role-pattern-specialist-analytics",
    "decision-groups",
    "taint-no-external",
    "taint-no-trusted-write",
    "role-case-lead-low-priority",
    "duties-must-be-checked",
    "duty-blocks-low-priority",
    "triage-blocks-low-priority",
    # workspace.cedar (docs/workspace.md)
    "role-workspace-read",
    "role-workspace-write",
    "ws-scratch-owner",
    "ws-results-read",
    "ws-no-cross-agent-scratch",
    "ws-write-scratch-only",
    "ws-same-case",
    # vendor screening (docs/a2a.md)
    "role-case-lead-vendor-screen",
    "taint-no-vendor",
    # session taint reaches the low-priority gate (OWASP ASI01)
    "taint-no-low-priority",
}

TRANSACTION = {"account_summary", "list_transactions", "counterparties", "get_transaction"}
EVIDENCE = {"list_evidence", "get_evidence"}
OBLIGATIONS = {"reporting_obligations"}
ANALYTICS = {
    "case_timeline",
    "flow_summary",
    "counterparty_risk",
    "normalise_amounts",
    "structuring_scan",
    "entity_owner",
}
ANALYTICS_PATTERNS = {"case_timeline", "flow_summary", "structuring_scan"}
WORKSPACE = {"ws_read", "ws_write"}
SKILLS = {"skill_list", "skill_get"}  # routed by the gateway (skills.cedar), not in the catalog
# role -> tools it may call (with in-case accounts and no PII)
ROLE_TOOLS = {
    "transaction_analyst": TRANSACTION | ANALYTICS | OBLIGATIONS | WORKSPACE | SKILLS,
    "pattern_specialist": EVIDENCE | ANALYTICS_PATTERNS | SKILLS,
    "report_writer": EVIDENCE | SKILLS,
    "verifier": EVIDENCE | TRANSACTION | ANALYTICS | OBLIGATIONS | {"ws_read"} | SKILLS,
    "case_lead": EVIDENCE | {"triage_score", "save_draft"} | OBLIGATIONS | SKILLS,
    "screening_agent": {"web_search"},
    "news_agent": {"web_search", "news_fetch"},
    "intruder": set(),
}
NEVER = {"close_alert", "file_report", "send_email", "notify_customer"}


@dataclass(frozen=True)
class P:
    """Stand-in for identity.Principal (same fields). ``role`` is the token's signed role."""

    role: str | None = None
    agent_id: str = "agent-1"
    case_id: str = CASE
    tools: tuple[str, ...] = ("*",)
    accounts: tuple[str, ...] = (IN_CASE, IN_CASE_2)
    read_only: bool = False
    expires_at: float = 0.0
    chain: tuple[str, ...] = field(default=("case_lead:case-7",))


@pytest.fixture(scope="module")
def engine():
    return PolicyEngine()


@pytest.fixture(scope="module")
def permissive(tmp_path_factory):
    """The real policies plus a blanket permit: shows each forbid wins over any permit."""
    d = tmp_path_factory.mktemp("permissive")
    for f in POLICY_DIR.iterdir():
        shutil.copy(f, d / f.name)
    (d / "zz-allow-all.cedar").write_text(
        '@id("test-allow-all")\npermit (principal, action, resource);\n'
    )
    return PolicyEngine(d)


def ctx(accounts=(), pii=False, case_accounts=(IN_CASE, IN_CASE_2)):
    return {
        "case_accounts": list(case_accounts),
        "accounts": list(accounts),
        "args_contain_pii": pii,
    }


def decide(engine, principal, tool, context=None, *, spec=None):
    spec = spec or tool_spec(tool)
    return engine.evaluate(principal, spec.action, spec.resource(tool), context or ctx())


# ---- loading ----------------------------------------------------------------------------------


def test_policies_validate_and_every_policy_has_an_id(engine):
    # memory-* policies belong to the memory layer (policies/memory.cedar, Phase 3) and skills-*
    # to the skills layer (policies/skills.cedar, checked in tests/test_skills.py)
    core = {i: p for i, p in engine.policies.items() if not i.startswith(("memory-", "skills-"))}
    assert set(core) == EXPECTED_IDS
    assert all(p.reason for p in engine.policies.values())
    forbids = {i for i, p in core.items() if p.effect == "forbid"}
    assert forbids == {
        "draft-only",
        "case-scope",
        "no-pii-to-external",
        "no-tipping-off",
        "read-only-token",
        "decision-groups",
        "taint-no-external",
        "taint-no-trusted-write",
        "duties-must-be-checked",
        "duty-blocks-low-priority",
        "triage-blocks-low-priority",
        "ws-no-cross-agent-scratch",
        "ws-write-scratch-only",
        "ws-same-case",
        "taint-no-vendor",
        "taint-no-low-priority",
    }


def test_loader_rejects_missing_or_duplicate_ids(tmp_path):
    shutil.copy(POLICY_DIR / "schema.cedarschema", tmp_path)
    (tmp_path / "a.cedar").write_text("permit (principal, action, resource);\n")
    with pytest.raises(ValueError, match="no @id"):
        PolicyEngine(tmp_path)
    (tmp_path / "a.cedar").write_text(
        '@id("x") permit (principal, action, resource);\n'
        '@id("x") forbid (principal, action, resource);\n'
    )
    with pytest.raises(ValueError, match="duplicate"):
        PolicyEngine(tmp_path)


def test_loader_rejects_policies_that_fail_the_schema(tmp_path):
    shutil.copy(POLICY_DIR / "schema.cedarschema", tmp_path)
    (tmp_path / "a.cedar").write_text(
        '@id("typo") permit (principal, action, resource) when { principal.rolee == "x" };\n'
    )
    with pytest.raises(ValueError, match="schema validation"):
        PolicyEngine(tmp_path)


# ---- role-based tool sets + default deny ------------------------------------------------------


@pytest.mark.parametrize("role", sorted(ROLE_TOOLS))
@pytest.mark.parametrize("tool", sorted(TOOL_CATALOG) + sorted(NEVER) + ["shell_exec"])
def test_role_matrix(engine, role, tool):
    p = P(role=role)
    spec = tool_spec(tool)
    accounts = [IN_CASE] if spec.account_args else []
    d = decide(engine, p, tool, ctx(accounts))
    assert d.allow == (tool in ROLE_TOOLS[role]), d
    if d.allow:  # the Tool request; a ws_* call also needs its File request (test_workspace_*)
        assert len(d.reasons) == 1 and d.reasons[0].startswith("role-")
    elif tool not in NEVER:
        assert d.reasons == [DEFAULT_DENY]


def test_catalog_registers_exactly_the_served_tools():
    assert (
        set(TOOL_CATALOG)
        == {
            "account_summary",
            "list_transactions",
            "counterparties",
            "get_transaction",
            "list_evidence",
            "get_evidence",
            "save_draft",
            "triage_score",
            "web_search",
            "news_fetch",
            "reporting_obligations",
        }
        | ANALYTICS
        | WORKSPACE
    )
    assert {n for n, s in TOOL_CATALOG.items() if s.action != "read"} == {"save_draft", "ws_write"}
    assert {n for n, s in TOOL_CATALOG.items() if "external" in s.tags} == {
        "web_search",
        "news_fetch",
    }
    filtered = {n for n, s in TOOL_CATALOG.items() if s.filter_results}
    assert filtered == (
        (TRANSACTION - {"account_summary"})
        | EVIDENCE
        | OBLIGATIONS
        | {"counterparty_risk", "normalise_amounts", "structuring_scan"}
        | {"ws_read"}
    )
    assert {n: TOOL_CATALOG[n].groups for n in WORKSPACE} == {
        "ws_read": ("workspace",),
        "ws_write": ("workspace",),
    }
    assert not any(TOOL_CATALOG[n].account_args for n in WORKSPACE)
    assert not SKILLS & set(TOOL_CATALOG)  # resolved per call by the gateway
    # vendor screening: an orchestrator tool, tagged vendor (not external), case-scoped
    vs = policy.ORCHESTRATOR_TOOLS["vendor_screen"]
    assert "vendor_screen" not in TOOL_CATALOG
    assert (vs.action, vs.groups, vs.tags, vs.account_args) == (
        "read",
        ("vendor_screening",),
        ("vendor",),
        ("account",),
    )
    assert not any("vendor_screen" in t for t in policy.ROLE_TOOLS.values())
    # analytics: single-string account arguments (case-scope checks them as they are)
    assert {n: TOOL_CATALOG[n].account_args for n in ANALYTICS} == {
        "case_timeline": ("account",),
        "flow_summary": ("source",),
        "counterparty_risk": ("account",),
        "normalise_amounts": (),
        "structuring_scan": ("account",),
        "entity_owner": ("account",),
    }
    assert {n for n in ANALYTICS if "analytics_patterns" in TOOL_CATALOG[n].groups} == (
        ANALYTICS_PATTERNS
    )
    assert all("analytics" in TOOL_CATALOG[n].groups for n in ANALYTICS)
    assert TOOL_CATALOG["reporting_obligations"].groups == ("obligations",)
    assert not TOOL_CATALOG["reporting_obligations"].account_args
    assert not set(policy.GUARDED_TOOLS) & set(TOOL_CATALOG)
    # the documented role table matches what Cedar decides (checked per tool in the matrix)
    assert {r: set(t) for r, t in policy.ROLE_TOOLS.items()} == {
        r: t for r, t in ROLE_TOOLS.items() if r != "intruder"
    }


def test_role_comes_only_from_the_signed_role():
    assert principal_role(P(role="report_writer")) == "report_writer"
    assert principal_role(P(agent_id="transaction_analyst:case-7")) == ""
    assert principal_role(P(agent_id="verifier", role=None)) == ""


@pytest.mark.parametrize("tool", sorted(TOOL_CATALOG))
def test_agent_id_never_implies_a_role(engine, tool):
    """No agent_id-prefix fallback: an agent named like a role but with no signed role is
    denied everything (default deny)."""
    for agent_id in ("transaction_analyst", "case_lead:case-7", "verifier@case-7"):
        d = decide(engine, P(agent_id=agent_id), tool, ctx())
        assert not d.allow and d.reasons == [DEFAULT_DENY]


def test_unknown_action_is_denied(engine):
    d = engine.evaluate(P(role="case_lead"), "delete_everything", {"id": "x"}, ctx())
    assert not d.allow and d.reasons == [DEFAULT_DENY]


# ---- draft-only -------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["close_alert", "file_report", "send_email", "notify_customer"])
@pytest.mark.parametrize("role", sorted(ROLE_TOOLS))
def test_draft_only_denies_decisions_for_every_role(engine, permissive, role, tool):
    for eng in (engine, permissive):
        d = decide(eng, P(role=role), tool)
        assert not d.allow and "draft-only" in d.reasons, (eng, d)


def test_draft_only_applies_to_any_tool_with_that_action(permissive):
    # a tool nobody catalogued, in a permitted group, still cannot close alerts
    spec = policy.ToolSpec("close_alert", ("transaction",))
    d = decide(permissive, P(role="transaction_analyst"), "auto_close", spec=spec)
    assert not d.allow and d.reasons == ["draft-only"]
    spec = policy.ToolSpec("read", ("transaction",))
    assert decide(permissive, P(role="transaction_analyst"), "auto_close", spec=spec).allow


# ---- case scope -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "accounts, allow",
    [
        ([], True),
        ([IN_CASE], True),
        ([IN_CASE, IN_CASE_2], True),
        ([OUT_OF_CASE], False),
        ([IN_CASE, OUT_OF_CASE], False),
    ],
)
def test_case_scope(engine, permissive, accounts, allow):
    for eng in (engine, permissive):
        d = decide(eng, P(role="transaction_analyst"), "list_transactions", ctx(accounts))
        assert d.allow == allow, d
        if not allow:
            assert d.reasons == ["case-scope"]


def test_case_scope_with_an_empty_case_allows_no_account(engine):
    d = decide(engine, P(role="verifier"), "account_summary", ctx([IN_CASE], case_accounts=()))
    assert not d.allow and d.reasons == ["case-scope"]


# ---- no PII to outside tools -------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["web_search", "news_fetch"])
def test_no_pii_to_external(engine, permissive, tool):
    news = P(role="news_agent")
    assert decide(engine, news, tool, ctx(pii=False)).allow
    for eng in (engine, permissive):
        d = decide(eng, news, tool, ctx(pii=True))
        assert not d.allow and d.reasons == ["no-pii-to-external"], d


def test_pii_to_internal_tools_is_fine(engine):
    d = decide(engine, P(role="transaction_analyst"), "account_summary", ctx([IN_CASE], True))
    assert d.allow


# ---- no tipping off ---------------------------------------------------------------------------


def test_no_tipping_off_even_as_a_read(permissive):
    # an outside messaging tool mis-catalogued as a 'read' is still blocked
    spec = policy.ToolSpec("read", ("communication",), ("external", "communication"))
    for role in ROLE_TOOLS:
        d = decide(permissive, P(role=role), "chat_with_customer", spec=spec)
        assert not d.allow and set(d.reasons) == {"no-tipping-off", "decision-groups"}
    # external but not communication (search) is not tipping off
    spec = policy.ToolSpec("read", ("external_research",), ("external",))
    assert decide(permissive, P(role="writer"), "web_search", spec=spec).allow


def test_send_email_hits_both_tipping_off_and_draft_only(engine):
    d = decide(engine, P(role="case_lead"), "send_email")
    assert not d.allow and set(d.reasons) == {"draft-only", "no-tipping-off", "decision-groups"}


# ---- read-only tokens -------------------------------------------------------------------------


def test_read_only_token_blocks_writes_but_not_reads(engine):
    lead = P(role="case_lead")
    ro = P(role="case_lead", read_only=True)
    assert decide(engine, lead, "save_draft").allow
    d = decide(engine, ro, "save_draft")
    assert not d.allow and d.reasons == ["read-only-token"]
    assert decide(engine, ro, "get_evidence").allow


# ---- reporting obligations and analytics ------------------------------------------------------

ALL_ROLES = (*sorted(policy.ROLE_TOOLS), "", "intruder")


@pytest.mark.parametrize("role", ALL_ROLES)
def test_obligations_readers(engine, role):
    d = decide(engine, P(role=role), "reporting_obligations")
    assert d.allow == (role in {"transaction_analyst", "case_lead", "verifier"}), d
    if d.allow:
        assert d.reasons == ["role-obligations-read"]
        # nobody who reads the duties may file
        assert not decide(engine, P(role=role), "file_report").allow
    else:
        assert d.reasons == [DEFAULT_DENY]


@pytest.mark.parametrize("role", ALL_ROLES)
@pytest.mark.parametrize("tool", sorted(ANALYTICS))
def test_analytics_role_matrix(engine, role, tool):
    spec = tool_spec(tool)
    accounts = [IN_CASE] if spec.account_args else []
    d = decide(engine, P(role=role), tool, ctx(accounts))
    if role in {"transaction_analyst", "verifier"}:
        assert d.allow and d.reasons == ["role-analytics"], d
    elif role == "pattern_specialist" and tool in ANALYTICS_PATTERNS:
        assert d.allow and d.reasons == ["role-pattern-specialist-analytics"], d
    else:
        assert not d.allow and d.reasons == [DEFAULT_DENY], d


@pytest.mark.parametrize("tool", sorted(n for n in ANALYTICS if tool_spec(n).account_args))
def test_analytics_account_args_are_case_scoped(engine, tool):
    for role in ("transaction_analyst", "verifier", "pattern_specialist"):
        if role == "pattern_specialist" and tool not in ANALYTICS_PATTERNS:
            continue
        d = decide(engine, P(role=role), tool, ctx([OUT_OF_CASE]))
        assert not d.allow and d.reasons == ["case-scope"], (role, d)


def test_new_tools_are_read_only_safe(engine):
    """Every new tool is a read: a read-only token may still use it."""
    ro = P(role="verifier", read_only=True)
    for tool in sorted(ANALYTICS | OBLIGATIONS):
        spec = tool_spec(tool)
        assert decide(engine, ro, tool, ctx([IN_CASE] if spec.account_args else [])).allow


# ---- decision-groups --------------------------------------------------------------------------


@pytest.mark.parametrize("group", ["case_actions", "communication"])
@pytest.mark.parametrize("action", policy.ACTIONS)
def test_decision_groups_deny_any_action(permissive, group, action):
    """A tool in case_actions or communication is denied whatever action it claims, even under a
    blanket permit and with no tags."""
    spec = policy.ToolSpec(action, (group, "transaction"))
    for role in policy.ROLE_TOOLS:
        d = decide(permissive, P(role=role), "auto_tool", spec=spec)
        assert not d.allow and "decision-groups" in d.reasons, (role, d)


def test_decision_groups_leave_other_groups_alone(permissive):
    spec = policy.ToolSpec("read", ("transaction",))
    assert decide(permissive, P(role="transaction_analyst"), "auto_tool", spec=spec).allow


# ---- memory v2 (policies/memory-v2.cedar, routed by the gateway) ------------------------------

V2_EXPECTED = {
    "case_lead": {
        "memory_facts",
        "graph_neighbours",
        "graph_paths",
        "graph_crosscase",
        "episode_search",
        "episode_reflect",
        "reference_search",
        "reference_get",
    },
    "transaction_analyst": {
        "memory_facts",
        "graph_neighbours",
        "graph_paths",
        "graph_propose_edge",
        "reference_search",
        "reference_get",
    },
    "pattern_specialist": {
        "memory_facts",
        "graph_neighbours",
        "graph_paths",
        "graph_propose_edge",
        "episode_search",
        "reference_search",
        "reference_get",
    },
    "report_writer": {"memory_facts", "reference_search", "reference_get"},
    "verifier": {"graph_neighbours", "graph_paths", "reference_search", "reference_get"},
    "screening_agent": set(),
    "news_agent": set(),
    "": set(),
    "intruder": set(),
}


def _v2(engine, role, tool, accounts_in_case=True, read_only=False):
    from aml_triage.core.memory import memory_v2_tool_spec

    spec = memory_v2_tool_spec(tool)
    acc = IN_CASE if accounts_in_case else OUT_OF_CASE
    accounts = [acc for _ in spec.account_args]
    return decide(engine, P(role=role, read_only=read_only), tool, ctx(accounts), spec=spec)


@pytest.mark.parametrize("role", sorted(V2_EXPECTED))
def test_memory_v2_role_matrix(engine, role):
    from aml_triage.core.memory import MEMORY_V2_TOOLS

    for tool in MEMORY_V2_TOOLS:
        d = _v2(engine, role, tool)
        assert d.allow == (tool in V2_EXPECTED[role]), (role, tool, d)


def test_memory_v2_named_forbids_and_context_rules(engine):
    d = _v2(engine, "verifier", "episode_search")
    assert not d.allow and d.reasons == ["memory-v2-verifier-no-episodes"]
    d = _v2(engine, "verifier", "graph_crosscase")
    assert not d.allow and d.reasons == ["memory-v2-verifier-no-episodes"]
    d = _v2(engine, "news_agent", "reference_search")
    assert not d.allow and d.reasons == ["memory-v2-no-untrusted-zone"]
    d = _v2(engine, "transaction_analyst", "graph_neighbours", accounts_in_case=False)
    assert not d.allow and d.reasons == ["case-scope"]
    d = _v2(engine, "pattern_specialist", "graph_propose_edge", read_only=True)
    assert not d.allow and d.reasons == ["read-only-token"]
    d = _v2(engine, "case_lead", "episode_reflect", read_only=True)
    assert not d.allow and d.reasons == ["read-only-token"]


def test_memory_v2_reference_is_never_written(permissive):
    spec = policy.ToolSpec("write_draft", ("memory_reference",))
    d = decide(permissive, P(role="case_lead"), "reference_put", spec=spec)
    assert not d.allow and "memory-v2-reference-no-write" in d.reasons


def test_memory_v2_file_matches_the_doc_block():
    """policies/memory-v2.cedar holds the same policies as docs/memory-v2.md's block (which
    tests/test_memory_v2.py checks on its own)."""
    import json
    import re

    import cedarpy

    doc = (POLICY_DIR.parent / "docs" / "memory-v2.md").read_text(encoding="utf-8")
    block = re.search(r"```cedar memory-v2\n(.*?)```", doc, re.S).group(1)
    file_text = (POLICY_DIR / "memory-v2.cedar").read_text(encoding="utf-8")

    def by_id(text):
        pols = json.loads(cedarpy.policies_to_json_str(text))["staticPolicies"].values()
        return {p["annotations"]["id"]: p for p in pols}

    assert by_id(file_text) == by_id(block)


# ---- fail closed ------------------------------------------------------------------------------


def test_engine_errors_deny(engine, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("engine down")

    monkeypatch.setattr(policy.cedarpy, "is_authorized", boom)
    d = decide(engine, P(role="transaction_analyst"), "get_transaction")
    assert not d.allow and d.reasons == [EVALUATION_ERROR]


def test_evaluation_diagnostics_errors_deny(engine, monkeypatch):
    class R:
        allowed = True

        class diagnostics:  # noqa: N801
            errors = ["while evaluating policy `policy3`: attribute not found"]
            reasons = ["policy9"]
            id_annotations_by_reason = {}

    monkeypatch.setattr(policy.cedarpy, "is_authorized", lambda *a, **k: R())
    d = decide(engine, P(role="transaction_analyst"), "get_transaction")
    assert not d.allow and d.reasons == [EVALUATION_ERROR]


def test_module_level_evaluate_uses_repo_policies():
    spec = tool_spec("get_transaction")
    d = policy.evaluate(P(role="verifier"), spec.action, spec.resource("get_transaction"), ctx())
    assert d.allow and d.reasons == ["role-verifier"]


# ---- swarm-3 integration: vendor screening, skills file, triage fail-safe ---------------------


def _session(tainted):
    return policy.Session(tainted, ("memo",) if tainted else ())


@pytest.mark.parametrize("role", (*sorted(policy.ROLE_TOOLS), "", "intruder"))
def test_vendor_screen_is_the_case_leads_only(engine, role):
    spec = tool_spec("vendor_screen")
    d = engine.evaluate(P(role=role), "read", spec.resource("vendor_screen"), ctx([IN_CASE]))
    assert d.allow == (role == "case_lead"), d
    if d.allow:
        assert d.reasons == ["role-case-lead-vendor-screen"]


def test_vendor_screen_is_case_scoped_and_refused_when_tainted(engine, permissive):
    spec = tool_spec("vendor_screen")
    lead = P(role="case_lead")
    out = engine.evaluate(lead, "read", spec.resource("vendor_screen"), ctx([OUT_OF_CASE]))
    assert not out.allow and "case-scope" in out.reasons
    for eng in (engine, permissive):
        c = {**ctx([IN_CASE]), "session": _session(True)}
        d = eng.evaluate(lead, "read", spec.resource("vendor_screen"), c)
        assert not d.allow and "taint-no-vendor" in d.reasons
    # not external: an in-case alias in the argument is not a PII denial
    c = {**ctx([IN_CASE]), "args_contain_pii": True}
    assert engine.evaluate(lead, "read", spec.resource("vendor_screen"), c).allow


def test_skills_file_matches_the_doc_block():
    """policies/skills.cedar is docs/skills.md's ```cedar skills block (tests/test_skills.py
    checks the role-by-group matrix on that block)."""
    import re

    doc = (POLICY_DIR.parent / "docs" / "skills.md").read_text(encoding="utf-8")
    block = re.search(r"```cedar skills\n(.*?)```", doc, re.S).group(1)
    assert (POLICY_DIR / "skills.cedar").read_text(encoding="utf-8") == block


def test_workspace_file_matches_the_doc_block():
    import re

    doc = (POLICY_DIR.parent / "docs" / "workspace.md").read_text(encoding="utf-8")
    block = re.search(r"```cedar\n(.*?)```", doc, re.S).group(1)
    assert (POLICY_DIR / "workspace.cedar").read_text(encoding="utf-8") == block


@pytest.mark.parametrize(
    "value, pct, top",
    [
        (None, 100, True),
        ("55", 100, True),
        (True, 100, True),
        (float("nan"), 100, True),
        (float("inf"), 100, True),
        (-1, 100, True),
        (100.5, 100, True),
        (0, 0, False),
        (12.5, 12, False),
        (89.99, 89, False),
        (90, 90, True),
        (99.9, 99, True),
    ],
)
def test_missing_triage_percentile_is_top_decile(engine, value, pct, top):
    """Lead decision 2026-12-29: an unknown percentile is the top decile, in Python and in
    Cedar alike (the low-priority recommendation is blocked)."""
    assert policy.effective_triage_percentile(value) == pct
    assert policy.triage_top(value) is top
    facts = policy.CaseFacts(True, 0, 0, policy.effective_triage_percentile(value))
    spec = tool_spec(policy.LOW_PRIORITY_ACTION)
    d = engine.evaluate(
        P(role="case_lead"),
        spec.action,
        spec.resource(policy.LOW_PRIORITY_ACTION),
        {**ctx(), "case_facts": facts},
    )
    assert d.allow is (not top), d
    if top:
        assert "triage-blocks-low-priority" in d.reasons
    # a facts mapping without a percentile reads as 100 too
    unknown = {"duties_checked": True, "open_duties": 0, "needs_human": 0}
    d = engine.evaluate(
        P(role="case_lead"),
        spec.action,
        spec.resource(policy.LOW_PRIORITY_ACTION),
        {**ctx(), "case_facts": unknown},
    )
    assert not d.allow and "triage-blocks-low-priority" in d.reasons


def test_evaluate_file_needs_both_requests_and_fails_closed(engine):
    analyst = P(role="transaction_analyst", agent_id="transaction_analyst")
    own = {
        "id": f"{CASE}/scratch/transaction_analyst/n.md",
        "area": "scratch",
        "owner": "transaction_analyst",
        "label": "untrusted",
        "case_id": CASE,
    }
    assert engine.evaluate_file(analyst, "write_draft", own, ctx()).allow
    theirs = {**own, "id": f"{CASE}/scratch/verifier/n.md", "owner": "verifier"}
    d = engine.evaluate_file(analyst, "read", theirs, ctx())
    assert not d.allow and "ws-no-cross-agent-scratch" in d.reasons
    # decision actions never apply to a File; a malformed resource is an evaluation error
    assert engine.evaluate_file(analyst, "close_alert", own, ctx()).reasons == [DEFAULT_DENY]
    bad = engine.evaluate_file(analyst, "read", {"id": "x"}, ctx())
    assert not bad.allow and bad.reasons == [EVALUATION_ERROR]
    # a read-only token never writes a file, even its own scratch
    ro = P(role="transaction_analyst", agent_id="transaction_analyst", read_only=True)
    d = engine.evaluate_file(ro, "write_draft", own, ctx())
    assert not d.allow and "read-only-token" in d.reasons
