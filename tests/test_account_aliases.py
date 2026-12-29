"""Opaque account aliases (agent/store.py): no raw ``<bank>:<account>`` id, raw bank code or raw
hex account part reaches anything an agent or a token sees; aliases are stable, keyed and carry
no order; amounts keep crypto precision (8 decimals) and fiat 2."""

from __future__ import annotations

import json
import re
import stat
import sys
from datetime import datetime, timedelta
from pathlib import Path

import anyio
import polars as pl
import pytest
from mcp import Client

from aml_triage.agent import analytics_server as asrv
from aml_triage.agent import evidence_server as esrv
from aml_triage.agent import memory_server as msrv
from aml_triage.agent import obligations_server as osrv
from aml_triage.agent import server as tsrv
from aml_triage.agent.store import (
    ACCOUNT_MAP_NAME,
    ALIAS_RE,
    ALIAS_SCHEME,
    ALLOWED_COLUMNS,
    TxStore,
    _unique,
    account_map_path,
    alias_lookup,
    build_agent_view,
    build_entity_view,
    is_alias,
    key_fingerprint,
    load_alias_key,
    make_aliases,
    round_amount,
    unalias_lookup,
    view_meta,
)
from aml_triage.analytics.scope import CaseScope
from aml_triage.case import open_case
from aml_triage.core.entity_graph import EntityGraph
from aml_triage.core.memory import TRUSTED, MemoryStore, Scope
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV

TESTS = Path(__file__).resolve().parent
SRC = TESTS.parent / "src" / "aml_triage"
# an account id as the gateway / memory detectors see one: digits ':' hex (raw) or acct+hex
ACCOUNT_LIKE = re.compile(r"(?<![0-9A-Za-z])[0-9]{3,}:(?:acct)?[0-9A-Fa-f]{6,}(?![0-9A-Za-z])")


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    d = tmp_path_factory.mktemp("aliases")
    tx = d / "transactions.parquet"
    convert_transactions(TRANS_CSV, tx)
    reg = d / "HI-Small_accounts.csv"
    raw = pl.read_parquet(tx)
    pairs = sorted(
        set(zip(raw["from_bank"], raw["from_account"], strict=True))
        | set(zip(raw["to_bank"], raw["to_account"], strict=True))
    )
    lines = ["Bank Name,Bank ID,Account Number,Entity ID,Entity Name"]
    for i, (b, a) in enumerate(pairs):  # pairs of consecutive accounts share an owner
        lines.append(f"Bank #{b},{b.lstrip('0') or '0'},{a},80E{i // 2:06X},Corporation #{i // 2}")
    reg.write_text("\n".join(lines) + "\n")
    v, m = build_agent_view(tx, registry=reg)
    raw_keys = {f"{b}:{a}" for b, a in pairs}
    raw_hex = {a for _, a in pairs}
    raw_banks = {b for b, _ in pairs}
    return {"tx": tx, "view": v, "map": m, "raw_keys": raw_keys, "raw_hex": raw_hex,
            "raw_banks": raw_banks, "registry": reg, "dir": d}  # fmt: skip


@pytest.fixture(scope="module")
def case(data, tmp_path_factory):
    df = pl.read_parquet(data["view"])
    src = (
        df.group_by(pl.col("from_bank") + ":" + pl.col("from_account"))
        .len()
        .sort(["len", "from_bank"], descending=[True, False])[0, 0]
    )
    rows = df.filter((pl.col("from_bank") + ":" + pl.col("from_account")) == src).sort("tx_id")
    tx_id = rows["tx_id"][rows.height - 1]
    alert_id = int(pl.read_parquet(data["map"]).filter(pl.col("tx_id") == tx_id)["edge_id"][0])
    return open_case(
        alert_id, root=tmp_path_factory.mktemp("cases"), view=data["view"], alerts=None, cap=12
    )


def _strings(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(obj, list | tuple):
        for v in obj:
            yield from _strings(v)
    elif obj is not None:
        yield str(obj)


def assert_no_raw_ids(obj, data, where=""):
    """No raw key, no raw hex part (any case), no raw bank code as an account's bank, and
    every account-shaped string is an alias."""
    text = "\n".join(_strings(obj))
    low = text.lower()
    for k in data["raw_keys"]:
        assert k not in text, (where, k)
    for h in data["raw_hex"]:
        assert h.lower() not in low, (where, h)
    for m in ACCOUNT_LIKE.finditer(text):
        tok = m.group(0)
        assert is_alias(tok), (where, tok)


# ---- the view and the maps --------------------------------------------------------------------


def test_view_holds_only_aliases(data):
    v = pl.read_parquet(data["view"])
    assert tuple(v.columns) == ALLOWED_COLUMNS
    keys = set(v["from_bank"] + ":" + v["from_account"]) | set(v["to_bank"] + ":" + v["to_account"])
    assert keys and all(ALIAS_RE.match(k) for k in keys)
    assert not keys & data["raw_keys"]
    assert len(keys) == len(data["raw_keys"])  # one alias per raw account, no merges
    meta = view_meta(data["view"])
    assert meta["alias_scheme"] == ALIAS_SCHEME
    assert meta["key_fingerprint"] == key_fingerprint(load_alias_key(create=False))
    assert meta["n_accounts"] == len(keys)


def test_alias_map_is_private_and_round_trips(data):
    p = account_map_path(data["view"])
    assert p.name == ACCOUNT_MAP_NAME
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    al = alias_lookup(data["view"])
    assert set(al) == data["raw_keys"]
    assert unalias_lookup(data["view"]) == {v: k for k, v in al.items()}
    # same bank -> same bank alias (same-bank grouping survives), different bank -> different
    by_bank: dict[str, set[str]] = {}
    for raw, alias in al.items():
        by_bank.setdefault(raw.split(":")[0], set()).add(alias.split(":")[0])
    assert all(len(s) == 1 for s in by_bank.values())
    assert len({next(iter(s)) for s in by_bank.values()}) == len(by_bank)


def test_aliases_are_keyed_stable_and_shaped():
    k1, k2 = b"\x01" * 32, b"\x02" * 32
    pairs = [("0011", "8000ABCDE"), ("0011", "8000ABCDF"), ("0222", "8000ABCDE")]
    a1, a1b, a2 = make_aliases(k1, pairs), make_aliases(k1, pairs), make_aliases(k2, pairs)
    assert a1 == a1b  # stable for one key
    assert all(a1[p] != a2[p] for p in pairs)  # another key, other aliases
    assert all(ALIAS_RE.match(a) for a in a1.values())
    assert len(set(a1.values())) == 3
    assert a1[pairs[0]].split(":")[0] == a1[pairs[1]].split(":")[0]  # same bank
    assert not is_alias("0011:8000ABCDE") and not is_alias("12345678:acct3F9A2B4C5D6E")


def test_collisions_are_resolved_without_raw_order():
    def make(k, salt):  # a tiny value space forces collisions
        return f"v{(hash((k, salt)) % 7)}" if salt >= 0 else str(hash(k))

    keys = [f"k{i}" for i in range(7)]
    out = _unique(keys, make)
    assert len(set(out.values())) == 7


def test_rebuild_on_key_change_and_skip_when_fresh(data, tmp_path):
    tx = tmp_path / "transactions.parquet"
    tx.write_bytes(data["tx"].read_bytes())
    v, _ = build_agent_view(tx)
    t0 = v.stat().st_mtime_ns
    build_agent_view(tx)
    assert v.stat().st_mtime_ns == t0  # fresh: skipped
    key2 = tmp_path / "other.key"
    build_agent_view(tx, alias_key=key2)
    assert view_meta(v)["key_fingerprint"] == key_fingerprint(load_alias_key(key2))
    assert set(alias_lookup(v).values()).isdisjoint(alias_lookup(data["view"]).values())


def test_tx_id_order_ignores_raw_bank_order(tmp_path):
    """Before aliasing the raw bank code broke ties inside a minute, so tx_id rank leaked its
    generation order. Now the tie-break is keyed: tx_id vs raw bank rank is uncorrelated."""
    from scipy.stats import spearmanr

    t = datetime(2022, 9, 1, 10, 0)
    rows = [
        {"edge_id": i, "timestamp": t, "ts": 0, "from_id": i, "to_id": 0,
         "from_bank": f"{i + 1:05d}", "from_account": f"8{i:08X}", "to_bank": "00001",
         "to_account": "800000000", "amount_received": 10.0, "receiving_currency": "US Dollar",
         "amount_paid": 10.0, "payment_currency": "US Dollar", "payment_format": "ACH",
         "is_laundering": 0}
        for i in range(300)
    ]  # fmt: skip
    tx = tmp_path / "transactions.parquet"
    pl.DataFrame(rows).with_columns(pl.col("is_laundering").cast(pl.Int8)).write_parquet(tx)
    v, m = build_agent_view(tx)
    j = pl.read_parquet(m).sort("edge_id")
    rho = spearmanr(j["edge_id"].to_numpy(), j["tx_id"].to_numpy()).statistic
    assert abs(rho) < 0.3


def test_open_case_refuses_a_raw_view(tmp_path):
    t = datetime(2022, 9, 1, 10, 0)
    v = tmp_path / "agent_tx.parquet"
    pl.DataFrame(
        {"tx_id": [1], "timestamp": [t], "from_bank": ["0011"], "from_account": ["8000ABCDE"],
         "to_bank": ["0022"], "to_account": ["8000ABCDF"], "amount_paid": [1.0],
         "payment_currency": ["US Dollar"], "amount_received": [1.0],
         "receiving_currency": ["US Dollar"], "payment_format": ["ACH"]}
    ).write_parquet(v)  # fmt: skip
    pl.DataFrame({"tx_id": [1], "edge_id": [7]}).write_parquet(tmp_path / "agent_tx_map.parquet")
    with pytest.raises(ValueError, match="raw account ids"):
        open_case(7, root=tmp_path / "cases", view=v, alerts=None)


def test_case_json_records_the_scheme(case):
    d = json.loads(case.case_file.read_text())
    assert d["account_scheme"] == ALIAS_SCHEME and case.aliased
    assert all(is_alias(a) for a in d["accounts"])


def test_tool_servers_never_open_the_private_maps():
    for name in ("server", "evidence_server", "analytics_server", "obligations_server",
                 "memory_server", "triage_server"):  # fmt: skip
        src = (SRC / "agent" / f"{name}.py").read_text()
        for bad in ("alias_lookup", "unalias_lookup", "account_map_path", "ACCOUNT_MAP_NAME",
                    "agent_account_map", "load_alias_key"):  # fmt: skip
            assert bad not in src, (name, bad)
    for name in ("scope", "tools", "entities"):
        src = (SRC / "analytics" / f"{name}.py").read_text()
        assert "alias_lookup" not in src and "agent_account_map" not in src


# ---- everything an agent sees -----------------------------------------------------------------


def _call_all(server, calls):
    async def go():
        out = []
        async with Client(server) as c:
            tools = (await c.list_tools()).tools
            out.append([t.model_dump(mode="json") for t in tools])  # descriptions + examples
            for name, args in calls:
                res = await c.call_tool(name, args)
                out.append({"text": [x.text for x in res.content], "sc": res.structured_content})
        return out

    return anyio.run(go)


@pytest.fixture(scope="module")
def fake_checker(tmp_path_factory) -> Path:
    exe = tmp_path_factory.mktemp("checker") / "amlrules"
    exe.write_text(
        f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(TESTS)!r})\n"
        "from test_obligations_reference import _main\n_main()\n"
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


def test_no_raw_id_in_any_agent_visible_output(data, case, fake_checker, tmp_path):
    view = data["view"]
    a, b = case.alert["from_account"], case.alert["to_account"]
    assert is_alias(a) and is_alias(b)
    assert_no_raw_ids(json.loads(case.case_file.read_text()), data, "case.json")
    seen = []

    # transaction server (with its evidence ledger)
    store = TxStore(view, case.cutoff, memory_limit="256MB", threads=1)
    ledger = case.ledger_dir / "transaction_analyst.jsonl"
    try:
        out = _call_all(
            tsrv.build_server(store, tsrv.EvidenceLedger(ledger)),
            [
                ("account_summary", {"account": a}),
                ("list_transactions", {"account": a, "direction": "both"}),
                ("counterparties", {"account": a, "direction": "both"}),
                ("get_transaction", {"tx_id": case.alert["tx_id"]}),
            ],  # fmt: skip
        )
        # a raw id (say, from an old note or an injected memo) reaches nothing
        raw = next(iter(sorted(data["raw_keys"])))
        assert store.account_summary(raw)["found"] is False
        assert store.list_transactions(raw)["total_matching"] == 0
    finally:
        store.close()
    seen.append(("transaction", out))
    seen.append(("ledger", ledger.read_text()))

    # evidence server
    store = TxStore(view, case.cutoff, memory_limit="256MB", threads=1)
    try:
        seen.append(("evidence", _call_all(esrv.build_server(case, store),
                                           [("list_evidence", {})])))  # fmt: skip
    finally:
        store.close()

    # analytics server, entity_owner from the aliased entity view
    scope = CaseScope.from_case(case, memory_limit="256MB", threads=1)
    try:
        ent = data["view"].parent / "agent_entities.parquet"
        out = _call_all(
            asrv.build_server(scope, ent),
            [
                ("case_timeline", {}),
                ("flow_summary", {"depth": 3}),
                ("counterparty_risk", {"account": a}),
                ("structuring_scan", {"account": b, "direction": "both"}),
                ("normalise_amounts", {"tx_ids": [case.alert["tx_id"]]}),
                ("entity_owner", {}),
            ],  # fmt: skip
        )
    finally:
        scope.close()
    assert out[-1]["sc"]["n_owner_groups"] >= 1  # the aliased registry matched
    seen.append(("analytics", out))

    # obligations server
    store = TxStore(view, case.cutoff, memory_limit="256MB", threads=1)
    try:
        seen.append(("obligations", _call_all(
            osrv.build_server(case, store, checker=fake_checker),
            [("reporting_obligations", {})])))  # fmt: skip
    finally:
        store.close()

    # memory: customer layer + entity graph built from the ledger
    root = tmp_path / "memory"
    with EntityGraph(root) as g:
        g.ingest_ledger(case.ledger_dir, case.case_id, case.accounts)
    mem = MemoryStore(root)
    sc = Scope(case.case_id, case.accounts, "case_lead:" + case.case_id, None, TRUSTED)
    try:
        seen.append(("memory", _call_all(
            msrv.build_server(mem, sc, graph_candidates=True),
            [("memory_write", {"layer": "customer", "account": a, "text": "Busy sender.",
                               "source": "agent_inference"}),
             ("memory_facts", {"account": a}),
             ("memory_search", {"layer": "customer", "query": "", "account": a}),
             ("graph_neighbours", {"account": a, "hops": 2, "include_candidates": True}),
             ("graph_paths", {"src": a, "max_hops": 2})])))  # fmt: skip
    finally:
        mem.close()

    for where, obj in seen:
        assert_no_raw_ids(obj, data, where)


def test_entity_registry_csv_is_refused_for_aliased_accounts(data, case):
    from aml_triage.analytics.entities import load_owner_groups

    with pytest.raises(ValueError, match="raw account ids"):
        load_owner_groups(data["registry"], case.accounts)
    groups = load_owner_groups(data["view"].parent / "agent_entities.parquet", case.accounts)
    assert all(is_alias(k) for k in groups.group_of)


def test_entity_view_has_no_raw_registry_fields(data, tmp_path):
    out = build_entity_view(data["registry"], account_map_path(data["view"]), tmp_path / "e.pq")
    e = pl.read_parquet(out)
    assert e.columns == ["account", "owner", "owner_type"]
    assert all(is_alias(x) for x in e["account"])
    text = e.write_csv()
    assert "80E0" not in text and "Corporation #" not in text and "Bank #" not in text


def test_alias_leakage_check_runs_offline(data):
    from aml_triage.analytics.alias_leakage import leakage_report

    rep = leakage_report(data["tx"], data["view"])
    assert set(rep["channels"]) == {"bank_raw", "account_raw", "bank_alias", "account_alias"}
    for ch in rep["channels"].values():
        assert 0.0 <= ch["auc_laundering_linked"] <= 1.0
    assert rep["alias_scheme"] == ALIAS_SCHEME
    assert 0.0 <= rep["tx_id_order"]["auc_within_minute_rank"] <= 1.0


def test_no_server_imports_the_leakage_module():
    import subprocess

    code = (
        "import sys; import aml_triage.agent.server, aml_triage.agent.analytics_server, "
        "aml_triage.agent.memory_server, aml_triage.agent.obligations_server; "
        "print('aml_triage.analytics.alias_leakage' in sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


# ---- amounts: Bitcoin keeps 8 decimals ----------------------------------------------------------


def test_round_amount():
    assert round_amount(0.000123456789, "Bitcoin") == 0.00012346
    assert round_amount(12.3456, "US Dollar") == 12.35
    assert round_amount(None, "Bitcoin") is None


def test_bitcoin_amounts_are_not_zeroed(tmp_path):
    t = datetime(2022, 9, 1, 10, 0)
    a, b = "10000001:acct000000000001", "10000002:acct000000000002"
    rows = [
        (1, t, a, b, 0.00012345, "Bitcoin", "Bitcoin"),
        (2, t + timedelta(minutes=1), a, b, 0.0042, "Bitcoin", "Bitcoin"),
        (3, t + timedelta(minutes=2), a, b, 12.3456, "US Dollar", "ACH"),
    ]
    recs = [
        {"tx_id": i, "timestamp": ts, "from_bank": f.split(":")[0],
         "from_account": f.split(":")[1], "to_bank": to.split(":")[0],
         "to_account": to.split(":")[1], "amount_paid": amt, "payment_currency": cur,
         "amount_received": amt, "receiving_currency": cur, "payment_format": fmt}
        for i, ts, f, to, amt, cur, fmt in rows
    ]  # fmt: skip
    v = tmp_path / "agent_tx.parquet"
    pl.DataFrame(recs).select(ALLOWED_COLUMNS).write_parquet(v)
    s = TxStore(v, None, memory_limit="256MB", threads=1)
    try:
        got = {r["tx_id"]: r for r in s.list_transactions(a)["transactions"]}
        assert got[1]["amount_paid"] == 0.00012345 and got[1]["amount_received"] == 0.00012345
        assert got[3]["amount_paid"] == 12.35
        summ = s.account_summary(a)
        btc = next(x for x in summ["sent_by_currency"] if x["currency"] == "Bitcoin")
        assert btc["total"] == pytest.approx(0.00432345, abs=1e-12)
        cps = s.counterparties(a)["counterparties"][0]["totals"]
        assert {x["currency"]: x["total"] for x in cps}["Bitcoin"] == pytest.approx(0.00432345)
        assert s.get_transaction(2)["transaction"]["amount_paid"] == 0.0042
    finally:
        s.close()
    scope = CaseScope(v, frozenset({a, b}), t + timedelta(hours=1), memory_limit="256MB",
                      threads=1)  # fmt: skip
    try:
        rec = scope.tx(1).record()
        assert rec["amount_paid"] == 0.00012345
        assert scope.tx(1).paid_cents > 0  # CAD from the unrounded amount
    finally:
        scope.close()
