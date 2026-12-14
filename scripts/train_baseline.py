"""Train the XGBoost baseline; write metrics.json, scores.parquet and alerts.parquet.

Usage: uv run python scripts/train_baseline.py [--data data/processed] [--out outputs]
"""

import argparse
import json
from pathlib import Path

from aml_triage.baseline import TrainConfig, train_and_evaluate


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--data", type=Path, default=Path("data/processed"))
    p.add_argument("--out", type=Path, default=Path("outputs"))
    p.add_argument("--n-estimators", type=int, default=TrainConfig.n_estimators)
    p.add_argument("--nthread", type=int, default=TrainConfig.nthread)
    args = p.parse_args(argv)
    cfg = TrainConfig(n_estimators=args.n_estimators, nthread=args.nthread)
    m = train_and_evaluate(
        args.data / "features.parquet",
        args.data / "transactions.parquet",
        args.data / "typology.parquet",
        args.out,
        cfg,
    )
    summary = {
        "test_minority_f1": m["test_minority_f1"],
        "test_pr_auc": m["test"]["pr_auc"],
        "thresholds": m["thresholds"],
        "test_at_recall_90": m["test_at"]["val_recall_90"],
        "test_at_recall_95": m["test_at"]["val_recall_95"],
        "alerts_files": m["alerts_files"],
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
