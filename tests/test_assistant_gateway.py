"""Integration: the orchestrator with real subprocesses for everything but the model.

Each agent run starts the real gateway CLI (``python -m aml_triage.core.gateway``) over stdio, as
the Claude Code CLI would from the MCP config, with real upstreams: the transaction server on the
fixture data, 2A's evidence server on a real case (``aml_triage.case.open_case``), and the Phase 3
memory server. Only the triage server is a stand-in (the fixture has no detector scores). The
model is scripted (FakeSDK in stdio mode). Checks: signed hops accepted by the gateway process,
the lead denied transaction tools, every tool call audited, the chain verifies, citations checked
against the real evidence ledger.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from test_assistant_fakes import PY, FakeSDK, lead_script, write_stdio_fake_server

from aml_triage.agent.store import build_agent_view
from aml_triage.assistant import agents as A
from aml_triage.assistant.orchestrator import Orchestrator, OrchestratorConfig, ToolServers
from aml_triage.core import audit as audit_mod
from aml_triage.core import identity
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV

case_mod = pytest.importorskip("aml_triage.case")


@pytest.fixture(scope="module")
def view(tmp_path_factory):
    d = tmp_path_factory.mktemp("assistant_fixture")
    tx = d / "transactions.parquet"
    convert_transactions(TRANS_CSV, tx)
    v, _ = build_agent_view(tx)
    return v


def _alert_id(view: Path) -> int:
    """An edge_id whose sender has several outgoing payments (so there is something to find)."""
    import duckdb

    m = view.parent / "agent_tx_map.parquet"
    (edge,) = (
        duckdb.connect()
        .execute(
            f"""
        WITH s AS (
          SELECT from_bank, from_account, count(*) n FROM read_parquet('{view}')
          WHERE from_bank || from_account <> to_bank || to_account GROUP BY 1, 2)
        SELECT m.edge_id FROM read_parquet('{view}') v JOIN read_parquet('{m}') m USING (tx_id)
        JOIN s USING (from_bank, from_account)
        WHERE v.from_bank || v.from_account <> v.to_bank || v.to_account
        ORDER BY s.n DESC, v.tx_id DESC LIMIT 1
        """
        )
        .fetchone()
    )
    return int(edge)


class FixtureServers(ToolServers):
    """Real tx/evidence/memory servers; a stand-in triage server (no scores on the fixture)."""

    def __init__(self, view: Path, fake: Path, memory_dir: Path):
        super().__init__(PY, view, memory_dir)
        self.fake = fake

    def command(self, name, **kw):
        if name == "triage":
            return [PY, str(self.fake), "triage"]
        cmd = super().command(name, **kw)
        if name == "tx":
            cmd += ["--threads", "1", "--memory", "256MB"]
        if name == "evidence":
            cmd += ["--tx", str(self.agent_view), "--threads", "1", "--memory", "256MB"]
        if name in ("obligations", "analytics"):
            cmd += ["--tx", str(self.agent_view), "--threads", "1", "--memory", "256MB"]
        return cmd


async def analyst(agent):
    alert = json.loads(
        agent.record.prompt.split("Flagged transaction (alert):\n", 1)[1].split("\n\n")[0]
    )
    text, err = await agent.call("list_transactions", {"account": alert["from_account"]})
    assert not err, text
    await agent.call("account_summary", {"account": alert["from_account"]})
    return {
        "accounts": [{"account": alert["from_account"], "role": "originator", "note": "sender"}],
        "flows": [],
        "candidate_typology": "fan-out",
        "cited_tx_ids": [],
        "summary": "sender history",
        "gaps": [],
    }


async def pattern(agent):
    text, err = await agent.call("list_evidence")
    assert not err, text
    return {"typology": "fan-out", "confidence": 0.5, "supporting_tx_ids": [], "reasoning": "r"}


async def writer(agent):
    text, err = await agent.call("list_evidence")
    assert not err, text
    txs = json.loads(text)["transactions"][:2]
    fields = ("amount_paid", "payment_currency", "to_account", "timestamp")
    return {
        "typology": "fan-out",
        "narrative": " ".join(f"[tx:{t['tx_id']}] {t['amount_paid']}." for t in txs),
        "cited_evidence": [{"tx_id": t["tx_id"], **{f: t[f] for f in fields}} for t in txs],
    }


async def verifier(agent):
    text, err = await agent.call("get_transaction", {"tx_id": 1})
    return {"typology": "fan-out", "issues": [], "checked_tx_ids": [1]}


async def nosy_lead(agent):
    text, err = await agent.call("list_transactions", {"account": "x"})
    assert err and "DENIED" in text
    return await lead_script(agent)


def test_orchestrator_with_real_gateway_processes(tmp_path, view):
    keys = tmp_path / "keys"
    authority = identity.Authority(keys, require_signed_hops=True)
    fake = write_stdio_fake_server(tmp_path)
    cfg = OrchestratorConfig(
        cases_root=tmp_path / "cases",
        agent_view=view,
        key_dir=keys,
        tracing_global=False,
        memory_dir=tmp_path / "memory",
    )
    scripts = {
        "case_lead": nosy_lead,
        "transaction_analyst": analyst,
        "pattern_specialist": pattern,
        "report_writer": writer,
        "verifier": verifier,
    }
    sdk = FakeSDK(authority, scripts, mode="stdio")

    def open_(alert_id):
        return case_mod.open_case(alert_id, root=cfg.cases_root, view=view, alerts=None)

    orch = Orchestrator(
        cfg,
        open_case=open_,
        query_fn=sdk,
        authority=authority,
        tool_servers=FixtureServers(view, fake, tmp_path / "memory"),
    )
    result = anyio.run(orch.investigate, _alert_id(view))
    r = result.report

    # every agent's gateway accepted its signed hop and served its role's tools
    for rec in sdk.records:
        spec = A.ROLES[rec.role]
        served_by_memory = {f"mcp__aml__{t}" for t in A.MEMORY_V2_TOOLS}
        non_memory = {
            t for t in spec.allowed_tools if "__memory_" not in t and t not in served_by_memory
        }
        assert non_memory <= set(rec.offered) <= set(spec.allowed_tools), rec.role
    # evidence-backed draft passes the deterministic checker
    assert r["checks"][0]["ok"], r["checks"]
    assert r["cited_evidence"] and all(c["in_ledger"] for c in r["cited_evidence"])
    assert r["recommendation"] in A.RECOMMENDATIONS
    # audit: every gateway tool call has a record, the chain verifies, the lead's try is denied
    au = r["audit"]
    assert au["chain_ok"] and audit_mod.verify(result.case_dir / "audit.jsonl").ok
    assert au["every_call_audited"], au["by_agent"]
    n_calls = sum(1 for rec in sdk.records for t, *_ in rec.results if t != "delegate")
    # the orchestrator's own calls, each through a real gateway process: the duty check, and
    # the low-priority gate when the Python fail-safe left low priority standing
    gate = r["low_priority_gate"]
    assert [ns.agent_id for ns in sdk.direct] == ["case_lead:duty-check"] + (
        ["case_lead:low-priority"] if gate else []
    )
    assert au["n_tool_call_events"] == n_calls + len(sdk.direct)
    # the real obligations server answered (checked, or "NOT checked" if the Lean binary is
    # missing); either way the result is typed and the report says so
    ob = r["obligations"]
    assert ob["agent_id"] == "case_lead:duty-check" and ob["decision"] == "allow"
    assert ob["duties_checked"] or "NOT checked" in (ob["error"] or "")
    assert ("case_lead", "list_transactions") in {(d["agent_id"], d["tool"]) for d in au["denials"]}
    assert (result.case_dir / "ledger" / "transaction_analyst.jsonl").exists()
    assert r["memory"]["sealed"] is True


# ---- the low-priority gate through a real gateway process (docs/core-gateway.md) ---------------


@pytest.mark.parametrize(
    ("triage", "obligations", "allowed", "rule"),
    [
        ({"reranker_percentile": 42.0}, {}, True, None),
        ({"reranker_percentile": 95.0}, {}, False, "triage-blocks-low-priority"),
        ({}, {}, False, "triage-blocks-low-priority"),  # unknown percentile = top decile
        (
            {"reranker_percentile": 42.0},
            {"duties": [{"id": "lctr-1", "duty": "LCTR", "transaction_ids": [1]}]},
            False,
            "duty-blocks-low-priority",
        ),
    ],
    ids=["allowed", "top-decile", "no-percentile", "open-duty"],
)
def test_low_priority_gate_through_the_real_gateway(tmp_path, triage, obligations, allowed, rule):
    import test_assistant_fakes as F

    from aml_triage.assistant import duties as D
    from aml_triage.assistant.orchestrator import _CaseRun

    keys = tmp_path / "keys"
    authority = identity.Authority(keys, require_signed_hops=True)
    cfg = OrchestratorConfig(cases_root=tmp_path / "cases", key_dir=keys, tracing_global=False)
    orch = Orchestrator(cfg, open_case=lambda a: F.FakeCase(), authority=authority)

    async def go():
        import anyio as _anyio

        cr = _CaseRun(orch, 4242)
        cr._lock = _anyio.Lock()
        cr.case = F.FakeCase()
        cr.attach()
        cr.obligations = D.summarise({**F.OBLIGATIONS_RESULT, **obligations})
        gate = await cr.low_priority_gate(triage)
        cr.end_run()
        return cr, gate

    cr, gate = anyio.run(go)
    assert gate["ran"] and gate["allowed"] is allowed, gate
    if rule:
        assert rule in gate["policy_reasons"] and gate["source"].startswith("policy:")
    facts = json.loads((cr.case_dir / "case_facts.json").read_text())
    assert facts["mac"].startswith("hmac-sha256:") and facts["case_id"] == "case-test-1"
    calls = [
        json.loads(x) for x in (cr.case_dir / "audit.jsonl").read_text().splitlines()
        if json.loads(x).get("type") == "tool_call"
    ]  # fmt: skip
    assert [(c["agent_id"], c["tool"]) for c in calls] == [
        ("case_lead:low-priority", "recommend_low_priority")
    ]
    assert calls[0]["decision"] == ("allow" if allowed else "deny")
