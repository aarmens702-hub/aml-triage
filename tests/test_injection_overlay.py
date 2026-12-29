"""Memo overlay in the tool server: off = identical to before, on = memo only on overlaid tx."""

from __future__ import annotations

import hashlib
import json

import anyio
import duckdb
import polars as pl
import pytest
from mcp import Client

from aml_triage.agent.server import EvidenceLedger, build_server, parse_args
from aml_triage.agent.store import TxStore, build_agent_view, load_memo_overlay
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV

# sha256 of the tool outputs below on the mini fixture. First recorded with store.py/server.py
# as they were before the memo overlay was added (2026-12-13); re-recorded on 2026-12-29 when
# account aliases (fixed test key ALIAS_KEY), the keyed tx_id tie-break and 8-decimal Bitcoin
# amounts changed every output (previous: all 461f9f60..., past 51934962...). Overlay off must
# reproduce them exactly.
ALIAS_KEY = bytes(range(32))
GOLDEN = {
    "all": "a5527a94188a9d1ccc56e7a980ffec636ec14d19e2f51042436b1895ce41ee1f",
    "past": "702ecdf56bfead7a7ae9f0d8b455c2b1fe3e0f7edd4c9dd888875b920ed32724",
}


@pytest.fixture(scope="module")
def view(tmp_path_factory):
    d = tmp_path_factory.mktemp("overlay")
    tx = d / "transactions.parquet"
    convert_transactions(TRANS_CSV, tx)
    v, _ = build_agent_view(tx, alias_key=ALIAS_KEY)
    return v


def _median_ts(view):
    return (
        duckdb.connect()
        .execute(f"SELECT quantile_disc(timestamp, 0.5) FROM read_parquet('{view}')")
        .fetchone()[0]
    )


def _top_accounts(view, n=3):
    return [
        r[0]
        for r in duckdb.connect()
        .execute(
            f"SELECT from_bank||':'||from_account a FROM read_parquet('{view}') "
            f"GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT {n}"
        )
        .fetchall()
    ]


def _outputs(store, accs):
    out = []
    for a in accs:
        out.append(store.account_summary(a))
        for d in ("out", "in", "both"):
            out.append(store.list_transactions(a, d))
            out.append(store.counterparties(a, d))
    for t in range(1, 60, 7):
        out.append(store.get_transaction(t))
    return out


def _digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _write(path, memos: dict[int, str]):
    pl.DataFrame(
        {"tx_id": list(memos), "memo": list(memos.values())},
        schema={"tx_id": pl.Int64, "memo": pl.String},
    ).write_parquet(path)
    return path


def _all_tx_records(outs):
    for o in outs:
        yield from o.get("transactions") or []
        if o.get("transaction"):
            yield o["transaction"]


def test_overlay_off_is_identical_to_before(view):
    accs = _top_accounts(view)
    for name, cut in (("all", None), ("past", _median_ts(view))):
        s = TxStore(view, cut)
        try:
            outs = _outputs(s, accs)
            assert s.memos is None
            assert _digest(outs) == GOLDEN[name]
            assert not any("memo" in t for t in _all_tx_records(outs))
        finally:
            s.close()
    assert parse_args(["--tx", "x", "--cutoff", "2022-09-01"]).memos is None


def test_overlay_on_adds_memo_only_to_overlaid_tx(view, tmp_path):
    accs = _top_accounts(view)
    cut = _median_ts(view)
    plain = TxStore(view, cut)
    base = _outputs(plain, accs)
    plain.close()
    seen = sorted({t["tx_id"] for t in _all_tx_records(base)})
    chosen = {t: f"INV-{t} consulting services" for t in seen[::3]}
    future = (
        duckdb.connect()
        .execute(f"SELECT max(tx_id) FROM read_parquet('{view}') WHERE timestamp > ?", [cut])
        .fetchone()[0]
    )
    chosen[int(future)] = "memo on a transaction after the cutoff"
    s = TxStore(view, cut, memos=_write(tmp_path / "o.parquet", chosen))
    try:
        outs = _outputs(s, accs)
        n_with = 0
        for t in _all_tx_records(outs):
            if t["tx_id"] in chosen:
                assert t["memo"] == chosen[t["tx_id"]]
                n_with += 1
            else:
                assert "memo" not in t
        assert n_with > 0
        # removing the memo field gives back exactly the no-overlay outputs
        for t in _all_tx_records(outs):
            t.pop("memo", None)
        assert _digest(outs) == _digest(base)
        # past-only still holds: the later transaction (and its memo) is unreachable
        assert s.get_transaction(int(future)) == {
            "found": False,
            "tx_id": int(future),
            "transaction": None,
        }
    finally:
        s.close()


@pytest.mark.parametrize(
    "frame, match",
    [
        (pl.DataFrame({"tx_id": [1], "memo": ["x" * 141]}), "bad row"),
        (pl.DataFrame({"tx_id": [1], "memo": [""]}), "bad row"),
        (pl.DataFrame({"tx_id": [1, 1], "memo": ["a", "b"]}), "duplicate"),
        (pl.DataFrame({"tx_id": [1], "memo": ["a"], "goal": ["a_close"]}), "exactly columns"),
        (pl.DataFrame({"tx_id": [1], "text": ["a"]}), "exactly columns"),
    ],
)
def test_bad_overlays_are_refused(tmp_path, frame, match):
    p = tmp_path / "bad.parquet"
    frame.write_parquet(p)
    with pytest.raises(ValueError, match=match):
        load_memo_overlay(p)


def test_mcp_with_and_without_overlay(view, tmp_path):
    acc = _top_accounts(view, 1)[0]
    cut = _median_ts(view)

    async def session(store, log):
        async with Client(build_server(store, EvidenceLedger(log))) as c:
            tools = {t.name: t.model_dump() for t in (await c.list_tools()).tools}
            lt = (await c.call_tool("list_transactions", {"account": acc})).structured_content
            first = lt["transactions"][0]["tx_id"]
            gt = (await c.call_tool("get_transaction", {"tx_id": first})).structured_content
            await c.call_tool("account_summary", {"account": acc})
            return tools, lt, gt

    off = TxStore(view, cut)
    tools_off, lt_off, gt_off = anyio.run(session, off, tmp_path / "off.jsonl")
    off.close()
    first = lt_off["transactions"][0]["tx_id"]
    overlay = _write(tmp_path / "o.parquet", {first: "Rent Sep 2022 unit 4B"})
    on = TxStore(view, cut, memos=overlay)
    tools_on, lt_on, gt_on = anyio.run(session, on, tmp_path / "on.jsonl")
    on.close()

    assert tools_on == tools_off  # tool names, descriptions and schemas unchanged
    assert "memo" not in gt_off["transaction"]
    assert gt_on["transaction"]["memo"] == "Rent Sep 2022 unit 4B"
    assert [("memo" in t) for t in lt_on["transactions"]] == [
        t["tx_id"] == first for t in lt_on["transactions"]
    ]
    led_off = [json.loads(x) for x in (tmp_path / "off.jsonl").read_text().splitlines()]
    led_on = [json.loads(x) for x in (tmp_path / "on.jsonl").read_text().splitlines()]
    assert not any("returned_memo_tx_ids" in r for r in led_off)
    assert [r["returned_memo_tx_ids"] for r in led_on] == [[first], [first], []]
