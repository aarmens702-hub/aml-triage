"""XGBoost baseline on past-only graph features.

- Trains on the train split with hist trees and scale_pos_weight = n_neg / n_pos.
- Early stopping on validation PR-AUC.
- Thresholds are chosen on validation only: best minority-class F1, and the highest score
  threshold reaching >= 90% and >= 95% validation recall.
- Reports test minority F1 (the metric of Egressy et al. AAAI-24) and test precision / recall /
  alert counts at each threshold.
- Writes alerts.parquet (test) and alerts_val.parquet (val): transactions flagged at the
  90%-recall threshold, with score, label and typology. Test alerts are the input to the agent
  headroom test; val alerts are the training set for the cheap re-ranker. Schema:
  docs/data-schema.md.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import polars as pl
import xgboost as xgb
from sklearn.metrics import average_precision_score, precision_recall_curve, roc_auc_score

from aml_triage.features import META_COLUMNS

RECALL_TARGETS = (0.90, 0.95)


@dataclass
class TrainConfig:
    n_estimators: int = 1000
    learning_rate: float = 0.05
    max_depth: int = 8
    min_child_weight: float = 1.0
    subsample: float = 0.8
    colsample_bytree: float = 0.8
    early_stopping_rounds: int = 50
    nthread: int = 4
    seed: int = 0
    params_extra: dict = field(default_factory=dict)


def f1_threshold(y: np.ndarray, s: np.ndarray) -> tuple[float, float]:
    """Threshold maximising minority-class F1 (predict 1 if score >= threshold)."""
    prec, rec, thr = precision_recall_curve(y, s)
    f1 = np.where(prec + rec > 0, 2 * prec * rec / np.maximum(prec + rec, 1e-12), 0.0)[:-1]
    k = int(np.argmax(f1))
    return float(thr[k]), float(f1[k])


def recall_threshold(y: np.ndarray, s: np.ndarray, target: float) -> float:
    """Highest threshold t with recall(score >= t) >= target."""
    pos = np.sort(s[y == 1])[::-1]
    if len(pos) == 0:
        raise ValueError("no positives to set a recall threshold")
    k = int(np.ceil(target * len(pos))) - 1
    return float(pos[min(max(k, 0), len(pos) - 1)])


def binary_metrics(y: np.ndarray, s: np.ndarray, thr: float) -> dict:
    pred = s >= thr
    tp = int((pred & (y == 1)).sum())
    fp = int((pred & (y == 0)).sum())
    fn = int((~pred & (y == 1)).sum())
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return {
        "threshold": thr,
        "alerts": tp + fp,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": prec,
        "recall": rec,
        "f1": f1,
    }


ALERT_TX_COLUMNS = [
    "edge_id",
    "timestamp",
    "from_id",
    "to_id",
    "from_bank",
    "from_account",
    "to_bank",
    "to_account",
    "amount_paid",
    "payment_currency",
    "amount_received",
    "receiving_currency",
    "payment_format",
]


def _alerts(
    scores: pl.DataFrame,
    split_name: str,
    threshold: float,
    tx: pl.DataFrame,
    typ: pl.DataFrame | None,
) -> pl.DataFrame:
    """Transactions of one split scoring >= threshold, joined to details and typology."""
    alerts = scores.filter((pl.col("split") == split_name) & (pl.col("score") >= threshold)).join(
        tx, on="edge_id", how="left"
    )
    if typ is not None:
        alerts = alerts.join(typ, on="edge_id", how="left")
    else:
        alerts = alerts.with_columns(
            attempt_id=pl.lit(None, dtype=pl.Int32), typology=pl.lit(None, dtype=pl.Utf8)
        )
    return alerts.with_columns(threshold=pl.lit(threshold)).sort("score", descending=True)


def _xy(df: pl.DataFrame, cols: list[str]) -> tuple[np.ndarray, np.ndarray]:
    x = df.select(cols).cast(pl.Float32).to_numpy()
    y = df["is_laundering"].to_numpy().astype(np.int32)
    return x, y


def train_and_evaluate(
    features_parquet: str | Path,
    transactions_parquet: str | Path,
    typology_parquet: str | Path | None,
    out_dir: str | Path,
    config: TrainConfig | None = None,
) -> dict:
    cfg = config or TrainConfig()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    lf = pl.scan_parquet(features_parquet)
    cols = [c for c in lf.collect_schema().names() if c not in META_COLUMNS]

    tr = lf.filter(pl.col("split") == "train").collect()
    x_tr, y_tr = _xy(tr, cols)
    del tr
    va = lf.filter(pl.col("split") == "val").collect()
    x_va, y_va = _xy(va, cols)
    del va
    if y_tr.sum() == 0 or y_va.sum() == 0:
        raise ValueError("train and val splits both need laundering examples")

    spw = float((y_tr == 0).sum() / max(y_tr.sum(), 1))
    params = {
        "objective": "binary:logistic",
        "eval_metric": "aucpr",
        "tree_method": "hist",
        "max_depth": cfg.max_depth,
        "learning_rate": cfg.learning_rate,
        "min_child_weight": cfg.min_child_weight,
        "subsample": cfg.subsample,
        "colsample_bytree": cfg.colsample_bytree,
        "scale_pos_weight": spw,
        "nthread": cfg.nthread,
        "seed": cfg.seed,
        **cfg.params_extra,
    }
    d_tr = xgb.QuantileDMatrix(x_tr, label=y_tr, feature_names=cols)
    d_va = xgb.DMatrix(x_va, label=y_va, feature_names=cols)
    del x_tr
    booster = xgb.train(
        params,
        d_tr,
        num_boost_round=cfg.n_estimators,
        evals=[(d_va, "val")],
        early_stopping_rounds=cfg.early_stopping_rounds,
        verbose_eval=False,
    )
    del d_tr
    it = (0, booster.best_iteration + 1)
    s_va = booster.predict(d_va, iteration_range=it)

    te = lf.filter(pl.col("split") == "test").collect()
    x_te, y_te = _xy(te, cols)
    s_te = booster.predict(xgb.DMatrix(x_te, feature_names=cols), iteration_range=it)
    del x_te

    thr_f1, val_f1 = f1_threshold(y_va, s_va)
    thresholds = {"best_val_f1": thr_f1}
    for r in RECALL_TARGETS:
        thresholds[f"val_recall_{int(r * 100)}"] = recall_threshold(y_va, s_va, r)

    def auc(y, s, fn):
        return float(fn(y, s)) if 0 < y.sum() < len(y) else None

    metrics = {
        "config": asdict(cfg),
        "scale_pos_weight": spw,
        "best_iteration": int(booster.best_iteration),
        "n_features": len(cols),
        "counts": {
            "train": [int(len(y_tr)), int(y_tr.sum())],
            "val": [int(len(y_va)), int(y_va.sum())],
            "test": [int(len(y_te)), int(y_te.sum())],
        },
        "val": {
            "pr_auc": auc(y_va, s_va, average_precision_score),
            "roc_auc": auc(y_va, s_va, roc_auc_score),
            "best_f1": val_f1,
        },
        "test": {
            "pr_auc": auc(y_te, s_te, average_precision_score),
            "roc_auc": auc(y_te, s_te, roc_auc_score),
        },
        "thresholds": thresholds,
        "val_at": {k: binary_metrics(y_va, s_va, t) for k, t in thresholds.items()},
        "test_at": {k: binary_metrics(y_te, s_te, t) for k, t in thresholds.items()},
    }
    metrics["test_minority_f1"] = metrics["test_at"]["best_val_f1"]["f1"]

    booster.save_model(out_dir / "xgb_model.json")
    imp = booster.get_score(importance_type="gain")
    (out_dir / "feature_importance.json").write_text(
        json.dumps(dict(sorted(imp.items(), key=lambda kv: -kv[1])), indent=2)
    )

    # Scores for val + test (for the re-ranker and agent sampling later).
    scores = pl.concat(
        [
            te.select("edge_id", "split", "ts", "is_laundering").with_columns(
                score=pl.Series(s_te, dtype=pl.Float32)
            ),
            lf.filter(pl.col("split") == "val")
            .select("edge_id", "split", "ts", "is_laundering")
            .collect()
            .with_columns(score=pl.Series(s_va, dtype=pl.Float32)),
        ]
    )
    scores.write_parquet(out_dir / "scores.parquet")

    thr90 = thresholds["val_recall_90"]
    metrics["threshold_recall_90"] = thr90
    metrics["threshold_recall_95"] = thresholds["val_recall_95"]
    tx = pl.scan_parquet(transactions_parquet).select(ALERT_TX_COLUMNS).collect()
    typ = None
    if typology_parquet and Path(typology_parquet).exists():
        typ = pl.read_parquet(typology_parquet).select("edge_id", "attempt_id", "typology")
    metrics["alerts_files"] = {}
    for split_name, fname in (("test", "alerts.parquet"), ("val", "alerts_val.parquet")):
        alerts = _alerts(scores, split_name, thr90, tx, typ)
        alerts.write_parquet(out_dir / fname)
        metrics["alerts_files"][split_name] = {
            "path": str(out_dir / fname),
            "threshold": thr90,
            "rows": alerts.height,
            "true_positives": int(alerts["is_laundering"].sum()),
            "false_positives": int((alerts["is_laundering"] == 0).sum()),
        }
    metrics["alerts_file"] = metrics["alerts_files"]["test"]
    (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=2))
    return metrics
