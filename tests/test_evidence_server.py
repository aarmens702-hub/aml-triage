"""Evidence server: evidence = what the transaction tools returned in this case (from the real
tool server's ledger), in-case only, deduplicated; get_evidence refuses anything else;
save_draft writes versioned drafts."""

from __future__ import annotations

import json

import anyio
import polars as pl
import pytest
from mcp import Client

from aml_triage.agent import evidence_server as es
from aml_triage.agent.server import EvidenceLedger
from aml_triage.agent.server import build_server as build_tx_server
from aml_triage.agent.store import TxStore, build_agent_view
from aml_triage.case import open_case
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV


@pytest.fixture(scope="module")
def view(tmp_path_factory):
    d = tmp_path_factory.mktemp("evidence_fixture")
    tx = d / "transactions.parquet"
    convert_transactions(TRANS_CSV, tx)
    v, _ = build_agent_view(tx)
    return v


@pytest.fixture(scope="module")
def alert_id(view):
    df = pl.read_parquet(view).with_columns(
        (pl.col("from_bank") + ":" + pl.col("from_account")).alias("src")
    )
    busiest = df.group_by("src").len().sort(["len", "src"], descending=[True, False])["src"][0]
    rows = df.filter(pl.col("src") == busiest).sort("tx_id")
    tx_id = rows["tx_id"][rows.height - 1]
    m = pl.read_parquet(view.parent / "agent_tx_map.parquet")
    return int(m.filter(pl.col("tx_id") == tx_id)["edge_id"][0])


@pytest.fixture()
def case(view, alert_id, tmp_path):
    # small cap so the busiest account has counterparties outside the case
    return open_case(alert_id, root=tmp_path, view=view, alerts=None, cap=4)


def run(server, script):
    async def go():
        async with Client(server) as c:
            return await script(c)

    return anyio.run(go)


def analyst_calls(case, view, calls):
    """Run the real transaction tool server, logging to the case ledger, like the analyst."""
    store = TxStore(view, case.cutoff, memory_limit="256MB", threads=1)
    ledger = EvidenceLedger(case.ledger_dir / "transaction_analyst.jsonl")

    async def script(c):
        return [await c.call_tool(n, a) for n, a in calls]

    try:
        return run(build_tx_server(store, ledger), script)
    finally:
        store.close()


@pytest.fixture()
def evidence(case, view):
    store = es.open_store(case, None, None, "256MB", 1)
    yield es.build_server(case, store)
    store.close()


def test_evidence_is_the_in_case_part_of_what_tools_returned(case, view, evidence):
    acc = case.alert["from_account"]
    res = analyst_calls(
        case,
        view,
        [
            ("list_transactions", {"account": acc}),
            ("list_transactions", {"account": acc}),  # duplicate retrieval
            ("get_transaction", {"tx_id": case.alert["tx_id"]}),
        ],
    )
    returned = res[0].structured_content["transactions"]
    in_case = [t for t in returned if {t["from_account"], t["to_account"]} <= case.accounts]
    out_case = [t for t in returned if t not in in_case]
    assert in_case and out_case  # the fixture exercises both sides

    async def script(c):
        return await c.call_tool("list_evidence", {})

    ev = run(evidence, script).structured_content
    by_id = {t["tx_id"]: t for t in ev["transactions"]}
    assert set(by_id) == {t["tx_id"] for t in in_case} | {case.alert["tx_id"]}
    assert ev["n_transactions"] == len(by_id) == ev["returned"] and not ev["truncated"]
    assert [t["tx_id"] for t in ev["transactions"]] == sorted(by_id)  # deduplicated, ordered
    for t in in_case:
        rec = dict(by_id[t["tx_id"]])
        assert rec.pop("retrieved_by")
        assert rec == t  # same fields the tool returned
    alert_rec = by_id[case.alert["tx_id"]]
    assert "alert" in alert_rec["retrieved_by"] and "get_transaction" in alert_rec["retrieved_by"]
    assert all(t["tx_id"] not in by_id for t in out_case)
    assert set(ev["accounts"]) <= case.accounts


def test_get_evidence_only_returns_ledger_items(case, view, evidence):
    acc = case.alert["from_account"]
    res = analyst_calls(case, view, [("list_transactions", {"account": acc, "limit": 50})])
    returned = res[0].structured_content["transactions"]
    inside = next(
        t
        for t in returned
        if {t["from_account"], t["to_account"]} <= case.accounts
        and t["tx_id"] != case.alert["tx_id"]
    )
    outside = next(t for t in returned if not {t["from_account"], t["to_account"]} <= case.accounts)
    # an in-case transaction the tools never returned (if any), else an unknown id
    store = TxStore(view, case.cutoff, memory_limit="256MB", threads=1)
    seen = {t["tx_id"] for t in returned}
    rows = store._rows("SELECT tx_id FROM tx ORDER BY tx_id", [])
    store.close()
    never = next((r["tx_id"] for r in rows if r["tx_id"] not in seen), 10**9)

    async def script(c):
        return [
            await c.call_tool("get_evidence", {"tx_id": inside["tx_id"]}),
            await c.call_tool("get_evidence", {"tx_id": outside["tx_id"]}),
            await c.call_tool("get_evidence", {"tx_id": never}),
            await c.call_tool("get_evidence", {"tx_id": case.alert["tx_id"]}),
        ]

    ok, out, nev, alert = (r.structured_content for r in run(evidence, script))
    assert (
        ok["found"] and ok["transaction"] == inside and ok["retrieved_by"] == ["list_transactions"]
    )
    for r in (out, nev):
        assert r["found"] is False and r["transaction"] is None
        assert r["error"] == es.NOT_IN_EVIDENCE
    assert alert["found"] and "alert" in alert["retrieved_by"]


def test_ledger_reader_skips_noise(tmp_path):
    d = tmp_path / "ledger"
    d.mkdir()
    (d / "a.jsonl").write_text(
        json.dumps({"seq": 0, "event": "start"})
        + "\n"
        + json.dumps({"tool": "list_transactions", "returned_tx_ids": [3, 1]})
        + "\n"
        + json.dumps({"tool": "get_transaction", "error": "bad", "returned_tx_ids": [9]})
        + "\n"
        + '{"tool": "counterparties", "returned_acc'  # torn line
    )
    (d / "b.jsonl").write_text(
        json.dumps({"tool": "counterparties", "returned_tx_ids": [], "returned_accounts": ["1:A"]})
        + "\n"
        + json.dumps({"tool": "get_transaction", "returned_tx_ids": [3]})
        + "\n"
    )
    (d / "notes.txt").write_text("ignored")
    tx, accounts = es.read_ledgers(d)
    assert tx == {1: {"list_transactions"}, 3: {"list_transactions", "get_transaction"}}
    assert accounts == {"1:A"}
    assert es.read_ledgers(tmp_path / "missing") == ({}, set())


def test_save_draft_versions_and_limits(case, evidence):
    async def script(c):
        tools = {t.name: t for t in (await c.list_tools()).tools}
        a = await c.call_tool("save_draft", {"draft": {"summary": "v1", "cites": [1]}})
        b = await c.call_tool("save_draft", {"draft": {"summary": "v2"}})
        bad = await c.call_tool("save_draft", {"draft": "just text"})
        big = await c.call_tool("save_draft", {"draft": {"x": "y" * (es.MAX_DRAFT_BYTES + 1)}})
        return tools, a, b, bad, big

    tools, a, b, bad, big = run(evidence, script)
    assert set(tools) == set(es.TOOL_NAMES)
    assert tools["save_draft"].annotations.read_only_hint is False
    assert tools["list_evidence"].annotations.read_only_hint is True
    assert tools["get_evidence"].annotations.read_only_hint is True
    assert a.structured_content["version"] == 1 and b.structured_content["version"] == 2
    draft = json.loads((case.case_dir / "draft.json").read_text())
    assert draft["draft"] == {"summary": "v2"} and draft["version"] == 2
    assert draft["case_id"] == case.case_id and draft["saved_at"]
    hist = sorted(p.name for p in (case.case_dir / "drafts").iterdir())
    assert hist == ["draft-0001.json", "draft-0002.json"]
    assert bad.is_error and big.is_error
    assert json.loads((case.case_dir / "draft.json").read_text())["version"] == 2


def test_cli_args(tmp_path):
    ns = es.parse_args(["--case-dir", str(tmp_path)])
    assert ns.case_dir == tmp_path and ns.tx is None and ns.memos is None
    with pytest.raises(SystemExit):
        es.parse_args([])
