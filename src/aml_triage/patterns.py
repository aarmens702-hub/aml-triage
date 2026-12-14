"""Parse an IBM AML Patterns TXT file (e.g. HI-Small_Patterns.txt) and join typologies onto
transactions.

File format (verified against HI-Small_Patterns.txt, Kaggle dataset version 8):

    BEGIN LAUNDERING ATTEMPT - FAN-OUT:  Max 16-degree Fan-Out
    2022/09/01 00:06,021174,800737690,012,80011F990,2848.96,Euro,2848.96,Euro,ACH,1
    ...
    END LAUNDERING ATTEMPT - FAN-OUT
    <blank line>

Each data row has the same 11 fields as the transactions CSV (no header). Some copies of the file
use CRLF line endings. The 8 AMLSim typologies are FAN-OUT, FAN-IN, CYCLE, GATHER-SCATTER,
SCATTER-GATHER, BIPARTITE, STACK and RANDOM. Not all laundering transactions belong to an attempt.

Join key: every raw field except the label (timestamp, both banks and accounts, both amounts and
currencies, payment format). A transaction matched by several attempts keeps the lowest
attempt_id; the count is kept in n_attempts.
"""

from __future__ import annotations

import argparse
import csv
import re
from datetime import datetime
from pathlib import Path

import polars as pl

from aml_triage.data import TS_FORMAT
from aml_triage.db import connect, q

BEGIN_RE = re.compile(
    r"^BEGIN LAUNDERING ATTEMPT\s*-\s*(?P<name>[^:]+?)\s*(?::\s*(?P<detail>.*))?$"
)
END_RE = re.compile(r"^END LAUNDERING ATTEMPT")

PATTERN_SCHEMA = {
    "attempt_id": pl.Int32,
    "typology": pl.Utf8,
    "typology_detail": pl.Utf8,
    "row_in_attempt": pl.Int32,
    "timestamp": pl.Datetime("us"),
    "from_bank": pl.Utf8,
    "from_account": pl.Utf8,
    "to_bank": pl.Utf8,
    "to_account": pl.Utf8,
    "amount_received": pl.Float64,
    "receiving_currency": pl.Utf8,
    "amount_paid": pl.Float64,
    "payment_currency": pl.Utf8,
    "payment_format": pl.Utf8,
    "is_laundering": pl.Int8,
}

JOIN_KEYS = [
    "timestamp",
    "from_bank",
    "from_account",
    "to_bank",
    "to_account",
    "amount_received",
    "receiving_currency",
    "amount_paid",
    "payment_currency",
    "payment_format",
]


def parse_patterns(path: str | Path) -> pl.DataFrame:
    """Parse the patterns TXT into one row per (attempt, transaction)."""
    rows: list[dict] = []
    attempt_id = -1
    typology = detail = None
    in_attempt = False
    row_i = 0
    with open(path, newline="", encoding="utf-8") as fh:
        for lineno, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            m = BEGIN_RE.match(line)
            if m:
                attempt_id += 1
                typology = m.group("name").strip().upper()
                detail = (m.group("detail") or "").strip() or None
                in_attempt, row_i = True, 0
                continue
            if END_RE.match(line):
                in_attempt = False
                continue
            if not in_attempt:
                raise ValueError(f"{path}:{lineno}: data row outside an attempt block")
            fields = next(csv.reader([line]))
            if len(fields) != 11:
                raise ValueError(f"{path}:{lineno}: expected 11 fields, got {len(fields)}")
            rows.append(
                {
                    "attempt_id": attempt_id,
                    "typology": typology,
                    "typology_detail": detail,
                    "row_in_attempt": row_i,
                    "timestamp": datetime.strptime(fields[0], TS_FORMAT),
                    "from_bank": fields[1],
                    "from_account": fields[2],
                    "to_bank": fields[3],
                    "to_account": fields[4],
                    "amount_received": float(fields[5]),
                    "receiving_currency": fields[6],
                    "amount_paid": float(fields[7]),
                    "payment_currency": fields[8],
                    "payment_format": fields[9],
                    "is_laundering": int(fields[10]),
                }
            )
            row_i += 1
    return pl.DataFrame(rows, schema=PATTERN_SCHEMA)


def label_transactions(
    transactions_parquet: str | Path,
    patterns: pl.DataFrame,
    out_path: str | Path,
) -> dict:
    """Join attempt/typology onto transactions; write edge_id -> typology Parquet and return a
    report of match counts."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    con = connect()
    try:
        con.register("patterns_df", patterns.to_arrow())
        on = " AND ".join(f"t.{k} = p.{k}" for k in JOIN_KEYS)
        con.execute(
            f"""
            CREATE TEMP TABLE matches AS
            SELECT t.edge_id, t.is_laundering, p.attempt_id, p.typology, p.row_in_attempt
            FROM read_parquet({q(transactions_parquet)}) t
            JOIN patterns_df p ON {on}
            """
        )
        con.execute(
            f"""
            COPY (
                SELECT edge_id,
                       arg_min(attempt_id, attempt_id) AS attempt_id,
                       arg_min(typology, attempt_id) AS typology,
                       CAST(count(DISTINCT attempt_id) AS INTEGER) AS n_attempts
                FROM matches GROUP BY edge_id ORDER BY edge_id
            ) TO {q(out_path)} (FORMAT parquet)
            """
        )
        n_pattern_rows = patterns.height
        n_attempts = int(patterns["attempt_id"].n_unique()) if n_pattern_rows else 0
        n_tx, n_laund = con.execute(
            f"SELECT count(*), coalesce(sum(is_laundering), 0) "
            f"FROM read_parquet({q(transactions_parquet)})"
        ).fetchone()
        (n_rows_matched,) = con.execute(
            "SELECT count(DISTINCT (attempt_id, row_in_attempt)) FROM matches"
        ).fetchone()
        (n_rows_multi,) = con.execute(
            "SELECT count(*) FROM (SELECT attempt_id, row_in_attempt FROM matches "
            "GROUP BY ALL HAVING count(*) > 1)"
        ).fetchone()
        n_edges, n_laund_labelled, n_legit_matched, n_multi = con.execute(
            f"""
            SELECT count(*), coalesce(sum(t.is_laundering), 0),
                   coalesce(sum(1 - t.is_laundering), 0),
                   coalesce(sum(CASE WHEN l.n_attempts > 1 THEN 1 ELSE 0 END), 0)
            FROM read_parquet({q(out_path)}) l
            JOIN read_parquet({q(transactions_parquet)}) t USING (edge_id)
            """
        ).fetchone()
        by_typ = con.execute(
            f"""
            SELECT l.typology, count(*) AS n FROM read_parquet({q(out_path)}) l
            JOIN read_parquet({q(transactions_parquet)}) t USING (edge_id)
            WHERE t.is_laundering = 1 GROUP BY 1 ORDER BY n DESC
            """
        ).fetchall()
    finally:
        con.close()
    return {
        "pattern_rows": n_pattern_rows,
        "attempts": n_attempts,
        "pattern_rows_matched": int(n_rows_matched),
        "pattern_rows_unmatched": int(n_pattern_rows - n_rows_matched),
        "pattern_rows_matching_several_transactions": int(n_rows_multi),
        "transactions": int(n_tx),
        "laundering_transactions": int(n_laund),
        "transactions_with_typology": int(n_edges),
        "laundering_with_typology": int(n_laund_labelled),
        "laundering_without_typology": int(n_laund - n_laund_labelled),
        "non_laundering_with_typology": int(n_legit_matched),
        "transactions_in_several_attempts": int(n_multi),
        "laundering_by_typology": {t: int(n) for t, n in by_typ},
    }


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Parse patterns TXT and join typologies.")
    p.add_argument("patterns_txt", type=Path)
    p.add_argument("transactions_parquet", type=Path)
    p.add_argument("--patterns-out", type=Path, default=Path("data/processed/patterns.parquet"))
    p.add_argument("--labels-out", type=Path, default=Path("data/processed/typology.parquet"))
    args = p.parse_args(argv)
    pats = parse_patterns(args.patterns_txt)
    args.patterns_out.parent.mkdir(parents=True, exist_ok=True)
    pats.write_parquet(args.patterns_out)
    report = label_transactions(args.transactions_parquet, pats, args.labels_out)
    print_report(report)


def print_report(report: dict) -> None:
    print(
        f"Laundering transactions with a typology label: "
        f"{report['laundering_with_typology']} / {report['laundering_transactions']}"
    )
    for k, v in report.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
