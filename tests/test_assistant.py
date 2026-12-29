"""Orchestration tests with a fake SDK query layer (no model, no subscription).

The gateway, tokens, Cedar policies and audit log are real (the gateway runs in-process from the
exact CLI args the orchestrator generates); only the model is scripted. See test_assistant_fakes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import anyio
import pytest
from test_assistant_fakes import (
    NARRATIVE_SENTINEL,
    FakeCase,
    FakeSDK,
    default_scripts,
    lead_script,
    lookup,
    trust_case_keyring,
    writer_bad,
    writer_good,
)

from aml_triage.assistant import agents as A
from aml_triage.assistant.orchestrator import (
    Orchestrator,
    OrchestratorConfig,
    validate_report,
)
from aml_triage.assistant.sdk_runner import (
    AgentRunSpec,
    CleanRunError,
    build_options,
    clean_environment,
)
from aml_triage.core import audit as audit_mod
from aml_triage.core import identity


@pytest.fixture()
def keys(tmp_path):
    return tmp_path / "keys"


@pytest.fixture()
def authority(keys):
    return identity.Authority(keys, require_signed_hops=True)


def run_case(tmp_path, authority, keys, scripts=None, *, case=None, **sdk_kw):
    sdk = FakeSDK(authority, scripts or default_scripts(), **sdk_kw)
    cfg = OrchestratorConfig(
        cases_root=tmp_path / "cases",
        key_dir=keys,
        tracing_global=False,
        max_delegations=6,
        memory_dir=tmp_path / "memory",
    )
    orch = Orchestrator(
        cfg,
        open_case=lambda alert_id: case or FakeCase(alert_id=alert_id),
        query_fn=sdk,
        authority=authority,
        lookup_factory=lambda case: lookup,
    )
    result = anyio.run(orch.investigate, 4242)
    return result, sdk


# ---- the happy path -----------------------------------------------------------------------------


def test_happy_path_writes_a_valid_report(tmp_path, authority, keys):
    result, sdk = run_case(tmp_path, authority, keys)
    r = json.loads(result.report_path.read_text())
    validate_report(r)
    assert r["recommendation"] == "low_priority_for_review"
    assert r["recommendation_source"] == "case_lead"
    assert r["typology"] == "fan-out" and r["typology_agreed_by_verifier"]
    assert [c["tx_id"] for c in r["cited_evidence"]] == [1, 2]
    assert all(c["in_ledger"] and c["record"]["tx_id"] == c["tx_id"] for c in r["cited_evidence"])
    assert r["open_issues"] == []
    assert r["citations"] == [1, 2]
    v = r["verification"]
    assert [c["status"] for c in v["citations"]] == ["pass", "pass"]
    assert v["citations"][0]["fields_checked"] == ["amount_paid", "to_account"]
    assert v["typology_check"] == {"name": "fan-out", "agrees": True}
    assert r["triage"]["detector_score"] == 0.91
    assert r["draft_saved"] is True
    assert [a["role"] for a in r["agents"]] == [
        "transaction_analyst",
        "pattern_specialist",
        "report_writer",
        "verifier",
        "case_lead",
    ]
    for a in r["agents"]:
        assert a["num_turns"] and a["total_cost_usd"] is not None and a["wall_s"] is not None
    assert r["totals"]["n_agent_runs"] == 5
    assert result.report_md_path.read_text().startswith("# Case case-test-1")
    assert (result.case_dir / "draft.json").exists()  # the lead's save_draft went through
    assert r["memory"] == {"sealed": True, "by": "orchestrator"}
    assert (result.case_dir / "ledger" / "transaction_analyst.jsonl").exists()


def test_every_tool_call_is_audited_and_the_chain_verifies(tmp_path, authority, keys):
    result, sdk = run_case(tmp_path, authority, keys)
    au = result.report["audit"]
    assert au["chain_ok"] and au["every_call_audited"]
    n_calls = sum(1 for rec in sdk.records for t, *_ in rec.results if t != "delegate")
    n_calls += len(sdk.direct)  # the orchestrator's own duty check and low-priority gate
    assert [ns.agent_id for ns in sdk.direct] == ["case_lead:duty-check", "case_lead:low-priority"]
    assert au["n_tool_call_events"] == au["n_gateway_tool_calls"] == n_calls
    assert au["n_delegation_events"] == len(result.report["hops"]) == 7
    assert audit_mod.verify(result.case_dir / "audit.jsonl").ok
    assert au["denials"] == []
    spans = [json.loads(x) for x in (result.case_dir / "traces.jsonl").read_text().splitlines()]
    names = [s["name"] for s in spans]
    assert names.count("agent_run") == 5 and names.count("delegation") == 3
    assert "investigate" in names
    # delegation spans nest under the lead's agent_run span
    # dashboard contract: aml.kind spans, tool calls linked to their audit records
    runs = [s for s in spans if s["attributes"].get("aml.kind") == "agent_run"]
    assert len(runs) == 5
    for s in runs:
        a = s["attributes"]
        assert json.loads(a["agent.chain"])[0] == "case_lead" and a["token.tools"]
        assert a.get("agent.parent") == (None if a["agent.id"] == "case_lead" else "case_lead")
    calls = [s for s in spans if s["attributes"].get("aml.kind") == "tool_call"]
    assert len(calls) == n_calls
    audit_seqs = {
        e["seq"]
        for e in map(json.loads, (result.case_dir / "audit.jsonl").read_text().splitlines())
        if e["type"] == "tool_call"
    }
    assert {s["attributes"]["audit.seq"] for s in calls} == audit_seqs
    assert all(s["attributes"]["decision"] == "allow" for s in calls)
    lead_span = next(s for s in spans if s["attributes"].get("role") == "case_lead")
    assert all(
        s["parent_span_id"] == lead_span["span_id"] for s in spans if s["name"] == "delegation"
    )


# ---- token narrowing per hop --------------------------------------------------------------------


def test_each_hop_is_narrowed_signed_and_role_bound(tmp_path, authority, keys):
    result, sdk = run_case(tmp_path, authority, keys)
    case = FakeCase()
    # the run's lead key was ephemeral and is gone; its public half stays in the case keyring
    ring = trust_case_keyring(authority, result.case_dir)
    assert set(ring) == {"case_lead"}
    assert not list(keys.glob("agents/case_lead*.key"))  # no long-lived lead key on disk
    for rec in sdk.records:
        p = authority.inspect(rec.token)
        spec = A.ROLES[rec.role]
        assert p.chain == ("case_lead", rec.role)  # root holder, then this agent
        assert p.hop_signed == (True,)  # signed by the case lead's key
        assert p.tools == frozenset(spec.tools)
        assert p.accounts == case.accounts
        assert p.read_only == spec.read_only
        assert p.role == rec.role  # the signed role in the token (2A's identity)
        assert p.agent_id == rec.agent_id == rec.gateway_args.agent_id
        assert rec.gateway_args.case_id == case.case_id
        # a tool outside the role fails at the token, before Cedar
        outside = sorted(set(A.CASE_TOOLS) - set(spec.tools))
        for tool in outside:
            with pytest.raises(identity.AuthzError) as ei:
                authority.verify(rec.token, tool=tool, account=None, agent_id=rec.agent_id)
            assert ei.value.reason == "tool_not_allowed"
        # the token cannot be replayed through another agent's gateway
        with pytest.raises(identity.AuthzError):
            authority.verify(rec.token, tool=spec.tools[0], account=None, agent_id="someone_else")
    for h in result.report["hops"]:
        if h["agent_id"] == "case_lead:duty-check":  # the orchestrator's duty check
            assert h["tools"] == ["reporting_obligations"] and h["read_only"]
            continue
        if h["agent_id"] == "case_lead:low-priority":  # the gateway gate on low priority
            assert h["tools"] == ["recommend_low_priority"] and not h["read_only"]
            continue
        assert h["tools"] == sorted(A.ROLES[h["role"]].tools)
    # every hop is revoked when its run ends, and the root when the investigation ends
    revoked = [json.loads(x) for x in (result.case_dir / "revoked.jsonl").read_text().splitlines()]
    ids = {e["token_id"] for e in revoked}
    assert {h["token_id"] for h in result.report["hops"]} < ids
    assert len(revoked) == len(result.report["hops"]) + 1  # + the root
    assert result.report["identity"]["n_revoked"] == len(revoked)
    events = [json.loads(x) for x in (result.case_dir / "audit.jsonl").read_text().splitlines()]
    assert sum(e["type"] == "revocation" for e in events) == len(revoked)
    (reg,) = [e for e in events if e["type"] == "key_registered"]
    assert reg["agent_id"] == "case_lead" and reg["public_key"] == ring["case_lead"]
    # the root carries Transaction-Token facts; every gateway is bound to the run's txn
    p = authority.inspect(sdk.records[0].token)
    assert p.txn == reg["run_id"] and p.requesting_workload == "orchestrator"
    assert p.purpose == "aml_investigation" and dict(p.request_context)["trigger"] == "alert"
    assert {rec.gateway_args.txn for rec in sdk.records} == {reg["run_id"]}
    # token files are gone once each run ends; the token never appears in the gateway args
    for rec in sdk.records:
        assert not Path(rec.gateway_args.token_file).exists()
        assert rec.token not in json.dumps(rec.options.mcp_servers["aml"])


def test_each_agent_gets_only_its_own_gateway(tmp_path, authority, keys):
    result, sdk = run_case(tmp_path, authority, keys)
    modules = {
        "tx": "aml_triage.agent.server",
        "evidence": "aml_triage.agent.evidence_server",
        "triage": "aml_triage.agent.triage_server",
        "memory": "aml_triage.agent.memory_server",
        "obligations": "aml_triage.agent.obligations_server",
        "analytics": "aml_triage.agent.analytics_server",
        "workspace": "aml_triage.agent.workspace_server",
        "skills": "aml_triage.agent.skills_server",
    }
    for rec in sdk.records:
        spec = A.ROLES[rec.role]
        o = rec.options
        expected_servers = {"aml", "lead"} if rec.role == "case_lead" else {"aml"}
        assert set(o.mcp_servers) == expected_servers
        cmds = rec.gateway_args.commands
        assert len(cmds) == len(spec.upstreams)
        assert all(modules[u] in " ".join(c) for u, c in zip(spec.upstreams, cmds, strict=True))
        # it sees only its role's tools through the gateway (memory tools appear once the
        # gateway resolves memory specs per layer; until then they stay hidden and denied)
        assert set(rec.offered) <= set(spec.allowed_tools)
        served_by_memory = {f"mcp__aml__{t}" for t in A.MEMORY_V2_TOOLS}
        non_memory = {
            t for t in spec.allowed_tools if "__memory_" not in t and t not in served_by_memory
        }
        assert non_memory <= set(rec.offered)
        mem = next(c for c in cmds if modules["memory"] in " ".join(c))
        label = mem[mem.index("--session-label") + 1]
        assert label == (
            "trusted" if rec.role in ("case_lead", "pattern_specialist") else "untrusted"
        )
        assert mem[mem.index("--agent-id") + 1] == rec.agent_id
        sk = next(c for c in cmds if modules["skills"] in " ".join(c))
        assert sk[sk.index("--role") + 1] == rec.role
        ga = rec.gateway_args
        assert ga.session_taint == []  # clean inputs: no session starts tainted
        assert ga.case_dir == result.case_dir.resolve() and ga.offload_bytes == 16384
        assert ga.agent_keyring == (result.case_dir / "keyring.json").resolve()
        assert ga.revocations == (result.case_dir / "revoked.jsonl").resolve()
        assert ga.skills_dir is None  # the repo tree: the gateway default
        assert not ga.recommendation_tool and not ga.case_facts
        if "workspace" in spec.upstreams:
            ws = next(c for c in cmds if modules["workspace"] in " ".join(c))
            assert ws[ws.index("--agent-id") + 1] == rec.agent_id and "--read-results" in ws
            assert ("--no-write" in ws) == (rec.role == "verifier")
        extra = ["mcp__lead__delegate"] if rec.role == "case_lead" else []
        assert o.allowed_tools == [*spec.allowed_tools, *extra]


def test_lead_cannot_reach_specialist_tools(tmp_path, authority, keys):
    async def nosy_lead(agent):
        # not offered to the lead, and its gateway fronts no transaction server
        text, err = await agent.call(
            "list_transactions", {"account": FakeCase().alert["from_account"]}
        )
        assert err and "DENIED" in text
        text, err = await agent.call("get_transaction", {"tx_id": 1})
        assert err and "DENIED" in text
        return await lead_script(agent)

    result, sdk = run_case(tmp_path, authority, keys, default_scripts(case_lead=nosy_lead))
    trust_case_keyring(authority, result.case_dir)
    (lead,) = sdk.by_role("case_lead")
    assert not any(t.startswith("mcp__aml__list_transactions") for t in lead.offered)
    assert {"account_summary", "list_transactions", "counterparties", "get_transaction"}.isdisjoint(
        authority.inspect(lead.token).tools
    )
    denials = result.report["audit"]["denials"]
    assert [(d["agent_id"], d["tool"]) for d in denials] == [
        ("case_lead", "list_transactions"),
        ("case_lead", "get_transaction"),
    ]
    assert result.report["audit"]["every_call_audited"]
    # the lead never holds another agent's token
    lead_text = json.dumps(lead.options.mcp_servers["aml"]) + lead.prompt
    for rec in sdk.records:
        if rec.role != "case_lead":
            assert rec.token not in lead_text


# ---- verification -------------------------------------------------------------------------------


def test_writer_citation_outside_ledger_is_caught_and_revised(tmp_path, authority, keys):
    scripts = default_scripts(report_writer=[writer_bad, writer_good])
    result, sdk = run_case(tmp_path, authority, keys, scripts)
    r = result.report
    first, second = r["checks"]
    assert not first["ok"]
    assert {(i["kind"], i["tx_id"]) for i in first["issues"]} == {("not_in_ledger", 999)}
    assert second["ok"] and r["revised"]
    assert r["open_issues"] == []
    assert [a["purpose"] for a in r["agents"] if a["role"] in ("report_writer", "verifier")] == [
        "draft",
        "verify-1",
        "revision",
        "verify-2",
    ]
    # the revision prompt carried the checker's finding
    revision = sdk.by_role("report_writer")[1]
    assert "[tx:999] is cited but is not in the evidence ledger" in revision.prompt


def test_unresolved_issues_become_open_issues_and_force_escalation(tmp_path, authority, keys):
    scripts = default_scripts(report_writer=writer_bad)  # both rounds bad
    result, _ = run_case(tmp_path, authority, keys, scripts)
    r = result.report
    assert r["revised"] and len(r["checks"]) == 2 and not r["checks"][1]["ok"]
    assert any("[tx:999]" in i for i in r["open_issues"])
    # the lead asked for low priority; a failed citation check overrides it
    assert r["recommendation"] == "escalate_for_review"
    assert r["recommendation_source"] == "fail_safe:draft_failed_citation_check"
    assert [c for c in r["cited_evidence"] if c["tx_id"] == 999][0]["in_ledger"] is False
    bad = [c for c in r["verification"]["citations"] if c["tx_id"] == 999][0]
    assert bad["status"] == "fail" and "not in the evidence ledger" in bad["problems"][0]


def test_verifier_sees_no_writer_reasoning_and_no_labels(tmp_path, authority, keys):
    _, sdk = run_case(tmp_path, authority, keys)
    (ver,) = sdk.by_role("verifier")
    assert NARRATIVE_SENTINEL not in ver.prompt
    assert "A1 fans out" not in ver.prompt  # the analyst's summary
    assert '"typology": "fan-out"' not in ver.prompt  # the draft's claim
    for rec in sdk.records:
        assert "is_laundering" not in rec.prompt and "FAN-OUT" not in rec.prompt
        assert "typology_label" not in rec.prompt


def test_typology_disagreement_goes_back_to_the_writer(tmp_path, authority, keys):
    async def disagreeing_verifier(agent):
        await agent.call("get_transaction", {"tx_id": 2})
        return {"typology": "scatter-gather", "issues": [], "checked_tx_ids": [2]}

    scripts = default_scripts(verifier=disagreeing_verifier)
    result, sdk = run_case(tmp_path, authority, keys, scripts)
    r = result.report
    assert r["revised"]
    assert any("scatter-gather" in i for i in r["open_issues"])
    assert r["recommendation"] == "escalate_for_review"
    assert r["recommendation_source"] == "fail_safe:open_issues"
    assert not r["typology_agreed_by_verifier"]


# ---- never clear or close -----------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["clear", "close_alert", "file_report", None])
def test_never_a_clear_or_close_recommendation(tmp_path, authority, keys, bad):
    async def lead(agent):
        out = await lead_script(agent)
        out["recommendation"] = bad
        return out

    result, _ = run_case(tmp_path, authority, keys, default_scripts(case_lead=lead))
    assert result.report["recommendation"] == "escalate_for_review"
    assert result.report["recommendation_source"].startswith("fail_safe")


def test_validate_report_rejects_clear():
    with pytest.raises(ValueError):
        validate_report({k: None for k in ("case_id",)})
    base = {k: [] for k in ("cited_evidence", "open_issues", "agents", "hops", "delegations")} | {
        "schema_version": 1,
        "case_id": "c",
        "alert_id": 1,
        "recommendation_source": "x",
        "typology": None,
        "narrative": None,
        "triage": None,
        "totals": {},
        "audit": {},
    }
    validate_report({**base, "recommendation": "escalate_for_review"})
    for bad in ("clear", "close", "low_priority", "file"):
        with pytest.raises(ValueError):
            validate_report({**base, "recommendation": bad})


def test_lead_schema_offers_only_review_recommendations():
    assert A.LEAD_SCHEMA["properties"]["recommendation"]["enum"] == [
        "escalate_for_review",
        "low_priority_for_review",
    ]
    for spec in A.ROLES.values():
        assert not {"close_alert", "file_report", "send_email", "notify_customer"} & set(spec.tools)


# ---- delegation ---------------------------------------------------------------------------------


def test_delegate_rejects_unknown_roles_and_enforces_the_budget(tmp_path, authority, keys):
    seen = {}

    async def greedy_lead(agent):
        seen["verifier"] = await agent.delegate("verifier", "check yourself")
        seen["bogus"] = await agent.delegate("bogus", "x")
        for i in range(7):
            seen[f"a{i}"] = await agent.delegate("pattern_specialist", "again")
        return await lead_script(agent)

    result, sdk = run_case(tmp_path, authority, keys, default_scripts(case_lead=greedy_lead))
    out, err = seen["verifier"]
    assert err  # rejected by the tool schema (verifier is not delegable)
    assert seen["bogus"][1]
    statuses = [d["status"] for d in result.report["delegations"]]
    assert statuses.count("ok") == 6 and "budget" in statuses
    assert result.report["recommendation"] == "escalate_for_review"  # no writer ran -> fail-safe


def test_a_failed_specialist_is_reported_to_the_lead(tmp_path, authority, keys):
    seen = {}

    async def lead(agent):
        seen["a"] = await agent.delegate("transaction_analyst", "go")
        return await lead_script(agent)

    async def crashing_analyst(agent):
        return None  # no structured output

    scripts = default_scripts(case_lead=lead, transaction_analyst=crashing_analyst)
    result, _ = run_case(tmp_path, authority, keys, scripts)
    out, err = seen["a"]
    assert err and out["status"] == "error"


# ---- clean subscription runs --------------------------------------------------------------------


def test_api_key_source_other_than_none_stops_the_investigation(tmp_path, authority, keys):
    with pytest.raises(CleanRunError, match="apiKeySource"):
        run_case(tmp_path, authority, keys, api_key_source="ANTHROPIC_API_KEY")


def test_api_key_is_stripped_during_the_run_and_restored(tmp_path, authority, keys, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    monkeypatch.setenv("CLAUDECODE", "1")
    _, sdk = run_case(tmp_path, authority, keys)
    for rec in sdk.records:
        assert "ANTHROPIC_API_KEY" not in rec.env_snapshot
        assert "ANTHROPIC_AUTH_TOKEN" not in rec.env_snapshot
        assert "CLAUDECODE" not in rec.env_snapshot
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-test"


def test_options_are_clean_for_every_run(tmp_path, authority, keys):
    _, sdk = run_case(tmp_path, authority, keys)
    for rec in sdk.records:
        o = rec.options
        assert o.tools == []
        assert o.setting_sources == []
        assert o.strict_mcp_config is True
        assert o.permission_mode == "dontAsk"
        assert o.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
        assert o.model == "haiku"
        assert o.max_turns == A.ROLES[rec.role].max_turns
        assert "bare" not in o.extra_args
        assert o.output_format["schema"] == A.ROLES[rec.role].schema
        assert Path(o.cwd).name.startswith("aml-agent-cwd-")
        assert not Path(o.cwd).exists()  # removed after the run
        assert o.system_prompt.startswith("You are")


def test_sdk_command_line_has_the_clean_flags(tmp_path):
    """What the SDK actually passes to the CLI (surprises here would break clean runs)."""
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    spec = AgentRunSpec(
        role="verifier",
        agent_id="verifier",
        purpose="t",
        prompt="p",
        system_prompt="sys",
        mcp_servers={"aml": {"type": "stdio", "command": "python", "args": []}},
        allowed_tools=["mcp__aml__get_transaction"],
        schema={"type": "object"},
        max_turns=5,
        model="haiku",
        run_dir=tmp_path,
        cli_path="/bin/echo",
    )
    cmd = SubprocessCLITransport(prompt="p", options=build_options(spec, tmp_path))._build_command()
    assert "--tools=" in cmd
    assert "--setting-sources=" in cmd
    assert "--strict-mcp-config" in cmd
    assert "--permission-mode=dontAsk" in cmd
    assert "--no-session-persistence" in cmd
    assert "--system-prompt=sys" in cmd
    assert "--max-turns=5" in cmd and "--model=haiku" in cmd
    assert not any(c.startswith("--bare") for c in cmd)
    assert any(c.startswith("--json-schema=") for c in cmd)


def test_clean_environment_restores(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    with clean_environment():
        assert "ANTHROPIC_API_KEY" not in os.environ
    assert os.environ["ANTHROPIC_API_KEY"] == "k"


def test_prompts_exist_for_every_role():
    for role in A.ROLES:
        text = A.system_prompt(role)
        assert "fan-out" in text and len(text) > 500


def test_describe_alert_is_a_whitelist():
    s = A.describe_alert({"tx_id": 1, "is_laundering": 1, "typology": "FAN-OUT", "amount_paid": 5})
    assert "is_laundering" not in s and "FAN-OUT" not in s and '"amount_paid": 5' in s


def test_writer_good_draft_passes_the_checker_directly():
    from aml_triage.assistant.checker import check_draft

    assert check_draft(anyio.run(writer_good, None), {1, 2, 3}, lookup).ok
