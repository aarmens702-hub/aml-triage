"""Headroom-test analysis exactly as frozen in the analysis plan; prints GO / KILL.

Inputs: test alerts (labels), the frozen sample, the agent runs log and the re-ranker scores.
Writes outputs/headroom_report.json and outputs/headroom_report.md.

Usage: uv run python scripts/analyze_headroom.py [--alerts outputs/alerts.parquet]
           [--sample outputs/sample.json] [--runs outputs/agent_runs.jsonl]
           [--reranker outputs/reranker/scores.parquet] [--out outputs/headroom_report]
"""

import argparse
import json
import math
import sys
from pathlib import Path

import polars as pl

from aml_triage.analysis import N_BOOT, load_runs, run_analysis, summary_lines, to_markdown
from aml_triage.sample import alerts_fingerprint, load_alert_labels, load_sample


def _json_safe(x):
    if isinstance(x, float) and math.isinf(x):
        return "+inf" if x > 0 else "-inf"
    if isinstance(x, dict):
        return {str(k): _json_safe(v) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [_json_safe(v) for v in x]
    return x


def load_reranker(path: Path) -> dict[int, float] | None:
    if not path.exists():
        return None
    df = pl.read_parquet(path)
    id_col = "edge_id" if "edge_id" in df.columns else "alert_id"
    if df[id_col].n_unique() != df.height:
        raise ValueError(f"{path} has duplicate ids")
    if df["score"].null_count() or df["score"].is_nan().any():
        raise ValueError(f"{path} has null/NaN scores")
    return dict(zip(df[id_col].cast(pl.Int64).to_list(), df["score"].to_list(), strict=True))


def main(argv=None):
    p = argparse.ArgumentParser(description="Headroom-test analysis (frozen plan).")
    p.add_argument("--alerts", type=Path, default=Path("outputs/alerts.parquet"))
    p.add_argument("--sample", type=Path, default=Path("outputs/sample.json"))
    p.add_argument("--runs", type=Path, default=Path("outputs/agent_runs.jsonl"))
    p.add_argument("--reranker", type=Path, default=Path("outputs/reranker/scores.parquet"))
    p.add_argument(
        "--out",
        type=Path,
        default=Path("outputs/headroom_report"),
        help="output stem; writes <stem>.json and <stem>.md",
    )
    p.add_argument("--n-boot", type=int, default=N_BOOT, help=argparse.SUPPRESS)  # tests only
    args = p.parse_args(argv)

    labels_df = load_alert_labels(args.alerts)
    sample = load_sample(args.sample)
    fp = alerts_fingerprint(labels_df)
    if sample.get("alerts_fingerprint") != fp:
        sys.exit(
            "alerts file changed since the sample was drawn (fingerprint mismatch); "
            "the sample is frozen against the original alerts"
        )
    labels = dict(zip(labels_df["edge_id"].to_list(), labels_df["label"].to_list(), strict=True))
    if not args.runs.exists():
        print(f"warning: {args.runs} not found; every agent run counts as missing", file=sys.stderr)
    runs = load_runs(args.runs)
    rer = load_reranker(args.reranker)
    if rer is None:
        print(f"warning: {args.reranker} not found; re-ranker rule not evaluated", file=sys.stderr)

    report = run_analysis(labels, sample["ids"], sample["subset"], runs, rer, n_boot=args.n_boot)
    report["inputs"] = {
        "alerts": str(args.alerts),
        "alerts_fingerprint": fp,
        "sample": str(args.sample),
        "sample_max_ts": sample.get("max_ts"),
        "runs": str(args.runs),
        "reranker": str(args.reranker),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.with_suffix(".json").write_text(json.dumps(_json_safe(report), indent=2) + "\n")
    args.out.with_suffix(".md").write_text(to_markdown(report))
    print("\n".join(summary_lines(report)))
    ag = report["methods"].get("agent", {})
    print(
        f"missing/failed agent runs (main): {ag.get('n_missing', 'n/a')}; "
        f"failed records in log: {len(report['runs_file']['failed_records'])}"
    )
    print(f"wrote {args.out.with_suffix('.json')} and {args.out.with_suffix('.md')}")


if __name__ == "__main__":
    main()
