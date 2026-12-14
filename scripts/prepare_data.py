"""CSV -> Parquet, patterns -> typology labels, Multi-GNN temporal split.

Usage: uv run python scripts/prepare_data.py [--raw data/raw] [--out data/processed]
"""

import argparse
import json
from pathlib import Path

import polars as pl

from aml_triage.data import convert_transactions
from aml_triage.patterns import label_transactions, parse_patterns, print_report
from aml_triage.split import temporal_split


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--raw", type=Path, default=Path("data/raw"))
    p.add_argument("--out", type=Path, default=Path("data/processed"))
    p.add_argument("--prefix", default="HI-Small")
    args = p.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    tx = args.out / "transactions.parquet"

    print("[1/3] converting transactions CSV -> Parquet")
    stats = convert_transactions(
        args.raw / f"{args.prefix}_Trans.csv", tx, accounts_out=args.out / "accounts.parquet"
    )
    print(json.dumps(stats, indent=2))

    print("[2/3] parsing patterns and joining typologies")
    pats = parse_patterns(args.raw / f"{args.prefix}_Patterns.txt")
    pats.write_parquet(args.out / "patterns.parquet")
    report = label_transactions(tx, pats, args.out / "typology.parquet")
    (args.out / "typology_report.json").write_text(json.dumps(report, indent=2))
    print_report(report)

    print("[3/3] temporal split (IBM/Multi-GNN rule)")
    split, info = temporal_split(pl.read_parquet(tx, columns=["edge_id", "ts", "is_laundering"]))
    split.write_parquet(args.out / "split.parquet")
    (args.out / "split.json").write_text(json.dumps(info, indent=2))
    for name in ("train", "val", "test"):
        s = info[name]
        print(
            f"  {name}: days {s['days']} | {s['transactions']} tx ({s['share']:.1%}) | "
            f"{s['laundering']} laundering ({s['illicit_rate']:.3%})"
        )


if __name__ == "__main__":
    main()
