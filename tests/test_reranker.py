"""Re-ranker: hand-built graph with known neighbourhood features, past-only and label-free."""

import json

import numpy as np
import polars as pl
import pytest

from aml_triage.reranker import (
    RerankerConfig,
    check_no_test_leak,
    feature_columns,
    neighbourhood_features,
    run,
    score_reranker,
    train_reranker,
)

T = 1_662_681_600  # 2022-09-09 00:00 UTC, the alert time
DAY = 86400
A, B = 100, 101  # alert edge ids


def _row(eid, dt_days, u, v, paid, pcur="US Dollar", recv=None, rcur=None, fmt="Wire", lab=0):
    return {
        "edge_id": eid,
        "ts": int(T + round(dt_days * DAY)),
        "from_id": u,
        "to_id": v,
        "from_bank": "001",
        "to_bank": "002",
        "amount_paid": paid,
        "payment_currency": pcur,
        "amount_received": paid if recv is None else recv,
        "receiving_currency": rcur or pcur,
        "payment_format": fmt,
        "is_laundering": lab,
    }


ROWS = [
    _row(0, -10, 1, 2, 100.0),  # round, Wire
    _row(1, -5, 1, 3, 50.5, fmt="ACH"),
    _row(2, -2, 4, 1, 70.25, fmt="Cheque"),
    _row(3, -0.5, 1, 2, 30.0, pcur="Euro", recv=33.0, rcur="US Dollar"),  # cross, round
    _row(4, -0.5, 2, 5, 9.99),
    _row(5, -20, 1, 6, 5.55),  # outside 14 d, but in the all-past pair graph
    _row(6, -3, 3, 7, 1.23),
    _row(7, -0.9, 2, 1, 12.34, fmt="Cash"),  # 2-cycle back to the sender of A
    _row(8, 0, 1, 8, 2.22),  # same minute as A: excluded under the strict rule
    _row(9, 1, 1, 9, 3.33),  # future: never seen
    _row(10, -30, 20, 21, 100.0, pcur="Euro", recv=110.0, rcur="US Dollar"),  # Euro rate 1.1
    _row(11, -0.8, 11, 12, 4.44),
    _row(12, -0.7, 12, 10, 4.45),  # with B (10 -> 11): 3-cycle 10 -> 11 -> 12 -> 10
    _row(A, 0, 1, 2, 10.0, lab=1),
    _row(B, 0, 10, 11, 20.0, lab=1),
]


@pytest.fixture()
def graph(tmp_path):
    tx = pl.DataFrame(ROWS).with_columns(
        pl.from_epoch("ts", time_unit="s").alias("timestamp"),
        pl.col("is_laundering").cast(pl.Int8),
        pl.col("from_id", "to_id").cast(pl.Int32),
    )
    split = tx.select(
        "edge_id",
        pl.lit(0).alias("day"),
        pl.when(pl.col("edge_id") == 10)
        .then(pl.lit("train"))
        .otherwise(pl.lit("test"))
        .alias("split"),
    )
    tx.write_parquet(tmp_path / "tx.parquet")
    split.write_parquet(tmp_path / "split.parquet")
    return tmp_path, tx


def _feats(graph, **kw):
    d, _ = graph
    f = neighbourhood_features(d / "tx.parquet", d / "split.parquet", [A, B], **kw)
    return {r["edge_id"]: r for r in f.to_dicts()}


def test_sender_window_counts_and_sums(graph):
    a = _feats(graph)[A]
    assert [a[f"u_out_cnt_{w}d"] for w in (1, 3, 7, 14)] == [1, 1, 2, 3]
    assert [a[f"u_in_cnt_{w}d"] for w in (1, 3, 7, 14)] == [1, 2, 2, 2]
    assert a["u_out_usd_14d"] == pytest.approx(100 + 50.5 + 30 * 1.1)
    assert a["u_out_usd_1d"] == pytest.approx(33.0)
    assert a["u_fan_out_14d"] == 2 and a["u_fan_in_14d"] == 2 and a["u_n_cp_14d"] == 3
    assert a["u_round_share_14d"] == pytest.approx(2 / 5)
    assert a["u_n_currencies_14d"] == 2
    assert a["u_cross_share_14d"] == pytest.approx(1 / 5)
    assert a["u_fmt_wire_share_14d"] == pytest.approx(2 / 5)
    assert a["u_fmt_cash_share_14d"] == pytest.approx(1 / 5)
    assert a["v_in_cnt_14d"] == 2 and a["v_out_cnt_14d"] == 2


def test_two_hop_and_cycles(graph):
    f = _feats(graph)
    a, b = f[A], f[B]
    assert a["u_deg_out_all"] == 3  # 1->2, 1->3, 1->6 (1->8 is same-minute)
    assert a["u_reach2_out"] == 2  # {5, 7}; 2->1 back to the account itself is excluded
    assert a["u_deg_in_all"] == 2 and a["u_reach2_in"] == 0
    assert a["cycle2_to_sender"] == 1 and a["cycle3_to_sender"] == 0
    assert b["cycle2_to_sender"] == 0 and b["cycle3_to_sender"] == 1


def test_strict_vs_inclusive_past(graph):
    strict = _feats(graph)[A]
    incl = _feats(graph, strict_past=False)[A]
    assert strict["u_out_cnt_1d"] == 1
    assert incl["u_out_cnt_1d"] == 3  # adds the same-minute 1->8 and the alert itself
    assert incl["u_deg_out_all"] == 4


def test_future_and_labels_do_not_matter(graph):
    d, tx = graph
    base = _feats(graph)
    # Change every label and every future transaction: features must not move.
    tx2 = tx.with_columns(
        is_laundering=1 - pl.col("is_laundering"),
        amount_paid=pl.when(pl.col("ts") > T).then(1e9).otherwise(pl.col("amount_paid")),
        to_id=pl.when(pl.col("ts") > T).then(1).otherwise(pl.col("to_id")).cast(pl.Int32),
    )
    tx2.write_parquet(d / "tx.parquet")
    assert _feats(graph) == base


def test_ids_and_row_order_do_not_matter(graph, tmp_path):
    """edge_id and from_id/to_id leak the label through row order: relabelling them (random
    bijections) and shuffling rows must leave every feature unchanged."""
    d, tx = graph
    base = _feats(graph)
    rng = np.random.default_rng(42)
    accts = sorted(set(tx["from_id"].to_list()) | set(tx["to_id"].to_list()))
    amap = dict(zip(accts, rng.permutation(10_000)[: len(accts)].tolist(), strict=True))
    eids = tx["edge_id"].to_list()
    emap = dict(zip(eids, (rng.permutation(10_000)[: len(eids)] + 500).tolist(), strict=True))
    tx2 = tx.with_columns(
        edge_id=pl.col("edge_id").replace_strict(emap),
        from_id=pl.col("from_id").replace_strict(amap).cast(pl.Int32),
        to_id=pl.col("to_id").replace_strict(amap).cast(pl.Int32),
    ).sample(fraction=1.0, shuffle=True, seed=3)
    split2 = pl.read_parquet(d / "split.parquet").with_columns(
        edge_id=pl.col("edge_id").replace_strict(emap)
    )
    d2 = tmp_path / "relabelled"
    d2.mkdir()
    tx2.write_parquet(d2 / "tx.parquet")
    split2.write_parquet(d2 / "split.parquet")
    for strict in (True, False):
        before = _feats(graph, strict_past=strict) if not strict else base
        f2 = neighbourhood_features(
            d2 / "tx.parquet", d2 / "split.parquet", [emap[A], emap[B]], strict_past=strict
        )
        after = {r.pop("edge_id"): r for r in f2.to_dicts()}
        for old in (A, B):
            want = {k: v for k, v in before[old].items() if k != "edge_id"}
            assert after[emap[old]] == want


def test_forbidden_columns_never_features():
    df = pl.DataFrame({c: [0.0] for c in ("edge_id", "from_id", "to_id", "ts", "label", "x")})
    assert feature_columns(df, use_detector_score=True) == ["x"]


def test_hub_cap_nulls_reach(graph):
    a = _feats(graph, hub_cap=1)[A]
    assert a["u_reach2_out"] is None and a["u_reach2_in"] is None
    assert a["u_deg_out_all"] == 3


def test_batches_give_same_result(graph):
    assert _feats(graph, batch_size=1) == _feats(graph)


def test_unknown_alert_id_raises(graph):
    d, _ = graph
    with pytest.raises(ValueError, match="not in transactions"):
        neighbourhood_features(d / "tx.parquet", d / "split.parquet", [A, 999])


def test_train_and_score_separable():
    rng = np.random.default_rng(0)
    n = 400
    y = (rng.random(n) < 0.2).astype(int)
    df = pl.DataFrame(
        {
            "edge_id": np.arange(n),
            "label": y,
            "signal": y + rng.normal(0, 0.3, n),
            "noise": rng.normal(0, 1, n),
            "detector_score": rng.random(n),
        }
    )
    cfg = RerankerConfig(max_rounds=50, early_stopping_rounds=10, cv_folds=3, nthread=1)
    booster, info = train_reranker(df, cfg)
    assert "label" not in info["features"] and "edge_id" not in info["features"]
    s = score_reranker(booster, df, info["features"])
    from sklearn.metrics import roc_auc_score

    assert roc_auc_score(y, s) > 0.9
    cfg2 = RerankerConfig(max_rounds=20, cv_folds=3, nthread=1, use_detector_score=False)
    _, info2 = train_reranker(df, cfg2)
    assert "detector_score" not in info2["features"]


def test_leak_guard(tmp_path):
    with pytest.raises(RuntimeError, match="in the training set"):
        check_no_test_leak({1, 2, 3}, {3, 4}, None)
    sp = pl.DataFrame({"edge_id": [1, 2, 3, 4], "split": ["val", "val", "test", "test"]})
    sp.write_parquet(tmp_path / "s.parquet")
    check_no_test_leak({1, 2}, {3, 4}, tmp_path / "s.parquet")
    with pytest.raises(RuntimeError, match="not in the val split"):
        check_no_test_leak({1, 3}, {4}, tmp_path / "s.parquet")
    with pytest.raises(RuntimeError, match="not in the test split"):
        check_no_test_leak({1}, {2}, tmp_path / "s.parquet")


def test_run_end_to_end_on_fixture(prepared, tmp_path):
    """Train on fixture val edges, score fixture test edges; labels of test never read."""
    tx = pl.read_parquet(prepared["tx"])
    sp = pl.read_parquet(prepared["dir"] / "split.parquet")
    df = tx.join(sp, on="edge_id").with_columns(score=pl.lit(0.5, dtype=pl.Float32))
    cols = ["edge_id", "split", "ts", "is_laundering", "score"]
    val = df.filter(pl.col("split") == "val").select(cols)
    test = df.filter(pl.col("split") == "test").select(cols)
    assert val["is_laundering"].sum() >= 3
    val.write_parquet(tmp_path / "alerts_val.parquet")
    # Test alerts file WITHOUT labels proves the re-ranker never needs them.
    test.drop("is_laundering").write_parquet(tmp_path / "alerts.parquet")
    ids = sorted(test["edge_id"].to_list())[:20]
    (tmp_path / "sample.json").write_text(
        json.dumps(
            {
                "alerts": [{"alert_id": i, "in_subset": False} for i in ids],
                "subset_ids": [],
            }
        )
    )
    cfg = RerankerConfig(max_rounds=20, early_stopping_rounds=5, cv_folds=2, nthread=1)
    info = run(
        prepared["tx"],
        prepared["dir"] / "split.parquet",
        tmp_path / "alerts_val.parquet",
        tmp_path / "alerts.parquet",
        tmp_path / "sample.json",
        tmp_path / "rr",
        cfg,
        verbose=False,
    )
    scores = pl.read_parquet(tmp_path / "rr" / "scores.parquet")
    assert sorted(scores["edge_id"].to_list()) == ids
    assert scores["score"].is_between(0, 1).all()
    assert info["n_train"] == val.height
    assert "label" not in pl.read_parquet(tmp_path / "rr" / "features_sample.parquet").columns
