"""Temporal train/val/test split, reproducing IBM/Multi-GNN (Egressy et al., AAAI-24).

Source: https://github.com/IBM/Multi-GNN/blob/main/data_loading.py (get_data, "data splitting").

Rule, as in their code:
1. t = Timestamp - min(Timestamp), in seconds. (format_kaggle_files.py stores seconds since
   midnight of the first row's day minus 10 s; data_loading.py then subtracts the minimum, so the
   day grid starts at the earliest transaction. Only differences matter, so epoch seconds give the
   same t.)
2. n_days = int(max(t) / 86400 + 1); day d holds transactions with d*86400 <= t < (d+1)*86400.
3. Over all day cut points (i, j) with 0 <= i < j < n_days (itertools.combinations), the split is
   train = days [0, i), val = days [i, j), test = days [j, n_days), chosen to minimise
   max_k |share_k - target_k| / target_k with targets (0.6, 0.2, 0.2) on transaction counts.
   Ties go to the first (i, j) in combinations order, as with Python's min() over their dict.
4. Whole days go to one split, so shares are only roughly 60/20/20.

Multi-GNN also lets val/test GNN message passing see earlier edges (train for val, everything for
test); for our tabular baseline this is matched by past-only features over the full timeline.
"""

from __future__ import annotations

import argparse
import itertools
import json
from pathlib import Path

import numpy as np
import polars as pl

SPLIT_TARGETS = (0.6, 0.2, 0.2)
SECONDS_PER_DAY = 24 * 3600
SPLIT_NAMES = ("train", "val", "test")


def day_index(ts: np.ndarray) -> tuple[np.ndarray, int]:
    t = ts - ts.min()
    n_days = int(t.max() / SECONDS_PER_DAY + 1)
    return (t // SECONDS_PER_DAY).astype(np.int64), n_days


def choose_cut_days(
    daily_counts: np.ndarray, targets: tuple[float, float, float] = SPLIT_TARGETS
) -> tuple[int, int]:
    """Return (i, j): train = days [0, i), val = [i, j), test = [j, n_days)."""
    d = np.asarray(daily_counts, dtype=np.int64)
    total = d.sum()
    best, best_score = None, None
    for i, j in itertools.combinations(range(len(d)), 2):
        totals = (d[:i].sum(), d[i:j].sum(), d[j:].sum())
        score = max(abs(v / total - t) / t for v, t in zip(totals, targets, strict=True))
        if best_score is None or score < best_score:
            best, best_score = (i, j), score
    if best is None:
        raise ValueError("need at least 2 days of data to split")
    return best


def temporal_split(tx: pl.DataFrame) -> tuple[pl.DataFrame, dict]:
    """tx needs columns edge_id, ts (epoch seconds), is_laundering."""
    ts = tx["ts"].to_numpy()
    y = tx["is_laundering"].to_numpy()
    day, n_days = day_index(ts)
    daily = np.bincount(day, minlength=n_days)
    daily_pos = np.bincount(day, weights=y, minlength=n_days).astype(np.int64)
    i, j = choose_cut_days(daily)
    code = np.where(day < i, 0, np.where(day < j, 1, 2))
    out = pl.DataFrame(
        {
            "edge_id": tx["edge_id"],
            "day": day,
            "split": pl.Series(np.array(SPLIT_NAMES)[code]),
        }
    )
    info: dict = {
        "rule": "Multi-GNN data_loading.py: whole days, min max relative error to 60/20/20",
        "source": "https://github.com/IBM/Multi-GNN/blob/main/data_loading.py",
        "n_days": n_days,
        "cut_days": {"val_start": int(i), "test_start": int(j)},
        "daily_transactions": daily.tolist(),
        "daily_laundering": daily_pos.tolist(),
    }
    for k, name in enumerate(SPLIT_NAMES):
        mask = code == k
        n = int(mask.sum())
        info[name] = {
            "days": [int(x) for x in np.unique(day[mask])],
            "transactions": n,
            "share": n / len(code),
            "laundering": int(y[mask].sum()),
            "illicit_rate": float(y[mask].mean()) if n else 0.0,
        }
    return out, info


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Multi-GNN temporal split.")
    p.add_argument("transactions_parquet", type=Path)
    p.add_argument("--out", type=Path, default=Path("data/processed/split.parquet"))
    args = p.parse_args(argv)
    tx = pl.read_parquet(args.transactions_parquet, columns=["edge_id", "ts", "is_laundering"])
    split, info = temporal_split(tx)
    split.write_parquet(args.out)
    args.out.with_suffix(".json").write_text(json.dumps(info, indent=2))
    print(json.dumps({k: info[k] for k in ("cut_days", "train", "val", "test")}, indent=2))


if __name__ == "__main__":
    main()
