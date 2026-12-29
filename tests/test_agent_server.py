"""Tool server: past-only cutoff, labels unreachable, 50-record cap + truncated flag, ledger."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import anyio
import duckdb
import polars as pl
import pytest
from mcp import Client

from aml_triage.agent.server import TOOL_NAMES, EvidenceLedger, build_server
from aml_triage.agent.store import (
    ALLOWED_COLUMNS,
    FORBIDDEN_COLUMNS,
    MAX_RECORDS,
    TxStore,
    alias_lookup,
    build_agent_view,
)
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV

LEAK_KEYS = {"is_laundering", "label", "typology", "attempt_id", "edge_id", "from_id", "to_id"}


@pytest.fixture(scope="module")
def fixture_view(tmp_path_factory):
    d = tmp_path_factory.mktemp("agent_fixture")
    tx = d / "transactions.parquet"
    convert_transactions(TRANS_CSV, tx)
    view, mp = build_agent_view(tx)
    return {"tx": tx, "view": view, "map": mp}


def _busiest(view: Path) -> tuple[str, datetime]:
    """Busiest sender account and the median timestamp of its activity."""
    con = duckdb.connect()
    (acc,) = con.execute(
        f"SELECT from_bank || ':' || from_account FROM read_parquet('{view}') "
        "GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1"
    ).fetchone()
    b, a = acc.split(":")
    (mid,) = con.execute(
        f"SELECT quantile_disc(timestamp, 0.5) FROM read_parquet('{view}') "
        "WHERE (from_bank = ? AND from_account = ?) OR (to_bank = ? AND to_account = ?)",
        [b, a, b, a],
    ).fetchone()
    return acc, mid


def _walk_keys(obj) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(k)
            keys |= _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            keys |= _walk_keys(v)
    return keys


# ---- view construction -------------------------------------------------------------------


def test_agent_view_has_no_label_or_row_order_columns(fixture_view):
    cols = pl.read_parquet_schema(fixture_view["view"]).keys()
    assert tuple(cols) == ALLOWED_COLUMNS
    assert not FORBIDDEN_COLUMNS.intersection(cols)
    # the map is the only place edge_id lives
    assert set(pl.read_parquet_schema(fixture_view["map"]).keys()) == {"tx_id", "edge_id"}


def test_tx_id_follows_time_not_file_order(fixture_view):
    v = pl.read_parquet(fixture_view["view"]).sort("tx_id")
    assert v["tx_id"].to_list() == list(range(1, v.height + 1))
    assert v["timestamp"].is_sorted()
    m = pl.read_parquet(fixture_view["map"])
    assert m["edge_id"].n_unique() == m.height == v.height
    # the raw file is not time-sorted, so edge_id order must differ from tx_id order
    assert m.sort("tx_id")["edge_id"].to_list() != sorted(m["edge_id"].to_list())


def test_store_refuses_a_file_with_labels(fixture_view):
    with pytest.raises(ValueError, match="must not see"):
        TxStore(fixture_view["tx"], cutoff=None)


# ---- cutoff ---------------------------------------------------------------------------------


def test_cutoff_is_enforced_by_every_tool(fixture_view):
    acc, cutoff = _busiest(fixture_view["view"])
    past = TxStore(fixture_view["view"], cutoff)
    full = TxStore(fixture_view["view"], None)
    try:
        lp = past.list_transactions(acc, "both")
        lf = full.list_transactions(acc, "both")
        assert 0 < lp["total_matching"] < lf["total_matching"]
        assert all(t["timestamp"] <= cutoff.strftime("%Y-%m-%d %H:%M") for t in lp["transactions"])

        sp = past.account_summary(acc)
        assert sp["last_seen"] <= cutoff.strftime("%Y-%m-%d %H:%M")
        assert sp["n_sent"] + sp["n_received"] <= lp["total_matching"] + sp["n_self_transfers"]

        for c in past.counterparties(acc, "both")["counterparties"]:
            assert c["last"] <= cutoff.strftime("%Y-%m-%d %H:%M")

        future = [
            t for t in lf["transactions"] if t["timestamp"] > cutoff.strftime("%Y-%m-%d %H:%M")
        ]
        assert future
        got = past.get_transaction(future[0]["tx_id"])
        assert got == {"found": False, "tx_id": future[0]["tx_id"], "transaction": None}
        assert full.get_transaction(future[0]["tx_id"])["found"]
        # a transaction exactly at the cutoff is visible (timestamp <= cutoff)
        at = full._rows("SELECT tx_id FROM tx WHERE timestamp = ? LIMIT 1", [cutoff])[0]["tx_id"]
        assert past.get_transaction(at)["found"]
    finally:
        past.close()
        full.close()


def test_counterparty_filter_and_paging(fixture_view):
    acc, _ = _busiest(fixture_view["view"])
    s = TxStore(fixture_view["view"], None)
    try:
        cps = s.counterparties(acc, "out")["counterparties"]
        cp = next(c for c in cps if c["account"] != acc)
        r = s.list_transactions(acc, "out", counterparty=cp["account"])
        assert r["total_matching"] == cp["n_sent_to"]
        assert all(t["to_account"] == cp["account"] for t in r["transactions"])

        first = s.list_transactions(acc, "both", limit=3)
        nxt = s.list_transactions(
            acc, "both", limit=3, before_tx_id=min(t["tx_id"] for t in first["transactions"])
        )
        ids1 = {t["tx_id"] for t in first["transactions"]}
        ids2 = {t["tx_id"] for t in nxt["transactions"]}
        assert not ids1 & ids2 and max(ids2) < min(ids1)
        with pytest.raises(ValueError):
            s.account_summary("no-colon-here")
    finally:
        s.close()


# ---- 50 cap ---------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def hub_view(tmp_path_factory):
    """One hub account with 120 outgoing payments to 70 distinct payees (needs the cap)."""
    d = tmp_path_factory.mktemp("hub")
    start = datetime(2022, 9, 1)
    rows = []
    for i in range(120):
        rows.append(
            {
                # edge_id deliberately not in time order
                "edge_id": (i * 37) % 120,
                "timestamp": start + timedelta(minutes=10 * i),
                "ts": 0,
                "from_id": 0,
                "to_id": 1 + i % 70,
                "from_bank": "010",
                "from_account": "80HUB0001",
                "to_bank": "020",
                "to_account": f"80P{i % 70:06d}",
                "amount_received": 100.0 + i,
                "receiving_currency": "US Dollar",
                "amount_paid": 100.0 + i,
                "payment_currency": "US Dollar",
                "payment_format": "ACH",
                "is_laundering": i % 2,
            }
        )
    tx = d / "transactions.parquet"
    pl.DataFrame(rows).with_columns(pl.col("is_laundering").cast(pl.Int8)).write_parquet(tx)
    view, _ = build_agent_view(tx)
    return view


def test_fifty_record_cap_and_truncated_flag(hub_view):
    al = alias_lookup(hub_view)
    hub, p1 = al["010:80HUB0001"], al["020:80P000001"]
    s = TxStore(hub_view, None)
    try:
        r = s.list_transactions(hub, "out", limit=500)
        assert r["returned"] == MAX_RECORDS == len(r["transactions"])
        assert r["total_matching"] == 120 and r["truncated"] is True
        ts = [t["timestamp"] for t in r["transactions"]]
        assert ts == sorted(ts, reverse=True)  # newest first
        small = s.list_transactions(hub, "out", limit=10)
        assert small["returned"] == 10 and small["truncated"]
        c = s.counterparties(hub, "out")
        assert c["total_counterparties"] == 70 and c["returned"] == 50 and c["truncated"]
        one = s.list_transactions(hub, "out", counterparty=p1)
        assert one["total_matching"] == 2 and one["truncated"] is False
    finally:
        s.close()


# ---- over the MCP protocol ------------------------------------------------------------------


def test_mcp_tools_labels_unreachable_and_ledger(fixture_view, tmp_path):
    acc, cutoff = _busiest(fixture_view["view"])
    store = TxStore(fixture_view["view"], cutoff)
    log = tmp_path / "ledger.jsonl"
    server = build_server(store, EvidenceLedger(log))

    async def go():
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            assert {t.name for t in tools} == set(TOOL_NAMES)
            for t in tools:
                assert t.annotations and t.annotations.read_only_hint
                props = set((t.input_schema or {}).get("properties", {}))
                assert not props & LEAK_KEYS, (t.name, props)
            outs = []
            for name, args in [
                ("account_summary", {"account": acc}),
                ("list_transactions", {"account": acc, "direction": "both"}),
                ("counterparties", {"account": acc, "direction": "in"}),
            ]:
                res = await client.call_tool(name, args)
                assert not res.is_error, res
                outs.append(res.structured_content)
            first_id = outs[1]["transactions"][0]["tx_id"]
            res = await client.call_tool("get_transaction", {"tx_id": first_id})
            outs.append(res.structured_content)
            assert res.structured_content["found"]
            # cap enforced at the protocol boundary too
            bad = await client.call_tool("list_transactions", {"account": acc, "limit": 51})
            assert bad.is_error
            # malformed account -> readable tool error, not a crash
            bad = await client.call_tool("account_summary", {"account": "oops"})
            assert bad.is_error and "<bank>:<account>" in bad.content[0].text
            # extra argument names cannot reach columns
            res = await client.call_tool("list_transactions", {"account": acc, "is_laundering": 1})
            outs.append(res.structured_content)
            return outs

    try:
        outs = anyio.run(go)
    finally:
        store.close()
    for o in outs:
        if o is not None:
            assert not _walk_keys(o) & LEAK_KEYS
    calls = [json.loads(x) for x in log.read_text().splitlines()]
    by_tool = {c["tool"] for c in calls}
    assert by_tool == set(TOOL_NAMES)
    lt = next(c for c in calls if c["tool"] == "list_transactions" and not c.get("error"))
    assert lt["returned_tx_ids"] and lt["truncated"] in (True, False)
    assert any(c.get("error") for c in calls)


def test_parallel_tool_calls_share_the_store_safely(hub_view):
    """Haiku sends several tool calls in one turn; the MCP server runs them in worker threads
    against one DuckDB connection. Every call must succeed and match a serial call."""
    from concurrent.futures import ThreadPoolExecutor

    acct, _ = _busiest(hub_view)
    s = TxStore(hub_view, None)
    serial = s.list_transactions(acct, "out")
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(s.list_transactions, acct, "out") for _ in range(24)]
        futs += [pool.submit(s.counterparties, acct, "out") for _ in range(24)]
        futs += [pool.submit(s.account_summary, acct) for _ in range(24)]
        results = [f.result() for f in futs]
    assert all(r == serial for r in results[:24])
