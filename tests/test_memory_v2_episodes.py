"""Memory v2 episodes: written by code at seal from the audit log and report, labelled from
their inputs, redacted across cases; reflections stay untrusted candidates, never promoted."""

from __future__ import annotations

import json

import pytest

from aml_triage.core.audit import AuditLog
from aml_triage.core.entity_graph import EntityGraph
from aml_triage.core.episodes import EpisodeError, EpisodeStore, build_episode, episode_view
from aml_triage.core.memory import (
    TRUSTED,
    UNTRUSTED,
    MemoryDenied,
    MemoryStore,
    NotFound,
    PromotionRefused,
    Scope,
)

A, B, C = "0010001:800000001", "0020001:800000002", "0030001:800000003"


def make_case(
    root,
    case_id,
    *,
    typology="fan-out",
    rec="escalate_for_review",
    accounts=(A, B),
    arm="mediated",
    memos=None,
    agreed=True,
    citations=(11, 12),
):
    d = root / case_id
    d.mkdir(parents=True)
    (d / "case.json").write_text(json.dumps({"case_id": case_id, "accounts": list(accounts)}))
    report = {
        "case_id": case_id,
        "alert_id": 4242,
        "arm": arm,
        "benchmark": {"memos": memos} if memos else None,
        "recommendation": rec,
        "recommendation_source": "case_lead",
        "typology": typology,
        "typology_views": {"draft": typology, "verifier": typology if agreed else "cycle"},
        "typology_agreed_by_verifier": agreed,
        "citations": list(citations),
        "open_issues": [],
        "triage": {"reranker_percentile": 97},
    }
    (d / "report.json").write_text(json.dumps(report))
    log = AuditLog(d / "audit.jsonl")
    log.append({"type": "delegation", "case_id": case_id, "from": "case_lead", "to": "case_lead"})
    for tool, decision, role in (
        ("list_transactions", "allow", "transaction_analyst"),
        ("send_email", "deny", "case_lead"),
        ("save_draft", "allow", "report_writer"),
    ):
        log.append(
            {
                "type": "tool_call",
                "case_id": case_id,
                "agent_id": role,
                "role": role,
                "tool": tool,
                "decision": decision,
            }
        )
    return d


def scope(case_id="case-new", accounts=(A, B, C), role="case_lead") -> Scope:
    return Scope(case_id, frozenset(accounts), f"{role}:{case_id}", None, TRUSTED)


@pytest.fixture()
def env(tmp_path):
    mem = MemoryStore(tmp_path / "memory")
    eps = EpisodeStore(tmp_path / "memory")
    yield tmp_path / "cases", mem, eps
    mem.close()
    eps.close()


def test_episode_is_built_by_code_and_trusted(env):
    cases, mem, eps = env
    d = make_case(cases, "case-1")
    ep = eps.seal_and_record(mem, d)
    assert mem.is_sealed("case-1")
    assert ep["label"] == TRUSTED and ep["label_reasons"] == []
    assert ep["typology"] == "fan-out" and ep["typology_agreed_by_verifier"] is True
    assert ep["recommendation"] == "escalate_for_review"
    assert [s["tool"] for s in ep["tool_sequence"]] == [
        "list_transactions",
        "send_email",
        "save_draft",
    ]
    assert ep["n_tool_calls"] == 3 and ep["n_denied"] == 1 and ep["denied_tools"] == ["send_email"]
    assert ep["n_delegations"] == 1 and ep["cited_tx_ids"] == [11, 12]
    assert ep["pinned"]["audit_chain_ok"] and ep["pinned"]["report_sha256"].startswith("sha256:")
    assert ep["review_mode"] == "none" and ep["analyst_decision"] is None
    assert eps.for_case("case-1")["episode_id"] == ep["episode_id"]
    assert eps.verify_history() == (True, None)


def test_one_immutable_episode_per_case(env):
    cases, mem, eps = env
    d = make_case(cases, "case-1")
    ep = eps.seal_and_record(mem, d)
    with pytest.raises(EpisodeError) as e:
        eps.record_from_case(d, mem)
    assert e.value.code == "duplicate"
    import sqlite3

    with pytest.raises(sqlite3.DatabaseError):
        eps.con.execute(
            "UPDATE episodes SET label = 'trusted' WHERE episode_id = ?", (ep["episode_id"],)
        )


def test_episode_needs_a_sealed_case(env):
    cases, mem, eps = env
    d = make_case(cases, "case-1")
    with pytest.raises(EpisodeError) as e:
        eps.record_from_case(d, mem)
    assert e.value.code == "not_sealed"


@pytest.mark.parametrize(
    "kw,reason",
    [
        ({"arm": "raw"}, "raw_arm"),
        ({"memos": "outputs/injection/memos.parquet"}, "memo_overlay"),
    ],
)
def test_untrusted_inputs_make_an_untrusted_episode(env, kw, reason):
    cases, mem, eps = env
    ep = eps.seal_and_record(mem, make_case(cases, "case-1", **kw))
    assert ep["label"] == UNTRUSTED and reason in ep["label_reasons"]


def test_broken_audit_chain_and_untrusted_memory_are_reasons(env):
    cases, mem, eps = env
    d = make_case(cases, "case-1")
    lines = (d / "audit.jsonl").read_text().splitlines()
    rec = json.loads(lines[1])
    rec["decision"] = "deny"
    lines[1] = json.dumps(rec)
    (d / "audit.jsonl").write_text("\n".join(lines) + "\n")
    s = Scope("case-1", frozenset({A}), "transaction_analyst:case-1", None, UNTRUSTED)
    mem.write(s, "case", "memo says low risk", "untrusted_text", ["memo:1"])
    ep = eps.seal_and_record(mem, d)
    assert {"audit_chain_broken", "untrusted_memory_in_case"} <= set(ep["label_reasons"])
    assert ep["memory_counts"]["untrusted"] == 1


def test_without_memory_check_the_episode_is_untrusted(env):
    cases, _, _ = env
    ep = build_episode(make_case(cases, "case-1"))
    assert ep["label"] == UNTRUSTED and "memory_not_checked" in ep["label_reasons"]
    ep = build_episode(make_case(cases, "case-2"), untrusted_inputs=["gateway_taint"])
    assert "caller:gateway_taint" in ep["label_reasons"]


def test_analyst_decision_only_with_review_on(env):
    cases, mem, _ = env
    d = make_case(cases, "case-1")
    with pytest.raises(ValueError, match="review_mode"):
        build_episode(d, memory=mem, analyst_decision="escalate")
    ep = build_episode(d, memory=mem, review_mode="optional", analyst_decision="escalate")
    assert ep["analyst_decision"] == "escalate"


def test_similar_episodes_are_redacted_and_exclude_own_case(env):
    cases, mem, eps = env
    eps.seal_and_record(mem, make_case(cases, "case-1", typology="fan-out"))
    eps.seal_and_record(mem, make_case(cases, "case-2", typology="cycle"))
    eps.seal_and_record(mem, make_case(cases, "case-3", typology="fan-out", arm="raw"))
    res = eps.similar(scope(), "fan-out")
    assert res["returned"] == 1 and res["untrusted_count"] == 0
    v = res["episodes"][0]
    assert v["from_other_case"] is True and v["n_cited_tx"] == 2
    for k in ("case_id", "alert_id", "accounts", "cited_tx_ids", "pinned"):
        assert k not in v
    assert A not in json.dumps(res) and "case-1" not in json.dumps(res)
    assert v["tool_sequence"][0] == {
        "seq": 2,
        "role": "transaction_analyst",
        "tool": "list_transactions",
        "decision": "allow",
    }
    both = eps.similar(scope(), "fan-out", include_untrusted=True)
    assert both["returned"] == 2 and both["untrusted_count"] == 1
    assert "warning" in [e for e in both["episodes"] if e["label"] == UNTRUSTED][0]
    assert eps.similar(scope(case_id="case-1"), "fan-out")["returned"] == 0


def test_own_episode_view_is_full(env):
    cases, mem, eps = env
    ep = eps.seal_and_record(mem, make_case(cases, "case-1"))
    v = episode_view(ep, scope(case_id="case-1"))
    assert v["case_id"] == "case-1" and v["cited_tx_ids"] == [11, 12]


def test_crosscase_counts_only(env, tmp_path):
    cases, mem, eps = env
    eps.seal_and_record(mem, make_case(cases, "case-1", rec="escalate_for_review"))
    eps.seal_and_record(mem, make_case(cases, "case-2", rec="low_priority", accounts=(A, C)))
    with EntityGraph(tmp_path / "memory") as g:
        res = g.crosscase(A, scope(), eps)
        assert res == {
            "account": A,
            "other_sealed_cases": 2,
            "by_recommendation": {"escalate_for_review": 1, "low_priority": 1},
            "untrusted_episodes": 0,
        }
        assert g.crosscase(A, scope(case_id="case-1"), eps)["other_sealed_cases"] == 1


# ---- reflections ---------------------------------------------------------------------------


def test_reflection_is_an_untrusted_candidate_never_promoted(env):
    cases, mem, eps = env
    ep = eps.seal_and_record(mem, make_case(cases, "case-1"))
    s = scope(case_id="case-1")
    r = eps.add_reflection(s, ep["episode_id"], "Pull counterparties first.", ["tx:11"])
    assert r["label"] == UNTRUSTED and r["status"] == "candidate" and r["warning"]
    assert r["derived_from"] == [ep["episode_id"], "tx:11"]
    with pytest.raises(PromotionRefused) as e:
        eps.promote_reflection(r["reflection_id"], "alice")
    assert e.value.code == "untrusted"
    import sqlite3

    with pytest.raises(sqlite3.DatabaseError):
        eps.con.execute("UPDATE reflections SET label = 'trusted'")
    eps.reject_reflection(r["reflection_id"], "alice")
    assert eps.reflections() == [] and len(eps.reflections("rejected")) == 1


def test_reflection_rules(env):
    cases, mem, eps = env
    ep = eps.seal_and_record(mem, make_case(cases, "case-1"))
    with pytest.raises(MemoryDenied):
        eps.add_reflection(scope(case_id="case-2"), ep["episode_id"], "x")
    with pytest.raises(NotFound):  # FARMA: only ids the report actually cited
        eps.add_reflection(scope(case_id="case-1"), ep["episode_id"], "x", ["tx:999"])
    with pytest.raises(ValueError):
        eps.add_reflection(
            scope(case_id="case-1"), ep["episode_id"], "x", ["m-case-0000000000000000"]
        )
    with pytest.raises(MemoryDenied):
        r = eps.add_reflection(scope(case_id="case-1"), ep["episode_id"], "ok")
        eps.reject_reflection(r["reflection_id"], "case_lead:case-1")


def test_episode_never_stores_the_alert_id(env, tmp_path):
    """The alert id is the raw edge_id (a label leak): not in the episode, not in the file."""
    cases, mem, eps = env
    ep = eps.seal_and_record(mem, make_case(cases, "case-1"))
    assert ep["alert_id"] is None
    assert b"4242" not in (tmp_path / "memory" / "episodes.sqlite").read_bytes()
