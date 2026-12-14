"""Precompute detector + re-ranker triage scores for the test alerts (triage tool data).

Writes outputs/triage_scores.parquet (alert_id, detector_score, reranker_score,
reranker_percentile) and outputs/triage_scores.json (run stats). Run it niced on the laptop:

    nice -n 10 uv run python scripts/precompute_triage.py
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
    precompute_triage,
)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--alerts", type=Path, default=DEFAULT_ALERTS)
    p.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR)
    p.add_argument("--transactions", type=Path, default=DEFAULT_TX)
    p.add_argument("--split", type=Path, default=DEFAULT_SPLIT)
    p.add_argument("--out", type=Path, default=DEFAULT_SCORES)
    p.add_argument("--before", default=DEFAULT_BEFORE, help="only alerts before this date")
    p.add_argument("--chunk", type=int, default=5000, help="alerts per feature pass")
    p.add_argument("--memory-limit", default="1500MB", help="DuckDB memory cap")
    p.add_argument("--threads", type=int, default=2)
    a = p.parse_args(argv)
    stats = precompute_triage(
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
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
