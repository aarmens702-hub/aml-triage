import csv
from datetime import datetime

import polars as pl

from conftest import TRANS_CSV


def _raw_rows():
    with open(TRANS_CSV, newline="") as fh:
        r = csv.reader(fh)
        header = next(r)
        return header, list(r)


def test_counts_and_types(prepared):
    header, rows = _raw_rows()
    assert header.count("Account") == 2
    df = pl.read_parquet(prepared["tx"])
    assert df.height == len(rows) == prepared["stats"]["transactions"]
    assert df["is_laundering"].sum() == sum(int(r[10]) for r in rows)
    assert df.schema["timestamp"] == pl.Datetime("us")
    assert df.schema["from_id"] == pl.Int32 and df.schema["to_id"] == pl.Int32


def test_edge_id_is_raw_row_order_and_text_kept(prepared):
    _, rows = _raw_rows()
    df = pl.read_parquet(prepared["tx"]).sort("edge_id")
    assert df["edge_id"].to_list() == list(range(len(rows)))
    for r, rec in zip(rows, df.iter_rows(named=True), strict=True):
        assert rec["timestamp"] == datetime.strptime(r[0], "%Y/%m/%d %H:%M")
        assert (rec["from_bank"], rec["from_account"]) == (r[1], r[2])
        assert (rec["to_bank"], rec["to_account"]) == (r[3], r[4])
        assert rec["amount_paid"] == float(r[7])
    # leading zeros in bank codes survive
    assert {"010", "03208", "0211050"} <= set(df["from_bank"].to_list() + df["to_bank"].to_list())


def test_account_ids_follow_multignn_first_appearance(prepared):
    _, rows = _raw_rows()
    ids: dict[tuple[str, str], int] = {}
    for r in rows:
        for key in ((r[1], r[2]), (r[3], r[4])):
            ids.setdefault(key, len(ids))
    df = pl.read_parquet(prepared["tx"]).sort("edge_id")
    for r, rec in zip(rows, df.iter_rows(named=True), strict=True):
        assert rec["from_id"] == ids[(r[1], r[2])]
        assert rec["to_id"] == ids[(r[3], r[4])]
    assert prepared["stats"]["accounts"] == len(ids)
