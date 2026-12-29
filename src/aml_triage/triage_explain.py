"""Triage explanations: TreeSHAP reasons, isotonic calibration and similar past alerts.

Everything here is **model output**, computed from the re-ranker and its label-free, past-only
features (``aml_triage.reranker``). It is never evidence about an alert and never derived from a
label. Three pieces, all precomputed by ``scripts/precompute_triage.py`` into new columns of
``outputs/triage_scores.parquet`` (docs/triage-explanations.md):

1. **Reasons.** XGBoost's built-in TreeSHAP (``predict(..., pred_contribs=True)``) gives exact
   per-feature contributions to the re-ranker's margin (log-odds), which sum with the bias to the
   margin. Each alert gets its top ``N_REASONS`` contributions by absolute size, as typed records
   ``{rank, feature, family, value, level, contribution, direction, text, source}``. ``text``
   comes from a fixed dictionary (``feature_info``), for example "sender distinct payees in last
   14 d (fan-out): 14 (high); raises the score". ``level`` compares the value with the val
   alerts' feature distribution (label column dropped), so it needs no label either.
2. **Calibration.** The re-ranker was trained on all val alerts, so its in-sample val scores are
   optimistic. ``oof_scores`` cross-fits the same model (same config and number of rounds) on
   ``k`` folds of the val alerts, and ``fit_isotonic`` fits isotonic regression on those
   out-of-fold scores. The map is applied to the deployed model's test scores as
   ``p_laundering``. ``reliability_report`` checks it on val only: nested k-fold (fit on k-1
   folds of the out-of-fold scores, score the held-out fold) and an earlier-half / later-half
   time split. Test labels are never read.
3. **Similar past alerts.** k nearest neighbours by cosine similarity on the standardised feature
   vector (``Standardiser``). The pool is val alerts and test alerts, and an alert only sees pool
   alerts with ``ts`` strictly before its own (``similar_alerts``). Results are opaque ids
   (``sa-<16 hex>``, an HMAC of the edge id under a local key) and similarities; never labels,
   never edge ids (edge ids leak labels through row order).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from aml_triage.features import CURRENCIES, PAYMENT_FORMATS

SOURCE = "model_output"
N_REASONS = 5
N_SIMILAR = 5
HIGH_PCT = 90.0
LOW_PCT = 10.0
LABEL_COLUMNS = frozenset({"label", "is_laundering", "typology"})
REASON_DTYPE = pl.List(
    pl.Struct(
        {
            "rank": pl.Int32,
            "feature": pl.String,
            "family": pl.String,
            "value": pl.Float64,
            "level": pl.String,
            "contribution": pl.Float64,
            "direction": pl.String,
            "text": pl.String,
            "source": pl.String,
        }
    )
)
SIMILAR_DTYPE = pl.List(pl.Struct({"similar_id": pl.String, "similarity": pl.Float64}))


# ---- the feature dictionary ---------------------------------------------------------------------

FAMILIES = (
    "detector",
    "amount",
    "velocity",
    "fan",
    "cycle",
    "currency",
    "format",
    "timing",
    "bank",
)
_SIDE = {"u": "sender", "v": "receiver"}
_FMT_BY_NAME = {f.lower().replace(" ", "_"): f for f in PAYMENT_FORMATS}
# kinds whose value is compared with the val-alert distribution (high / typical / low)
_LEVELLED = frozenset({"count", "usd", "share", "amount", "usd_amount", "score"})


@dataclass(frozen=True)
class FeatureInfo:
    family: str
    phrase: str
    kind: str  # count | usd | share | flag | format | currency | amount | usd_amount | score | hour


_FIXED = {
    "detector_score": FeatureInfo("detector", "detector score", "score"),
    "log_amount_paid": FeatureInfo("amount", "amount paid (payment currency)", "amount"),
    "log_amount_received": FeatureInfo("amount", "amount received (receiving currency)", "amount"),
    "log_amount_usd": FeatureInfo("amount", "amount in USD", "usd_amount"),
    "payment_format_code": FeatureInfo("format", "payment format", "format"),
    "payment_currency_code": FeatureInfo("currency", "payment currency", "currency"),
    "receiving_currency_code": FeatureInfo("currency", "receiving currency", "currency"),
    "cross_currency": FeatureInfo("currency", "cross-currency payment", "flag"),
    "same_bank": FeatureInfo("bank", "both accounts at the same bank", "flag"),
    "self_loop": FeatureInfo("cycle", "self-transfer", "flag"),
    "round_amount": FeatureInfo("amount", "round-number amount", "flag"),
    "hour": FeatureInfo("timing", "hour of day", "hour"),
    "cycle2_to_sender": FeatureInfo(
        "cycle", "receiver has paid the sender before (2-cycle)", "flag"
    ),
    "cycle3_to_sender": FeatureInfo(
        "cycle", "money went receiver -> another account -> sender before (3-cycle)", "flag"
    ),
}
_SIDED = [
    (r"(in|out)_cnt_(\d+)d", "velocity", "count", "{dir} payments in last {w} d"),
    (r"(in|out)_usd_(\d+)d", "amount", "usd", "money {dir_usd} in last {w} d"),
    (r"fan_in_(\d+)d", "fan", "count", "distinct payers in last {w} d (fan-in)"),
    (r"fan_out_(\d+)d", "fan", "count", "distinct payees in last {w} d (fan-out)"),
    (r"n_cp_(\d+)d", "fan", "count", "distinct counterparties in last {w} d"),
    (r"self_cnt_(\d+)d", "cycle", "count", "self-transfers in last {w} d"),
    (r"round_share_(\d+)d", "amount", "share", "share of round-number payments in last {w} d"),
    (r"n_currencies_(\d+)d", "currency", "count", "currencies used in last {w} d"),
    (r"cross_share_(\d+)d", "currency", "share", "share of cross-currency payments in last {w} d"),
    (r"fmt_([a-z_]+)_share_(\d+)d", "format", "share", "share of {fmt} payments in last {w} d"),
    (r"deg_out_all", "fan", "count", "distinct payees up to this alert"),
    (r"deg_in_all", "fan", "count", "distinct payers up to this alert"),
    (r"reach2_out", "fan", "count", "accounts reachable in two outgoing hops"),
    (r"reach2_in", "fan", "count", "accounts reaching it in two incoming hops"),
]


def feature_info(name: str) -> FeatureInfo:
    """The fixed dictionary entry for a re-ranker feature. Unknown names raise KeyError."""
    if name in _FIXED:
        return _FIXED[name]
    m = re.fullmatch(r"(u|v)_(.+)", name)
    if m:
        side, rest = _SIDE[m.group(1)], m.group(2)
        for pat, family, kind, tmpl in _SIDED:
            mm = re.fullmatch(pat, rest)
            if not mm:
                continue
            g = mm.groups()
            ctx: dict[str, str] = {}
            if pat.startswith("(in|out)"):
                ctx = {
                    "dir": "incoming" if g[0] == "in" else "outgoing",
                    "dir_usd": "received" if g[0] == "in" else "sent",
                    "w": g[1],
                }
            elif pat.startswith("fmt_"):
                if g[0] not in _FMT_BY_NAME:
                    break
                ctx = {"fmt": _FMT_BY_NAME[g[0]], "w": g[1]}
            elif g:
                ctx = {"w": g[0]}
            return FeatureInfo(family, f"{side} {tmpl.format(**ctx)}", kind)
    raise KeyError(f"no plain-language entry for feature {name!r}")


def _missing(x: float | None) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


def format_value(name: str, x: float | None) -> str:
    info = feature_info(name)
    if _missing(x):
        return "not computed (hub account)" if "reach2" in name else "no history"
    k = info.kind
    if k == "count":
        return f"{int(round(x)):,}"
    if k in ("usd", "usd_amount"):
        v = x if k == "usd" else math.expm1(x)
        return f"${v:,.0f}"
    if k == "amount":
        return f"{math.expm1(x):,.2f}"
    if k == "share":
        return f"{100 * x:.0f}%"
    if k == "flag":
        return "yes" if x >= 0.5 else "no"
    if k == "format":
        i = int(x)
        return PAYMENT_FORMATS[i] if 0 <= i < len(PAYMENT_FORMATS) else "other"
    if k == "currency":
        i = int(x)
        return CURRENCIES[i] if 0 <= i < len(CURRENCIES) else "other"
    if k == "hour":
        return f"{int(x):02d}:00"
    return f"{x:.3f}"  # score


# ---- reference distribution (val alerts, label-free) -------------------------------------------


def drop_labels(df: pl.DataFrame) -> pl.DataFrame:
    return df.drop([c for c in df.columns if c in LABEL_COLUMNS])


@dataclass
class Reference:
    """Sorted non-null values of each levelled feature over a label-free reference set."""

    values: dict[str, np.ndarray]

    @classmethod
    def fit(cls, ref: pl.DataFrame, cols: list[str]) -> Reference:
        ref = drop_labels(ref)
        out = {}
        for c in cols:
            if feature_info(c).kind in _LEVELLED:
                v = ref[c].cast(pl.Float64).drop_nulls().drop_nans().to_numpy()
                out[c] = np.sort(v)
        return cls(out)

    def percentile(self, name: str, x: float | None) -> float | None:
        v = self.values.get(name)
        if v is None or len(v) == 0 or _missing(x):
            return None
        return float(100.0 * np.searchsorted(v, x, side="right") / len(v))

    def level(self, name: str, x: float | None) -> str | None:
        p = self.percentile(name, x)
        if p is None:
            return None
        if p >= HIGH_PCT:
            return "high"
        if p <= LOW_PCT:
            return "low"
        return "typical"


# ---- TreeSHAP reasons ---------------------------------------------------------------------------


def shap_contributions(booster, df: pl.DataFrame, cols: list[str]) -> tuple[np.ndarray, np.ndarray]:
    """Exact TreeSHAP contributions (n, F) and bias (n,) in margin (log-odds) units."""
    import xgboost as xgb

    if set(df.columns) & LABEL_COLUMNS & set(cols):
        raise ValueError("a label column is listed as a model feature")
    x = df.select(cols).cast(pl.Float32).to_numpy()
    c = booster.predict(xgb.DMatrix(x, feature_names=cols, missing=np.nan), pred_contribs=True)
    return c[:, :-1].astype(np.float64), c[:, -1].astype(np.float64)


def reasons_for_row(
    contrib: np.ndarray,
    values: dict[str, float | None],
    cols: list[str],
    ref: Reference,
    k: int = N_REASONS,
) -> list[dict[str, Any]]:
    """Top-k contributions by |contribution| (ties by feature name), as typed reason records."""
    order = sorted(
        (i for i in range(len(cols)) if contrib[i] != 0.0),
        key=lambda i: (-abs(round(float(contrib[i]), 9)), cols[i]),
    )[:k]
    out = []
    for rank, i in enumerate(order, 1):
        name = cols[i]
        info = feature_info(name)
        x = values.get(name)
        x = None if _missing(x) else float(x)
        level = ref.level(name, x)
        c = float(contrib[i])
        direction = "raises" if c > 0 else "lowers"
        lvl = f" ({level})" if level else ""
        out.append(
            {
                "rank": rank,
                "feature": name,
                "family": info.family,
                "value": x,
                "level": level,
                "contribution": round(c, 6),
                "direction": direction,
                "text": f"{info.phrase}: {format_value(name, x)}{lvl}; {direction} the score",
                "source": SOURCE,
            }
        )
    return out


def explain(
    booster, df: pl.DataFrame, cols: list[str], ref: Reference, k: int = N_REASONS
) -> tuple[list[list[dict[str, Any]]], np.ndarray]:
    """Reasons for every row of ``df`` (features only; label columns are refused) and the bias."""
    if set(df.columns) & LABEL_COLUMNS:
        raise ValueError("explain() takes label-free features; drop the label columns first")
    contrib, bias = shap_contributions(booster, df, cols)
    vals = df.select(cols).to_dicts()
    return [reasons_for_row(contrib[r], vals[r], cols, ref, k) for r in range(df.height)], bias


# ---- calibration --------------------------------------------------------------------------------


@dataclass
class IsotonicCalibrator:
    """Piecewise-linear isotonic map (sklearn's thresholds), clipped outside the fitted range."""

    x: list[float]
    y: list[float]
    n_fit: int = 0
    n_fit_pos: int = 0
    fitted_on: str = "val"

    def predict(self, s) -> np.ndarray:
        return np.interp(np.asarray(s, dtype=np.float64), self.x, self.y)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> IsotonicCalibrator:
        return cls(**d)


def fit_isotonic(scores, labels, fitted_on: str = "val") -> IsotonicCalibrator:
    from sklearn.isotonic import IsotonicRegression

    s = np.asarray(scores, dtype=np.float64)
    y = np.asarray(labels, dtype=np.float64)
    ir = IsotonicRegression(y_min=0.0, y_max=1.0, increasing=True, out_of_bounds="clip")
    ir.fit(s, y)
    return IsotonicCalibrator(
        [float(v) for v in ir.X_thresholds_],
        [float(v) for v in ir.y_thresholds_],
        int(len(y)),
        int(y.sum()),
        fitted_on,
    )


def oof_scores(val: pl.DataFrame, info: dict[str, Any], folds: int = 5, seed: int = 13):
    """Out-of-fold re-ranker scores on the val alerts (same config and rounds as the model)."""
    import xgboost as xgb
    from sklearn.model_selection import StratifiedKFold

    from aml_triage.reranker import RerankerConfig, _params

    cols = info["features"]
    cfg = RerankerConfig(**info["config"])
    x = val.select(cols).cast(pl.Float32).to_numpy()
    y = val["label"].to_numpy().astype(np.int32)
    out = np.full(len(y), np.nan)
    skf = StratifiedKFold(n_splits=folds, shuffle=True, random_state=seed)
    for tr, te in skf.split(x, y):
        spw = float((y[tr] == 0).sum() / max(1, y[tr].sum()))
        d = xgb.DMatrix(x[tr], label=y[tr], feature_names=cols, missing=np.nan)
        b = xgb.train(_params(cfg, spw), d, num_boost_round=int(info["cv_rounds"]))
        out[te] = b.predict(xgb.DMatrix(x[te], feature_names=cols, missing=np.nan))
    return out


def reliability_bins(p, y, n_bins: int = 10, uniform: bool = False) -> dict[str, Any]:
    """Bins of the predicted probability (equal-count, or equal-width with ``uniform``): mean
    prediction vs observed rate, ECE and Brier."""
    p = np.asarray(p, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    if uniform:
        b = np.minimum((p * n_bins).astype(int), n_bins - 1)
        groups = [np.flatnonzero(b == i) for i in range(n_bins)]
    else:
        groups = np.array_split(np.argsort(p, kind="stable"), n_bins)
    bins = []
    ece = 0.0
    for idx in groups:
        if len(idx) == 0:
            continue
        mp, obs = float(p[idx].mean()), float(y[idx].mean())
        ece += len(idx) / len(p) * abs(mp - obs)
        bins.append({"n": int(len(idx)), "mean_pred": mp, "observed": obs})
    return {"bins": bins, "ece": ece, "brier": float(np.mean((p - y) ** 2))}


def reliability_report(
    oof, y, ts=None, folds: int = 5, seed: int = 13, n_bins: int = 10
) -> dict[str, Any]:
    """Val-only checks of the isotonic map on out-of-fold scores: nested CV and a time split."""
    from sklearn.model_selection import StratifiedKFold

    oof = np.asarray(oof, dtype=np.float64)
    y = np.asarray(y, dtype=np.int32)
    held = np.full(len(y), np.nan)
    skf = StratifiedKFold(n_splits=folds, shuffle=True, random_state=seed + 1)
    for tr, te in skf.split(oof.reshape(-1, 1), y):
        held[te] = fit_isotonic(oof[tr], y[tr]).predict(oof[te])
    rep: dict[str, Any] = {
        "n": int(len(y)),
        "n_pos": int(y.sum()),
        "base_rate": float(y.mean()),
        "raw_oof": reliability_bins(oof, y, n_bins),
        "isotonic_cv": reliability_bins(held, y, n_bins),
        "isotonic_cv_uniform": reliability_bins(held, y, n_bins, uniform=True),
    }
    if ts is not None:
        ts = np.asarray(ts)
        cut = np.median(ts)
        early, late = ts < cut, ts >= cut
        if y[early].sum() and y[late].sum():
            cal = fit_isotonic(oof[early], y[early])
            rep["time_split"] = {
                "fit": "earlier half of val (ts < median)",
                "check": "later half of val",
                "n_fit": int(early.sum()),
                "n_check": int(late.sum()),
                **reliability_bins(cal.predict(oof[late]), y[late], n_bins),
            }
    return rep


def format_reliability(rep: dict[str, Any]) -> str:
    lines = [
        f"val alerts {rep['n']} ({rep['n_pos']} laundering, base rate {rep['base_rate']:.4f})",
        f"raw out-of-fold score: ECE {rep['raw_oof']['ece']:.4f}, "
        f"Brier {rep['raw_oof']['brier']:.5f}",
        f"isotonic, {len(rep['isotonic_cv']['bins'])}-bin nested CV: "
        f"ECE {rep['isotonic_cv']['ece']:.4f}, Brier {rep['isotonic_cv']['brier']:.5f}",
        "  bin      n   mean_pred   observed",
    ]
    for i, b in enumerate(rep["isotonic_cv"]["bins"]):
        lines.append(f"  {i:3d} {b['n']:6d}   {b['mean_pred']:9.4f}  {b['observed']:9.4f}")
    u = rep.get("isotonic_cv_uniform")
    if u:
        lines.append("  equal-width bins (non-empty):")
        lines.append("  bin      n   mean_pred   observed")
        for i, b in enumerate(u["bins"]):
            lines.append(f"  {i:3d} {b['n']:6d}   {b['mean_pred']:9.4f}  {b['observed']:9.4f}")
    if "time_split" in rep:
        t = rep["time_split"]
        lines.append(
            f"time split (fit earlier half, check later half): ECE {t['ece']:.4f}, "
            f"Brier {t['brier']:.5f}"
        )
    return "\n".join(lines)


# ---- similar past alerts ------------------------------------------------------------------------


def load_or_create_key(path: Path) -> bytes:
    """The local HMAC key for opaque similar-alert ids (created once, mode 0600)."""
    path = Path(path)
    if path.exists():
        return bytes.fromhex(path.read_text().strip())
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key.hex() + "\n")
    return key


def opaque_id(edge_id: int, key: bytes) -> str:
    return "sa-" + hmac.new(key, str(int(edge_id)).encode(), hashlib.sha256).hexdigest()[:16]


@dataclass
class Standardiser:
    """Feature vector for similarity: log1p for counts/sums, z-scores for continuous features,
    centred 0/1 for flags, centred one-hots for codes, NaN -> 0 (the mean), unit L2 norm."""

    cols: list[str]
    mean: dict[str, float] = field(default_factory=dict)
    std: dict[str, float] = field(default_factory=dict)

    def _columns(self, df: pl.DataFrame) -> list[pl.Expr]:
        exprs = []
        for c in self.cols:
            k = feature_info(c).kind
            x = pl.col(c).cast(pl.Float64).fill_nan(None)
            if k in ("count", "usd"):
                exprs.append((x.sign() * x.abs().log1p()).alias(c))
            elif k == "hour":
                ang = x * (2 * math.pi / 24)
                exprs += [ang.sin().alias(f"{c}__sin"), ang.cos().alias(f"{c}__cos")]
            elif k in ("format", "currency"):
                cats = PAYMENT_FORMATS if k == "format" else CURRENCIES
                for i in [*range(len(cats)), -1]:
                    exprs.append((x == i).cast(pl.Float64).alias(f"{c}__{i}"))
            else:
                exprs.append(x.alias(c))
        return exprs

    def _binary(self, name: str) -> bool:
        base = name.split("__")[0]
        return (
            "__" in name
            and not name.endswith(("__sin", "__cos"))
            or (feature_info(base).kind == "flag")
        )

    def fit(self, ref: pl.DataFrame) -> Standardiser:
        t = drop_labels(ref).select(self._columns(ref))
        for c in t.columns:
            v = t[c].drop_nulls()
            m = float(v.mean()) if v.len() else 0.0
            s = float(v.std()) if v.len() > 1 else 0.0
            self.mean[c] = m
            self.std[c] = 1.0 if self._binary(c) or not s or math.isnan(s) else s
        return self

    def transform(self, df: pl.DataFrame) -> np.ndarray:
        t = df.select(self._columns(df))
        z = t.select(
            [((pl.col(c) - self.mean[c]) / self.std[c]).fill_null(0.0) for c in t.columns]
        ).to_numpy()
        z = z.astype(np.float32)
        n = np.linalg.norm(z, axis=1, keepdims=True)
        n[n == 0] = 1.0
        return z / n


def similar_alerts(
    queries: pl.DataFrame,
    pool: pl.DataFrame,
    std: Standardiser,
    key: bytes,
    k: int = N_SIMILAR,
    chunk: int = 512,
) -> pl.DataFrame:
    """For each query (``edge_id, ts`` + features), the k most similar pool alerts with
    ``ts < query ts`` (strictly earlier). Returns ``edge_id, similar_alerts`` where each item is
    ``{similar_id, similarity}``: an opaque id and a cosine similarity, never a label."""
    for d in (queries, pool):
        if set(d.columns) & LABEL_COLUMNS:
            raise ValueError("similar_alerts takes label-free frames")
    pool = pool.with_columns(
        pl.col("edge_id")
        .map_elements(lambda e: opaque_id(e, key), return_dtype=pl.String)
        .alias("_sid")
    ).sort("ts", "_sid")
    pz = std.transform(pool)
    pts = pool["ts"].to_numpy()
    psid = pool["_sid"].to_list()
    q = queries.sort("ts", "edge_id")
    qz = std.transform(q)
    qts = q["ts"].to_numpy()
    lim = np.searchsorted(pts, qts, side="left")  # pool[:lim] is strictly earlier
    results: list[list[dict[str, Any]]] = []
    for a in range(0, q.height, chunk):
        b = min(a + chunk, q.height)
        hi = int(lim[a:b].max()) if b > a else 0
        if hi == 0:
            results += [[] for _ in range(b - a)]
            continue
        sims = qz[a:b] @ pz[:hi].T
        sims[np.arange(hi)[None, :] >= lim[a:b, None]] = -np.inf
        for r in range(b - a):
            n_ok = int(lim[a + r])
            if n_ok == 0:
                results.append([])
                continue
            kk = min(k, n_ok)
            row = sims[r, :n_ok]
            top = np.argpartition(-row, kk - 1)[:kk] if kk < n_ok else np.arange(n_ok)
            top = top[np.lexsort((top, -row[top]))]  # by similarity, ties by pool order
            results.append(
                [{"similar_id": psid[j], "similarity": round(float(row[j]), 6)} for j in top]
            )
    return pl.DataFrame(
        {"edge_id": q["edge_id"], "similar_alerts": results},
        schema={"edge_id": pl.Int64, "similar_alerts": SIMILAR_DTYPE},
    )


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2) + "\n")


# ---- precompute ---------------------------------------------------------------------------------

NEW_COLUMNS = ("p_laundering", "shap_base", "reasons", "similar_alerts")


def precompute(
    *,
    alerts: Path,
    model_dir: Path,
    transactions: Path,
    split: Path,
    out: Path,
    val_alerts: Path,
    key_path: Path,
    before: str | None,
    chunk: int = 5000,
    batch_size: int = 2000,
    memory_limit: str = "1500MB",
    threads: int = 2,
    folds: int = 5,
    n_reasons: int = N_REASONS,
    n_similar: int = N_SIMILAR,
    features_out: Path | None = None,
    verbose: bool = True,
) -> dict[str, Any]:
    """Triage scores plus explanations for every test alert with timestamp < ``before``.

    The four existing columns are computed exactly as ``triage_server.precompute_triage`` does
    (same chunks, same feature call, same scoring, same percentile). New columns: ``p_laundering``
    (isotonic on val out-of-fold scores), ``shap_base`` (TreeSHAP bias, log-odds), ``reasons``
    and ``similar_alerts``. Writes ``out``, ``<out stem>.json`` (run stats),
    ``<out stem>_calibration.json``, ``<out stem>_val_oof.parquet`` (val out-of-fold score
    distribution, no ids or labels), ``<out stem>_similar_map.parquet`` (opaque id -> alert id,
    for server-side resolution only) and, if given, ``features_out`` (label-free test features).
    The test alerts' labels are never read: only ``edge_id, split, ts, timestamp, score,
    threshold`` are loaded from ``alerts``.
    """
    import sys
    import time

    import xgboost as xgb

    from aml_triage.agent.triage_server import SCORE_COLUMNS, _peak_rss_mb
    from aml_triage.reranker import check_no_test_leak, neighbourhood_features, score_reranker

    def log(msg: str) -> None:
        if verbose:
            print(
                f"  [{time.perf_counter() - t0:6.1f}s, peak RSS {_peak_rss_mb():.0f} MB] {msg}",
                file=sys.stderr,
                flush=True,
            )

    t0 = time.perf_counter()
    info = json.loads((model_dir / "info.json").read_text())
    if not info["config"].get("use_detector_score", True):
        raise ValueError("expected the with-score re-ranker (use_detector_score=True)")
    cols: list[str] = info["features"]
    for c in cols:
        feature_info(c)  # every model feature has a dictionary entry
    booster = xgb.Booster()
    booster.load_model(str(model_dir / "model.json"))
    booster.set_param({"nthread": threads})
    strict_past = bool(info.get("strict_past", False))
    hub_cap = int(info.get("hub_cap", 2000))

    al = pl.read_parquet(
        alerts, columns=["edge_id", "split", "ts", "timestamp", "score", "threshold"]
    )
    al = al.filter(pl.col("split") == "test")
    if before:
        al = al.filter(pl.col("timestamp") < pl.lit(before).str.to_datetime())
    al = al.sort("timestamp", "edge_id").rename({"score": "detector_score"})
    ids = al["edge_id"].to_list()
    if not ids:
        raise ValueError("no alerts to score")

    # 1. existing scores (identical code path to triage_server.precompute_triage) + TreeSHAP
    parts, feat_parts, contrib_parts, bias_parts = [], [], [], []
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
        s = score_reranker(booster, df, cols)
        parts.append(
            pl.DataFrame(
                {
                    "alert_id": df["edge_id"].cast(pl.Int64),
                    "detector_score": df["detector_score"].cast(pl.Float64),
                    "reranker_score": s.astype(np.float64),
                }
            )
        )
        con, bias = shap_contributions(booster, df, cols)
        contrib_parts.append(con.astype(np.float32))
        bias_parts.append(bias)
        feat_parts.append(df.select("edge_id", *cols))
        del feats
        log(f"chunk {i + 1}/{n_chunks}: {len(cids)} alerts")

    res = pl.concat(parts)
    n = res.height
    res = res.with_columns(
        (pl.col("reranker_score").rank(method="max") / n * 100).alias("reranker_percentile")
    )
    tf = pl.concat(feat_parts)
    contrib = np.concatenate(contrib_parts)
    bias = np.concatenate(bias_parts)
    del contrib_parts, feat_parts
    # TreeSHAP property: contributions + bias = margin
    margin = booster.predict(
        xgb.DMatrix(
            tf.select(cols).cast(pl.Float32).to_numpy(), feature_names=cols, missing=np.nan
        ),
        output_margin=True,
    )
    shap_err = float(np.max(np.abs(contrib.sum(1) + bias - margin)))

    # 2. calibration on val alerts only (out-of-fold), applied to the test scores
    fv = pl.read_parquet(model_dir / "features_val.parquet")
    vts = pl.read_parquet(val_alerts, columns=["edge_id", "ts"]).with_columns(
        pl.col("edge_id").cast(pl.Int64)
    )
    fv = fv.with_columns(pl.col("edge_id").cast(pl.Int64)).join(vts, on="edge_id", how="inner")
    check_no_test_leak(set(fv["edge_id"].to_list()), set(ids), split)
    oof = oof_scores(fv, info, folds=folds, seed=int(info["config"].get("seed", 13)))
    yv = fv["label"].to_numpy().astype(np.int32)
    cal = fit_isotonic(oof, yv, fitted_on="val (out-of-fold)")
    rel = reliability_report(oof, yv, ts=fv["ts"].to_numpy(), folds=folds)
    if verbose:
        print(format_reliability(rel), file=sys.stderr, flush=True)
    res = res.with_columns(pl.Series("p_laundering", cal.predict(res["reranker_score"])))
    log("calibration fitted on val")

    # 3. reasons (reference = val features without the label)
    fv_free = drop_labels(fv)
    ref = Reference.fit(fv_free, cols)
    vals = tf.select(cols).to_dicts()
    reasons = [reasons_for_row(contrib[r], vals[r], cols, ref, n_reasons) for r in range(tf.height)]
    del vals
    expl = pl.DataFrame(
        {"alert_id": tf["edge_id"], "shap_base": bias, "reasons": reasons},
        schema={"alert_id": pl.Int64, "shap_base": pl.Float64, "reasons": REASON_DTYPE},
    )
    log("reasons done")

    # 4. similar past alerts: pool = val alerts + test alerts, strictly earlier than the query
    key = load_or_create_key(key_path)
    tts = al.select("edge_id", "ts")
    tq = tf.join(tts, on="edge_id", how="inner")
    pool = pl.concat(
        [fv_free.select("edge_id", "ts", *cols), tq.select("edge_id", "ts", *cols)],
        how="vertical_relaxed",
    )
    std = Standardiser(cols).fit(fv_free)
    sim = similar_alerts(tq.select("edge_id", "ts", *cols), pool, std, key, k=n_similar)
    sim = sim.rename({"edge_id": "alert_id"})
    sim_map = pl.DataFrame(
        {
            "similar_id": [opaque_id(e, key) for e in pool["edge_id"].to_list()],
            "alert_id": pool["edge_id"],
        }
    )
    log("similar alerts done")

    full = (
        res.join(expl, on="alert_id", how="left")
        .join(sim, on="alert_id", how="left")
        .sort("alert_id")
        .select(*SCORE_COLUMNS, *NEW_COLUMNS)
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    full.write_parquet(out)
    stem = out.with_suffix("")
    sim_map.write_parquet(Path(f"{stem}_similar_map.parquet"))
    write_json(
        Path(f"{stem}_calibration.json"),
        {
            "calibrator": cal.to_dict(),
            "reliability": rel,
            "folds": folds,
            "source": "val alerts only; test labels never read",
        },
    )
    if features_out is not None:
        tf.write_parquet(features_out)  # label-free
    # val score distribution for drift checks: no ids, no labels
    pl.DataFrame({"reranker_score": oof, "p_laundering": cal.predict(oof)}).write_parquet(
        Path(f"{stem}_val_oof.parquet")
    )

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
        "columns": list(full.columns),
        "n_val_calibration": int(len(yv)),
        "calibration_ece_cv": round(rel["isotonic_cv"]["ece"], 5),
        "shap_max_abs_error": shap_err,
        "n_reasons": n_reasons,
        "n_similar": n_similar,
        "similar_pool": {"val": int(fv_free.height), "test": int(tq.height)},
    }
    write_json(out.with_suffix(".json"), stats)
    return stats
