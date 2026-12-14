import polars as pl
import pytest

from aml_triage.data import convert_transactions
from aml_triage.features import build_features

HEADER = (
    "Timestamp,From Bank,Account,To Bank,Account,Amount Received,Receiving Currency,"
    "Amount Paid,Payment Currency,Payment Format,Is Laundering"
)
ACC = {k: ("001", f"8000000{k}0") for k in "ABCD"}


def _row(ts, a, b, amt, fmt="ACH", lab=0):
    (ba, aa), (bb, ab) = ACC[a], ACC[b]
    usd = f"{amt:.2f},US Dollar"
    return f"2022/09/01 {ts},{ba},{aa},{bb},{ab},{usd},{usd},{fmt},{lab}"


@pytest.fixture(scope="module")
def toy(tmp_path_factory):
    d = tmp_path_factory.mktemp("toy")
    rows = [
        _row("00:00", "A", "B", 100),  # 0
        _row("01:00", "B", "C", 100),  # 1
        _row("02:00", "C", "A", 100),  # 2 closes A->B->C->A
        _row("03:00", "B", "A", 50),  # 3 reverse of edge 0
        _row("04:00", "A", "D", 77),  # 4
        _row("04:00", "A", "C", 77),  # 5 same minute as 4
        _row("05:00", "A", "D", 77),  # 6
        _row("06:00", "A", "A", 10, fmt="Reinvestment"),  # 7 self-loop
        _row("07:00", "A", "B", 5),  # 8
    ]
    csv = d / "toy.csv"
    csv.write_text(HEADER + "\n" + "\n".join(rows) + "\n")
    tx = d / "tx.parquet"
    convert_transactions(csv, tx)
    split = d / "split.parquet"
    pl.DataFrame({"edge_id": list(range(len(rows))), "split": ["train"] * len(rows)}).write_parquet(
        split
    )
    out = d / "feat.parquet"
    build_features(tx, split, out)
    return pl.read_parquet(out).sort("edge_id")


def test_three_cycle_and_reverse(toy):
    # edge 2 closes A->B->C->A; edge 8 (A->B) closes B->C->A->B using edges 1 and 2
    assert toy["cycle3_cnt_72h"].to_list() == [0, 0, 1, 0, 0, 0, 0, 0, 1]
    # edge 3 (B->A) reverses 0; edge 5 (A->C) reverses 2; edge 8 (A->B) reverses 3
    assert toy["rev_cnt_72h"].to_list() == [0, 0, 0, 1, 0, 1, 0, 0, 1]


def test_flow_fan_and_repeats(toy):
    r6 = toy.row(6, named=True)
    assert r6["u_out_cnt_6h"] == 3 and r6["u_out_cp_6h"] == 3
    assert r6["u_in_cnt_6h"] == 2 and r6["u_in_amt_6h"] == pytest.approx(150.0)
    assert r6["u_same_amt_out_24h"] == 2
    assert r6["pair_cnt_past"] == 1
    assert r6["v_in_cnt_6h"] == 1  # D received edge 4


def test_strictly_past(toy):
    r4 = toy.row(4, named=True)  # edge 5 has the same minute and must not be seen
    assert r4["u_out_cnt_6h"] == 1 and r4["u_same_amt_out_24h"] == 0
    assert toy.row(0, named=True)["u_out_cnt_all"] == 0
    assert toy.row(0, named=True)["u_secs_since_last"] is None


def test_self_loops_counted_apart(toy):
    r8 = toy.row(8, named=True)
    assert r8["u_out_cnt_6h"] == 3  # edges 4, 5, 6; edge 0 is outside 6 h; self-loop excluded
    assert r8["u_self_cnt_all"] == 1
    assert r8["u_secs_since_last"] == 3600
    assert toy.row(7, named=True)["self_loop"] == 1


def test_no_future_leakage(prepared, tmp_path):
    """Features of every edge at or before T are unchanged when all later data is removed."""
    d = prepared["dir"]
    full = tmp_path / "full.parquet"
    build_features(prepared["tx"], d / "split.parquet", full)
    tx = pl.read_parquet(prepared["tx"])
    cut = tx["ts"].quantile(0.9)
    trunc_tx = tmp_path / "tx_trunc.parquet"
    tx.filter(pl.col("ts") <= cut).write_parquet(trunc_tx)
    trunc = tmp_path / "trunc.parquet"
    build_features(trunc_tx, d / "split.parquet", trunc)
    a = pl.read_parquet(full).filter(pl.col("ts") <= cut).sort("edge_id")
    b = pl.read_parquet(trunc).sort("edge_id")
    assert a.height == b.height > 0
    assert a.equals(b)
