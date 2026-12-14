"""Frozen headroom-test sample (analysis plan, "Sample").

From the test-set alerts, with seed 13:
- main sample: 100 false positives (label 0) and 100 true positives (label 1), drawn uniformly
  without replacement;
- check subset: 25 FPs and 25 TPs drawn uniformly from those 200, used for the repeat-run and
  leakage checks.

Determinism: alert ids are sorted before drawing, so the sample depends only on the set of
(alert id, label) pairs, not on the row order of the alerts file. The main draw and the subset
draw each start a fresh ``numpy.random.default_rng(13)``; within each draw the FPs are drawn
first, then the TPs.

``sample.json`` holds ids and subset membership only, never labels, so a harness that reads it
cannot see the answer. A content hash of the sorted (id, label) pairs of the alerts file is stored
so the analysis can check that the alerts have not changed since the draw.

Timestamp cut (``max_ts``, analysis plan Amendment 1): only alerts with timestamp strictly
BEFORE max_ts are eligible. Default 2022-09-11 00:00: from Sep 11 the test data is a sparse,
almost all-laundering simulator tail. ``max_ts=None`` disables the cut.
``timestamp_breakdown`` prints the TP/FP counts on either side of the candidate cuts.

The sample is frozen once drawn: ``write_sample`` refuses to overwrite unless ``force=True``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path

import numpy as np
import polars as pl

SEED = 13
N_PER_CLASS = 100
N_SUBSET_PER_CLASS = 25

ID_COLUMNS = ("edge_id", "transaction_id", "alert_id")
LABEL_COLUMNS = ("is_laundering", "label")
TIME_COLUMN = "timestamp"
# Candidate cuts printed for the tail decision (the Kaggle page says data ends on Sep 10).
BREAKDOWN_CUTS = ("2022-09-10 00:00", "2022-09-11 00:00")
# Analysis plan Amendment 1 (2026-12-13): sample only alerts before this time (exclusive).
DEFAULT_MAX_TS = "2022-09-11 00:00"


def _pick(cols: list[str], candidates: tuple[str, ...], what: str) -> str:
    for c in candidates:
        if c in cols:
            return c
    raise ValueError(f"alerts file has no {what} column (looked for {candidates}); has {cols}")


def parse_ts(value: str | dt.datetime) -> dt.datetime:
    """Parse a cut like '2022-09-10', '2022-09-10 00:00' or '2022-09-10T23:59:00' (naive)."""
    if isinstance(value, dt.datetime):
        return value
    v = value.strip().replace("/", "-")
    try:
        return dt.datetime.fromisoformat(v)
    except ValueError as e:
        raise ValueError(f"cannot parse timestamp {value!r}; use YYYY-MM-DD[ HH:MM]") from e


def load_alert_labels(alerts_path: str | Path, with_time: bool = False) -> pl.DataFrame:
    """Read (edge_id, label[, timestamp]) from an alerts Parquet file."""
    names = pl.scan_parquet(alerts_path).collect_schema().names()
    id_col = _pick(names, ID_COLUMNS, "alert id")
    lab_col = _pick(names, LABEL_COLUMNS, "label")
    cols = [id_col, lab_col]
    exprs = [
        pl.col(id_col).cast(pl.Int64).alias("edge_id"),
        pl.col(lab_col).cast(pl.Int8).alias("label"),
    ]
    if with_time:
        if TIME_COLUMN not in names:
            raise ValueError(f"alerts file has no {TIME_COLUMN!r} column; has {names}")
        cols.append(TIME_COLUMN)
        exprs.append(pl.col(TIME_COLUMN).cast(pl.Datetime("us")).alias("timestamp"))
    df = pl.read_parquet(alerts_path, columns=cols).select(exprs)
    if with_time and df["timestamp"].null_count():
        raise ValueError("alerts file has null timestamps")
    if df["edge_id"].null_count() or df["label"].null_count():
        raise ValueError("alerts file has null ids or labels")
    if df["edge_id"].n_unique() != df.height:
        raise ValueError("alerts file has duplicate alert ids")
    bad = set(df["label"].unique().to_list()) - {0, 1}
    if bad:
        raise ValueError(f"labels must be 0/1, found {sorted(bad)}")
    return df.sort("edge_id")


def apply_max_ts(alerts: pl.DataFrame, max_ts: str | dt.datetime | None) -> pl.DataFrame:
    """Keep alerts with timestamp < max_ts, strictly before (None = keep all)."""
    if max_ts is None:
        return alerts
    return alerts.filter(pl.col("timestamp") < parse_ts(max_ts))


def timestamp_breakdown(alerts: pl.DataFrame, cuts: tuple[str, ...] = BREAKDOWN_CUTS) -> dict:
    """TP/FP counts before / at-or-after each cut, and per calendar day."""

    def counts(df: pl.DataFrame) -> dict:
        tp = int((df["label"] == 1).sum())
        return {"tp": tp, "fp": df.height - tp}

    out: dict = {"total": counts(alerts), "cuts": {}, "per_day": []}
    for c in cuts:
        t = parse_ts(c)
        out["cuts"][c] = {
            "before": counts(alerts.filter(pl.col("timestamp") < t)),
            "at_or_after": counts(alerts.filter(pl.col("timestamp") >= t)),
        }
    days = (
        alerts.group_by(pl.col("timestamp").dt.date().alias("day"))
        .agg(tp=(pl.col("label") == 1).sum(), fp=(pl.col("label") == 0).sum())
        .sort("day")
    )
    out["per_day"] = [
        {"day": str(r["day"]), "tp": int(r["tp"]), "fp": int(r["fp"])} for r in days.to_dicts()
    ]
    return out


def format_breakdown(b: dict) -> str:
    lines = [f"test alerts: {b['total']['tp']} TP / {b['total']['fp']} FP"]
    for c, v in b["cuts"].items():
        lines.append(
            f"  before {c}: {v['before']['tp']} TP / {v['before']['fp']} FP;  "
            f"at or after: {v['at_or_after']['tp']} TP / {v['at_or_after']['fp']} FP"
        )
    lines.append("  per day (TP / FP):")
    for r in b["per_day"]:
        lines.append(f"    {r['day']}: {r['tp']:>6} / {r['fp']:>6}")
    return "\n".join(lines)


def alerts_fingerprint(labels: pl.DataFrame) -> str:
    """sha256 of the sorted (edge_id, label) pairs. Stable across Parquet rewrites."""
    df = labels.sort("edge_id")
    h = hashlib.sha256()
    h.update(np.ascontiguousarray(df["edge_id"].to_numpy().astype("<i8")).tobytes())
    h.update(np.ascontiguousarray(df["label"].to_numpy().astype("<i1")).tobytes())
    return h.hexdigest()


def draw_sample(
    labels: pl.DataFrame,
    seed: int = SEED,
    n_per_class: int = N_PER_CLASS,
    n_subset_per_class: int = N_SUBSET_PER_CLASS,
) -> dict:
    """Return {"main": {"fp": [...], "tp": [...]}, "subset": {"fp": [...], "tp": [...]}}.

    Ids inside each list are sorted ascending. Raises if a class has too few alerts.
    """
    df = labels.sort("edge_id")
    fp_ids = df.filter(pl.col("label") == 0)["edge_id"].to_numpy()
    tp_ids = df.filter(pl.col("label") == 1)["edge_id"].to_numpy()
    for name, ids in (("false positives", fp_ids), ("true positives", tp_ids)):
        if len(ids) < n_per_class:
            raise ValueError(f"only {len(ids)} {name} among alerts; need {n_per_class}")
    if n_subset_per_class > n_per_class:
        raise ValueError("subset cannot be larger than the main sample")

    rng = np.random.default_rng(seed)
    main_fp = np.sort(rng.choice(fp_ids, size=n_per_class, replace=False))
    main_tp = np.sort(rng.choice(tp_ids, size=n_per_class, replace=False))
    rng_sub = np.random.default_rng(seed)
    sub_fp = np.sort(rng_sub.choice(main_fp, size=n_subset_per_class, replace=False))
    sub_tp = np.sort(rng_sub.choice(main_tp, size=n_subset_per_class, replace=False))
    return {
        "main": {"fp": main_fp.tolist(), "tp": main_tp.tolist()},
        "subset": {"fp": sub_fp.tolist(), "tp": sub_tp.tolist()},
        "available": {"fp": int(len(fp_ids)), "tp": int(len(tp_ids))},
    }


def build_sample_doc(
    alerts_path: str | Path,
    seed: int = SEED,
    max_ts: str | dt.datetime | None = DEFAULT_MAX_TS,
) -> dict:
    """The sample.json document: ids and subset membership only (no labels)."""
    alerts = load_alert_labels(alerts_path, with_time=True)
    pool = apply_max_ts(alerts, max_ts)
    drawn = draw_sample(pool.select("edge_id", "label"), seed=seed)
    main_ids = sorted(drawn["main"]["fp"] + drawn["main"]["tp"])
    subset_ids = set(drawn["subset"]["fp"] + drawn["subset"]["tp"])
    return {
        "description": (
            "Headroom-test sample (frozen). 'alerts' lists the 200 sampled test alerts; "
            "in_subset marks the 50-alert repeat-run / leakage subset. Labels are deliberately "
            "not stored here."
        ),
        "seed": seed,
        "n_per_class": N_PER_CLASS,
        "n_subset_per_class": N_SUBSET_PER_CLASS,
        "source_alerts": str(alerts_path),
        "alerts_fingerprint": alerts_fingerprint(alerts.select("edge_id", "label")),
        "max_ts": None if max_ts is None else parse_ts(max_ts).isoformat(sep=" "),
        "max_ts_rule": "eligible alerts have timestamp < max_ts (exclusive); null = no cut",
        "alerts_in_file": alerts.height,
        "alerts_available": {"total": pool.height, **drawn["available"]},
        "created_utc": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "alerts": [{"alert_id": int(i), "in_subset": i in subset_ids} for i in main_ids],
        "subset_ids": sorted(int(i) for i in subset_ids),
    }


def write_sample(doc: dict, out_path: str | Path, force: bool = False) -> Path:
    out_path = Path(out_path)
    if out_path.exists() and not force:
        raise FileExistsError(
            f"{out_path} exists; the sample is frozen once drawn. Pass --force to redraw."
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, indent=2) + "\n")
    return out_path


def load_sample(path: str | Path) -> dict:
    doc = json.loads(Path(path).read_text())
    ids = [int(a["alert_id"]) for a in doc["alerts"]]
    if len(set(ids)) != len(ids):
        raise ValueError("sample.json has duplicate alert ids")
    subset = [int(a["alert_id"]) for a in doc["alerts"] if a["in_subset"]]
    if sorted(subset) != sorted(int(i) for i in doc["subset_ids"]):
        raise ValueError("sample.json subset_ids disagree with in_subset flags")
    return {**doc, "ids": ids, "subset": subset}
