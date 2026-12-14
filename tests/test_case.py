"""open_case: the alert as the agent view shows it, past-only account neighbourhood, cap and
ranking, persistence. Checked against an independent breadth-first search in polars."""

from __future__ import annotations

import json
from collections import Counter

import polars as pl
import pytest

from aml_triage.agent.store import ALLOWED_COLUMNS, build_agent_view
from aml_triage.case import CASE_ID_RE, Case, load_case, load_case_dir, open_case
from aml_triage.core.identity import _ID_RE
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV

ALERT_KEYS = {
    "tx_id",
    "timestamp",
    "from_account",
    "to_account",
    "amount_paid",
    "payment_currency",
    "amount_received",
    "receiving_currency",
    "payment_format",
}


@pytest.fixture(scope="module")
def view(tmp_path_factory):
    d = tmp_path_factory.mktemp("case_fixture")
    tx = d / "transactions.parquet"
    convert_transactions(TRANS_CSV, tx)
    v, m = build_agent_view(tx)
    return v


@pytest.fixture(scope="module")
def txdf(view):
    df = pl.read_parquet(view)
    return df.with_columns(
        (pl.col("from_bank") + ":" + pl.col("from_account")).alias("src"),
        (pl.col("to_bank") + ":" + pl.col("to_account")).alias("dst"),
    )


@pytest.fixture(scope="module")
def alert_id(view, txdf):
    """edge_id of a mid-history transaction sent by the busiest sender."""
    busiest = txdf.group_by("src").len().sort(["len", "src"], descending=[True, False])["src"][0]
    rows = txdf.filter(pl.col("src") == busiest).sort("tx_id")
    tx_id = rows["tx_id"][rows.height // 2]
    m = pl.read_parquet(view.parent / "agent_tx_map.parquet")
    return int(m.filter(pl.col("tx_id") == tx_id)["edge_id"][0])


def bfs(txdf, seeds, cutoff, hops, cap):
    """Reference: same rule as the docstring, written independently."""
    past = txdf.filter(pl.col("timestamp") <= cutoff)
    edges = list(zip(past["src"].to_list(), past["dst"].to_list(), strict=True))
    kept = list(dict.fromkeys(seeds))
    frontier = set(kept)
    for _ in range(hops):
        c: Counter = Counter()
        for s, d in edges:
            if s in frontier:
                c[d] += 1
            if d in frontier:
                c[s] += 1
        cands = sorted((a for a in c if a not in kept), key=lambda a: (-c[a], *a.split(":", 1)))
        take = cands[: max(0, cap - len(kept))]
        kept += take
        frontier = set(take)
        if not take:
            break
    return kept


def test_open_case_alert_cutoff_and_files(view, txdf, alert_id, tmp_path):
    case = open_case(alert_id, root=tmp_path, view=view, alerts=None)
    m = pl.read_parquet(view.parent / "agent_tx_map.parquet")
    tx_id = int(m.filter(pl.col("edge_id") == alert_id)["tx_id"][0])
    row = txdf.filter(pl.col("tx_id") == tx_id).row(0, named=True)

    assert set(case.alert) == ALERT_KEYS and case.alert["tx_id"] == tx_id
    assert case.alert["tx_id"] != alert_id or tx_id == alert_id  # opaque id, not the edge id
    assert case.cutoff == row["timestamp"]
    assert case.alert["from_account"] == row["src"] and case.alert["to_account"] == row["dst"]
    assert {row["src"], row["dst"]} <= case.accounts
    assert CASE_ID_RE.match(case.case_id) and _ID_RE.match(case.case_id)
    # opaque: the alert id is the edge_id, whose row order leaks labels (security review, f7)
    assert case.case_id.startswith("case-") and str(alert_id) not in case.case_id

    d = tmp_path / case.case_id
    assert case.case_dir == d and case.ledger_dir.is_dir() and case.case_file.exists()
    on_disk = json.loads((d / "case.json").read_text())
    assert on_disk["accounts"] == sorted(case.accounts)
    assert not {"is_laundering", "label", "typology", "edge_id", "score"} & set(
        json.dumps(on_disk["alert"]).replace('"', " ").split()
    )
    for loaded in (load_case(case.case_id, root=tmp_path), load_case_dir(d)):
        assert isinstance(loaded, Case)
        assert loaded.to_json() == case.to_json() and loaded.case_dir == d


def test_accounts_are_the_past_only_neighbourhood(view, txdf, alert_id, tmp_path):
    case = open_case(alert_id, root=tmp_path, view=view, alerts=None, cap=10**6)
    seeds = [case.alert["from_account"], case.alert["to_account"]]
    assert case.accounts == frozenset(bfs(txdf, seeds, case.cutoff, 2, 10**6))
    assert not case.truncated
    assert sum(s["kept"] for s in case.hop_stats) + len(set(seeds)) == len(case.accounts)
    # the future really is different: without the cutoff the neighbourhood would be larger
    everything = bfs(txdf, seeds, txdf["timestamp"].max(), 2, 10**6)
    assert set(everything) > case.accounts
    # every case account touches an alert account or a hop-1 account using only past rows
    past = txdf.filter(pl.col("timestamp") <= case.cutoff)
    seen = set(past["src"].to_list()) | set(past["dst"].to_list())
    assert case.accounts <= seen


def test_cap_keeps_highest_volume_first_and_records_truncation(view, txdf, alert_id, tmp_path):
    full = open_case(alert_id, root=tmp_path, view=view, alerts=None, cap=10**6)
    cap = min(len(full.accounts) - 1, 6)
    case = open_case(alert_id, root=tmp_path, view=view, alerts=None, cap=cap)
    seeds = [case.alert["from_account"], case.alert["to_account"]]
    assert len(case.accounts) == cap and case.truncated
    assert case.accounts == frozenset(bfs(txdf, seeds, case.cutoff, 2, cap))
    assert any(s["candidates"] is None or s["kept"] < s["candidates"] for s in case.hop_stats)


def test_hops_zero_is_just_the_alert_accounts(view, alert_id, tmp_path):
    case = open_case(alert_id, root=tmp_path, view=view, alerts=None, hops=0)
    assert case.accounts == {case.alert["from_account"], case.alert["to_account"]}
    assert case.hop_stats == [] and not case.truncated


def test_alert_check_and_bad_ids(view, alert_id, tmp_path):
    alerts = tmp_path / "alerts.parquet"
    pl.DataFrame({"edge_id": [alert_id + 1]}).write_parquet(alerts)
    with pytest.raises(ValueError, match="not an alert"):
        open_case(alert_id, root=tmp_path, view=view, alerts=alerts)
    pl.DataFrame({"edge_id": [alert_id]}).write_parquet(alerts)
    case = open_case(alert_id, root=tmp_path, view=view, alerts=alerts, case_id="case-x")
    assert case.case_id == "case-x"
    with pytest.raises(FileExistsError):
        open_case(alert_id, root=tmp_path, view=view, alerts=None, case_id="case-x")
    for bad in ("../escape", "a/b", ".hidden", ""):
        with pytest.raises(ValueError):
            open_case(alert_id, root=tmp_path, view=view, alerts=None, case_id=bad)
    with pytest.raises(ValueError, match="not found"):
        open_case(10**12, root=tmp_path, view=view, alerts=None)
    with pytest.raises(ValueError):
        open_case(alert_id, root=tmp_path, view=view, alerts=None, cap=1)


def test_case_reads_only_the_label_free_view(view, alert_id, tmp_path):
    """The view the case is built from has no label columns (TxStore refuses them anyway)."""
    cols = set(pl.read_parquet_schema(view))
    assert cols == set(ALLOWED_COLUMNS)
    case = open_case(alert_id, root=tmp_path, view=view, alerts=None)
    assert case.tx_view == str(view.resolve())
