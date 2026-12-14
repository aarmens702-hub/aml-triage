"""Convert the IBM AML transactions CSV (e.g. HI-Small_Trans.csv) to Parquet with DuckDB.

Raw header (verified against the Kaggle file, dataset version 8):

    Timestamp,From Bank,Account,To Bank,Account,Amount Received,Receiving Currency,
    Amount Paid,Payment Currency,Payment Format,Is Laundering

Notes:
- "Account" appears twice, so columns are named explicitly here.
- Bank codes have leading zeros ("010", "03208") and accounts are hex strings, so both are read
  as text. An account is identified by (bank, account), as in IBM/Multi-GNN format_kaggle_files.py.
- Timestamps look like "2022/09/01 00:20" (minute resolution) and the file is NOT time-sorted.
- edge_id is the 0-based row index in the raw CSV, the same as Multi-GNN's EdgeID.
- Numeric account ids follow Multi-GNN: ids are given in order of first appearance while scanning
  rows top to bottom, sender before receiver.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from aml_triage.db import connect, q

RAW_COLUMNS = {
    "timestamp_raw": "VARCHAR",
    "from_bank": "VARCHAR",
    "from_account": "VARCHAR",
    "to_bank": "VARCHAR",
    "to_account": "VARCHAR",
    "amount_received": "DOUBLE",
    "receiving_currency": "VARCHAR",
    "amount_paid": "DOUBLE",
    "payment_currency": "VARCHAR",
    "payment_format": "VARCHAR",
    "is_laundering": "TINYINT",
}

TS_FORMAT = "%Y/%m/%d %H:%M"


def _columns_sql() -> str:
    return "{" + ", ".join(f"'{k}': '{v}'" for k, v in RAW_COLUMNS.items()) + "}"


def read_raw_sql(csv_path: str | Path) -> str:
    """SQL table expression reading a raw IBM AML CSV (transactions or pattern rows)."""
    return (
        f"read_csv({q(csv_path)}, header = true, delim = ',', quote = '\"', "
        f"columns = {_columns_sql()})"
    )


def convert_transactions(
    csv_path: str | Path,
    out_path: str | Path,
    accounts_out: str | Path | None = None,
    memory_limit: str | None = None,
    threads: int | None = None,
) -> dict:
    """Stream the raw CSV into Parquet. Returns basic counts."""
    csv_path, out_path = Path(csv_path), Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    work_db = out_path.with_suffix(".work.duckdb")
    if work_db.exists():
        work_db.unlink()
    kwargs = {}
    if memory_limit:
        kwargs["memory_limit"] = memory_limit
    if threads:
        kwargs["threads"] = threads
    # On-disk work database: keeps RAM low and makes rowid follow file order
    # (preserve_insertion_order is on), which gives us edge_id = raw row index.
    con = connect(work_db, **kwargs)
    try:
        con.execute(f"CREATE TABLE raw AS SELECT * FROM {read_raw_sql(csv_path)}")
        con.execute(
            """
            CREATE TABLE accounts AS
            WITH sides AS (
                SELECT from_bank AS bank, from_account AS account, rowid * 2 AS pos FROM raw
                UNION ALL
                SELECT to_bank, to_account, rowid * 2 + 1 FROM raw
            ),
            firsts AS (SELECT bank, account, min(pos) AS first_pos FROM sides GROUP BY ALL)
            SELECT CAST(row_number() OVER (ORDER BY first_pos) - 1 AS INTEGER) AS account_id,
                   bank, account
            FROM firsts
            """
        )
        con.execute(
            f"""
            COPY (
                SELECT
                    CAST(r.rowid AS BIGINT) AS edge_id,
                    strptime(r.timestamp_raw, '{TS_FORMAT}') AS timestamp,
                    CAST(epoch(strptime(r.timestamp_raw, '{TS_FORMAT}')) AS BIGINT) AS ts,
                    fa.account_id AS from_id,
                    ta.account_id AS to_id,
                    r.from_bank, r.from_account, r.to_bank, r.to_account,
                    r.amount_received, r.receiving_currency,
                    r.amount_paid, r.payment_currency,
                    r.payment_format,
                    r.is_laundering
                FROM raw r
                JOIN accounts fa ON fa.bank = r.from_bank AND fa.account = r.from_account
                JOIN accounts ta ON ta.bank = r.to_bank AND ta.account = r.to_account
                ORDER BY r.rowid
            ) TO {q(out_path)} (FORMAT parquet, COMPRESSION zstd)
            """
        )
        if accounts_out:
            con.execute(
                f"COPY (SELECT * FROM accounts ORDER BY account_id) TO {q(accounts_out)} "
                "(FORMAT parquet, COMPRESSION zstd)"
            )
        n_tx, n_laund, t_min, t_max = con.execute(
            f"SELECT count(*), sum(is_laundering), min(timestamp), max(timestamp) "
            f"FROM read_parquet({q(out_path)})"
        ).fetchone()
        n_acc = con.execute("SELECT count(*) FROM accounts").fetchone()[0]
    finally:
        con.close()
        work_db.unlink(missing_ok=True)
        Path(str(work_db) + ".wal").unlink(missing_ok=True)
    return {
        "transactions": int(n_tx),
        "laundering": int(n_laund or 0),
        "accounts": int(n_acc),
        "first_timestamp": str(t_min),
        "last_timestamp": str(t_max),
    }


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("csv", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--accounts-out", type=Path)
    args = p.parse_args(argv)
    print(convert_transactions(args.csv, args.out, args.accounts_out))


if __name__ == "__main__":
    main()
