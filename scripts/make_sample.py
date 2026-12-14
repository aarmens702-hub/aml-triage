"""Draw the frozen headroom-test sample from the test alerts.

Seed 13: 100 false positives + 100 true positives, plus a balanced 25/25 subset of those 200
for the repeat-run and leakage checks. Writes ids and subset membership (no labels).
Refuses to overwrite an existing sample unless --force.

Always prints how many TP / FP alerts fall before and after 2022-09-10 00:00 (and 09-11 00:00,
plus a per-day table), so the decision on the post-Sep-10 simulator tail can be made first.
--max-ts: only alerts with timestamp strictly before it are eligible. Default 2022-09-11 00:00
(analysis plan Amendment 1: the Sep 11+ simulator tail is excluded). "--max-ts none" = no cut.
--dry-run prints the breakdown and the pool size and writes nothing.

Usage: uv run python scripts/make_sample.py [--alerts outputs/alerts.parquet]
           [--out outputs/sample.json] [--max-ts "2022-09-11 00:00"|none] [--dry-run] [--force]
"""

import argparse
import sys
from pathlib import Path

from aml_triage.sample import (
    DEFAULT_MAX_TS,
    SEED,
    apply_max_ts,
    build_sample_doc,
    format_breakdown,
    load_alert_labels,
    parse_ts,
    timestamp_breakdown,
    write_sample,
)


def main(argv=None):
    p = argparse.ArgumentParser(description="Draw the frozen headroom-test sample.")
    p.add_argument("--alerts", type=Path, default=Path("outputs/alerts.parquet"))
    p.add_argument("--out", type=Path, default=Path("outputs/sample.json"))
    p.add_argument(
        "--max-ts",
        default=DEFAULT_MAX_TS,
        help=(
            "keep only alerts with timestamp strictly before this (YYYY-MM-DD[ HH:MM]); "
            f"default {DEFAULT_MAX_TS} (plan Amendment 1); 'none' disables the cut"
        ),
    )
    p.add_argument("--dry-run", action="store_true", help="print the breakdown; write nothing")
    p.add_argument("--force", action="store_true", help="overwrite an existing sample")
    args = p.parse_args(argv)
    if args.max_ts is not None and args.max_ts.strip().lower() == "none":
        args.max_ts = None

    alerts = load_alert_labels(args.alerts, with_time=True)
    print(format_breakdown(timestamp_breakdown(alerts)))
    if args.max_ts is None:
        print("no timestamp cut (--max-ts none): every test alert is eligible")
    else:
        pool = apply_max_ts(alerts, args.max_ts)
        n_tp = int((pool["label"] == 1).sum())
        print(
            f"cut: timestamp < {parse_ts(args.max_ts)}: pool {pool.height} alerts "
            f"({n_tp} TP / {pool.height - n_tp} FP); {alerts.height - pool.height} excluded"
        )
    if args.dry_run:
        print("dry run: nothing written")
        return
    if args.out.exists() and not args.force:
        sys.exit(f"refusing to overwrite {args.out}: the sample is frozen once drawn (use --force)")
    doc = build_sample_doc(args.alerts, seed=SEED, max_ts=args.max_ts)
    write_sample(doc, args.out, force=args.force)
    n_sub = sum(a["in_subset"] for a in doc["alerts"])
    av = doc["alerts_available"]
    print(
        f"wrote {args.out}: {len(doc['alerts'])} alerts ({n_sub} in subset) from a pool of "
        f"{av['total']} test alerts ({av['fp']} FP / {av['tp']} TP), max_ts={doc['max_ts']}; "
        f"fingerprint {doc['alerts_fingerprint'][:12]}"
    )


if __name__ == "__main__":
    main()
