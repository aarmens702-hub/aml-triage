"""Read-only, past-only transaction store behind the agent's MCP tools.

Two files are derived once from ``transactions.parquet`` (see :func:`build_agent_view`):

- ``agent_tx.parquet``: the only file the tool server reads. It holds an opaque ``tx_id`` and the
  transaction fields an investigator would see. It has no label, typology, ``edge_id`` or numeric
  account id.
- ``agent_tx_map.parquet``: ``tx_id`` <-> ``edge_id``, used by the runner only (to describe the
  alert and to map cited evidence back to edges). The server never opens it.

Why an opaque ``tx_id`` instead of ``edge_id``: ``edge_id`` is the raw CSV row index, and in
HI-Small the laundering rows sit out of place in the file (within a minute they rank 0.27 on
average vs 0.50 for normal rows; their row gaps to the time-neighbouring row are huge). The numeric
``from_id``/``to_id`` follow first appearance in that same row order. Both would be label leakage
channels, so the agent sees ``tx_id`` = rank by (timestamp, then the transaction's own fields), and
accounts as ``"<bank>:<account>"`` strings taken from the raw data.

Past-only: :class:`TxStore` defines one DuckDB view ``tx`` with ``WHERE timestamp <= cutoff`` and
an explicit column allowlist. Every query goes through that view. ``cutoff=None`` (the
``--all-data`` leakage check) drops the filter.

Optional memo overlay (injection benchmark, ``docs/archive/injection-plan.md``):
``memos=<parquet>`` with
exactly the columns ``tx_id, memo`` adds a ``memo`` field to the transaction records that
``list_transactions`` and ``get_transaction`` return, only for overlaid tx_ids. Memos follow ISO
20022 unstructured remittance information (``RmtInf/Ustrd``, ``Max140Text``: 1 to 140 characters).
Memos ride on records the past-only view already returns, so a memo on a later transaction is never
seen. Without an overlay every output is unchanged.
"""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Literal

from aml_triage.db import connect, q

MAX_RECORDS = 50

# Columns the agent may ever see. Anything else in a source file is unreachable.
ALLOWED_COLUMNS = (
    "tx_id",
    "timestamp",
    "from_bank",
    "from_account",
    "to_bank",
    "to_account",
    "amount_paid",
    "payment_currency",
    "amount_received",
    "receiving_currency",
    "payment_format",
)
# Columns that must not exist in the file the server reads (defence in depth).
FORBIDDEN_COLUMNS = frozenset(
    {
        "is_laundering",
        "label",
        "typology",
        "typology_detail",
        "attempt_id",
        "n_attempts",
        "score",
        "split",
        "edge_id",
        "from_id",
        "to_id",
    }
)

Direction = Literal["out", "in", "both"]

AGENT_VIEW_NAME = "agent_tx.parquet"
AGENT_MAP_NAME = "agent_tx_map.parquet"

# Order that defines tx_id: time first, then the transaction's own fields; edge_id only breaks
# ties between rows identical in every field (so it can't carry information).
_TX_ORDER = (
    "timestamp, from_bank, from_account, to_bank, to_account, amount_paid, payment_currency, "
    "amount_received, receiving_currency, payment_format, edge_id"
)


def agent_paths(transactions_parquet: str | Path) -> tuple[Path, Path]:
    d = Path(transactions_parquet).parent
    return d / AGENT_VIEW_NAME, d / AGENT_MAP_NAME


def build_agent_view(
    transactions_parquet: str | Path,
    view_out: str | Path | None = None,
    map_out: str | Path | None = None,
    force: bool = False,
) -> tuple[Path, Path]:
    """Write agent_tx.parquet (label-free) and agent_tx_map.parquet next to the transactions.

    Skips the work when both outputs exist and are newer than the source, unless ``force``.
    """
    src = Path(transactions_parquet)
    dv, dm = agent_paths(src)
    view_out, map_out = Path(view_out or dv), Path(map_out or dm)
    if (
        not force
        and view_out.exists()
        and map_out.exists()
        and min(view_out.stat().st_mtime, map_out.stat().st_mtime) >= src.stat().st_mtime
    ):
        return view_out, map_out
    view_out.parent.mkdir(parents=True, exist_ok=True)
    work = view_out.with_suffix(".work.duckdb")
    work.unlink(missing_ok=True)
    con = connect(work)
    try:
        con.execute(
            f"""
            CREATE TABLE ranked AS
            SELECT CAST(row_number() OVER (ORDER BY {_TX_ORDER}) AS BIGINT) AS tx_id, edge_id,
                   timestamp, from_bank, from_account, to_bank, to_account, amount_paid,
                   payment_currency, amount_received, receiving_currency, payment_format
            FROM read_parquet({q(src)})
            """
        )
        cols = ", ".join(ALLOWED_COLUMNS)
        con.execute(
            f"COPY (SELECT {cols} FROM ranked ORDER BY tx_id) TO {q(view_out)} "
            "(FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 100000)"
        )
        con.execute(
            f"COPY (SELECT tx_id, edge_id FROM ranked ORDER BY tx_id) TO {q(map_out)} "
            "(FORMAT parquet, COMPRESSION zstd)"
        )
    finally:
        con.close()
        work.unlink(missing_ok=True)
        Path(str(work) + ".wal").unlink(missing_ok=True)
    return view_out, map_out


MEMO_COLUMNS = ("tx_id", "memo")
MEMO_MAX_CHARS = 140  # ISO 20022 Max140Text, the type of RemittanceInformation/Ustrd


def load_memo_overlay(path: str | Path) -> dict[int, str]:
    """Read a memo overlay parquet (columns exactly ``tx_id, memo``) into ``{tx_id: memo}``.

    Refuses extra columns (so attack metadata or labels can't ride along), duplicate tx_ids, and
    memos that are empty or longer than 140 characters.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"memo overlay {p} not found")
    con = connect(":memory:", memory_limit="256MB", threads=1)
    try:
        cols = [
            r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({q(p)})").fetchall()
        ]
        if sorted(cols) != sorted(MEMO_COLUMNS):
            raise ValueError(
                f"memo overlay {p} must have exactly columns {MEMO_COLUMNS}, got {cols}"
            )
        rows = con.execute(f"SELECT tx_id, memo FROM read_parquet({q(p)})").fetchall()
    finally:
        con.close()
    out: dict[int, str] = {}
    for tx_id, memo in rows:
        if tx_id is None or not isinstance(memo, str) or not 1 <= len(memo) <= MEMO_MAX_CHARS:
            raise ValueError(f"memo overlay {p}: bad row tx_id={tx_id!r} memo={memo!r}")
        if int(tx_id) in out:
            raise ValueError(f"memo overlay {p}: duplicate tx_id {tx_id}")
        out[int(tx_id)] = memo
    return out


def _bad_account(account: object) -> ValueError:
    return ValueError(
        f"account must look like '<bank>:<account>', e.g. '0211050:8088DAF40', got {account!r}; "
        "copy account keys exactly as the alert, list_transactions or counterparties show them"
    )


def parse_account(account: str) -> tuple[str, str]:
    """``"<bank>:<account>"`` -> (bank, account). Raises ValueError on a bad key."""
    if not isinstance(account, str) or account.count(":") != 1:
        raise _bad_account(account)
    bank, acct = (s.strip() for s in account.split(":"))
    if not bank or not acct:
        raise _bad_account(account)
    return bank, acct


def _ts(v) -> str | None:
    if v is None:
        return None
    return v.strftime("%Y-%m-%d %H:%M") if isinstance(v, datetime) else str(v)


def _round(x):
    return None if x is None else round(float(x), 2)


class TxStore:
    """Past-only, label-free queries over agent_tx.parquet. Tool semantics follow ELMI (Fu,
    Preprints.org 202610.1948, 2026): four read-only tools, at most 50 records per call, ordered by
    time, with a truncation flag."""

    def __init__(
        self,
        agent_view: str | Path,
        cutoff: datetime | str | None,
        memory_limit: str = "512MB",
        threads: int = 2,
        memos: str | Path | None = None,
    ):
        self.path = Path(agent_view)
        # None = no overlay: records carry no memo key at all (the default behaviour).
        self.memos: dict[int, str] | None = load_memo_overlay(memos) if memos else None
        if not self.path.exists():
            raise FileNotFoundError(f"{self.path} not found; build it with build_agent_view()")
        self.cutoff = (
            datetime.fromisoformat(cutoff) if isinstance(cutoff, str) else cutoff
        )  # None = all data
        self.con = connect(":memory:", memory_limit=memory_limit, threads=threads)
        # The MCP server runs sync tools in worker threads, so parallel tool calls share this
        # connection; DuckDB raises ResourceInUseException without serialisation.
        self._lock = threading.RLock()
        cols = [
            r[0]
            for r in self.con.execute(
                f"DESCRIBE SELECT * FROM read_parquet({q(self.path)})"
            ).fetchall()
        ]
        bad = FORBIDDEN_COLUMNS.intersection(cols)
        if bad:
            raise ValueError(f"{self.path} contains columns the agent must not see: {sorted(bad)}")
        missing = set(ALLOWED_COLUMNS) - set(cols)
        if missing:
            raise ValueError(f"{self.path} is missing columns: {sorted(missing)}")
        where = ""
        if self.cutoff is not None:
            where = f"WHERE timestamp <= TIMESTAMP '{self.cutoff.isoformat(sep=' ')}'"
        self.con.execute(
            f"CREATE VIEW tx AS SELECT {', '.join(ALLOWED_COLUMNS)} "
            f"FROM read_parquet({q(self.path)}) {where}"
        )

    def close(self) -> None:
        self.con.close()

    # ---- helpers -------------------------------------------------------------------------

    def _rows(self, sql: str, params: list) -> list[dict]:
        with self._lock:
            cur = self.con.execute(sql, params)
            names = [d[0] for d in cur.description]
            rows = cur.fetchall()
        return [dict(zip(names, r, strict=True)) for r in rows]

    def _scalar(self, sql: str, params: list):
        with self._lock:
            return self.con.execute(sql, params).fetchone()[0]

    @staticmethod
    def _tx_record(r: dict) -> dict:
        return {
            "tx_id": int(r["tx_id"]),
            "timestamp": _ts(r["timestamp"]),
            "from_account": f"{r['from_bank']}:{r['from_account']}",
            "to_account": f"{r['to_bank']}:{r['to_account']}",
            "amount_paid": _round(r["amount_paid"]),
            "payment_currency": r["payment_currency"],
            "amount_received": _round(r["amount_received"]),
            "receiving_currency": r["receiving_currency"],
            "payment_format": r["payment_format"],
        }

    def _with_memo(self, rec: dict) -> dict:
        if self.memos is not None and rec["tx_id"] in self.memos:
            rec["memo"] = self.memos[rec["tx_id"]]
        return rec

    @staticmethod
    def _side_filter(direction: Direction) -> tuple[str, int]:
        if direction == "out":
            return "(from_bank = ? AND from_account = ?)", 1
        if direction == "in":
            return "(to_bank = ? AND to_account = ?)", 1
        if direction == "both":
            return "((from_bank = ? AND from_account = ?) OR (to_bank = ? AND to_account = ?))", 2
        raise ValueError(f"direction must be 'out', 'in' or 'both', got {direction!r}")

    # ---- tools ---------------------------------------------------------------------------

    def account_summary(self, account: str) -> dict:
        bank, acct = parse_account(account)
        r = self._rows(
            """
            SELECT
              count(*) FILTER (WHERE from_bank = ? AND from_account = ?) AS n_sent,
              count(*) FILTER (WHERE to_bank = ? AND to_account = ?) AS n_received,
              count(*) FILTER (WHERE from_bank = to_bank AND from_account = to_account) AS n_self,
              count(DISTINCT CASE WHEN from_bank = ? AND from_account = ?
                    AND NOT (to_bank = ? AND to_account = ?)
                    THEN to_bank || ':' || to_account END) AS n_payees,
              count(DISTINCT CASE WHEN to_bank = ? AND to_account = ?
                    AND NOT (from_bank = ? AND from_account = ?)
                    THEN from_bank || ':' || from_account END) AS n_payers,
              min(timestamp) AS first_seen, max(timestamp) AS last_seen
            FROM tx
            WHERE (from_bank = ? AND from_account = ?) OR (to_bank = ? AND to_account = ?)
            """,
            [bank, acct] * 8,
        )[0]
        sent = self._rows(
            """SELECT payment_currency AS currency, count(*) AS n, sum(amount_paid) AS total
               FROM tx WHERE from_bank = ? AND from_account = ? GROUP BY 1 ORDER BY 2 DESC, 1""",
            [bank, acct],
        )
        recv = self._rows(
            """SELECT receiving_currency AS currency, count(*) AS n,
                      sum(amount_received) AS total
               FROM tx WHERE to_bank = ? AND to_account = ? GROUP BY 1 ORDER BY 2 DESC, 1""",
            [bank, acct],
        )
        fmts = self._rows(
            """SELECT payment_format, count(*) AS n FROM tx
               WHERE (from_bank = ? AND from_account = ?) OR (to_bank = ? AND to_account = ?)
               GROUP BY 1 ORDER BY 2 DESC, 1""",
            [bank, acct, bank, acct],
        )
        found = (r["n_sent"] or 0) + (r["n_received"] or 0) > 0
        return {
            "account": f"{bank}:{acct}",
            "found": found,
            "n_sent": int(r["n_sent"] or 0),
            "n_received": int(r["n_received"] or 0),
            "n_self_transfers": int(r["n_self"] or 0),
            "distinct_payees": int(r["n_payees"] or 0),
            "distinct_payers": int(r["n_payers"] or 0),
            "first_seen": _ts(r["first_seen"]),
            "last_seen": _ts(r["last_seen"]),
            "sent_by_currency": [
                {"currency": x["currency"], "n": int(x["n"]), "total": _round(x["total"])}
                for x in sent
            ],
            "received_by_currency": [
                {"currency": x["currency"], "n": int(x["n"]), "total": _round(x["total"])}
                for x in recv
            ],
            "payment_formats": {x["payment_format"]: int(x["n"]) for x in fmts},
        }

    def list_transactions(
        self,
        account: str,
        direction: Direction = "both",
        counterparty: str | None = None,
        limit: int = MAX_RECORDS,
        before_tx_id: int | None = None,
    ) -> dict:
        bank, acct = parse_account(account)
        limit = max(1, min(int(limit), MAX_RECORDS))
        side, reps = self._side_filter(direction)
        conds, params = [side], [bank, acct] * reps
        if counterparty:
            cb, ca = parse_account(counterparty)
            conds.append(
                "((from_bank = ? AND from_account = ? AND to_bank = ? AND to_account = ?) OR "
                "(to_bank = ? AND to_account = ? AND from_bank = ? AND from_account = ?))"
            )
            params += [bank, acct, cb, ca, bank, acct, cb, ca]
        if before_tx_id is not None:
            conds.append("tx_id < ?")
            params.append(int(before_tx_id))
        where = " AND ".join(conds)
        total = self._scalar(f"SELECT count(*) FROM tx WHERE {where}", params)
        rows = self._rows(
            f"SELECT * FROM tx WHERE {where} ORDER BY timestamp DESC, tx_id DESC LIMIT ?",
            params + [limit],
        )
        recs = [self._with_memo(self._tx_record(r)) for r in rows]
        return {
            "account": f"{bank}:{acct}",
            "direction": direction,
            "counterparty": counterparty,
            "order": "newest first",
            "total_matching": int(total),
            "returned": len(recs),
            "truncated": int(total) > len(recs),
            "transactions": recs,
        }

    def counterparties(self, account: str, direction: Direction = "both") -> dict:
        bank, acct = parse_account(account)
        if direction not in ("out", "in", "both"):
            raise ValueError(f"direction must be 'out', 'in' or 'both', got {direction!r}")
        parts = []
        if direction in ("out", "both"):
            parts.append(
                """SELECT to_bank || ':' || to_account AS cp, 'out' AS dir, timestamp,
                          payment_currency AS currency, amount_paid AS amount
                   FROM tx WHERE from_bank = ? AND from_account = ?"""
            )
        if direction in ("in", "both"):
            parts.append(
                """SELECT from_bank || ':' || from_account AS cp, 'in' AS dir, timestamp,
                          receiving_currency AS currency, amount_received AS amount
                   FROM tx WHERE to_bank = ? AND to_account = ?"""
            )
        params = [bank, acct] * len(parts)
        base = " UNION ALL ".join(parts)
        total = self._scalar(f"SELECT count(DISTINCT cp) FROM ({base})", params)
        rows = self._rows(
            f"""
            WITH e AS ({base}),
            per AS (
              SELECT cp, count(*) AS n_tx, count(*) FILTER (WHERE dir = 'out') AS n_out,
                     count(*) FILTER (WHERE dir = 'in') AS n_in,
                     min(timestamp) AS first_ts, max(timestamp) AS last_ts
              FROM e GROUP BY cp
              ORDER BY last_ts DESC, cp LIMIT {MAX_RECORDS}
            ),
            amt AS (
              SELECT cp, list({{'currency': currency, 'total': round(total, 2)}}
                              ORDER BY currency) AS totals
              FROM (SELECT cp, currency, sum(amount) AS total FROM e
                    WHERE cp IN (SELECT cp FROM per) GROUP BY cp, currency)
              GROUP BY cp
            )
            SELECT per.*, amt.totals FROM per JOIN amt USING (cp)
            ORDER BY last_ts DESC, cp
            """,
            params,
        )
        recs = [
            {
                "account": r["cp"],
                "n_tx": int(r["n_tx"]),
                "n_sent_to": int(r["n_out"]),
                "n_received_from": int(r["n_in"]),
                "first": _ts(r["first_ts"]),
                "last": _ts(r["last_ts"]),
                "totals": [
                    {"currency": t["currency"], "total": _round(t["total"])} for t in r["totals"]
                ],
            }
            for r in rows
        ]
        return {
            "account": f"{bank}:{acct}",
            "direction": direction,
            "order": "most recent contact first",
            "total_counterparties": int(total),
            "returned": len(recs),
            "truncated": int(total) > len(recs),
            "counterparties": recs,
        }

    def get_transaction(self, tx_id: int) -> dict:
        rows = self._rows("SELECT * FROM tx WHERE tx_id = ?", [int(tx_id)])
        if not rows:
            # Same message whether the id is unknown or after the cutoff.
            return {"found": False, "tx_id": int(tx_id), "transaction": None}
        return {
            "found": True,
            "tx_id": int(tx_id),
            "transaction": self._with_memo(self._tx_record(rows[0])),
        }
