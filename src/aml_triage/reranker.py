"""Cheap re-ranker for the headroom test (analysis plan, "Methods compared", item 2).

A second XGBoost, trained on VAL-set alerts only (label = is_laundering), scoring the sampled
test alerts. It never sees a test label: training rows come from the val alerts file, and the
code checks that no training id is a sampled id and that every training id is in the val split.

Features per alert transaction (u -> v at time t), all label-free and past-only:
- history = transactions with ts < t (strict, the repo's past-only rule in docs/data-schema.md,
  the same cut the agent tools use; set ``strict_past=False`` for ts <= t);
- for sender u and receiver v, over windows of 1/3/7/14 days ending at t: in/out counts and
  in/out USD sums;
- over the 14-day window: fan-in (distinct senders), fan-out (distinct receivers), distinct
  counterparties, share of round amounts (whole-number amount in the transaction's own currency),
  number of distinct currencies, share of cross-currency transactions, share of each payment
  format, self-loop count;
- over all history: 2-hop reachability (distinct accounts reachable by a 2-hop out-path a -> w ->
  x, and distinct accounts reaching a by a 2-hop in-path x -> w -> a, using account pairs that
  first appeared before t); skipped (null) when a's 1-hop degree exceeds ``hub_cap``, to bound
  memory;
- cycles back to the sender: 2-cycle (v -> u seen before t) and 3-cycle (some w with v -> w and
  w -> u both seen before t), as 0/1 flags (no time ordering inside the cycle);
- the alert's own attributes (log amounts, USD amount, format, currencies, cross-currency, same
  bank, self-loop, round amount, hour of day) and, by default, the detector's score.

Row-order leak: edge_id (raw CSV row index) and from_id / to_id (numbered in row order) leak
the label, so they are never features (FORBIDDEN_FEATURES) and row order never breaks
same-minute ties: history is cut on the timestamp only (ts < t strict, or ts <= t with every
same-minute row included). Account ids are used only as identity keys; a test checks that
relabelling edge ids and account ids leaves every feature unchanged.

USD conversion uses the same label-free rate table as features.py (medians on train rows).
Every query is computed only for the alerts needed, in batches, with DuckDB under the repo's
memory cap.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import polars as pl
import xgboost as xgb

from aml_triage.db import connect, q
from aml_triage.features import CURRENCIES, PAYMENT_FORMATS
from aml_triage.sample import load_sample

DAY = 86400
WINDOWS_DAYS = (1, 3, 7, 14)
MIX_WINDOW_DAYS = 14
DEFAULT_HUB_CAP = 2000
DEFAULT_BATCH = 2000
SEED = 13

# Columns read from transactions.parquet. is_laundering is deliberately absent.
TX_COLUMNS = (
    "edge_id",
    "ts",
    "timestamp",
    "from_id",
    "to_id",
    "from_bank",
    "to_bank",
    "amount_paid",
    "payment_currency",
    "amount_received",
    "receiving_currency",
    "payment_format",
)


def _code_case(col: str, values: tuple[str, ...]) -> str:
    whens = " ".join(f"WHEN {col} = '{v}' THEN {i}" for i, v in enumerate(values))
    return f"CASE {whens} ELSE -1 END"


def _fmt_name(f: str) -> str:
    return f.lower().replace(" ", "_")


def _log(msg: str, verbose: bool) -> None:
    if verbose:
        print(msg, file=sys.stderr, flush=True)


def neighbourhood_features(
    transactions_parquet: str | Path,
    split_parquet: str | Path,
    alert_ids: list[int],
    strict_past: bool = True,
    hub_cap: int = DEFAULT_HUB_CAP,
    batch_size: int = DEFAULT_BATCH,
    memory_limit: str | None = None,
    threads: int | None = None,
    verbose: bool = False,
) -> pl.DataFrame:
    """One row per alert edge_id with the features above (no labels, no detector score)."""
    kwargs = {}
    if memory_limit:
        kwargs["memory_limit"] = memory_limit
    if threads:
        kwargs["threads"] = threads
    con = connect(":memory:", **kwargs)
    try:
        return _features(
            con,
            transactions_parquet,
            split_parquet,
            alert_ids,
            strict_past,
            hub_cap,
            batch_size,
            verbose,
        )
    finally:
        con.close()


def _features(con, tx_path, split_path, alert_ids, strict_past, hub_cap, batch_size, verbose):
    t0 = time.perf_counter()
    lt = "<" if strict_past else "<="
    cols = ", ".join(f"t.{c}" for c in TX_COLUMNS)
    con.execute(f"CREATE TEMP VIEW tx AS SELECT {cols} FROM read_parquet({q(tx_path)}) t")
    con.execute(
        "CREATE TABLE qids AS SELECT CAST(unnest($ids) AS BIGINT) AS edge_id",
        {"ids": [int(i) for i in alert_ids]},
    )
    # Label-free currency -> USD rates on train rows (same method as features.py).
    con.execute(
        f"""
        CREATE TABLE rates AS
        WITH tr AS (
            SELECT t.* FROM tx t JOIN read_parquet({q(split_path)}) s USING (edge_id)
            WHERE s.split = 'train' AND t.amount_paid > 0 AND t.amount_received > 0
        ),
        direct AS (
            SELECT payment_currency AS currency, median(amount_received / amount_paid) AS r
            FROM tr WHERE receiving_currency = 'US Dollar' AND payment_currency <> 'US Dollar'
            GROUP BY 1
        ),
        inverse AS (
            SELECT receiving_currency AS currency, median(amount_paid / amount_received) AS r
            FROM tr WHERE payment_currency = 'US Dollar' AND receiving_currency <> 'US Dollar'
            GROUP BY 1
        )
        SELECT 'US Dollar' AS currency, 1.0 AS usd_rate
        UNION ALL
        SELECT coalesce(d.currency, i.currency), coalesce(d.r, i.r)
        FROM direct d FULL OUTER JOIN inverse i ON d.currency = i.currency
        """
    )
    con.execute(
        f"""
        CREATE TABLE qa AS
        SELECT t.edge_id, t.ts AS t, t.from_id AS u, t.to_id AS v,
            ln(1 + t.amount_paid) AS log_amount_paid,
            ln(1 + t.amount_received) AS log_amount_received,
            ln(1 + t.amount_paid * coalesce(r.usd_rate, 1.0)) AS log_amount_usd,
            {_code_case("t.payment_format", PAYMENT_FORMATS)} AS payment_format_code,
            {_code_case("t.payment_currency", CURRENCIES)} AS payment_currency_code,
            {_code_case("t.receiving_currency", CURRENCIES)} AS receiving_currency_code,
            CAST(t.payment_currency <> t.receiving_currency AS TINYINT) AS cross_currency,
            CAST(t.from_bank = t.to_bank AS TINYINT) AS same_bank,
            CAST(t.from_id = t.to_id AS TINYINT) AS self_loop,
            CAST(t.amount_paid = round(t.amount_paid) AS TINYINT) AS round_amount,
            hour(t.timestamp) AS hour
        FROM tx t SEMI JOIN qids USING (edge_id)
        LEFT JOIN rates r ON r.currency = t.payment_currency
        """
    )
    n_found = con.execute("SELECT count(*) FROM qa").fetchone()[0]
    if n_found != len(set(alert_ids)):
        raise ValueError(f"{len(set(alert_ids)) - n_found} alert ids not in transactions")
    lo, hi = con.execute(f"SELECT min(t) - {MIX_WINDOW_DAYS * DAY}, max(t) FROM qa").fetchone()

    # Query points: one per (alert, side).
    con.execute(
        """
        CREATE TABLE qs AS
        SELECT edge_id, 'u' AS side, u AS acct, t FROM qa
        UNION ALL SELECT edge_id, 'v', v, t FROM qa
        """
    )
    # Events of the accounts we need, inside the time range we need.
    con.execute("CREATE TABLE accts AS SELECT DISTINCT acct FROM qs")
    con.execute(
        f"""
        CREATE TABLE ev AS
        WITH base AS (
            SELECT t.*, t.amount_paid * coalesce(r.usd_rate, 1.0) AS amt_usd
            FROM tx t LEFT JOIN rates r ON r.currency = t.payment_currency
            WHERE t.ts >= {int(lo)} AND t.ts <= {int(hi)}
        )
        SELECT from_id AS acct, to_id AS cp, ts, false AS is_in, amt_usd,
               amount_paid = round(amount_paid) AS is_round, payment_currency AS cur,
               payment_currency <> receiving_currency AS cross_cur, payment_format AS fmt,
               from_id = to_id AS self_loop
        FROM base SEMI JOIN accts ON base.from_id = accts.acct
        UNION ALL
        SELECT to_id, from_id, ts, true, amt_usd,
               amount_received = round(amount_received), receiving_currency,
               payment_currency <> receiving_currency, payment_format, from_id = to_id
        FROM base SEMI JOIN accts ON base.to_id = accts.acct
        """
    )
    _log(f"  [{time.perf_counter() - t0:6.1f}s] events table ready", verbose)
    # Distinct account pairs (no self-loops) with the time they first appear.
    con.execute(
        f"""
        CREATE TABLE pairs AS
        SELECT from_id AS src, to_id AS dst, min(ts) AS first_ts
        FROM tx WHERE from_id <> to_id AND ts <= {int(hi)} GROUP BY 1, 2
        """
    )
    _log(f"  [{time.perf_counter() - t0:6.1f}s] pairs table ready", verbose)

    aggs = []
    for w in WINDOWS_DAYS:
        inw = f"e.ts > qs.t - {w * DAY}"
        for d, cond in (("in", "e.is_in"), ("out", "NOT e.is_in")):
            aggs += [
                f"count(*) FILTER (WHERE {cond} AND {inw}) AS {d}_cnt_{w}d",
                f"coalesce(sum(e.amt_usd) FILTER (WHERE {cond} AND {inw}), 0) AS {d}_usd_{w}d",
            ]
    m = MIX_WINDOW_DAYS
    aggs += [
        f"count(DISTINCT e.cp) FILTER (WHERE e.is_in AND NOT e.self_loop) AS fan_in_{m}d",
        f"count(DISTINCT e.cp) FILTER (WHERE NOT e.is_in AND NOT e.self_loop) AS fan_out_{m}d",
        f"count(DISTINCT e.cp) FILTER (WHERE NOT e.self_loop) AS n_cp_{m}d",
        f"count(*) FILTER (WHERE e.self_loop AND NOT e.is_in) AS self_cnt_{m}d",
        f"avg(CAST(e.is_round AS DOUBLE)) AS round_share_{m}d",
        f"count(DISTINCT e.cur) AS n_currencies_{m}d",
        f"avg(CAST(e.cross_cur AS DOUBLE)) AS cross_share_{m}d",
    ]
    for f in PAYMENT_FORMATS:
        aggs.append(f"avg(CAST(e.fmt = '{f}' AS DOUBLE)) AS fmt_{_fmt_name(f)}_share_{m}d")

    con.execute(
        f"""
        CREATE TABLE qsb AS
        SELECT qs.*,
               CAST((dense_rank() OVER (ORDER BY edge_id) - 1) // {int(batch_size)} AS INTEGER)
                   AS bid
        FROM qs
        """
    )
    n_batches = con.execute("SELECT max(bid) + 1 FROM qsb").fetchone()[0]
    agg_sql = ", ".join(aggs)
    con.execute(
        f"""
        CREATE TABLE acct_out AS
        SELECT qs.edge_id, qs.side, {agg_sql}
        FROM qsb qs JOIN ev e ON e.acct = qs.acct
        WHERE false GROUP BY ALL
        """
    )
    con.execute(
        """
        CREATE TABLE hop_out (edge_id BIGINT, side VARCHAR, deg_out_all BIGINT,
            deg_in_all BIGINT, reach2_out BIGINT, reach2_in BIGINT)
        """
    )
    for b in range(n_batches):
        con.execute(
            f"""
            INSERT INTO acct_out
            SELECT qs.edge_id, qs.side, {agg_sql}
            FROM (SELECT * FROM qsb WHERE bid = {b}) qs
            JOIN ev e ON e.acct = qs.acct
            WHERE e.ts {lt} qs.t AND e.ts > qs.t - {m * DAY}
            GROUP BY qs.edge_id, qs.side
            """
        )
        # 1-hop degree (all history) and 2-hop reach, out and in.
        con.execute(
            f"""
            INSERT INTO hop_out
            WITH qb AS (SELECT edge_id, side, acct, t FROM qsb WHERE bid = {b}),
            n_out AS (
                SELECT qb.edge_id, qb.side, qb.acct, qb.t, p.dst AS w
                FROM qb JOIN pairs p ON p.src = qb.acct AND p.first_ts {lt} qb.t
            ),
            n_in AS (
                SELECT qb.edge_id, qb.side, qb.acct, qb.t, p.src AS w
                FROM qb JOIN pairs p ON p.dst = qb.acct AND p.first_ts {lt} qb.t
            ),
            d_out AS (SELECT edge_id, side, count(*) AS deg FROM n_out GROUP BY ALL),
            d_in AS (SELECT edge_id, side, count(*) AS deg FROM n_in GROUP BY ALL),
            small_out AS (
                SELECT n.* FROM n_out n JOIN d_out d USING (edge_id, side)
                WHERE d.deg <= {int(hub_cap)}
            ),
            small_in AS (
                SELECT n.* FROM n_in n JOIN d_in d USING (edge_id, side)
                WHERE d.deg <= {int(hub_cap)}
            ),
            r_out AS (
                SELECT s.edge_id, s.side, count(DISTINCT p.dst) AS reach
                FROM small_out s JOIN pairs p ON p.src = s.w AND p.first_ts {lt} s.t
                WHERE p.dst <> s.acct GROUP BY ALL
            ),
            r_in AS (
                SELECT s.edge_id, s.side, count(DISTINCT p.src) AS reach
                FROM small_in s JOIN pairs p ON p.dst = s.w AND p.first_ts {lt} s.t
                WHERE p.src <> s.acct GROUP BY ALL
            )
            SELECT qb.edge_id, qb.side,
                coalesce(d_out.deg, 0), coalesce(d_in.deg, 0),
                CASE WHEN coalesce(d_out.deg, 0) > {int(hub_cap)} THEN NULL
                     ELSE coalesce(r_out.reach, 0) END,
                CASE WHEN coalesce(d_in.deg, 0) > {int(hub_cap)} THEN NULL
                     ELSE coalesce(r_in.reach, 0) END
            FROM qb
            LEFT JOIN d_out USING (edge_id, side)
            LEFT JOIN d_in USING (edge_id, side)
            LEFT JOIN r_out USING (edge_id, side)
            LEFT JOIN r_in USING (edge_id, side)
            """
        )
        _log(f"  [{time.perf_counter() - t0:6.1f}s] batch {b + 1}/{n_batches}", verbose)

    # Cycles back to the sender: v -> u (2-cycle); v -> w -> u (3-cycle).
    con.execute(
        f"""
        CREATE TABLE cyc AS
        WITH c2 AS (
            SELECT qa.edge_id FROM qa SEMI JOIN pairs p
            ON p.src = qa.v AND p.dst = qa.u AND p.first_ts {lt} qa.t
            WHERE qa.u <> qa.v
        ),
        vo AS (
            SELECT qa.edge_id, p.dst AS w FROM qa JOIN pairs p
            ON p.src = qa.v AND p.first_ts {lt} qa.t
            WHERE p.dst <> qa.u AND qa.u <> qa.v
        ),
        ui AS (
            SELECT qa.edge_id, p.src AS w FROM qa JOIN pairs p
            ON p.dst = qa.u AND p.first_ts {lt} qa.t
            WHERE p.src <> qa.v AND qa.u <> qa.v
        ),
        c3 AS (SELECT DISTINCT vo.edge_id FROM vo JOIN ui USING (edge_id, w))
        SELECT qa.edge_id,
            CAST(qa.edge_id IN (SELECT edge_id FROM c2) AS TINYINT) AS cycle2_to_sender,
            CAST(qa.edge_id IN (SELECT edge_id FROM c3) AS TINYINT) AS cycle3_to_sender
        FROM qa
        """
    )
    _log(f"  [{time.perf_counter() - t0:6.1f}s] cycles done", verbose)

    per_side = con.sql(
        """
        SELECT qs.edge_id, qs.side, a.* EXCLUDE (edge_id, side), h.* EXCLUDE (edge_id, side)
        FROM qs
        LEFT JOIN acct_out a USING (edge_id, side)
        LEFT JOIN hop_out h USING (edge_id, side)
        """
    ).pl()
    own = con.sql("SELECT * EXCLUDE (t, u, v) FROM qa").pl()
    cyc = con.sql("SELECT * FROM cyc").pl()

    feat_cols = [c for c in per_side.columns if c not in ("edge_id", "side")]
    # Accounts with no history before t get no acct_out row: counts/sums 0, shares null.
    zero_fill = [c for c in feat_cols if "share" not in c and "reach2" not in c]
    per_side = per_side.with_columns([pl.col(c).fill_null(0) for c in zero_fill])
    wide = None
    for side in ("u", "v"):
        part = per_side.filter(pl.col("side") == side).select(
            "edge_id", *[pl.col(c).alias(f"{side}_{c}") for c in feat_cols]
        )
        wide = part if wide is None else wide.join(part, on="edge_id", how="full", coalesce=True)
    out = own.join(wide, on="edge_id", how="left").join(cyc, on="edge_id", how="left")
    return out.sort("edge_id")


# ---- training and scoring -----------------------------------------------------------------
@dataclass
class RerankerConfig:
    max_depth: int = 4
    learning_rate: float = 0.05
    subsample: float = 0.8
    colsample_bytree: float = 0.8
    min_child_weight: float = 1.0
    max_rounds: int = 1000
    early_stopping_rounds: int = 50
    cv_folds: int = 5
    nthread: int = 2
    seed: int = SEED
    use_detector_score: bool = True


def _params(cfg: RerankerConfig, spw: float) -> dict:
    return {
        "objective": "binary:logistic",
        "eval_metric": "auc",
        "tree_method": "hist",
        "max_depth": cfg.max_depth,
        "learning_rate": cfg.learning_rate,
        "subsample": cfg.subsample,
        "colsample_bytree": cfg.colsample_bytree,
        "min_child_weight": cfg.min_child_weight,
        "scale_pos_weight": spw,
        "nthread": cfg.nthread,
        "seed": cfg.seed,
    }


# Never model inputs. edge_id is the raw CSV row index and from_id / to_id are numbered in the
# same row order; both leak the label (laundering rows sit early within a minute). They are used
# only as join / identity keys (a bijection of (bank, account), so counts do not depend on them).
FORBIDDEN_FEATURES = frozenset({"edge_id", "from_id", "to_id", "u", "v", "t", "ts", "label"})


def feature_columns(df: pl.DataFrame, use_detector_score: bool) -> list[str]:
    drop = set(FORBIDDEN_FEATURES)
    if not use_detector_score:
        drop.add("detector_score")
    cols = [c for c in df.columns if c not in drop]
    assert not (set(cols) & FORBIDDEN_FEATURES)
    return cols


def train_reranker(train: pl.DataFrame, cfg: RerankerConfig) -> tuple[xgb.Booster, dict]:
    """train: features + 'label' (+ 'detector_score'). Rounds picked by stratified k-fold CV."""
    cols = feature_columns(train, cfg.use_detector_score)
    x = train.select(cols).cast(pl.Float32).to_numpy()
    y = train["label"].to_numpy().astype(np.int32)
    if y.sum() == 0 or y.sum() == len(y):
        raise ValueError("training alerts need both classes")
    spw = float((y == 0).sum() / y.sum())
    params = _params(cfg, spw)
    d = xgb.DMatrix(x, label=y, feature_names=cols, missing=np.nan)
    cv = xgb.cv(
        params,
        d,
        num_boost_round=cfg.max_rounds,
        nfold=cfg.cv_folds,
        stratified=True,
        early_stopping_rounds=cfg.early_stopping_rounds,
        seed=cfg.seed,
        verbose_eval=False,
        as_pandas=False,
    )
    # With early stopping the history is cut at the best iteration.
    n_rounds = len(cv["test-auc-mean"])
    booster = xgb.train(params, d, num_boost_round=n_rounds)
    info = {
        "config": asdict(cfg),
        "features": cols,
        "n_train": int(len(y)),
        "n_train_pos": int(y.sum()),
        "scale_pos_weight": spw,
        "cv_rounds": int(n_rounds),
        "cv_auc_mean": float(cv["test-auc-mean"][-1]),
        "cv_auc_std": float(cv["test-auc-std"][-1]),
    }
    return booster, info


def score_reranker(booster: xgb.Booster, df: pl.DataFrame, cols: list[str]) -> np.ndarray:
    x = df.select(cols).cast(pl.Float32).to_numpy()
    return booster.predict(xgb.DMatrix(x, feature_names=cols, missing=np.nan))


def check_no_test_leak(
    train_ids: set[int], sample_ids: set[int], split_parquet: str | Path | None
) -> None:
    overlap = train_ids & sample_ids
    if overlap:
        raise RuntimeError(f"{len(overlap)} sampled test alerts are in the training set")
    if split_parquet is None:
        return
    sp = pl.read_parquet(split_parquet, columns=["edge_id", "split"])
    tr = sp.filter(pl.col("edge_id").is_in(list(train_ids)))
    bad = tr.filter(pl.col("split") != "val").height + (len(train_ids) - tr.height)
    if bad:
        raise RuntimeError(f"{bad} training alerts are not in the val split")
    smp = sp.filter(pl.col("edge_id").is_in(list(sample_ids)))
    bad = smp.filter(pl.col("split") != "test").height + (len(sample_ids) - smp.height)
    if bad:
        raise RuntimeError(f"{bad} sampled alerts are not in the test split")


def _alerts(path: str | Path, with_label: bool) -> pl.DataFrame:
    cols = ["edge_id", "score"] + (["is_laundering"] if with_label else [])
    df = pl.read_parquet(path, columns=cols).rename({"score": "detector_score"})
    if with_label:
        df = df.rename({"is_laundering": "label"})
    return df.with_columns(pl.col("edge_id").cast(pl.Int64))


def run(
    transactions: Path,
    split: Path,
    val_alerts: Path,
    test_alerts: Path,
    sample: Path,
    out_dir: Path,
    cfg: RerankerConfig,
    strict_past: bool = True,
    hub_cap: int = DEFAULT_HUB_CAP,
    batch_size: int = DEFAULT_BATCH,
    memory_limit: str | None = None,
    verbose: bool = True,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    smp = load_sample(sample)
    sample_ids = [int(i) for i in smp["ids"]]
    va = _alerts(val_alerts, with_label=True)
    te = _alerts(test_alerts, with_label=False).filter(pl.col("edge_id").is_in(sample_ids))
    if te.height != len(sample_ids):
        raise ValueError(f"only {te.height} of {len(sample_ids)} sampled ids in the test alerts")
    check_no_test_leak(set(va["edge_id"].to_list()), set(sample_ids), split)

    feats_kw = dict(
        strict_past=strict_past,
        hub_cap=hub_cap,
        batch_size=batch_size,
        memory_limit=memory_limit,
        verbose=verbose,
    )
    _log(f"val alerts: {va.height} ({int(va['label'].sum())} laundering)", verbose)
    fv = neighbourhood_features(transactions, split, va["edge_id"].to_list(), **feats_kw)
    train = va.join(fv, on="edge_id", how="inner")
    train.write_parquet(out_dir / "features_val.parquet")
    _log("sampled test alerts: features", verbose)
    ft = neighbourhood_features(transactions, split, sample_ids, **feats_kw)
    test = te.join(ft, on="edge_id", how="inner")
    test.write_parquet(out_dir / "features_sample.parquet")  # no labels in this file

    booster, info = train_reranker(train, cfg)
    s = score_reranker(booster, test, info["features"])
    pl.DataFrame({"edge_id": test["edge_id"], "score": s.astype(np.float64)}).write_parquet(
        out_dir / "scores.parquet"
    )
    booster.save_model(out_dir / "model.json")
    info.update(
        {
            "strict_past": strict_past,
            "hub_cap": hub_cap,
            "windows_days": list(WINDOWS_DAYS),
            "n_scored": int(len(s)),
            "sample_file": str(sample),
            "sample_fingerprint": smp.get("alerts_fingerprint"),
        }
    )
    (out_dir / "info.json").write_text(json.dumps(info, indent=2))
    return info


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Train the val-only re-ranker; score the sample.")
    p.add_argument("--transactions", type=Path, default=Path("data/processed/transactions.parquet"))
    p.add_argument("--split", type=Path, default=Path("data/processed/split.parquet"))
    p.add_argument("--val-alerts", type=Path, default=Path("outputs/alerts_val.parquet"))
    p.add_argument("--test-alerts", type=Path, default=Path("outputs/alerts.parquet"))
    p.add_argument("--sample", type=Path, default=Path("outputs/sample.json"))
    p.add_argument("--out", type=Path, default=Path("outputs/reranker"))
    p.add_argument("--hub-cap", type=int, default=DEFAULT_HUB_CAP)
    p.add_argument("--batch-size", type=int, default=DEFAULT_BATCH)
    p.add_argument("--memory-limit", default=None)
    p.add_argument("--inclusive-past", action="store_true", help="use ts <= t instead of ts < t")
    p.add_argument("--no-detector-score", action="store_true")
    args = p.parse_args(argv)
    cfg = RerankerConfig(use_detector_score=not args.no_detector_score)
    info = run(
        args.transactions,
        args.split,
        args.val_alerts,
        args.test_alerts,
        args.sample,
        args.out,
        cfg,
        strict_past=not args.inclusive_past,
        hub_cap=args.hub_cap,
        batch_size=args.batch_size,
        memory_limit=args.memory_limit,
    )
    print(json.dumps({k: v for k, v in info.items() if k != "features"}, indent=2))


if __name__ == "__main__":
    main()
