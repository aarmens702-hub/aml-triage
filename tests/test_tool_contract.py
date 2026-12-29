"""Tool contract (docs/case-and-tools.md, "Tool contract") on all four tool servers: one example
call per description, text and structuredContent on every result (equal on success,
``{"error", "message"}`` on error), concise vs detailed modes (detailed = the default,
unchanged), actionable errors, and no label, edge id or alert id in any mode."""

from __future__ import annotations

import json

import anyio
import polars as pl
import pytest
from mcp import Client

from aml_triage.agent import evidence_server as es
from aml_triage.agent import memory_server as ms
from aml_triage.agent import triage_server as ts
from aml_triage.agent.contract import CONCISE_TX_FIELDS, ERROR_CODES
from aml_triage.agent.server import EvidenceLedger
from aml_triage.agent.server import build_server as build_tx_server
from aml_triage.agent.store import FORBIDDEN_COLUMNS, TxStore, build_agent_view
from aml_triage.case import open_case
from aml_triage.core.memory import TRUSTED, MemoryStore, Scope
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV

# no laundering label, typology, edge id, numeric account id or raw alert id, in any mode
LEAK_KEYS = set(FORBIDDEN_COLUMNS) | {"alert_id"}


@pytest.fixture(scope="module")
def view(tmp_path_factory):
    d = tmp_path_factory.mktemp("contract_fixture")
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
    return open_case(alert_id, root=tmp_path, view=view, alerts=None, cap=4)


@pytest.fixture()
def scores(tmp_path):
    p = tmp_path / "triage_scores.parquet"
    pl.DataFrame(
        {
            "alert_id": [11, 22],
            "detector_score": [0.02, 0.5],
            "reranker_score": [0.01, 0.4],
            "reranker_percentile": [50.0, 100.0],
        }
    ).write_parquet(p)
    return p


def run(server, script):
    async def go():
        async with Client(server) as c:
            return await script(c)

    return anyio.run(go)


def text(res) -> str:
    assert len(res.content) == 1 and res.content[0].type == "text", res
    return res.content[0].text


def check_contract(res) -> dict:
    """Every result: one text block plus structuredContent, consistent. Returns the payload."""
    sc = res.structured_content
    assert isinstance(sc, dict), res
    if res.is_error:
        assert set(sc) == {"error", "message"} and sc["error"] in ERROR_CODES, sc
        assert sc["message"] == text(res)
    else:
        assert json.loads(text(res)) == sc
    return sc


def walk_keys(obj) -> set[str]:
    if isinstance(obj, dict):
        return set(obj) | set().union(*(walk_keys(v) for v in obj.values()))
    if isinstance(obj, list):
        return set().union(*(walk_keys(v) for v in obj)) if obj else set()
    return set()


def tools_of(server) -> dict:
    async def script(c):
        return {t.name: t for t in (await c.list_tools()).tools}

    return run(server, script)


def assert_described(tools: dict) -> None:
    for name, t in tools.items():
        assert t.description and f"Example: {name}(" in t.description, name
        assert t.description.count("Example:") == 1, name


# ---- transaction server --------------------------------------------------------------------


def test_transaction_tools_contract_modes_and_errors(case, view, tmp_path):
    acc = case.alert["from_account"]
    store = TxStore(view, case.cutoff, memory_limit="256MB", threads=1)
    log = tmp_path / "ledger.jsonl"
    server = build_tx_server(store, EvidenceLedger(log))

    async def script(c):
        tools = {t.name: t for t in (await c.list_tools()).tools}
        calls = {
            "summary": ("account_summary", {"account": acc}),
            "lt": ("list_transactions", {"account": acc}),
            "lt_detailed": ("list_transactions", {"account": acc, "response_format": "detailed"}),
            "lt_concise": ("list_transactions", {"account": acc, "response_format": "concise"}),
            "cp": ("counterparties", {"account": acc}),
            "cp_concise": ("counterparties", {"account": acc, "response_format": "concise"}),
            "missing": ("get_transaction", {"tx_id": 10**9}),
            "bad_account": ("list_transactions", {"account": "oops"}),
            "bad_limit": ("list_transactions", {"account": acc, "limit": 51}),
            "bad_format": ("counterparties", {"account": acc, "response_format": "short"}),
        }
        out = {k: await c.call_tool(n, a) for k, (n, a) in calls.items()}
        first = out["lt"].structured_content["transactions"][0]["tx_id"]
        out["one"] = await c.call_tool("get_transaction", {"tx_id": first})
        return tools, out

    try:
        tools, out = run(server, script)
    finally:
        store.close()
    assert_described(tools)
    assert "response_format" in tools["list_transactions"].input_schema["properties"]
    assert "response_format" in tools["counterparties"].input_schema["properties"]
    p = {k: check_contract(r) for k, r in out.items()}
    for k, sc in p.items():
        assert not walk_keys(sc) & LEAK_KEYS, k

    # detailed is the default and unchanged
    assert p["lt"] == p["lt_detailed"] and "response_format" not in p["lt"]
    # concise: same records (ids and both accounts kept, for the gateway filter), fewer fields
    full, short = p["lt"]["transactions"], p["lt_concise"]["transactions"]
    assert [t["tx_id"] for t in short] == [t["tx_id"] for t in full]
    for t_full, t_short in zip(full, short, strict=True):
        assert set(t_short) <= set(CONCISE_TX_FIELDS)
        assert {"tx_id", "from_account", "to_account"} <= set(t_short)
        assert all(t_short[k] == t_full[k] for k in t_short)
    assert len(text(out["lt_concise"])) < len(text(out["lt"]))
    assert p["lt_concise"]["total_matching"] == p["lt"]["total_matching"]
    assert [c["account"] for c in p["cp_concise"]["counterparties"]] == [
        c["account"] for c in p["cp"]["counterparties"]
    ]
    assert set(p["cp_concise"]["counterparties"][0]) == {"account", "n_tx", "last"}

    # not found is an answer, not an error (and its shape is the gateway's out-of-case answer)
    assert p["missing"] == {"found": False, "tx_id": 10**9, "transaction": None}
    assert p["one"]["found"]
    # errors: a code, the problem, and what to do next
    for k in ("bad_account", "bad_limit", "bad_format"):
        assert out[k].is_error and p[k]["error"] == "invalid_argument", k
        assert "Example call: " in p[k]["message"], k
    assert "<bank>:<account>" in p["bad_account"]["message"]
    assert "counterparties" in p["bad_account"]["message"]  # where to get a valid key
    assert "limit" in p["bad_limit"]["message"] and "51" not in p["bad_limit"]["message"]

    # the ledger always logs the full records, whatever the mode
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    concise_line = next(x for x in lines if x["args"].get("response_format") == "concise")
    assert concise_line["records"] and "amount_received" in concise_line["records"][0]
    default_line = next(x for x in lines if x["tool"] == "list_transactions")
    assert "response_format" not in default_line["args"]  # default ledger line unchanged


# ---- evidence server -----------------------------------------------------------------------


def test_evidence_tools_contract_modes_and_errors(case, view):
    acc = case.alert["from_account"]
    tstore = TxStore(view, case.cutoff, memory_limit="256MB", threads=1)
    ledger = EvidenceLedger(case.ledger_dir / "transaction_analyst.jsonl")

    async def analyst(c):
        return await c.call_tool("list_transactions", {"account": acc})

    try:
        run(build_tx_server(tstore, ledger), analyst)
    finally:
        tstore.close()
    store = es.open_store(case, None, None, "256MB", 1)
    server = es.build_server(case, store)

    async def script(c):
        out = {
            "all": await c.call_tool("list_evidence", {}),
            "concise": await c.call_tool("list_evidence", {"response_format": "concise"}),
            "page1": await c.call_tool("list_evidence", {"limit": 1}),
            "missing": await c.call_tool("get_evidence", {"tx_id": 10**9}),
            "bad_draft": await c.call_tool("save_draft", {"draft": "text"}),
            "big_draft": await c.call_tool("save_draft", {"draft": {"x": "y" * 300_000}}),
        }
        first = out["page1"].structured_content["transactions"][0]["tx_id"]
        out["page2"] = await c.call_tool("list_evidence", {"limit": 1, "after_tx_id": first})
        out["one"] = await c.call_tool("get_evidence", {"tx_id": first})
        out["saved"] = await c.call_tool("save_draft", {"draft": {"summary": "ok"}})
        return out

    try:
        tools = tools_of(server)
        out = run(server, script)
    finally:
        store.close()
    assert_described(tools)
    p = {k: check_contract(r) for k, r in out.items()}
    for k, sc in p.items():
        assert not walk_keys(sc) & LEAK_KEYS, k
    full, short = p["all"]["transactions"], p["concise"]["transactions"]
    assert len(full) >= 2 and "response_format" not in p["all"]
    assert [t["tx_id"] for t in short] == [t["tx_id"] for t in full]
    assert all("retrieved_by" not in t and "to_account" in t for t in short)
    # paging: limit + after_tx_id walk the same list; n_transactions is always the total
    assert p["page1"]["truncated"] and p["page1"]["n_transactions"] == p["all"]["n_transactions"]
    assert p["page2"]["transactions"][0]["tx_id"] == full[1]["tx_id"]
    assert p["missing"]["error"] == es.NOT_IN_EVIDENCE and "list_evidence" in p["missing"]["hint"]
    assert p["one"]["found"] and p["saved"]["saved"]
    assert p["bad_draft"]["error"] == "invalid_argument"
    assert p["big_draft"]["error"] == "too_large" and "cite tx_ids" in p["big_draft"]["message"]


# ---- triage server -------------------------------------------------------------------------


def test_triage_tool_contract_and_no_alert_id(scores):
    async def script(c):
        return await c.call_tool("triage_score", {})

    found_srv, missing_srv = ts.build_server(scores, 22), ts.build_server(scores, 99)
    assert_described(tools_of(found_srv))
    found, missing = run(found_srv, script), run(missing_srv, script)
    for res, alert in ((found, 22), (missing, 99)):
        sc = check_contract(res)
        assert not walk_keys(sc) & LEAK_KEYS
        assert f'"{alert}"' not in text(res) and f": {alert}" not in text(res)
    assert missing.structured_content["found"] is False
    assert "without an ML score" in missing.structured_content["hint"]


# ---- memory server -------------------------------------------------------------------------

ACC = "0211050:8088DAF40"
OUT = "0999999:80BADBAD0"


def test_memory_tools_contract_modes_and_errors(tmp_path):
    mstore = MemoryStore(tmp_path / "memory")
    scope = Scope(
        case_id="case-7",
        accounts=frozenset({ACC}),
        agent_id="transaction_analyst:case-7",
        analyst_id="alice",
        session_label=TRUSTED,
    )
    long_note = "Sent on within the hour. " * 40

    async def script(c):
        w = await c.call_tool(
            "memory_write",
            {"layer": "case", "text": long_note, "source": "agent_inference"},
        )
        return {
            "write": w,
            "search": await c.call_tool("memory_search", {"layer": "case", "query": ""}),
            "concise": await c.call_tool(
                "memory_search", {"layer": "case", "query": "", "response_format": "concise"}
            ),
            "stranger": await c.call_tool(
                "memory_search", {"layer": "customer", "query": "", "account": OUT}
            ),
            "missing": await c.call_tool("memory_get", {"item_id": "m-case-0123456789abcdef"}),
            "bad_layer": await c.call_tool("memory_search", {"layer": "secrets", "query": ""}),
        }

    try:
        server = ms.build_server(mstore, scope)
        assert_described(tools_of(server))
        out = run(server, script)
    finally:
        mstore.close()
    p = {k: check_contract(r) for k, r in out.items()}
    full, short = p["search"]["items"][0], p["concise"]["items"][0]
    assert "response_format" not in p["search"] and full["text"] == long_note.strip()
    assert set(short) <= {"item_id", "layer", "label", "display", "warning"}
    assert short["label"] == full["label"] and short["display"].startswith("[TRUSTED] ")
    assert len(short["display"]) == ms.CONCISE_TEXT_CHARS
    assert p["stranger"]["error"] == "not_in_case"
    assert "not in this case" in p["stranger"]["message"]
    assert p["missing"]["error"] == "refused"
    assert p["bad_layer"]["error"] == "invalid_argument"
    assert "Example call: memory_search(" in p["bad_layer"]["message"]
