"""Past-only graph features per transaction (edge), computed with DuckDB.

Stand-in for IBM Snap ML's Graph Feature Preprocessor (used by Egressy et al. AAAI-24 for the
XGBoost baseline), which has no macOS arm64 wheel.

No future leakage: every graph feature of an edge (u -> v, t) uses only transactions with
timestamp strictly before t (window frames end at "1 PRECEDING" on integer seconds; joins use
r.ts < t). Transactions in the same minute as the edge are not seen. Self-loops (u -> u, mostly
"Reinvestment") are excluded from flow, fan and cycle counts and counted separately.

The only statistic not computed per edge is the currency -> USD rate table, which is fitted on
training-split transactions only (label-free medians of amount_received / amount_paid).

Features
- edge: log amounts (raw and USD), cross-currency flag, same bank, self-loop, payment format and
  currency codes, hour of day, weekday.
- sender u and receiver v, per window W: in/out count, in/out USD sum, distinct counterparties
  in/out (fan-in / fan-out); over all past: in/out count, self-loop count, seconds since the
  account's last transaction.
- pair: past u -> v count; reverse v -> u count in W (2-cycle); same-amount repeats from u
  (same currency and amount paid) and into v; 3-cycles v -> w -> u in W with time-ordered hops,
  closed by this edge (intermediate accounts above a degree cap are skipped to bound memory).
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from aml_triage.db import connect, q

DEFAULT_WINDOWS = (6 * 3600, 24 * 3600, 72 * 3600)
DEFAULT_REPEAT_WINDOW = 24 * 3600
DEFAULT_CYCLE_WINDOW = 72 * 3600
DEFAULT_HUB_CAP = 200

META_COLUMNS = ("edge_id", "split", "is_laundering", "ts")

PAYMENT_FORMATS = ("ACH", "Bitcoin", "Cash", "Cheque", "Credit Card", "Reinvestment", "Wire")
CURRENCIES = (
    "Australian Dollar",
    "Bitcoin",
    "Brazil Real",
    "Canadian Dollar",
    "Euro",
    "Mexican Peso",
    "Ruble",
    "Rupee",
    "Saudi Riyal",
    "Shekel",
    "Swiss Franc",
    "UK Pound",
    "US Dollar",
    "Yen",
    "Yuan",
)


def _code_case(col: str, values: tuple[str, ...]) -> str:
    whens = " ".join(f"WHEN {col} = '{v}' THEN {i}" for i, v in enumerate(values))
    return f"CASE {whens} ELSE -1 END"


def _label(w: int) -> str:
    return f"{w // 3600}h" if w % 3600 == 0 else f"{w}s"


def build_features(
    transactions_parquet: str | Path,
    split_parquet: str | Path,
    out_path: str | Path,
    windows: tuple[int, ...] = DEFAULT_WINDOWS,
    repeat_window: int = DEFAULT_REPEAT_WINDOW,
    cycle_window: int = DEFAULT_CYCLE_WINDOW,
    hub_cap: int = DEFAULT_HUB_CAP,
    cycles: bool = True,
    memory_limit: str | None = None,
    threads: int | None = None,
    verbose: bool = False,
) -> list[str]:
    """Write features Parquet (one row per edge). Returns the feature column names."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    work_db = out_path.with_suffix(".work.duckdb")
    work_db.unlink(missing_ok=True)
    kwargs = {}
    if memory_limit:
        kwargs["memory_limit"] = memory_limit
    if threads:
        kwargs["threads"] = threads
    con = connect(work_db, **kwargs)
    try:
        _build(
            _Timed(con, verbose),
            transactions_parquet,
            split_parquet,
            out_path,
            windows,
            repeat_window,
            cycle_window,
            hub_cap,
            cycles,
        )
        cols = [
            r[0]
            for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({q(out_path)})").fetchall()
        ]
    finally:
        con.close()
        work_db.unlink(missing_ok=True)
        Path(str(work_db) + ".wal").unlink(missing_ok=True)
    return [c for c in cols if c not in META_COLUMNS]


class _Timed:
    """Connection wrapper that logs each statement's duration (progress on long runs)."""

    def __init__(self, con, verbose: bool):
        self.con, self.verbose = con, verbose

    def execute(self, sql: str):
        t0 = time.perf_counter()
        res = self.con.execute(sql)
        if self.verbose:
            head = " ".join(sql.split())[:70]
            print(f"  [{time.perf_counter() - t0:6.1f}s] {head}", file=sys.stderr, flush=True)
        return res


def _build(
    con, tx_path, split_path, out_path, windows, repeat_window, cycle_window, hub_cap, cycles
) -> None:
    # Currency -> USD rates, fitted on training rows only.
    con.execute(
        f"""
        CREATE TABLE rates AS
        WITH tr AS (
            SELECT t.* FROM read_parquet({q(tx_path)}) t
            JOIN read_parquet({q(split_path)}) s USING (edge_id)
            WHERE s.split = 'train' AND t.amount_paid > 0 AND t.amount_received > 0
        ),
        direct AS (  -- c -> USD
            SELECT payment_currency AS currency, median(amount_received / amount_paid) AS r
            FROM tr WHERE receiving_currency = 'US Dollar' AND payment_currency <> 'US Dollar'
            GROUP BY 1
        ),
        inverse AS (  -- USD -> c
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
        CREATE TABLE e AS
        SELECT t.edge_id, t.ts, t.from_id AS u, t.to_id AS v, s.split, t.is_laundering,
               t.amount_paid * coalesce(r.usd_rate, 1.0) AS amt,
               r.usd_rate IS NULL AS usd_rate_missing,
               t.from_id = t.to_id AS self_loop,
               t.amount_paid, t.amount_received, t.payment_currency, t.receiving_currency,
               t.payment_format, t.from_bank, t.to_bank, t.timestamp
        FROM read_parquet({q(tx_path)}) t
        JOIN read_parquet({q(split_path)}) s USING (edge_id)
        LEFT JOIN rates r ON r.currency = t.payment_currency
        """
    )

    # Account event stream: each edge is an "out" event for u and an "in" event for v. Each event
    # row is also the query point for that account at time ts (frames end 1 s before ts).
    con.execute(
        """
        CREATE TABLE ev AS
        SELECT edge_id, ts, u AS acct, v AS cp, amt, false AS is_in, self_loop FROM e
        UNION ALL
        SELECT edge_id, ts, v AS acct, u AS cp, amt, true AS is_in, self_loop FROM e
        """
    )
    aggs, wins = [], []
    for w in windows:
        lab = _label(w)
        wn = f"w{lab}"
        wins.append(
            f"{wn} AS (PARTITION BY acct ORDER BY ts RANGE BETWEEN {int(w)} PRECEDING "
            f"AND 1 PRECEDING)"
        )
        for d, cond in (("in", "is_in"), ("out", "NOT is_in")):
            f = f"FILTER (WHERE {cond} AND NOT self_loop)"
            aggs += [
                f"count(*) {f} OVER {wn} AS {d}_cnt_{lab}",
                f"coalesce(sum(amt) {f} OVER {wn}, 0) AS {d}_amt_{lab}",
                f"count(DISTINCT cp) {f} OVER {wn} AS {d}_cp_{lab}",
            ]
    wins.append(
        "wall AS (PARTITION BY acct ORDER BY ts RANGE BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)"
    )
    aggs += [
        "count(*) FILTER (WHERE is_in AND NOT self_loop) OVER wall AS in_cnt_all",
        "count(*) FILTER (WHERE NOT is_in AND NOT self_loop) OVER wall AS out_cnt_all",
        "count(*) FILTER (WHERE self_loop AND NOT is_in) OVER wall AS self_cnt_all",
        "ts - max(ts) OVER wall AS secs_since_last",
    ]
    con.execute(
        f"CREATE TABLE acct_feats AS SELECT edge_id, is_in, {', '.join(aggs)} "
        f"FROM ev WINDOW {', '.join(wins)}"
    )
    con.execute("DROP TABLE ev")
    acct_cols = [
        r[0]
        for r in con.execute("DESCRIBE acct_feats").fetchall()
        if r[0] not in ("edge_id", "is_in")
    ]

    # Pair and repeat features.
    rw = int(repeat_window)
    con.execute(
        f"""
        CREATE TABLE pair_feats AS
        SELECT edge_id,
            count(*) OVER (PARTITION BY u, v ORDER BY ts
                RANGE BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS pair_cnt_past,
            count(*) OVER (PARTITION BY u, payment_currency, amount_paid ORDER BY ts
                RANGE BETWEEN {rw} PRECEDING AND 1 PRECEDING) AS u_same_amt_out_{_label(rw)},
            count(*) OVER (PARTITION BY v, receiving_currency, amount_received ORDER BY ts
                RANGE BETWEEN {rw} PRECEDING AND 1 PRECEDING) AS v_same_amt_in_{_label(rw)}
        FROM e WHERE NOT self_loop
        """
    )
    cw = int(cycle_window)
    con.execute(
        f"""
        CREATE TABLE rev_feats AS
        SELECT a.edge_id, count(*) AS rev_cnt_{_label(cw)}
        FROM e a JOIN e b ON b.u = a.v AND b.v = a.u
        WHERE NOT a.self_loop AND b.ts < a.ts AND b.ts >= a.ts - {cw}
        GROUP BY a.edge_id
        """
    )
    cyc_col = f"cycle3_cnt_{_label(cw)}"
    if cycles:
        # Count paths v -> w -> u with t1 <= t2 < t and t1 >= t - W, closed by edge u -> v at t.
        # Enumerate 2-hop paths only through non-hub intermediaries w (total degree <= hub_cap),
        # keep those whose reverse pair (d -> s) ever occurs, then match closing edges. Each step is
        # materialised so DuckDB cannot reorder into a hub x hub join.
        con.execute("CREATE TABLE ne AS SELECT edge_id, ts, u, v FROM e WHERE NOT self_loop")
        con.execute(
            f"""
            CREATE TABLE mids AS
            SELECT acct FROM (SELECT u AS acct FROM ne UNION ALL SELECT v FROM ne)
            GROUP BY acct HAVING count(*) <= {int(hub_cap)}
            """
        )
        con.execute(
            f"""
            CREATE TABLE paths_all AS
            WITH a AS (SELECT ne.* FROM ne SEMI JOIN mids ON ne.v = mids.acct),
                 b AS (SELECT ne.* FROM ne SEMI JOIN mids ON ne.u = mids.acct)
            SELECT a.u AS s, b.v AS d, a.ts AS t1, b.ts AS t2
            FROM a JOIN b ON a.v = b.u
            WHERE b.ts >= a.ts AND b.ts <= a.ts + {cw} AND a.u <> b.v
            """
        )
        con.execute(
            """
            CREATE TABLE paths AS
            SELECT p.* FROM paths_all p
            SEMI JOIN (SELECT DISTINCT u, v FROM ne) c ON c.u = p.d AND c.v = p.s
            """
        )
        con.execute("DROP TABLE paths_all")
        con.execute(
            f"""
            CREATE TABLE cyc_feats AS
            SELECT x.edge_id, count(*) AS {cyc_col}
            FROM ne x JOIN paths p ON p.s = x.v AND p.d = x.u
            WHERE p.t2 < x.ts AND p.t1 >= x.ts - {cw}
            GROUP BY x.edge_id
            """
        )
    else:
        con.execute(f"CREATE TABLE cyc_feats AS SELECT NULL::BIGINT AS edge_id, 0 AS {cyc_col}")

    # Assemble: every part is one row per edge sorted by edge_id, then combined with POSITIONAL
    # JOIN (no wide hash join, which ran out of memory at 5M rows on a 2 GB DuckDB budget).
    con.execute(
        f"""
        CREATE TABLE part_edge AS
        SELECT e.edge_id, e.split, e.is_laundering, e.ts,
            ln(1 + e.amount_paid) AS log_amount_paid,
            ln(1 + e.amount_received) AS log_amount_received,
            ln(1 + e.amt) AS log_amount_usd,
            CAST(e.usd_rate_missing AS TINYINT) AS usd_rate_missing,
            CAST(e.payment_currency <> e.receiving_currency AS TINYINT) AS cross_currency,
            CAST(e.from_bank = e.to_bank AS TINYINT) AS same_bank,
            CAST(e.self_loop AS TINYINT) AS self_loop,
            {_code_case("e.payment_format", PAYMENT_FORMATS)} AS payment_format_code,
            {_code_case("e.payment_currency", CURRENCIES)} AS payment_currency_code,
            {_code_case("e.receiving_currency", CURRENCIES)} AS receiving_currency_code,
            hour(e.timestamp) AS hour,
            dayofweek(e.timestamp) AS weekday,
            coalesce(p.pair_cnt_past, 0) AS pair_cnt_past,
            coalesce(p.u_same_amt_out_{_label(rw)}, 0) AS u_same_amt_out_{_label(rw)},
            coalesce(p.v_same_amt_in_{_label(rw)}, 0) AS v_same_amt_in_{_label(rw)},
            coalesce(r.rev_cnt_{_label(cw)}, 0) AS rev_cnt_{_label(cw)},
            coalesce(c.{cyc_col}, 0) AS {cyc_col}
        FROM e
        LEFT JOIN pair_feats p ON p.edge_id = e.edge_id
        LEFT JOIN rev_feats r ON r.edge_id = e.edge_id
        LEFT JOIN cyc_feats c ON c.edge_id = e.edge_id
        ORDER BY e.edge_id
        """
    )
    con.execute("DROP TABLE e")
    for side, cond in (("u", "NOT is_in"), ("v", "is_in")):
        sel = ", ".join(f"{c} AS {side}_{c}" for c in acct_cols)
        con.execute(
            f"CREATE TABLE part_{side} AS SELECT edge_id AS {side}_edge_id, {sel} "
            f"FROM acct_feats WHERE {cond} ORDER BY edge_id"
        )
    con.execute("DROP TABLE acct_feats")
    (bad,) = con.execute(
        "SELECT count(*) FROM part_edge POSITIONAL JOIN part_u POSITIONAL JOIN part_v "
        "WHERE edge_id IS DISTINCT FROM u_edge_id OR edge_id IS DISTINCT FROM v_edge_id"
    ).fetchone()
    if bad:
        raise RuntimeError(f"feature parts misaligned on {bad} rows")
    con.execute(
        f"""
        COPY (
            SELECT * EXCLUDE (u_edge_id, v_edge_id)
            FROM part_edge POSITIONAL JOIN part_u POSITIONAL JOIN part_v
        ) TO {q(out_path)} (FORMAT parquet, COMPRESSION zstd)
        """
    )


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Build past-only graph features.")
    p.add_argument("--transactions", type=Path, default=Path("data/processed/transactions.parquet"))
    p.add_argument("--split", type=Path, default=Path("data/processed/split.parquet"))
    p.add_argument("--out", type=Path, default=Path("data/processed/features.parquet"))
    p.add_argument("--no-cycles", action="store_true", help="skip the 3-cycle feature")
    p.add_argument("--hub-cap", type=int, default=DEFAULT_HUB_CAP)
    p.add_argument("--memory-limit", default=None, help="DuckDB memory limit, e.g. 3GB")
    args = p.parse_args(argv)
    cols = build_features(
        args.transactions,
        args.split,
        args.out,
        cycles=not args.no_cycles,
        hub_cap=args.hub_cap,
        memory_limit=args.memory_limit,
        verbose=True,
    )
    print(f"wrote {args.out} with {len(cols)} features")


if __name__ == "__main__":
    main()
