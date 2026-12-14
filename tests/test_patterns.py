import polars as pl

from aml_triage.patterns import parse_patterns
from conftest import PATTERNS_TXT


def test_parse_blocks_and_crlf():
    assert b"\r\n" in PATTERNS_TXT.read_bytes()
    p = parse_patterns(PATTERNS_TXT)
    assert p["attempt_id"].n_unique() == 10
    assert set(p["typology"].unique()) == {"FAN-OUT", "FAN-IN", "CYCLE", "SCATTER-GATHER"}
    assert (p["is_laundering"] == 1).all()
    assert not p["payment_format"].str.contains("\r").any()
    fan_out = p.filter(pl.col("typology") == "FAN-OUT")
    assert fan_out["typology_detail"][0] == "Max 5-degree Fan-Out"
    # a BEGIN line without ":  detail" parses with an empty detail
    assert p.filter(pl.col("typology") == "SCATTER-GATHER")["typology_detail"].is_null().all()


def test_typology_join_report(prepared):
    rep = prepared["report"]
    n_rows = prepared["patterns"].height
    assert rep["pattern_rows_matched"] == n_rows
    assert rep["pattern_rows_unmatched"] == 0
    assert rep["laundering_with_typology"] == n_rows
    # fixture adds one off-pattern laundering transaction per day
    assert rep["laundering_without_typology"] == 10
    assert rep["non_laundering_with_typology"] == 0
    lab = pl.read_parquet(prepared["dir"] / "typology.parquet")
    assert lab["edge_id"].is_unique().all()
    assert sum(rep["laundering_by_typology"].values()) == n_rows
