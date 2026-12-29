"""Triage tool server (MCP stdio): the ML scores for one alert, for the case lead.

Triage is a tool, not an agent (docs/archive/assistant-plan.md): the headroom test showed the
XGBoost detector + re-ranker rank alerts far better than an LLM agent.
The scores are precomputed once by
``scripts/precompute_triage.py`` (``precompute_triage`` below) into
``outputs/triage_scores.parquet`` with columns ``alert_id, detector_score, reranker_score,
reranker_percentile``:

- ``detector_score``: the XGBoost detector's score (``outputs/alerts.parquet`` column ``score``);
- ``reranker_score``: the val-trained re-ranker with the detector score as a feature
  (``outputs/reranker/model.json``), on the same label-free, past-only features as
  ``aml_triage.reranker`` (history ``ts <= t`` when the model was trained that way);
- ``reranker_percentile``: share of the precomputed alerts (in %) whose re-ranker score is at or
  below this one.

When the parquet also has agent H's columns (``scripts/precompute_triage.py``,
docs/triage-explanations.md), the tool adds them, all labelled ``kind: model_output``:
``p_laundering`` (isotonic-calibrated on validation alerts, shown capped at 0.97 because the
map's top bin is a plateau at 1.0), ``reasons`` (top 5 TreeSHAP contributions as fixed text,
each ``source: model_output``) and ``similar_alerts`` (opaque ``sa-`` ids + similarity only;
the ``similar_id -> alert_id`` map stays server-side). Old four-column files give the old answer.

The server is started for one case's alert and offers one read-only tool, ``triage_score()``.

Run:  python -m aml_triage.agent.triage_server --alert-id 4550049 \\
          [--scores outputs/triage_scores.parquet]
"""

from __future__ import annotations

import argparse
import json
import re
import resource
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SCORES = REPO_ROOT / "outputs" / "triage_scores.parquet"
DEFAULT_ALERTS = REPO_ROOT / "outputs" / "alerts.parquet"
DEFAULT_MODEL_DIR = REPO_ROOT / "outputs" / "reranker"
DEFAULT_TX = REPO_ROOT / "data" / "processed" / "transactions.parquet"
DEFAULT_SPLIT = REPO_ROOT / "data" / "processed" / "split.parquet"
DEFAULT_BEFORE = "2022-09-11"
SCORE_COLUMNS = ("alert_id", "detector_score", "reranker_score", "reranker_percentile")
EXPLAIN_COLUMNS = ("p_laundering", "reasons", "similar_alerts")
P_CAP = 0.97  # isotonic top plateau (observed 0.971 in the top val bin): show 0.97, never 1.0
REASON_KEYS = ("rank", "family", "feature", "level", "direction", "text", "source")
SIMILAR_ID_RE = re.compile(r"^sa-[0-9a-f]{16}$")
SERVER_NAME = "aml-triage"


# ---- precompute -------------------------------------------------------------------------------


def _peak_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / 2**20 if sys.platform == "darwin" else rss / 1024  # bytes on macOS, KiB on Linux


def precompute_triage(
    *,
    alerts: Path = DEFAULT_ALERTS,
    model_dir: Path = DEFAULT_MODEL_DIR,
    transactions: Path = DEFAULT_TX,
    split: Path = DEFAULT_SPLIT,
    out: Path = DEFAULT_SCORES,
    before: str | None = DEFAULT_BEFORE,
    chunk: int = 5000,
    batch_size: int = 2000,
    memory_limit: str = "1500MB",
    threads: int = 2,
    verbose: bool = True,
) -> dict[str, Any]:
    """Score every test alert (timestamp < ``before``) with the detector and the re-ranker.

    Alerts are processed in time-ordered chunks of ``chunk`` ids, each through
    ``reranker.neighbourhood_features`` with a DuckDB memory cap, so peak memory stays bounded.
    Only the alerts file's ``edge_id, split, timestamp, score, threshold`` columns are read (no
    label). Returns run stats, also written next to ``out`` as ``<out stem>.json``.
    """
    import numpy as np
    import polars as pl
    import xgboost as xgb

    from aml_triage.reranker import neighbourhood_features, score_reranker

    t0 = time.perf_counter()
    info = json.loads((model_dir / "info.json").read_text())
    if not info["config"].get("use_detector_score", True):
        raise ValueError("expected the with-score re-ranker (use_detector_score=True)")
    booster = xgb.Booster()
    booster.load_model(str(model_dir / "model.json"))
    strict_past = bool(info.get("strict_past", False))
    hub_cap = int(info.get("hub_cap", 2000))

    al = pl.read_parquet(alerts, columns=["edge_id", "split", "timestamp", "score", "threshold"])
    al = al.filter(pl.col("split") == "test")
    if before:
        al = al.filter(pl.col("timestamp") < pl.lit(before).str.to_datetime())
    al = al.sort("timestamp", "edge_id").rename({"score": "detector_score"})
    ids = al["edge_id"].to_list()
    if not ids:
        raise ValueError("no alerts to score")

    parts: list[pl.DataFrame] = []
    n_chunks = (len(ids) + chunk - 1) // chunk
    for i in range(n_chunks):
        cids = ids[i * chunk : (i + 1) * chunk]
        feats = neighbourhood_features(
            transactions,
            split,
            cids,
            strict_past=strict_past,
            hub_cap=hub_cap,
            batch_size=batch_size,
            memory_limit=memory_limit,
            threads=threads,
        )
        df = (
            al.filter(pl.col("edge_id").is_in(cids))
            .select("edge_id", "detector_score")
            .join(feats, on="edge_id", how="inner")
        )
        if df.height != len(cids):
            raise RuntimeError(f"chunk {i}: features for {df.height} of {len(cids)} alerts")
        s = score_reranker(booster, df, info["features"])
        parts.append(
            pl.DataFrame(
                {
                    "alert_id": df["edge_id"].cast(pl.Int64),
                    "detector_score": df["detector_score"].cast(pl.Float64),
                    "reranker_score": s.astype(np.float64),
                }
            )
        )
        del feats, df
        if verbose:
            print(
                f"  chunk {i + 1}/{n_chunks}: {len(cids)} alerts, "
                f"{time.perf_counter() - t0:.0f}s, peak RSS {_peak_rss_mb():.0f} MB",
                file=sys.stderr,
                flush=True,
            )

    res = pl.concat(parts)
    n = res.height
    res = res.with_columns(
        (pl.col("reranker_score").rank(method="max") / n * 100).alias("reranker_percentile")
    ).sort("alert_id")
    out.parent.mkdir(parents=True, exist_ok=True)
    res.select(SCORE_COLUMNS).write_parquet(out)
    stats = {
        "n_alerts": n,
        "before": before,
        "split": "test",
        "model": str(model_dir / "model.json"),
        "strict_past": strict_past,
        "hub_cap": hub_cap,
        "detector_threshold": float(al["threshold"][0]),
        "chunk": chunk,
        "memory_limit": memory_limit,
        "threads": threads,
        "seconds": round(time.perf_counter() - t0, 1),
        "peak_rss_mb": round(_peak_rss_mb(), 1),
        "out": str(out),
    }
    out.with_suffix(".json").write_text(json.dumps(stats, indent=2) + "\n")
    return stats


# ---- the tool ---------------------------------------------------------------------------------


def _band(pct: float) -> str:
    if pct >= 90:
        return "in the top 10% of alerts"
    if pct >= 50:
        return "above the median alert"
    return "below the median alert"


def _explain_fields(scores: Path, alert_id: int) -> dict[str, Any]:
    """H's explanation columns for one alert, when the file has them ({} otherwise)."""
    import polars as pl

    lf = pl.scan_parquet(scores)
    have = [c for c in EXPLAIN_COLUMNS if c in lf.collect_schema().names()]
    if not have:
        return {}
    r = lf.filter(pl.col("alert_id") == int(alert_id)).select(have).collect()
    if r.height == 0:
        return {}
    r = r.row(0, named=True)
    out: dict[str, Any] = {"kind": "model_output"}
    if r.get("p_laundering") is not None:
        out["p_laundering"] = round(min(float(r["p_laundering"]), P_CAP), 3)
    if r.get("reasons") is not None:
        out["reasons"] = [
            {k: x.get(k) for k in REASON_KEYS}
            | {
                "contribution": round(float(x["contribution"]), 3),
                "source": "model_output",
            }
            for x in r["reasons"]
        ]
    if r.get("similar_alerts") is not None:
        sims = []
        for x in r["similar_alerts"]:
            sid = str(x.get("similar_id"))
            if not SIMILAR_ID_RE.match(sid):  # only opaque ids ever leave the server
                continue
            sims.append({"similar_id": sid, "similarity": round(float(x["similarity"]), 4)})
        out["similar_alerts"] = sims
    return out


def triage_record(scores: Path, alert_id: int, threshold: float | None = None) -> dict[str, Any]:
    """The tool's answer for one alert (read from the precomputed parquet)."""
    import polars as pl

    row = (
        pl.scan_parquet(scores)
        .filter(pl.col("alert_id") == int(alert_id))
        .select(SCORE_COLUMNS)
        .collect()
    )
    if row.height == 0:
        return {
            "found": False,
            "alert_id": int(alert_id),
            "explanation": "No triage score was precomputed for this alert.",
            "hint": (
                "continue the investigation without an ML score and say in the draft that none "
                "was available; calling again will not produce one"
            ),
        }
    r = row.row(0, named=True)
    det, rr, pct = r["detector_score"], r["reranker_score"], r["reranker_percentile"]
    thr = f" (alert threshold {threshold:.3f})" if threshold is not None else ""
    rec = {
        "found": True,
        "alert_id": int(alert_id),
        "detector_score": round(float(det), 4),
        "reranker_score": round(float(rr), 4),
        "reranker_percentile": round(float(pct), 1),
        "explanation": (
            f"The detector scored this alert {det:.3f}{thr}; the re-ranker, which also looks at "
            f"the two accounts' recent history, scored it {rr:.3f}, higher than "
            f"{pct:.0f}% of alerts ({_band(pct)}); higher means more likely to be laundering."
        ),
    }
    extra = _explain_fields(scores, alert_id)
    rec.update(extra)
    if "p_laundering" in extra:
        rec["explanation"] += (
            f" Calibrated on validation alerts, that is about a {extra['p_laundering']:.0%} "
            "chance (97% or more is shown as 97%)."
        )
    if "reasons" in extra:
        rec["explanation"] += (
            " The reasons are the model's top feature contributions: leads to check, not evidence."
        )
    return rec


TRIAGE_EXAMPLE = "triage_score()"
TRIAGE_DESCRIPTION = (
    "The ML triage scores for this case's alert: the detector score, the re-ranker score, the "
    "re-ranker percentile among alerts, and a one-line plain explanation; plus, when "
    "available, p_laundering (probability calibrated on validation alerts, capped at 0.97), "
    "reasons (the top 5 feature contributions as plain text, labelled model_output: leads to "
    "check, not evidence) and similar_alerts (opaque ids of the 5 most similar earlier alerts, "
    "with similarity). All of it is model output; never cite it as evidence. Takes no "
    "arguments; the alert is fixed when the server starts. found=false means no score was "
    "precomputed."
)


def build_server(scores: Path, alert_id: int, threshold: float | None = None):
    from mcp.types import ToolAnnotations

    from aml_triage.agent.contract import ContractServer, describe

    mcp = ContractServer(
        SERVER_NAME,
        instructions="ML triage scores for this case's alert (read-only, precomputed).",
        examples={"triage_score": TRIAGE_EXAMPLE},
    )

    @mcp.tool(
        description=describe(TRIAGE_DESCRIPTION, TRIAGE_EXAMPLE),
        annotations=ToolAnnotations(
            read_only_hint=True, idempotent_hint=True, open_world_hint=False
        ),
    )
    def triage_score() -> dict[str, Any]:
        rec = triage_record(scores, alert_id, threshold)
        # the alert id is the raw edge_id, whose row order leaks labels: never shown to an agent
        rec.pop("alert_id", None)
        return rec

    return mcp


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="AML triage-score MCP server (stdio).")
    p.add_argument("--alert-id", required=True, type=int, help="the case's alert (edge_id)")
    p.add_argument("--scores", type=Path, default=DEFAULT_SCORES)
    return p.parse_args(argv)


def _threshold(scores: Path) -> float | None:
    side = scores.with_suffix(".json")
    try:
        return float(json.loads(side.read_text())["detector_threshold"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if not args.scores.exists():
        raise SystemExit(f"{args.scores} not found; run scripts/precompute_triage.py")
    print(f"aml triage server: alert={args.alert_id} scores={args.scores}", file=sys.stderr)
    build_server(args.scores, args.alert_id, _threshold(args.scores)).run("stdio")


if __name__ == "__main__":
    main()
