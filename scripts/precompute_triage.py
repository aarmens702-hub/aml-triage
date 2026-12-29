"""Precompute triage scores and explanations for the test alerts (triage tool data).

Writes outputs/triage_scores.parquet with the four existing columns (alert_id, detector_score,
reranker_score, reranker_percentile, computed exactly as before) plus p_laundering, shap_base,
reasons and similar_alerts (docs/triage-explanations.md), and next to it triage_scores.json (run
stats), triage_scores_calibration.json and triage_scores_similar_map.parquet. Run it niced:

    nice -n 10 uv run python scripts/precompute_triage.py

``--scores-only`` runs the old path (``triage_server.precompute_triage``, four columns only).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from aml_triage.agent.triage_server import (
    DEFAULT_ALERTS,
    DEFAULT_BEFORE,
    DEFAULT_MODEL_DIR,
    DEFAULT_SCORES,
    DEFAULT_SPLIT,
    DEFAULT_TX,
    REPO_ROOT,
    precompute_triage,
)

DEFAULT_VAL_ALERTS = REPO_ROOT / "outputs" / "alerts_val.parquet"
DEFAULT_KEY = REPO_ROOT / "data" / "keys" / "triage_similar.key"


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--alerts", type=Path, default=DEFAULT_ALERTS)
    p.add_argument("--val-alerts", type=Path, default=DEFAULT_VAL_ALERTS)
    p.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR)
    p.add_argument("--transactions", type=Path, default=DEFAULT_TX)
    p.add_argument("--split", type=Path, default=DEFAULT_SPLIT)
    p.add_argument("--out", type=Path, default=DEFAULT_SCORES)
    p.add_argument("--key", type=Path, default=DEFAULT_KEY, help="HMAC key for similar-alert ids")
    p.add_argument("--before", default=DEFAULT_BEFORE, help="only alerts before this date")
    p.add_argument("--chunk", type=int, default=5000, help="alerts per feature pass")
    p.add_argument("--memory-limit", default="1500MB", help="DuckDB memory cap")
    p.add_argument("--threads", type=int, default=2)
    p.add_argument("--folds", type=int, default=5, help="cross-fitting folds for calibration")
    p.add_argument(
        "--features-out",
        type=Path,
        default=None,
        help="label-free test features (default <model-dir>/features_triage.parquet)",
    )
    p.add_argument("--scores-only", action="store_true", help="old four-column output only")
    a = p.parse_args(argv)
    common = dict(
        alerts=a.alerts,
        model_dir=a.model_dir,
        transactions=a.transactions,
        split=a.split,
        out=a.out,
        before=a.before or None,
        chunk=a.chunk,
        memory_limit=a.memory_limit,
        threads=a.threads,
    )
    if a.scores_only:
        stats = precompute_triage(**common)
    else:
        from aml_triage.triage_explain import precompute

        stats = precompute(
            **common,
            val_alerts=a.val_alerts,
            key_path=a.key,
            folds=a.folds,
            features_out=a.features_out or a.model_dir / "features_triage.parquet",
        )
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
