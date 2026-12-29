"""Population stability index (PSI) drift checks between train, val and test.

PSI of a feature between a reference sample (expected, e) and a current sample (actual, a), over
bins b: ``PSI = sum_b (a_b - e_b) * ln(a_b / e_b)``, with each share floored at ``EPS`` so empty
bins stay finite. Bins are the reference's deciles (unique ``quantile_disc`` cut points, so a
feature with many ties gets fewer bins); a value ``x`` falls in bin ``#{edges < x}``, and nulls /
NaNs get their own bin. Rule of thumb: < 0.1 stable, 0.1-0.25 moderate shift, >= 0.25 major.

Three checks, no labels needed:

1. **Detector features** (``data/processed/features.parquet``, every transaction): DuckDB SQL,
   PSI of each feature for val vs train, test vs train and test vs val (``psi_sql``).
2. **Re-ranker features and scores on alerts** (polars + numpy): the val alerts'
   ``outputs/reranker/features_val.parquet`` (label column dropped) against the precomputed test
   alerts' features and scores (``psi``).
3. **Alert volume** at the frozen detector threshold: alerts per day and per 1,000 transactions.

``run`` writes ``outputs/drift_report.json`` and ``outputs/drift_report.md``.

Run:  nice -n 10 uv run python -m aml_triage.drift
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

EPS = 1e-4
N_BINS = 10
MODERATE = 0.1
MAJOR = 0.25
LABEL_COLUMNS = frozenset({"label", "is_laundering", "typology"})
DETECTOR_META = frozenset({"edge_id", "split", "is_laundering", "ts"})


def band(v: float) -> str:
    if v >= MAJOR:
        return "major"
    if v >= MODERATE:
        return "moderate"
    return "stable"


def psi_from_counts(expected, actual, eps: float = EPS) -> float:
    """PSI from two count vectors over the same bins (shares floored at ``eps``)."""
    e = np.asarray(expected, dtype=np.float64)
    a = np.asarray(actual, dtype=np.float64)
    if e.shape != a.shape or e.sum() == 0 or a.sum() == 0:
        raise ValueError("need two non-empty count vectors over the same bins")
    e = np.maximum(e / e.sum(), eps)
    a = np.maximum(a / a.sum(), eps)
    return float(np.sum((a - e) * np.log(a / e)))


def bin_edges(ref, n_bins: int = N_BINS) -> np.ndarray:
    """Unique reference cut points at q = 1/n .. (n-1)/n (``quantile_disc`` semantics)."""
    v = np.asarray(ref, dtype=np.float64)
    v = np.sort(v[~np.isnan(v)])
    if len(v) == 0:
        return np.array([])
    qs = np.arange(1, n_bins) / n_bins
    # DuckDB quantile_disc: the value at index floor(q * (n - 1)) of the sorted sample
    idx = np.floor(qs * (len(v) - 1)).astype(int)
    return np.unique(v[idx])


def bin_counts(values, edges) -> np.ndarray:
    """Counts per bin: ``len(edges) + 1`` value bins, then one null/NaN bin."""
    v = np.asarray(values, dtype=np.float64)
    nan = np.isnan(v)
    b = np.searchsorted(np.asarray(edges, dtype=np.float64), v[~nan], side="left")
    c = np.bincount(b, minlength=len(edges) + 1).astype(np.int64)
    return np.append(c, int(nan.sum()))


def psi(ref, cur, n_bins: int = N_BINS, edges=None) -> float:
    edges = bin_edges(ref, n_bins) if edges is None else np.asarray(edges, dtype=np.float64)
    return psi_from_counts(bin_counts(ref, edges), bin_counts(cur, edges))


# ---- DuckDB SQL ---------------------------------------------------------------------------------


def _qi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def psi_sql(
    con,
    relation: str,
    columns: list[str],
    group: str,
    ref: str,
    targets: list[str],
    n_bins: int = N_BINS,
    edges: dict[str, list[float]] | None = None,
) -> dict[str, dict[str, Any]]:
    """PSI of each column of ``relation`` (a table/view name or a parenthesised query) between
    the rows with ``group = ref`` and each target group, all in SQL.

    Returns ``{column: {"edges": [...], "counts": {group: [...]}, "psi": {target: value}}}``.
    """
    qs = [i / n_bins for i in range(1, n_bins)]
    out: dict[str, dict[str, Any]] = {}
    groups = [ref, *targets]
    glist = ", ".join("'" + g.replace("'", "''") + "'" for g in groups)
    for c in columns:
        col = _qi(c)
        x = f"CASE WHEN isnan(CAST({col} AS DOUBLE)) THEN NULL ELSE CAST({col} AS DOUBLE) END"
        if edges is not None and c in edges:
            e = [float(v) for v in edges[c]]
        else:
            row = con.execute(
                f"SELECT quantile_disc({x}, {qs}) FROM {relation} WHERE {_qi(group)} = ?", [ref]
            ).fetchone()
            e = sorted({float(v) for v in (row[0] or []) if v is not None})
        lit = "[" + ", ".join(repr(v) for v in e) + "]::DOUBLE[]" if e else "[]::DOUBLE[]"
        rows = con.execute(
            f"""
            SELECT g, CASE WHEN x IS NULL THEN -1
                           ELSE len(list_filter(edges, lambda e: e < x)) END AS b, count(*)
            FROM (
                SELECT {_qi(group)} AS g, {x} AS x FROM {relation}
                WHERE {_qi(group)} IN ({glist})
            ), (SELECT {lit} AS edges)
            GROUP BY ALL
            """
        ).fetchall()
        nb = len(e) + 1
        counts = {g: [0] * (nb + 1) for g in groups}
        for g, b, n in rows:
            counts[g][nb if b == -1 else int(b)] += int(n)
        res: dict[str, float | None] = {}
        for t in targets:
            if sum(counts[ref]) == 0 or sum(counts[t]) == 0:
                res[t] = None
            else:
                res[t] = psi_from_counts(counts[ref], counts[t])
        out[c] = {"edges": e, "counts": counts, "psi": res}
    return out


def detector_feature_drift(
    features: Path, memory_limit: str = "1GB", threads: int = 2, n_bins: int = N_BINS
) -> dict[str, Any]:
    """PSI of every detector feature: val vs train, test vs train, test vs val (SQL)."""
    from aml_triage.db import connect, q

    con = connect(":memory:", memory_limit=memory_limit, threads=threads)
    try:
        con.execute(f"CREATE VIEW f AS SELECT * FROM read_parquet({q(features)})")
        names = [r[0] for r in con.execute("DESCRIBE f").fetchall()]
        cols = [c for c in names if c not in DETECTOR_META and c not in LABEL_COLUMNS]
        n = dict(con.execute("SELECT split, count(*) FROM f GROUP BY 1").fetchall())
        vs_train = psi_sql(con, "f", cols, "split", "train", ["val", "test"], n_bins)
        vs_val = psi_sql(con, "f", cols, "split", "val", ["test"], n_bins)
    finally:
        con.close()
    rows = [
        {
            "feature": c,
            "val_vs_train": vs_train[c]["psi"]["val"],
            "test_vs_train": vs_train[c]["psi"]["test"],
            "test_vs_val": vs_val[c]["psi"]["test"],
        }
        for c in cols
    ]
    return {"rows_per_split": {k: int(v) for k, v in n.items()}, "features": rows}


def alert_drift(
    val_features: pl.DataFrame,
    test_features: pl.DataFrame,
    columns: list[str],
    val_scores: dict[str, np.ndarray] | None = None,
    test_scores: dict[str, np.ndarray] | None = None,
    n_bins: int = N_BINS,
) -> dict[str, Any]:
    """PSI of re-ranker features (and scores) on alerts: test alerts vs val alerts."""
    for d in (val_features, test_features):
        if set(d.columns) & LABEL_COLUMNS:
            raise ValueError("alert_drift takes label-free frames")
    rows = []
    for c in columns:
        r = val_features[c].cast(pl.Float64).fill_null(np.nan).to_numpy()
        t = test_features[c].cast(pl.Float64).fill_null(np.nan).to_numpy()
        rows.append({"feature": c, "test_vs_val": psi(r, t, n_bins)})
    scores = {}
    for k in sorted(set(val_scores or {}) & set(test_scores or {})):
        scores[k] = psi(val_scores[k], test_scores[k], n_bins)
    return {
        "n_val": int(val_features.height),
        "n_test": int(test_features.height),
        "features": rows,
        "scores": scores,
    }


def alert_volume(alerts: list[Path], split: Path) -> list[dict[str, Any]]:
    """Alerts per split day at the frozen detector threshold, and per 1,000 transactions."""
    sp = pl.scan_parquet(split).select("edge_id", "day", "split")
    tx = sp.group_by("day").agg(n_tx=pl.len())
    al = pl.concat([pl.scan_parquet(p).select("edge_id") for p in alerts]).unique()
    per = (
        al.join(sp, on="edge_id", how="inner")
        .group_by("day", "split")
        .agg(n_alerts=pl.len())
        .join(tx, on="day", how="left")
        .sort("day")
        .collect()
    )
    return [
        {
            "day": int(r["day"]),
            "split": r["split"],
            "n_alerts": int(r["n_alerts"]),
            "n_tx": int(r["n_tx"]),
            "alerts_per_1000_tx": round(1000 * r["n_alerts"] / r["n_tx"], 3),
        }
        for r in per.iter_rows(named=True)
    ]


def _top(rows: list[dict[str, Any]], key: str, n: int = 20) -> list[dict[str, Any]]:
    ok = [r for r in rows if r.get(key) is not None and not math.isnan(r[key])]
    return sorted(ok, key=lambda r: (-r[key], r["feature"]))[:n]


def to_markdown(rep: dict[str, Any], top: int = 20) -> str:
    def f(v):
        return "n/a" if v is None else f"{v:.3f} ({band(v)})"

    lines = [
        "# Drift report",
        "",
        f"Generated {rep['generated']}. PSI over reference deciles with a null bin; "
        f"< {MODERATE} stable, {MODERATE}-{MAJOR} moderate, >= {MAJOR} major. No labels used.",
        "",
    ]
    det = rep.get("detector_features")
    if det:
        lines += [
            "## Detector features (all transactions)",
            "",
            f"Rows per split: {det['rows_per_split']}.",
            "",
            f"Top {top} by test vs train:",
            "",
            "| feature | val vs train | test vs train | test vs val |",
            "|---|---|---|---|",
        ]
        for r in _top(det["features"], "test_vs_train", top):
            lines.append(
                f"| {r['feature']} | {f(r['val_vs_train'])} | {f(r['test_vs_train'])} | "
                f"{f(r['test_vs_val'])} |"
            )
        counts = {b: 0 for b in ("stable", "moderate", "major")}
        for r in det["features"]:
            if r["test_vs_train"] is not None:
                counts[band(r["test_vs_train"])] += 1
        lines += ["", f"Test vs train bands over all features: {counts}.", ""]
    al = rep.get("alert_features")
    if al:
        lines += [
            "## Re-ranker features and scores (alerts: test vs val)",
            "",
            f"{al['n_val']} val alerts, {al['n_test']} test alerts.",
            "",
            "| score | test vs val |",
            "|---|---|",
        ]
        for k, v in al["scores"].items():
            lines.append(f"| {k} | {f(v)} |")
        lines += ["", f"Top {top} features:", "", "| feature | test vs val |", "|---|---|"]
        for r in _top(al["features"], "test_vs_val", top):
            lines.append(f"| {r['feature']} | {f(r['test_vs_val'])} |")
        lines.append("")
    vol = rep.get("alert_volume")
    if vol:
        lines += [
            "## Alert volume at the frozen detector threshold",
            "",
            "| day | split | alerts | transactions | alerts per 1,000 tx |",
            "|---|---|---|---|---|",
        ]
        for r in vol:
            lines.append(
                f"| {r['day']} | {r['split']} | {r['n_alerts']} | {r['n_tx']} | "
                f"{r['alerts_per_1000_tx']} |"
            )
        lines.append("")
    return "\n".join(lines)


def run(
    *,
    features: Path | None,
    val_features: Path | None,
    test_features: Path | None,
    val_scores: Path | None,
    test_scores: Path | None,
    alerts: list[Path],
    split: Path | None,
    out_json: Path,
    out_md: Path,
    memory_limit: str = "1GB",
    threads: int = 2,
) -> dict[str, Any]:
    """Write the drift report. Missing inputs are skipped (their section is left out)."""
    from datetime import UTC, datetime

    def ok(p):
        return p is not None and Path(p).exists()

    t0 = time.perf_counter()
    rep: dict[str, Any] = {"generated": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if ok(features):
        rep["detector_features"] = detector_feature_drift(features, memory_limit, threads)
    if ok(val_features) and ok(test_features):
        fv = pl.read_parquet(val_features)
        fv = fv.drop([c for c in fv.columns if c in LABEL_COLUMNS])
        ft = pl.read_parquet(test_features)
        cols = [c for c in fv.columns if c in ft.columns and c != "edge_id"]
        vs: dict[str, np.ndarray] = {}
        ts: dict[str, np.ndarray] = {}
        if ok(val_scores) and ok(test_scores):
            # val side: out-of-fold re-ranker scores (the deployed model saw every val alert)
            v = pl.read_parquet(val_scores)
            t = pl.read_parquet(test_scores)
            for k in ("reranker_score", "p_laundering"):
                if k in v.columns and k in t.columns:
                    vs[k] = v[k].cast(pl.Float64).to_numpy()
                    ts[k] = t[k].cast(pl.Float64).to_numpy()
        rep["alert_features"] = alert_drift(fv, ft, cols, vs, ts)
    if alerts and ok(split) and all(ok(p) for p in alerts):
        rep["alert_volume"] = alert_volume(alerts, split)
    rep["seconds"] = round(time.perf_counter() - t0, 1)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(rep, indent=2) + "\n")
    out_md.write_text(to_markdown(rep))
    return rep


def main(argv: list[str] | None = None) -> None:
    root = Path(__file__).resolve().parents[2]
    out = root / "outputs"
    p = argparse.ArgumentParser(description="PSI drift report (train / val / test).")
    p.add_argument("--features", type=Path, default=root / "data/processed/features.parquet")
    p.add_argument("--val-features", type=Path, default=out / "reranker/features_val.parquet")
    p.add_argument("--test-features", type=Path, default=out / "reranker/features_triage.parquet")
    p.add_argument("--val-scores", type=Path, default=out / "triage_scores_val_oof.parquet")
    p.add_argument("--test-scores", type=Path, default=out / "triage_scores.parquet")
    p.add_argument(
        "--alerts",
        type=Path,
        nargs="*",
        default=[out / "alerts_val.parquet", out / "alerts.parquet"],
    )
    p.add_argument("--split", type=Path, default=root / "data/processed/split.parquet")
    p.add_argument("--out", type=Path, default=out / "drift_report.json")
    p.add_argument("--memory-limit", default="1GB")
    p.add_argument("--threads", type=int, default=2)
    p.add_argument("--skip-detector", action="store_true", help="skip the 5M-row SQL pass")
    a = p.parse_args(argv)
    rep = run(
        features=None if a.skip_detector else a.features,
        val_features=a.val_features,
        test_features=a.test_features,
        val_scores=a.val_scores,
        test_scores=a.test_scores,
        alerts=a.alerts,
        split=a.split,
        out_json=a.out,
        out_md=a.out.with_suffix(".md"),
        memory_limit=a.memory_limit,
        threads=a.threads,
    )
    print(f"wrote {a.out} and {a.out.with_suffix('.md')} in {rep['seconds']}s", file=sys.stderr)


if __name__ == "__main__":
    main()
