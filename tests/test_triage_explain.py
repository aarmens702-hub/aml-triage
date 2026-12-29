"""Triage explanations: the existing scores are unchanged, reasons are deterministic, typed and
label-free, calibration is monotone and fitted on val only, similar alerts are past-only and
opaque, and the PSI math is right (numpy and SQL agree)."""

from __future__ import annotations

import json
import math
import re
import shutil

import duckdb
import numpy as np
import polars as pl
import pytest

from aml_triage import drift
from aml_triage import triage_explain as te
from aml_triage.agent import triage_server as ts
from aml_triage.reranker import RerankerConfig, run

KEY = bytes(range(32))


@pytest.fixture(scope="module")
def trained(prepared, tmp_path_factory):
    """A tiny val-trained, with-score re-ranker on the fixture, plus a label-free alerts file."""
    d = tmp_path_factory.mktemp("explain")
    tx = pl.read_parquet(prepared["tx"])
    sp = pl.read_parquet(prepared["dir"] / "split.parquet")
    df = tx.join(sp, on="edge_id").with_columns(
        score=(pl.col("edge_id") % 97 / 97).cast(pl.Float32), threshold=pl.lit(0.1)
    )
    val = df.filter(pl.col("split") == "val")
    val.select("edge_id", "split", "ts", "timestamp", "is_laundering", "score").write_parquet(
        d / "alerts_val.parquet"
    )
    test = df.filter(pl.col("split") == "test")
    # no is_laundering column: precompute must never need the test labels
    test.select("edge_id", "split", "ts", "timestamp", "score", "threshold").write_parquet(
        d / "alerts.parquet"
    )
    ids = sorted(test["edge_id"].to_list())[:20]
    (d / "sample.json").write_text(
        json.dumps({"alerts": [{"alert_id": i, "in_subset": False} for i in ids], "subset_ids": []})
    )
    cfg = RerankerConfig(max_rounds=20, early_stopping_rounds=5, cv_folds=2, nthread=1)
    run(
        prepared["tx"],
        prepared["dir"] / "split.parquet",
        d / "alerts_val.parquet",
        d / "alerts.parquet",
        d / "sample.json",
        d / "rr",
        cfg,
        strict_past=False,
        verbose=False,
    )
    return {"dir": d, "prepared": prepared, "test": test, "val": val}


def _common(trained, out, model_dir=None, **kw):
    d, prep = trained["dir"], trained["prepared"]
    return dict(
        alerts=d / "alerts.parquet",
        model_dir=model_dir or d / "rr",
        transactions=prep["tx"],
        split=prep["dir"] / "split.parquet",
        out=out,
        memory_limit="256MB",
        threads=1,
        **kw,
    )


def _explained(trained, out, model_dir=None, key=None, **kw):
    if key is None:
        key = out.parent / "k.key"
        if not key.exists():
            key.write_text(KEY.hex())
    kw.setdefault("before", None)
    return te.precompute(
        **_common(trained, out, model_dir),
        val_alerts=trained["dir"] / "alerts_val.parquet",
        key_path=key,
        folds=2,
        verbose=False,
        **kw,
    )


@pytest.fixture(scope="module")
def explained(trained, tmp_path_factory):
    d = tmp_path_factory.mktemp("explained")
    stats = _explained(trained, d / "s.parquet", features_out=d / "feat.parquet")
    return {"dir": d, "stats": stats, "df": pl.read_parquet(d / "s.parquet")}


# ---- existing scores ----------------------------------------------------------------------------


def test_existing_scores_unchanged(trained, explained, tmp_path):
    old = tmp_path / "old.parquet"
    ts.precompute_triage(**_common(trained, old, before=None), verbose=False)
    a = pl.read_parquet(old)
    b = explained["df"]
    assert a.columns == list(ts.SCORE_COLUMNS)
    assert b.columns == [*ts.SCORE_COLUMNS, *te.NEW_COLUMNS]
    assert b.select(ts.SCORE_COLUMNS).equals(a)  # bit-identical
    # small chunks change nothing either
    _explained(trained, tmp_path / "c7.parquet", chunk=7)
    assert pl.read_parquet(tmp_path / "c7.parquet").equals(b)
    side = json.loads((explained["dir"] / "s.json").read_text())
    assert side["n_alerts"] == a.height and side["peak_rss_mb"] > 0
    assert set(json.loads((tmp_path / "old.json").read_text())) <= set(side)


# ---- reasons ------------------------------------------------------------------------------------


def test_every_model_feature_has_a_plain_phrase(trained):
    feats = json.loads((trained["dir"] / "rr" / "info.json").read_text())["features"]
    for f in feats:
        info = te.feature_info(f)
        assert info.family in te.FAMILIES and info.phrase and "_" not in info.phrase
    assert (
        te.feature_info("u_fan_out_14d").phrase == "sender distinct payees in last 14 d (fan-out)"
    )
    assert te.format_value("u_out_usd_7d", 12345.4) == "$12,345"
    assert te.format_value("payment_format_code", 6.0) == "Wire"
    assert te.format_value("u_reach2_out", None) == "not computed (hub account)"
    with pytest.raises(KeyError):
        te.feature_info("is_laundering")


def test_reasons_are_typed_model_output_and_exact(explained):
    df = explained["df"]
    assert explained["stats"]["shap_max_abs_error"] < 1e-3  # contributions + bias = margin
    for rs in df["reasons"].to_list():
        assert 1 <= len(rs) <= te.N_REASONS
        assert [r["rank"] for r in rs] == list(range(1, len(rs) + 1))
        mags = [abs(r["contribution"]) for r in rs]
        assert mags == sorted(mags, reverse=True)
        for r in rs:
            assert r["source"] == "model_output"
            assert r["direction"] == ("raises" if r["contribution"] > 0 else "lowers")
            info = te.feature_info(r["feature"])
            assert r["family"] == info.family and r["text"].startswith(info.phrase + ": ")
            assert r["text"].endswith(f"{r['direction']} the score")
            assert r["level"] in (None, "high", "typical", "low")


def test_reasons_deterministic_and_label_free(trained, explained, tmp_path):
    # rerun: identical reasons and neighbours
    _explained(trained, tmp_path / "again.parquet")
    again = pl.read_parquet(tmp_path / "again.parquet")
    assert again.equals(explained["df"])
    # permute the val labels: only the calibrated probability may change
    md = tmp_path / "rr_perm"
    shutil.copytree(trained["dir"] / "rr", md)
    fv = pl.read_parquet(md / "features_val.parquet")
    perm = np.random.default_rng(0).permutation(fv["label"].to_numpy())
    fv.with_columns(pl.Series("label", perm)).write_parquet(md / "features_val.parquet")
    _explained(trained, tmp_path / "perm.parquet", model_dir=md)
    p = pl.read_parquet(tmp_path / "perm.parquet")
    keep = [c for c in p.columns if c != "p_laundering"]
    assert p.select(keep).equals(explained["df"].select(keep))
    # labelled frames are refused
    feats = json.loads((trained["dir"] / "rr" / "info.json").read_text())["features"]
    with pytest.raises(ValueError):
        te.explain(None, fv, feats, te.Reference({}))
    ref_a = te.Reference.fit(fv, feats)
    ref_b = te.Reference.fit(fv.with_columns(pl.Series("label", perm)), feats)
    assert ref_a.values.keys() == ref_b.values.keys()
    assert all(np.array_equal(ref_a.values[k], ref_b.values[k]) for k in ref_a.values)


def test_reason_ranking_ties_and_levels():
    cols = ["u_fan_out_14d", "detector_score", "same_bank"]
    ref = te.Reference.fit(
        pl.DataFrame({c: list(range(100)) for c in cols} | {"label": [0] * 100}), cols
    )
    rs = te.reasons_for_row(
        np.array([0.5, -0.5, 0.0]),
        {"u_fan_out_14d": 95, "detector_score": 3, "same_bank": 1},
        cols,
        ref,
    )
    assert [r["feature"] for r in rs] == ["detector_score", "u_fan_out_14d"]  # tie by name; 0 cut
    assert rs[1]["level"] == "high" and rs[0]["level"] == "low"
    assert rs[1]["text"] == (
        "sender distinct payees in last 14 d (fan-out): 95 (high); raises the score"
    )


# ---- calibration --------------------------------------------------------------------------------


def test_calibration_monotone_and_matches_sklearn():
    from sklearn.isotonic import IsotonicRegression

    rng = np.random.default_rng(1)
    s = rng.random(500)
    y = (rng.random(500) < s**2).astype(int)
    cal = te.fit_isotonic(s, y)
    grid = np.linspace(-0.5, 1.5, 2001)
    p = cal.predict(grid)
    assert np.all(np.diff(p) >= 0) and p.min() >= 0 and p.max() <= 1
    ir = IsotonicRegression(y_min=0, y_max=1, out_of_bounds="clip").fit(s, y)
    assert np.allclose(cal.predict(grid), ir.predict(grid))
    assert te.IsotonicCalibrator.from_dict(cal.to_dict()).predict(grid).tolist() == p.tolist()
    rep = te.reliability_report(s, y, ts=np.arange(500), folds=3)
    assert {"raw_oof", "isotonic_cv", "time_split"} <= set(rep)
    assert sum(b["n"] for b in rep["isotonic_cv"]["bins"]) == 500
    assert "nested CV" in te.format_reliability(rep)


def test_calibration_fitted_on_val_only(trained, explained, tmp_path):
    df = explained["df"].sort("reranker_score")
    assert np.all(np.diff(df["p_laundering"].to_numpy()) >= 0)  # monotone in the raw score
    calj = json.loads((explained["dir"] / "s_calibration.json").read_text())
    assert calj["calibrator"]["n_fit"] == trained["val"].height
    assert calj["calibrator"]["fitted_on"].startswith("val")
    oof = pl.read_parquet(explained["dir"] / "s_val_oof.parquet")
    assert oof.columns == ["reranker_score", "p_laundering"]  # no ids, no labels
    # a test alert slipped into the calibration set is refused
    md = tmp_path / "rr_leak"
    shutil.copytree(trained["dir"] / "rr", md)
    fv = pl.read_parquet(md / "features_val.parquet")
    tid = int(trained["test"]["edge_id"][0])
    leak = fv.head(1).with_columns(pl.lit(tid).cast(fv["edge_id"].dtype).alias("edge_id"))
    pl.concat([fv, leak]).write_parquet(md / "features_val.parquet")
    al = pl.read_parquet(trained["dir"] / "alerts_val.parquet")
    al2 = pl.concat(
        [al, al.head(1).with_columns(pl.lit(tid).cast(al["edge_id"].dtype).alias("edge_id"))]
    )
    al2.write_parquet(tmp_path / "av.parquet")
    with pytest.raises(RuntimeError, match="sampled test alerts"):
        te.precompute(
            **_common(trained, tmp_path / "x.parquet", md, before=None),
            val_alerts=tmp_path / "av.parquet",
            key_path=explained["dir"] / "k.key",
            folds=2,
            verbose=False,
        )


# ---- similar alerts -----------------------------------------------------------------------------


def _toy(n, t0, seed):
    rng = np.random.default_rng(seed)
    return pl.DataFrame(
        {
            "edge_id": (np.arange(n) + 1000 * seed).astype(np.int64),
            "ts": (t0 + np.arange(n) * 60).astype(np.int64),
            "u_fan_out_14d": rng.integers(0, 20, n),
            "detector_score": rng.random(n),
            "payment_format_code": rng.integers(0, 7, n),
            "hour": rng.integers(0, 24, n),
        }
    )


def test_similar_alerts_past_only_and_opaque():
    cols = ["u_fan_out_14d", "detector_score", "payment_format_code", "hour"]
    val = _toy(40, 0, 1)
    test = _toy(30, 10_000, 2)
    # a future exact copy of query 0 must never be returned to it
    fut = test.head(1).with_columns(edge_id=pl.lit(999_999, pl.Int64), ts=pl.lit(10**7, pl.Int64))
    pool = pl.concat([val, test, fut])
    std = te.Standardiser(cols).fit(val)
    sim = te.similar_alerts(test, pool, std, KEY, k=5)
    ts_of = dict(zip([te.opaque_id(e, KEY) for e in pool["edge_id"]], pool["ts"], strict=True))
    q_ts = dict(zip(test["edge_id"], test["ts"], strict=True))
    for row in sim.iter_rows(named=True):
        items = row["similar_alerts"]
        assert len(items) == 5
        sims = [i["similarity"] for i in items]
        assert sims == sorted(sims, reverse=True) and all(-1.0001 <= s <= 1.0001 for s in sims)
        for i in items:
            assert set(i) == {"similar_id", "similarity"}
            assert re.fullmatch(r"sa-[0-9a-f]{16}", i["similar_id"])
            assert ts_of[i["similar_id"]] < q_ts[row["edge_id"]]
    returned = {i["similar_id"] for items in sim["similar_alerts"].to_list() for i in items}
    assert te.opaque_id(999_999, KEY) not in returned
    first = sim.filter(pl.col("edge_id") == test["edge_id"][0])["similar_alerts"][0]
    assert te.opaque_id(999_999, KEY) not in [i["similar_id"] for i in first]
    # nothing earlier -> no neighbours; a strictly-same-ts alert is not "earlier"
    empty = te.similar_alerts(val.head(1), val.head(1), std, KEY)
    assert empty["similar_alerts"][0].to_list() == []
    with pytest.raises(ValueError):
        te.similar_alerts(test.with_columns(label=pl.lit(1)), pool, std, KEY)
    # the id is keyed: a different key gives different ids
    assert te.opaque_id(5, KEY) != te.opaque_id(5, bytes(32))


def test_similar_alerts_in_precompute_are_past_only(trained, explained):
    m = pl.read_parquet(explained["dir"] / "s_similar_map.parquet")
    assert m.columns == ["similar_id", "alert_id"]
    ts_all = pl.concat(
        [
            trained["val"].select("edge_id", "ts"),
            trained["test"].select("edge_id", "ts"),
        ]
    )
    t_of = dict(zip(ts_all["edge_id"], ts_all["ts"], strict=True))
    sid_of = dict(zip(m["similar_id"], m["alert_id"], strict=True))
    n = 0
    for row in explained["df"].select("alert_id", "similar_alerts").iter_rows(named=True):
        for i in row["similar_alerts"]:
            assert t_of[sid_of[i["similar_id"]]] < t_of[row["alert_id"]]
            n += 1
    assert n > 0
    assert te.load_or_create_key(explained["dir"] / "k.key") == KEY


def test_key_created_once(tmp_path):
    p = tmp_path / "keys" / "k.key"
    k1 = te.load_or_create_key(p)
    assert len(k1) == 32 and (p.stat().st_mode & 0o777) == 0o600
    assert te.load_or_create_key(p) == k1


# ---- PSI ----------------------------------------------------------------------------------------


def test_psi_math():
    want = 0.4 * math.log(0.9 / 0.5) + (-0.4) * math.log(0.1 / 0.5)
    assert drift.psi_from_counts([50, 50], [90, 10]) == pytest.approx(want)
    assert drift.psi_from_counts([10, 20, 30], [1, 2, 3]) == pytest.approx(0.0)
    v = drift.psi_from_counts([10, 0], [5, 5])  # empty reference bin: floored, finite
    assert math.isfinite(v) and v > 1
    with pytest.raises(ValueError):
        drift.psi_from_counts([1, 2], [1, 2, 3])
    rng = np.random.default_rng(0)
    a = rng.normal(size=5000)
    assert drift.psi(a, rng.normal(size=5000)) < 0.02
    assert drift.psi(a, rng.normal(1.0, 1.0, size=5000)) > drift.MAJOR
    assert drift.band(0.05) == "stable" and drift.band(0.2) == "moderate"
    assert drift.band(0.3) == "major"
    # bins: #{edges < x}, plus a null bin
    assert drift.bin_counts([np.nan, 0, 1, 1.5, 3], [1, 2]).tolist() == [2, 1, 1, 1]


def test_psi_sql_matches_numpy():
    rng = np.random.default_rng(3)
    ref = np.round(rng.gamma(2.0, 2.0, 3000), 1)
    cur = np.round(rng.gamma(2.5, 2.0, 2000), 1)
    ref[:50] = np.nan
    df = pl.DataFrame(
        {"g": ["ref"] * len(ref) + ["cur"] * len(cur), "x": np.concatenate([ref, cur])}
    ).with_columns(pl.col("x").fill_nan(None))
    con = duckdb.connect()
    con.register("d", df.to_arrow())
    got = drift.psi_sql(con, "d", ["x"], "g", "ref", ["cur"])["x"]
    edges = drift.bin_edges(ref)
    assert got["edges"] == pytest.approx(edges.tolist())  # quantile_disc == numpy rule
    assert got["counts"]["ref"] == drift.bin_counts(ref, edges).tolist()
    assert got["counts"]["cur"] == drift.bin_counts(cur, edges).tolist()
    assert got["psi"]["cur"] == pytest.approx(drift.psi(ref, cur))


def test_drift_report_end_to_end(trained, explained, tmp_path):
    fv = trained["dir"] / "rr" / "features_val.parquet"
    # a detector-features-like table: train/val/test with a few columns + label (ignored)
    sp = pl.read_parquet(trained["prepared"]["dir"] / "split.parquet")
    tx = pl.read_parquet(trained["prepared"]["tx"]).join(sp, on="edge_id")
    tx.select(
        "edge_id",
        "split",
        "is_laundering",
        "ts",
        pl.col("amount_paid").log1p().alias("log_amount_paid"),
        (pl.col("from_bank") == pl.col("to_bank")).cast(pl.Int8).alias("same_bank"),
    ).write_parquet(tmp_path / "features.parquet")
    rep = drift.run(
        features=tmp_path / "features.parquet",
        val_features=fv,
        test_features=explained["dir"] / "feat.parquet",
        val_scores=explained["dir"] / "s_val_oof.parquet",
        test_scores=explained["dir"] / "s.parquet",
        alerts=[trained["dir"] / "alerts_val.parquet", trained["dir"] / "alerts.parquet"],
        split=trained["prepared"]["dir"] / "split.parquet",
        out_json=tmp_path / "drift.json",
        out_md=tmp_path / "drift.md",
        memory_limit="256MB",
        threads=1,
    )
    det = rep["detector_features"]["features"]
    assert {r["feature"] for r in det} == {"log_amount_paid", "same_bank"}  # no label / meta
    assert set(rep["alert_features"]["scores"]) == {"reranker_score", "p_laundering"}
    assert all(r["feature"] != "label" for r in rep["alert_features"]["features"])
    assert rep["alert_volume"] and all(r["n_tx"] >= r["n_alerts"] for r in rep["alert_volume"])
    md = (tmp_path / "drift.md").read_text()
    assert "# Drift report" in md and "| log_amount_paid |" in md
    with pytest.raises(ValueError):
        drift.alert_drift(pl.read_parquet(fv), pl.read_parquet(fv), ["detector_score"])
