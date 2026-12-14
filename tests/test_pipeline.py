"""End-to-end: raw fixture -> prepare -> features -> XGBoost -> alerts, via the CLI scripts."""

import json
import subprocess
import sys
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[1]


def _run(script, *args):
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script), *map(str, args)],
        check=True,
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def test_end_to_end(raw_dir, tmp_path):
    proc, out = tmp_path / "processed", tmp_path / "baseline"
    _run("prepare_data.py", "--raw", raw_dir, "--out", proc)
    for f in ("transactions.parquet", "typology.parquet", "split.parquet", "split.json"):
        assert (proc / f).exists()
    _run(
        "build_features.py",
        "--transactions",
        proc / "transactions.parquet",
        "--split",
        proc / "split.parquet",
        "--out",
        proc / "features.parquet",
    )
    _run(
        "train_baseline.py", "--data", proc, "--out", out, "--n-estimators", "50", "--nthread", "1"
    )

    m = json.loads((out / "metrics.json").read_text())
    assert 0.0 <= m["test_minority_f1"] <= 1.0
    for k in ("best_val_f1", "val_recall_90", "val_recall_95"):
        assert k in m["thresholds"]
    assert m["val_at"]["val_recall_90"]["recall"] >= 0.90
    assert m["val_at"]["val_recall_95"]["recall"] >= 0.95
    assert m["thresholds"]["val_recall_95"] <= m["thresholds"]["val_recall_90"]

    alerts = pl.read_parquet(out / "alerts.parquet")
    need = {
        "edge_id",
        "score",
        "is_laundering",
        "typology",
        "attempt_id",
        "timestamp",
        "from_id",
        "to_id",
        "amount_paid",
        "payment_format",
        "threshold",
    }
    assert need <= set(alerts.columns)
    assert alerts.height == m["alerts_file"]["rows"] > 0
    assert (alerts["split"] == "test").all()
    assert (alerts["score"] >= m["thresholds"]["val_recall_90"]).all()
    split = pl.read_parquet(proc / "split.parquet")
    n_test_flagged = (
        pl.read_parquet(out / "scores.parquet")
        .filter((pl.col("split") == "test") & (pl.col("score") >= m["thresholds"]["val_recall_90"]))
        .height
    )
    assert n_test_flagged == alerts.height
    assert split.filter(pl.col("split") == "test").height == m["counts"]["test"][0]
    val_alerts = pl.read_parquet(out / "alerts_val.parquet")
    assert val_alerts.columns == alerts.columns
    assert (val_alerts["split"] == "val").all()
    assert val_alerts.height == m["alerts_files"]["val"]["rows"]
    assert val_alerts["is_laundering"].sum() / m["counts"]["val"][1] >= 0.90
    assert m["threshold_recall_90"] == m["thresholds"]["val_recall_90"]
    assert m["threshold_recall_95"] == m["thresholds"]["val_recall_95"]
    # typology only on laundering rows
    assert alerts.filter(pl.col("typology").is_not_null())["is_laundering"].eq(1).all()


def test_download_script_only_hi_small():
    s = (ROOT / "scripts" / "download.sh").read_text()
    files_line = next(line for line in s.splitlines() if line.startswith("FILES="))
    assert files_line == 'FILES=("HI-Small_Trans.csv" "HI-Small_Patterns.txt")'
    assert '-f "$f"' in s  # always single-file downloads
