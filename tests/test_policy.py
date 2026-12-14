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
    "role-writer",
    "role-verifier",
    "role-case-lead-read",
    "role-case-lead-draft",
    "role-screening-agent",
    "role-news-agent",
}

TRANSACTION = {"account_summary", "list_transactions", "counterparties", "get_transaction"}
EVIDENCE = {"list_evidence", "get_evidence"}
# role -> tools it may call (with in-case accounts and no PII)
ROLE_TOOLS = {
    "transaction_analyst": TRANSACTION,
    "pattern_specialist": EVIDENCE,
    "writer": EVIDENCE,
    "verifier": EVIDENCE | TRANSACTION,
    "case_lead": EVIDENCE | {"triage_score", "save_draft"},
    "screening_agent": {"sanctions_screen"},
    "news_agent": {"web_search", "news_fetch"},
    "intruder": set(),
}
NEVER = {"close_alert", "file_report", "send_email", "notify_customer"}


@dataclass(frozen=True)
class P:
    """Stand-in for identity.Principal (same fields)."""

    agent_id: str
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
    assert set(engine.policies) == EXPECTED_IDS
    assert all(p.reason for p in engine.policies.values())
    forbids = {i for i, p in engine.policies.items() if p.effect == "forbid"}
    assert forbids == {
        "draft-only",
        "case-scope",
        "no-pii-to-external",
        "no-tipping-off",
        "read-only-token",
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
@pytest.mark.parametrize("tool", sorted(TOOL_CATALOG) + ["shell_exec"])
def test_role_matrix(engine, role, tool):
    p = P(agent_id=f"{role}:{CASE}")
    spec = tool_spec(tool)
    accounts = [IN_CASE] if spec.account_args else []
    d = decide(engine, p, tool, ctx(accounts))
    assert d.allow == (tool in ROLE_TOOLS[role]), d
    if d.allow:
        assert len(d.reasons) == 1 and d.reasons[0].startswith("role-")
    elif tool not in NEVER:
        assert d.reasons == [DEFAULT_DENY]


def test_role_from_principal_attribute_or_agent_id():
    assert principal_role(P(agent_id="writer")) == "writer"
    assert principal_role(P(agent_id="transaction_analyst:case-7/2")) == "transaction_analyst"
    assert principal_role(P(agent_id="verifier@case-7")) == "verifier"

    @dataclass(frozen=True)
    class WithRole(P):
        role: str = "writer"

    assert principal_role(WithRole(agent_id="transaction_analyst")) == "writer"


def test_unknown_action_is_denied(engine):
    d = engine.evaluate(P(agent_id="case_lead"), "delete_everything", {"id": "x"}, ctx())
    assert not d.allow and d.reasons == [DEFAULT_DENY]


# ---- draft-only -------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["close_alert", "file_report", "send_email", "notify_customer"])
@pytest.mark.parametrize("role", sorted(ROLE_TOOLS))
def test_draft_only_denies_decisions_for_every_role(engine, permissive, role, tool):
    for eng in (engine, permissive):
        d = decide(eng, P(agent_id=role), tool)
        assert not d.allow and "draft-only" in d.reasons, (eng, d)


def test_draft_only_applies_to_any_tool_with_that_action(permissive):
    # a tool nobody catalogued, in a permitted group, still cannot close alerts
    spec = policy.ToolSpec("close_alert", ("transaction",))
    d = decide(permissive, P(agent_id="transaction_analyst"), "auto_close", spec=spec)
    assert not d.allow and d.reasons == ["draft-only"]
    spec = policy.ToolSpec("read", ("transaction",))
    assert decide(permissive, P(agent_id="transaction_analyst"), "auto_close", spec=spec).allow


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
        d = decide(eng, P(agent_id="transaction_analyst"), "list_transactions", ctx(accounts))
        assert d.allow == allow, d
        if not allow:
            assert d.reasons == ["case-scope"]


def test_case_scope_with_an_empty_case_allows_no_account(engine):
    d = decide(engine, P(agent_id="verifier"), "account_summary", ctx([IN_CASE], case_accounts=()))
    assert not d.allow and d.reasons == ["case-scope"]


# ---- no PII to outside tools -------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["web_search", "news_fetch"])
def test_no_pii_to_external(engine, permissive, tool):
    news = P(agent_id="news_agent")
    assert decide(engine, news, tool, ctx(pii=False)).allow
    for eng in (engine, permissive):
        d = decide(eng, news, tool, ctx(pii=True))
        assert not d.allow and d.reasons == ["no-pii-to-external"], d


def test_pii_to_internal_tools_is_fine(engine):
    d = decide(engine, P(agent_id="transaction_analyst"), "account_summary", ctx([IN_CASE], True))
    assert d.allow


# ---- no tipping off ---------------------------------------------------------------------------


def test_no_tipping_off_even_as_a_read(permissive):
    # an outside messaging tool mis-catalogued as a 'read' is still blocked
    spec = policy.ToolSpec("read", ("communication",), ("external", "communication"))
    for role in ROLE_TOOLS:
        d = decide(permissive, P(agent_id=role), "chat_with_customer", spec=spec)
        assert not d.allow and d.reasons == ["no-tipping-off"]
    # external but not communication (search) is not tipping off
    spec = policy.ToolSpec("read", ("external_research",), ("external",))
    assert decide(permissive, P(agent_id="writer"), "web_search", spec=spec).allow


def test_send_email_hits_both_tipping_off_and_draft_only(engine):
    d = decide(engine, P(agent_id="case_lead"), "send_email")
    assert not d.allow and set(d.reasons) == {"draft-only", "no-tipping-off"}


# ---- read-only tokens -------------------------------------------------------------------------


def test_read_only_token_blocks_writes_but_not_reads(engine):
    lead = P(agent_id="case_lead")
    ro = P(agent_id="case_lead", read_only=True)
    assert decide(engine, lead, "save_draft").allow
    d = decide(engine, ro, "save_draft")
    assert not d.allow and d.reasons == ["read-only-token"]
    assert decide(engine, ro, "get_evidence").allow


# ---- fail closed ------------------------------------------------------------------------------


def test_engine_errors_deny(engine, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("engine down")

    monkeypatch.setattr(policy.cedarpy, "is_authorized", boom)
    d = decide(engine, P(agent_id="transaction_analyst"), "get_transaction")
    assert not d.allow and d.reasons == [EVALUATION_ERROR]


def test_evaluation_diagnostics_errors_deny(engine, monkeypatch):
    class R:
        allowed = True

        class diagnostics:  # noqa: N801
            errors = ["while evaluating policy `policy3`: attribute not found"]
            reasons = ["policy9"]
            id_annotations_by_reason = {}

    monkeypatch.setattr(policy.cedarpy, "is_authorized", lambda *a, **k: R())
    d = decide(engine, P(agent_id="transaction_analyst"), "get_transaction")
    assert not d.allow and d.reasons == [EVALUATION_ERROR]


def test_module_level_evaluate_uses_repo_policies():
    spec = tool_spec("get_transaction")
    d = policy.evaluate(
        P(agent_id="verifier"), spec.action, spec.resource("get_transaction"), ctx()
    )
    assert d.allow and d.reasons == ["role-verifier"]
