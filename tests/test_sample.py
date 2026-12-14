"""Sampler: deterministic, balanced, label-free output, frozen (no overwrite), timestamp cut."""

import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from aml_triage.sample import (
    DEFAULT_MAX_TS,
    alerts_fingerprint,
    apply_max_ts,
    build_sample_doc,
    draw_sample,
    load_alert_labels,
    load_sample,
    timestamp_breakdown,
    write_sample,
)

ROOT = Path(__file__).resolve().parents[1]
START = dt.datetime(2022, 9, 9)


def _alerts(path, n_fp=400, n_tp=150, n_tail_fp=5, n_tail_tp=60, seed=0, shuffle=False):
    """Synthetic alerts: Sep 9-10 body plus a Sep 11+ tail (ids are not contiguous)."""
    rng = np.random.default_rng(seed)
    n_body = n_fp + n_tp
    n = n_body + n_tail_fp + n_tail_tp
    ids = rng.choice(10_000_000, size=n, replace=False)
    labels = [0] * n_fp + [1] * n_tp + [0] * n_tail_fp + [1] * n_tail_tp
    minutes = list(rng.integers(0, 2 * 24 * 60, size=n_body)) + list(
        rng.integers(2 * 24 * 60, 5 * 24 * 60, size=n - n_body)
    )
    df = pl.DataFrame(
        {
            "edge_id": ids.astype(np.int64),
            "is_laundering": np.array(labels, dtype=np.int8),
            "score": rng.random(n).astype(np.float32),
            "timestamp": [START + dt.timedelta(minutes=int(m)) for m in minutes],
        }
    )
    if shuffle:
        df = df.sample(fraction=1.0, shuffle=True, seed=seed + 1)
    df.write_parquet(path)
    return df


def test_default_cut_is_amendment_1(tmp_path):
    assert DEFAULT_MAX_TS == "2022-09-11 00:00"
    df = _alerts(tmp_path / "a.parquet")
    pool = apply_max_ts(load_alert_labels(tmp_path / "a.parquet", with_time=True), DEFAULT_MAX_TS)
    assert pool.height == 550 and pool["timestamp"].max() < dt.datetime(2022, 9, 11)
    doc = build_sample_doc(tmp_path / "a.parquet")
    tail = set(df.filter(pl.col("timestamp") >= dt.datetime(2022, 9, 11))["edge_id"].to_list())
    assert not tail & {a["alert_id"] for a in doc["alerts"]}
    assert doc["max_ts"] == "2022-09-11 00:00:00"
    assert doc["alerts_available"] == {"total": 550, "fp": 400, "tp": 150}


def test_cut_is_exclusive():
    df = pl.DataFrame(
        {
            "edge_id": [1, 2, 3],
            "label": [0, 1, 0],
            "timestamp": [
                dt.datetime(2022, 9, 10, 23, 59),
                dt.datetime(2022, 9, 11, 0, 0),
                dt.datetime(2022, 9, 11, 0, 1),
            ],
        }
    )
    assert apply_max_ts(df, "2022-09-11 00:00")["edge_id"].to_list() == [1]
    assert apply_max_ts(df, None).height == 3


def test_no_cut_option(tmp_path):
    _alerts(tmp_path / "a.parquet")
    doc = build_sample_doc(tmp_path / "a.parquet", max_ts=None)
    assert doc["max_ts"] is None and doc["alerts_available"]["total"] == 615


def test_balanced_and_subset(tmp_path):
    df = _alerts(tmp_path / "a.parquet")
    lab = dict(zip(df["edge_id"].to_list(), df["is_laundering"].to_list(), strict=True))
    doc = build_sample_doc(tmp_path / "a.parquet")
    ids = [a["alert_id"] for a in doc["alerts"]]
    sub = [a["alert_id"] for a in doc["alerts"] if a["in_subset"]]
    assert len(ids) == len(set(ids)) == 200
    assert sum(lab[i] for i in ids) == 100
    assert len(sub) == 50 and sum(lab[i] for i in sub) == 25
    assert set(sub) <= set(ids) and sorted(sub) == doc["subset_ids"]


def test_no_labels_in_sample_json(tmp_path):
    _alerts(tmp_path / "a.parquet")
    doc = build_sample_doc(tmp_path / "a.parquet")
    for a in doc["alerts"]:
        assert set(a) == {"alert_id", "in_subset"}
    text = json.dumps(doc)
    assert "is_laundering" not in text and '"label"' not in text


def test_deterministic_and_row_order_free(tmp_path):
    _alerts(tmp_path / "a.parquet")
    _alerts(tmp_path / "b.parquet", shuffle=True)
    d1 = build_sample_doc(tmp_path / "a.parquet")
    d2 = build_sample_doc(tmp_path / "a.parquet")
    d3 = build_sample_doc(tmp_path / "b.parquet")
    assert d1["alerts"] == d2["alerts"] == d3["alerts"]
    assert d1["alerts_fingerprint"] == d3["alerts_fingerprint"]


def test_seed_matters():
    labels = pl.DataFrame({"edge_id": np.arange(1000), "label": [0] * 700 + [1] * 300})
    a = draw_sample(labels, seed=13)
    b = draw_sample(labels, seed=14)
    assert a["main"] != b["main"]
    assert a == draw_sample(labels.reverse(), seed=13)


def test_seed_13_pinned():
    """Pins the exact draw so an accidental change to the sampling code is caught."""
    labels = pl.DataFrame({"edge_id": np.arange(1000), "label": [0] * 700 + [1] * 300})
    a = draw_sample(labels, seed=13)
    rng = np.random.default_rng(13)
    fp = np.sort(rng.choice(np.arange(700), size=100, replace=False)).tolist()
    tp = np.sort(rng.choice(np.arange(700, 1000), size=100, replace=False)).tolist()
    assert a["main"] == {"fp": fp, "tp": tp}
    rng2 = np.random.default_rng(13)
    assert a["subset"]["fp"] == np.sort(rng2.choice(fp, size=25, replace=False)).tolist()


def test_too_few_raises():
    labels = pl.DataFrame({"edge_id": np.arange(150), "label": [0] * 120 + [1] * 30})
    with pytest.raises(ValueError, match="only 30 true positives"):
        draw_sample(labels)


def test_fingerprint_detects_label_change(tmp_path):
    df = _alerts(tmp_path / "a.parquet")
    lab = load_alert_labels(tmp_path / "a.parquet")
    flipped = lab.with_columns(
        label=pl.when(pl.col("edge_id") == df["edge_id"][0])
        .then(1 - pl.col("label"))
        .otherwise(pl.col("label"))
    )
    assert alerts_fingerprint(lab) != alerts_fingerprint(flipped)


def test_no_overwrite_without_force(tmp_path):
    _alerts(tmp_path / "a.parquet")
    doc = build_sample_doc(tmp_path / "a.parquet")
    out = tmp_path / "sample.json"
    write_sample(doc, out)
    before = out.read_text()
    with pytest.raises(FileExistsError):
        write_sample({**doc, "seed": 99}, out)
    assert out.read_text() == before
    write_sample({**doc, "seed": 99}, out, force=True)
    assert json.loads(out.read_text())["seed"] == 99
    s = load_sample(out)
    assert len(s["ids"]) == 200 and len(s["subset"]) == 50


def test_breakdown_counts(tmp_path):
    _alerts(tmp_path / "a.parquet")
    b = timestamp_breakdown(load_alert_labels(tmp_path / "a.parquet", with_time=True))
    assert b["total"] == {"tp": 210, "fp": 405}
    assert b["cuts"]["2022-09-11 00:00"]["before"] == {"tp": 150, "fp": 400}
    assert b["cuts"]["2022-09-11 00:00"]["at_or_after"] == {"tp": 60, "fp": 5}
    assert sum(r["tp"] + r["fp"] for r in b["per_day"]) == 615


def _script(*args):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "make_sample.py"), *map(str, args)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def test_script_dry_run_force_and_refusal(tmp_path):
    _alerts(tmp_path / "a.parquet")
    out = tmp_path / "sample.json"
    r = _script("--alerts", tmp_path / "a.parquet", "--out", out, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "before 2022-09-10 00:00" in r.stdout and "before 2022-09-11 00:00" in r.stdout
    assert not out.exists()
    r = _script("--alerts", tmp_path / "a.parquet", "--out", out)
    assert r.returncode == 0, r.stderr
    first = out.read_text()
    r = _script("--alerts", tmp_path / "a.parquet", "--out", out)
    assert r.returncode != 0 and "refusing to overwrite" in r.stderr
    assert out.read_text() == first
    r = _script("--alerts", tmp_path / "a.parquet", "--out", out, "--force", "--max-ts", "none")
    assert r.returncode == 0, r.stderr
    assert json.loads(out.read_text())["max_ts"] is None
