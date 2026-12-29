"""The wiring round (docs/sprints/2026-12-29-wiring.md, W3): per-role upstreams and tokens, the
mandatory duty check, the claim checks, case close in memory v2, live events and crash resume.

Same fakes as test_assistant.py / test_workflow.py: the gateway, tokens, Cedar, audit log and
memory server are real; the model, the obligations server and the analytics server are fakes
(test_assistant_fakes).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import anyio
import pytest
import test_assistant_fakes as F
from test_assistant_fakes import (
    A1,
    B2,
    FakeCase,
    FakeSDK,
    analyst_script,
    default_scripts,
    good_draft,
    lookup,
)

from aml_triage.assistant import agents as A
from aml_triage.assistant import duties as D
from aml_triage.assistant import handoffs as H
from aml_triage.assistant.checker import check_draft
from aml_triage.assistant.orchestrator import (
    CASE_CLOSE_FILE,
    DUTY_CHECK_AGENT,
    Orchestrator,
    OrchestratorConfig,
    validate_report,
)
from aml_triage.core import identity
from aml_triage.service import events as ev
from aml_triage.workflow import GraphEngine
from aml_triage.workflow.graph import SimulatedCrash

DUTY = {
    "id": "lctr-7f3a",
    "cite": "rule:lctr-7f3a",
    "duty": "LCTR",
    "transaction_ids": [1, 2],
    "total_cents": 1890050,
    "total_cad": "18900.50",
    "deadline": "2022-09-16",
}
STRADDLE = {
    "kind": "window_straddle",
    "reason": "two cash deposits straddle the 24-hour window boundary",
    "transaction_ids": [1, 2],
    "rule_refs": [],
    "source": "amlrules",
}


@pytest.fixture()
def keys(tmp_path):
    return tmp_path / "keys"


@pytest.fixture()
def authority(keys):
    return identity.Authority(keys, require_signed_hops=True)


@pytest.fixture()
def duties(monkeypatch):
    """Script the fake obligations server: duties(duties=[...], needs_human=[...], error=...)."""

    def set_(duties=(), needs_human=(), error=None, warnings=None):
        res = json.loads(json.dumps(F.OBLIGATIONS_RESULT))
        res["duties"] = list(duties)
        res["needs_human"] = list(needs_human)
        res["open_duties"] = len(duties)
        res["needs_human_count"] = len(needs_human)
        res["status"] = "obligations_found" if duties else "no_obligation_found"
        if warnings is not None:
            res["data_warnings"] = list(warnings)
        monkeypatch.setattr(F, "OBLIGATIONS_RESULT", res)
        monkeypatch.setattr(F, "OBLIGATIONS_ERROR", error)

    return set_


def _orch(root: Path, authority, keys, sdk, case=None, **cfg_kw) -> Orchestrator:
    cfg = OrchestratorConfig(
        cases_root=root / "cases",
        key_dir=keys,
        tracing_global=False,
        max_delegations=6,
        memory_dir=root / "memory",
        **cfg_kw,
    )
    return Orchestrator(
        cfg,
        open_case=lambda alert_id: case or FakeCase(alert_id=alert_id),
        query_fn=sdk,
        authority=authority,
        lookup_factory=lambda case: lookup,
    )


def run_legacy(root, authority, keys, scripts=None, **cfg_kw):
    sdk = FakeSDK(authority, scripts or default_scripts())
    return anyio.run(_orch(root, authority, keys, sdk, **cfg_kw).investigate, 4242), sdk


def engine_for(root, authority, keys, scripts=None, **kw):
    sdk = FakeSDK(authority, scripts or default_scripts())
    case = kw.pop("case", None) or FakeCase()
    eng = GraphEngine(
        _orch(root, authority, keys, sdk, case=case), load_case=lambda cid: case, **kw
    )
    return eng, sdk


def audit_events(case_dir: Path, kind: str) -> list[dict]:
    lines = (case_dir / "audit.jsonl").read_text().splitlines()
    return [e for e in map(json.loads, lines) if e.get("type") == kind]


def lead_result(sdk: FakeSDK) -> dict:
    """The typed writer result the lead got back from delegate(report_writer)."""
    lead = sdk.by_role("case_lead")[-1]
    out = [json.loads(t) for tool, args, _, t in lead.results if tool == "delegate"]
    return next(o for o in out if o.get("role") == "report_writer")


# ---- 1. per-role upstreams and tokens -----------------------------------------------------------

UPSTREAM_MODULES = {
    "tx": "aml_triage.agent.server",
    "evidence": "aml_triage.agent.evidence_server",
    "triage": "aml_triage.agent.triage_server",
    "memory": "aml_triage.agent.memory_server",
    "obligations": "aml_triage.agent.obligations_server",
    "analytics": "aml_triage.agent.analytics_server",
}


def test_role_upstreams_match_the_research_matrix():
    up = {r: set(s.upstreams) for r, s in A.ROLES.items()}
    assert {r for r, u in up.items() if "obligations" in u} == {
        "case_lead",
        "transaction_analyst",
        "verifier",
    }
    assert {r for r, u in up.items() if "analytics" in u} == {
        "transaction_analyst",
        "verifier",
        "pattern_specialist",
    }
    assert all("memory" in u for u in up.values())
    tools = {r: set(s.tools) for r, s in A.ROLES.items()}
    assert {r for r, t in tools.items() if A.OBLIGATIONS_TOOL in t} == {
        "case_lead",
        "transaction_analyst",
        "verifier",
    }
    assert set(A.ANALYTICS_TOOLS) <= tools["transaction_analyst"] & tools["verifier"]
    assert tools["pattern_specialist"] & set(A.ANALYTICS_TOOLS) == set(A.ANALYTICS_PATTERN_TOOLS)
    # memory v2 matrix (docs/memory-v2.md): the verifier never reads episodes, cross-case
    # counts, customer facts or triage output; only the lead sees cross-case counts
    v = tools["verifier"]
    assert not v & {"episode_search", "graph_crosscase", "memory_facts", "triage_score"}
    assert {r for r, t in tools.items() if "graph_crosscase" in t} == {"case_lead"}
    assert {r for r, t in tools.items() if "episode_search" in t} == {
        "case_lead",
        "pattern_specialist",
    }
    assert {r for r, t in tools.items() if "graph_propose_edge" in t} == {
        "transaction_analyst",
        "pattern_specialist",
    }
    assert all(set(A.REFERENCE_TOOLS) <= t for t in tools.values())
    assert not any("episode_reflect" in t for t in tools.values())  # not wired (no post-seal run)
    assert A.ROLES["report_writer"].read_only and A.ROLES["verifier"].read_only


def test_each_gateway_fronts_its_roles_upstreams_and_the_token_grants_exactly_its_tools(
    tmp_path, authority, keys
):
    result, sdk = run_legacy(tmp_path, authority, keys)
    case_dir = result.case_dir
    for rec in sdk.records:
        spec = A.ROLES[rec.role]
        cmds = rec.gateway_args.commands
        assert [
            next(u for u, m in UPSTREAM_MODULES.items() if m in " ".join(c)) for c in cmds
        ] == list(spec.upstreams)
        p = authority.inspect(rec.token)
        assert p.tools == frozenset(spec.tools) and p.role == rec.role
        for c in cmds:
            joined = " ".join(c)
            if UPSTREAM_MODULES["obligations"] in joined:
                assert c[c.index("--case-dir") + 1] == str(case_dir)
                log = Path(c[c.index("--log") + 1])
                if rec.role == "verifier":  # its own queries never become evidence
                    assert log.parent == case_dir / "runs"
                else:
                    assert log == case_dir / "ledger" / "obligations.jsonl"
            if UPSTREAM_MODULES["analytics"] in joined:
                assert c[c.index("--case-dir") + 1] == str(case_dir)
            if UPSTREAM_MODULES["memory"] in joined:
                assert ("--graph-candidates" in c) == (rec.role in A.GRAPH_CANDIDATE_ROLES)
    verifier = sdk.by_role("verifier")[0]
    mem = next(c for c in verifier.gateway_args.commands if "memory_server" in " ".join(c))
    assert "--graph-candidates" not in mem


def test_the_duty_check_token_grants_one_tool_and_nothing_else(tmp_path, authority, keys):
    result, sdk = run_legacy(tmp_path, authority, keys)
    (ns,), (token,) = sdk.direct, sdk.direct_tokens
    p = authority.inspect(token)
    assert p.tools == frozenset({A.OBLIGATIONS_TOOL}) and p.read_only
    assert p.chain == ("case_lead", DUTY_CHECK_AGENT) and p.hop_signed == (True,)
    assert p.role == "case_lead" and ns.agent_id == DUTY_CHECK_AGENT
    assert [" ".join(c) for c in ns.commands] == [
        next(" ".join(c) for c in ns.commands if "obligations_server" in " ".join(c))
    ]
    with pytest.raises(identity.AuthzError):
        authority.verify(token, tool="list_transactions", account=None, agent_id=ns.agent_id)
    assert not Path(ns.token_file).exists()  # deleted after the call
    hop = next(h for h in result.report["hops"] if h["agent_id"] == DUTY_CHECK_AGENT)
    assert hop["tools"] == [A.OBLIGATIONS_TOOL] and hop["purpose"] == "obligations"
    au = result.report["audit"]
    assert au["every_call_audited"] and au["by_agent"][DUTY_CHECK_AGENT] == {
        "audited": 1,
        "calls": 1,
    }


# ---- 2. the mandatory duty check ----------------------------------------------------------------


def test_data_warnings_never_block_and_appear_in_the_report(tmp_path, authority, keys, duties):
    duties(duties=[], needs_human=[])  # the default fake: only an EFTR data warning
    result, sdk = run_legacy(tmp_path, authority, keys)
    r = result.report
    ob = r["obligations"]
    assert ob["duties_checked"] and ob["open_duties"] == 0 and ob["needs_human_count"] == 0
    assert [w["kind"] for w in ob["data_warnings"]] == ["eftr_international_unknown"]
    assert r["recommendation"] == "low_priority_for_review"  # decision 1
    assert r["recommendation_source"] == "case_lead"
    md = result.report_md_path.read_text()
    assert "Data warning (does not block): eftr_international_unknown" in md
    # the lead's view of the writer result carries the typed duty facts only
    assert lead_result(sdk)["reporting_duties"] == {
        "duties_checked": True,
        "open_duties": 0,
        "needs_human": 0,
        "n_data_warnings": 1,
        "duty_ids": [],
    }


def test_old_needs_human_data_items_are_split_into_warnings(tmp_path, authority, keys, duties):
    """A server that still lists missing-data items under needs_human: they move to
    data_warnings and still never block (decision 1)."""
    scope = {"kind": "scope_incomplete", "reason": "x", "transaction_ids": [4], "source": "tool"}
    duties(needs_human=[scope], warnings=[])
    r = run_legacy(tmp_path, authority, keys)[0].report
    assert r["obligations"]["needs_human_count"] == 0
    assert [w["kind"] for w in r["obligations"]["data_warnings"]] == ["scope_incomplete"]
    assert r["recommendation"] == "low_priority_for_review"


@pytest.mark.parametrize(
    "kw, source",
    [
        ({"duties": [DUTY]}, "fail_safe:reporting_duties"),
        ({"needs_human": [STRADDLE]}, "fail_safe:reporting_duties"),
        ({"error": "checker not built"}, "fail_safe:duties_not_checked"),
    ],
    ids=["open-duty", "window-straddle", "not-checked"],
)
def test_duties_or_needs_human_or_no_check_escalate(tmp_path, authority, keys, duties, kw, source):
    duties(**kw)
    result, sdk = run_legacy(tmp_path, authority, keys)
    r = result.report
    validate_report(r)
    assert r["recommendation"] == "escalate_for_review"
    assert r["recommendation_source"] == source
    if "error" in kw:
        assert r["obligations"]["duties_checked"] is False and r["obligations"]["error"]
        assert "NOT CHECKED" in result.report_md_path.read_text()
        assert lead_result(sdk)["reporting_duties"]["duties_checked"] is False


def test_the_writer_and_verifier_get_the_duty_facts_and_never_triage(
    tmp_path, authority, keys, duties
):
    duties(duties=[DUTY])
    _, sdk = run_legacy(tmp_path, authority, keys)
    writer = sdk.by_role("report_writer")[0].prompt
    assert "rule:lctr-7f3a" in writer and "Reporting duty check" in writer
    v = sdk.by_role("verifier")[0]
    assert '"lctr-7f3a"' in v.prompt and "Reporting duty check" in v.prompt
    # the verifier never sees the triage output (scores, reasons, calibrated p, similar alerts)
    for needle in ("triage", "0.91", "0.77", "p_laundering", "similar", "reranker"):
        assert needle not in v.prompt.lower()
    assert not any("triage_server" in " ".join(c) for c in v.gateway_args.commands)


def test_a_lead_that_never_drafts_still_gets_the_duty_check(tmp_path, authority, keys):
    async def lazy_lead(agent):
        await agent.call("triage_score")
        return {
            "recommendation": "low_priority_for_review",
            "typology": "unsure",
            "summary": "s",
            "key_tx_ids": [],
            "draft_saved": False,
        }

    result, sdk = run_legacy(tmp_path, authority, keys, default_scripts(case_lead=lazy_lead))
    assert len(sdk.direct) == 1 and result.report["obligations"]["duties_checked"]
    assert result.report["recommendation"] == "escalate_for_review"  # no draft


def test_a_gateway_that_cannot_start_means_not_checked(tmp_path, authority, keys):
    sdk = FakeSDK(authority, default_scripts())
    orch = _orch(tmp_path, authority, keys, sdk)

    class Broken:
        async def __aenter__(self):
            raise OSError("gateway did not start")

        async def __aexit__(self, *exc):
            return False

    orch.tool_client = lambda cfg: Broken()
    r = anyio.run(orch.investigate, 4242).report
    assert r["obligations"]["duties_checked"] is False
    assert "could not run" in r["obligations"]["error"]
    assert r["recommendation_source"] == "fail_safe:duties_not_checked"
    assert r["audit"]["every_call_audited"]  # an unreached call is not counted as made


def test_graph_runs_the_duty_check_before_the_draft_and_stores_it(tmp_path, authority, keys):
    eng, sdk = engine_for(tmp_path, authority, keys)
    out = anyio.run(eng.start, 4242)
    case_dir = out.result.case_dir
    nodes = [s["node"] for s in audit_events(case_dir, "graph_step")]
    assert nodes.index("obligations") < nodes.index("draft")
    st = anyio.run(eng.state, out.case_id).values
    assert st["duties_checked"] is True and st["open_duties"] == 0 and st["n_data_warnings"] == 1
    assert st["obligations_epoch"] == st["epoch"] == 1
    data = H.read_handoff(case_dir, st["obligations_ref"], "obligations")
    assert data["check"] == out.result.report["obligations"]
    assert data["hop"]["agent_id"] == DUTY_CHECK_AGENT and data["calls"] == 1
    # the duty check's tool call sits between the lead's and the writer's in the audit chain
    calls = [(e["agent_id"], e["tool"]) for e in audit_events(case_dir, "tool_call")]
    assert (DUTY_CHECK_AGENT, A.OBLIGATIONS_TOOL) in calls


def test_graph_lead_without_draft_goes_obligations_then_failsafe(tmp_path, authority, keys):
    async def lazy_lead(agent):
        await agent.call("triage_score")
        return {
            "recommendation": "escalate_for_review",
            "typology": "unsure",
            "summary": "s",
            "key_tx_ids": [],
            "draft_saved": False,
        }

    eng, sdk = engine_for(tmp_path, authority, keys, default_scripts(case_lead=lazy_lead))
    out = anyio.run(eng.start, 4242)
    nodes = [s["node"] for s in audit_events(out.result.case_dir, "graph_step")]
    assert nodes == [
        "open_case", "triage", "investigate", "obligations", "failsafe", "recommend", "finalize",
    ]  # fmt: skip
    r = out.result.report
    assert r["obligations"]["duties_checked"]
    assert any(h["agent_id"] == DUTY_CHECK_AGENT for h in r["hops"])  # kept after the snapshot
    assert r["audit"]["every_call_audited"]


def test_graph_resume_after_the_duty_check_does_not_repeat_it(tmp_path, authority, keys, duties):
    duties(duties=[DUTY])

    def crash_once(point, fired=[]):  # noqa: B006
        if point == "failsafe" and not fired:
            fired.append(point)
            raise SimulatedCrash(point)

    eng, _ = engine_for(tmp_path, authority, keys, fault=crash_once)
    with pytest.raises(SimulatedCrash):
        anyio.run(eng.start, 4242)

    async def never(agent):
        raise AssertionError("no agent may run on this resume")

    eng2, sdk2 = engine_for(tmp_path, authority, keys, {r: never for r in A.ROLES})
    out = anyio.run(eng2.resume, "case-test-1")
    r = out.result.report
    assert sdk2.records == [] and sdk2.direct == []
    assert r["recommendation_source"] == "fail_safe:reporting_duties"
    assert r["obligations"]["duties"][0]["id"] == "lctr-7f3a"
    assert r["audit"]["every_call_audited"]


# ---- 3. the checker -----------------------------------------------------------------------------

CHECKED = D.summarise(F.OBLIGATIONS_RESULT)
WITH_DUTY = D.summarise({**F.OBLIGATIONS_RESULT, "duties": [DUTY], "status": "obligations_found"})
WITH_STRADDLE = D.summarise({**F.OBLIGATIONS_RESULT, "needs_human": [STRADDLE]})


def _check(narrative: str, duties=CHECKED, references=None, ids=(1, 2)):
    d = good_draft(ids)
    d["narrative"] += " " + narrative
    return check_draft(d, {1, 2, 3, 4, 5}, lookup, duties=duties, references=references)


def kinds(res) -> list[str]:
    return sorted(i.kind for i in res.issues)


@pytest.mark.parametrize(
    "duties, ok",
    [(CHECKED, True), (WITH_DUTY, False), (WITH_STRADDLE, False), (None, False)],
    ids=["clean", "duty", "needs-human", "not-checked"],
)
def test_a_no_duty_claim_needs_a_clean_duty_check(duties, ok):
    for claim in (
        "There is no reporting duty for these payments.",
        "No LCTR is required.",
        "The transfers are not reportable.",
        "The payments do not trigger an LCTR.",
    ):
        res = _check(claim, duties)
        assert ("unsupported_no_duty_claim" not in kinds(res)) == ok, claim


def test_structuring_language_is_not_a_no_duty_claim():
    res = _check("Each payment is just below the 10,000 threshold [tx:1].")
    assert "unsupported_no_duty_claim" not in kinds(res)


def test_rule_citations_must_name_a_duty_of_this_check():
    assert _check("The deposits are reportable under rule:lctr-7f3a.", WITH_DUTY).ok
    assert kinds(_check("The deposits are reportable under rule:lctr-0000.", WITH_DUTY)) == [
        "unknown_rule"
    ]
    assert kinds(_check("The deposits are reportable.", WITH_DUTY)) == ["duty_claim_without_rule"]
    assert "unknown_rule" in kinds(_check("See rule:lctr-7f3a.", None))  # no check: unresolvable


class FakeRefs:
    known = {"ref:fintrac-lctr#aggregation"}

    def check_citations(self, text):
        import re

        refs = re.findall(r"ref:[a-z0-9-]+#[a-z0-9-]+", text)
        return {
            "resolved": [r for r in refs if r in self.known],
            "unknown": [r for r in refs if r not in self.known],
        }


def test_unknown_or_unchecked_reference_citations_are_issues():
    good = "Aggregation follows ref:fintrac-lctr#aggregation."
    assert _check(good, references=FakeRefs()).ok
    assert kinds(_check("See ref:fintrac-lctr#made-up.", references=FakeRefs())) == [
        "unknown_reference"
    ]
    assert kinds(_check(good, references=None)) == ["unchecked_reference"]


def test_model_output_is_never_evidence():
    assert kinds(_check("The triage score was high [tx:1].", ids=(1,))) == [
        "model_output_as_evidence"
    ]
    for s in (
        "A calibrated probability of 0.93 supports it [tx:2].",
        "Similar alerts show the same pattern [tx:2].",
        "SHAP reasons point to fan-out under rule:lctr-7f3a.",
    ):
        assert "model_output_as_evidence" in kinds(_check(s, WITH_DUTY)), s
    assert "model_output_citation" in kinds(_check("See [similar:ab12cd]."))
    assert _check("The alert was ranked by the triage model.").ok  # uncited context is fine


def test_an_unsupported_no_duty_sentence_becomes_an_open_issue(tmp_path, authority, keys, duties):
    duties(duties=[DUTY])

    async def writer_no_duty(agent):
        d = good_draft()
        d["narrative"] += " There is no reporting duty."
        return d

    r = run_legacy(tmp_path, authority, keys, default_scripts(report_writer=writer_no_duty))[
        0
    ].report
    assert any("no reporting duty" in i for i in r["open_issues"])
    assert r["recommendation"] == "escalate_for_review"
    assert "unsupported_no_duty_claim" in {i["kind"] for i in r["checks"][-1]["issues"]}


# ---- 4. case close: graph ingest, seal, episode -------------------------------------------------


def _episode(memory: Path, case_id: str):
    from aml_triage.core.episodes import EpisodeStore

    with EpisodeStore(memory) as eps:
        return eps.for_case(case_id)


def _graph_tx(memory: Path) -> set[int]:
    from aml_triage.core.entity_graph import EntityGraph

    with EntityGraph(memory) as g:
        return {r[0] for r in g.con.execute("SELECT tx_id FROM graph_tx")}


def test_case_close_ingests_the_ledger_and_records_one_episode(tmp_path, authority, keys):
    result, _ = run_legacy(tmp_path, authority, keys)
    close = json.loads((result.case_dir / CASE_CLOSE_FILE).read_text())
    assert close["done"] is True, close
    assert close["graph"]["new_tx"] >= 1
    assert {1, 2, 3} <= _graph_tx(tmp_path / "memory")  # the analyst's list_transactions
    ep = _episode(tmp_path / "memory", result.case_id)
    assert ep is not None and ep["episode_id"] == close["episode"]["episode_id"]
    sha = hashlib.sha256(result.report_path.read_bytes()).hexdigest()
    # recorded after report.json, which is unchanged since
    assert ep["pinned"]["report_sha256"].removeprefix("sha256:") == sha
    from aml_triage.core.memory import MemoryStore

    assert MemoryStore(tmp_path / "memory").is_sealed(result.case_id)


def test_graph_finalize_closes_the_case_once(tmp_path, authority, keys):
    eng, _ = engine_for(tmp_path, authority, keys)
    out = anyio.run(eng.start, 4242)
    ep = _episode(tmp_path / "memory", out.case_id)
    assert ep is not None and ep["review_mode"] == "none"
    # closing again (a retried finalize) keeps the one episode
    cr = eng._runs[out.case_id]
    again = cr.close_case()
    assert again["episode"]["already_recorded"] is True
    assert again["episode"]["episode_id"] == ep["episode_id"]


def test_case_close_is_off_when_memory_sealing_is_off(tmp_path, authority, keys):
    result, _ = run_legacy(tmp_path, authority, keys, seal_memory=False)
    assert not (result.case_dir / CASE_CLOSE_FILE).exists()
    assert _episode(tmp_path / "memory", result.case_id) is None


# ---- 5. live events and crash resume ------------------------------------------------------------


def test_graph_emits_agent_and_tool_events_that_the_service_accepts(tmp_path, authority, keys):
    events: list[dict] = []
    eng, _ = engine_for(tmp_path, authority, keys)
    out = anyio.run(lambda: eng.start(4242, on_event=events.append))
    case_dir = out.result.case_dir
    for e in events:  # every payload survives the service's cleaning, unchanged in type
        if e["type"] not in ev.SERVICE_TYPES:
            assert ev.clean_payload(e)["type"] == e["type"]
    started = [e for e in events if e["type"] == "agent_started"]
    finished = [e for e in events if e["type"] == "agent_finished"]
    assert [e["agent_id"] for e in started] == [
        "case_lead", "transaction_analyst", "pattern_specialist", DUTY_CHECK_AGENT,
        "report_writer", "verifier",
    ]  # fmt: skip
    assert len(finished) == len(started) and all(e["status"] == "OK" for e in finished)
    lead = started[0]
    assert lead["parent"] is None and lead["chain"] == ["case_lead"]
    assert started[1]["parent"] == "case_lead"
    assert started[1]["chain"] == ["case_lead", "transaction_analyst"]
    assert set(started[1]["token"]["tools"]) == set(A.ROLES["transaction_analyst"].tools)
    assert started[1]["token"]["hop_signed"] is True and started[1]["token"]["n_accounts"] == 5
    # each tool call comes after its agent's agent_started and links to its audit record
    seen: set[str] = set()
    audit = {e["seq"]: e for e in audit_events(case_dir, "tool_call")}
    calls = []
    for e in events:
        if e["type"] == "agent_started":
            seen.add(e["agent_id"])
        if e["type"] == "tool_call":
            assert e["agent_id"] in seen
            assert audit[e["audit_seq"]]["tool"] == e["tool"]
            calls.append(e)
    assert {e["audit_seq"] for e in calls} == set(audit)
    lt = next(e for e in calls if e["tool"] == "list_transactions")
    assert lt["args"] == {"account": A1, "direction": "out"} and lt["decision"] == "allow"
    assert {r["tx_id"] for r in lt["records"]} == {1, 2, 3} == set(lt["returned_tx_ids"])
    assert all(r["from_account"] in FakeCase().accounts for r in lt["records"])
    assert lt["records"][0]["from_account"].count(":") == 1  # "<bank>:<account>"
    duty = next(e for e in calls if e["tool"] == A.OBLIGATIONS_TOOL)
    assert duty["agent_id"] == DUTY_CHECK_AGENT and duty["args"] == {}
    mem = [e for e in calls if e["tool"].startswith("memory_")]
    assert all("text" not in e["args"] for e in mem)  # free text never rides along
    assert "SENTINEL" not in json.dumps(events) and "4242" not in json.dumps(events)


def test_a_denied_call_carries_its_rule(tmp_path, authority, keys):
    async def nosy_analyst(agent):
        await agent.call("list_transactions", {"account": "999:OUTSIDE"})
        return await analyst_script(agent)

    events: list[dict] = []
    eng, _ = engine_for(
        tmp_path, authority, keys, default_scripts(transaction_analyst=nosy_analyst)
    )
    anyio.run(lambda: eng.start(4242, on_event=events.append))
    denied = [e for e in events if e["type"] == "tool_call" and e["decision"] == "deny"]
    assert denied and denied[0]["rule"] == denied[0]["policy_reasons"][0]
    assert denied[0]["denial"][0]["rule"] == denied[0]["rule"]
    assert denied[0].get("records") is None


class _Ctx:
    run_id = "run-test"
    alert_tx = 3

    async def wait_for_review(self, request):  # pragma: no cover - review is off here
        raise AssertionError("no review")


def test_graph_runner_passes_on_event_straight_through(tmp_path, authority, keys):
    from aml_triage.service.runners import GraphRunner

    eng, _ = engine_for(tmp_path, authority, keys)
    runner = GraphRunner(eng, tmp_path / "cases", poll_s=0.01)
    events: list[dict] = []
    outcome = anyio.run(lambda: runner(4242, events.append, _Ctx()))
    assert outcome.case_id == "case-test-1" and (outcome.case_dir / "report.json").exists()
    kinds_ = [e["type"] for e in events]
    assert "agent_started" in kinds_ and "tool_call" in kinds_ and "case_opened" in kinds_


def test_graph_runner_resumes_a_case_cut_by_a_crash(tmp_path, authority, keys):
    from aml_triage.service.runners import GraphRunner

    def crash_once(point, fired=[]):  # noqa: B006
        if point == "recommend" and not fired:
            fired.append(point)
            raise SimulatedCrash(point)

    eng, _ = engine_for(tmp_path, authority, keys, fault=crash_once)
    with pytest.raises(SimulatedCrash):
        anyio.run(lambda: GraphRunner(eng, tmp_path / "cases", poll_s=0.01)(4242, print, _Ctx()))
    assert not (tmp_path / "cases" / "case-test-1" / "report.json").exists()

    async def never(agent):
        raise AssertionError("no agent may run on this resume")

    eng2, sdk2 = engine_for(tmp_path, authority, keys, {r: never for r in A.ROLES})
    events: list[dict] = []
    runner = GraphRunner(eng2, tmp_path / "cases", poll_s=0.01)
    assert anyio.run(runner.unfinished_case, 4242) == "case-test-1"
    outcome = anyio.run(lambda: runner(4242, events.append, _Ctx()))
    assert outcome.case_id == "case-test-1" and sdk2.records == []
    assert (outcome.case_dir / "report.json").exists()
    assert events[0]["type"] == "case_opened" and events[0]["case_id"] == "case-test-1"
    steps = [e["step"] for e in events if e["type"] == "step_started"]
    assert steps == ["recommend", "finalize"]
    # a finished case is never resumed: the next run opens a new case
    assert anyio.run(runner.unfinished_case, 4242) is None


# ---- 6. prompts ---------------------------------------------------------------------------------

NEW_TOOLS = (A.OBLIGATIONS_TOOL, *A.ANALYTICS_TOOLS, *A.MEMORY_V2_TOOLS)


def test_prompts_name_only_tools_the_role_holds():
    for role, spec in A.ROLES.items():
        body = (A.PROMPT_DIR / spec.prompt_file).read_text()
        for tool in NEW_TOOLS:
            if tool in body:
                assert tool in spec.tools, (role, tool)


def test_shared_prompt_sections_are_byte_identical_across_roles():
    """Cache-friendly: the shared sections are static files appended verbatim in a fixed order,
    and nothing case-specific is in a system prompt."""
    ref = (A.PROMPT_DIR / "reference.md").read_text().strip()
    typ = (A.PROMPT_DIR / "typologies.md").read_text().strip()
    for role in A.ROLES:
        sp = A.system_prompt(role)
        assert sp == A.system_prompt(role)
        assert sp.endswith(typ + "\n") and ref in sp and A.ONE_CALL_AT_A_TIME in sp
        assert sp.index(A.ONE_CALL_AT_A_TIME) < sp.index(ref) < sp.index(typ)
        assert "case-" not in sp and A1 not in sp and B2 not in sp
    assert len((A.PROMPT_DIR / "case_lead.md").read_text().split()) < 600  # no bloat


# ---- interfaces with W1 (catalog, Cedar) and W2 (memory v2 tools) -------------------------------


def test_role_tools_match_the_policy_catalog():
    from aml_triage.core import policy

    for role, spec in A.ROLES.items():
        catalog_tools = set(spec.tools) - set(A.MEMORY_TOOLS) - set(A.MEMORY_V2_TOOLS)
        assert catalog_tools == set(policy.ROLE_TOOLS[role]), role


V2_ARGS = {
    "memory_facts": {"account": A1},
    "graph_neighbours": {"account": A1},
    "graph_paths": {"src": A1, "dst": B2},
    "graph_propose_edge": {
        "src": A1,
        "dst": B2,
        "kind": "same_owner",
        "rationale": "same address in two records",
        "derived_from": ["tx:1"],
    },
    "graph_crosscase": {"account": A1},
    "episode_search": {"typology": "fan-out"},
    "reference_search": {"query": "24-hour rule"},
    "reference_get": {"ref": "ref:fintrac-lctr#overview"},
}


def test_every_granted_memory_v2_tool_is_permitted_by_cedar(tmp_path, authority, keys):
    def with_v2(script):
        async def run(agent):
            for tool in A.ROLES[agent.record.role].tools:
                if tool in V2_ARGS:
                    await agent.call(tool, V2_ARGS[tool])
            return await script(agent)

        return run

    scripts = {r: with_v2(s) for r, s in default_scripts().items()}
    result, sdk = run_legacy(tmp_path, authority, keys, scripts)
    seen = {
        (e["agent_id"], e["tool"]): e["decision"]
        for e in audit_events(result.case_dir, "tool_call")
        if e["tool"] in V2_ARGS
    }
    expected = {(r, t) for r, s in A.ROLES.items() for t in s.tools if t in V2_ARGS}
    assert set(seen) == expected
    denied = {k: v for k, v in seen.items() if v != "allow"}
    assert denied == {}, denied
