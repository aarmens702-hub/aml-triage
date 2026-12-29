"""The case scope every analytics tool reads: past-only, label-free, case accounts only.

:class:`CaseScope` wraps :class:`aml_triage.agent.store.TxStore` (the one past-only view, with
its column allowlist and forbidden-column check) for one case: its account set and its cutoff
(the alert's timestamp). On first use it loads the **in-case transactions**, the past
transactions whose sender and receiver are both case accounts, converted to CAD cents with the
pinned rate table that the FINTRAC rules use (``aml_triage.rules.mapping.RateTable``,
``rules/rates_cad.json``).

What a tool may return, and what it may not:

- records and ids (``tx_id``, account keys) only for in-case transactions and case accounts;
- aggregates (counts, totals) over a case account's whole past history, the way
  ``account_summary`` already does, including the count of transactions with counterparties
  outside the case (never their ids);
- never a label, typology, score, ``edge_id``, numeric account id or anything after the cutoff.

An account outside the case gets exactly the same reply as an account that does not exist
(:data:`NOT_FOUND`), so the reply cannot be used to probe the bank's other customers.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from aml_triage.agent.store import TxStore, parse_account, round_amount
from aml_triage.rules.mapping import DEFAULT_RATES, RateTable, UnknownCurrency

# The reply for an account that is unknown, has no past activity, or is outside the case. It
# does not echo the account, so the three cases are byte-identical.
NOT_FOUND: dict[str, Any] = {
    "found": False,
    "message": (
        "no in-case transactions for this account at or before the alert time; use an account "
        "key exactly as the alert, case_timeline or counterparty_risk shows it"
    ),
}


def ts_str(v: datetime | None) -> str | None:
    return None if v is None else v.strftime("%Y-%m-%d %H:%M")


def cad(cents: int | None) -> float | None:
    """CAD cents -> dollars with two decimals (for JSON; the cents stay exact)."""
    return None if cents is None else round(cents / 100, 2)


@dataclass(frozen=True)
class Tx:
    """One in-case transaction. ``paid_cents`` / ``received_cents`` are CAD cents."""

    tx_id: int
    ts: datetime
    src: str
    dst: str
    amount_paid: float
    payment_currency: str
    amount_received: float
    receiving_currency: str
    payment_format: str
    paid_cents: int | None
    received_cents: int | None

    @property
    def is_self(self) -> bool:
        return self.src == self.dst

    def record(self) -> dict[str, Any]:
        """The record in the transaction tools' shape (same keys as ``list_transactions``)."""
        return {
            "tx_id": self.tx_id,
            "timestamp": ts_str(self.ts),
            "from_account": self.src,
            "to_account": self.dst,
            "amount_paid": round_amount(self.amount_paid, self.payment_currency),
            "payment_currency": self.payment_currency,
            "amount_received": round_amount(self.amount_received, self.receiving_currency),
            "receiving_currency": self.receiving_currency,
            "payment_format": self.payment_format,
        }


class CaseScope:
    """One case's past-only, in-case view for the analytics tools."""

    def __init__(
        self,
        tx_view: str | Path,
        accounts: frozenset[str] | set[str] | list[str],
        cutoff: datetime,
        *,
        rates: RateTable | None = None,
        alert: dict | None = None,
        memory_limit: str = "512MB",
        threads: int = 2,
    ):
        if cutoff is None:
            raise ValueError("analytics tools are past-only: a cutoff is required")
        self.accounts = frozenset(map(str, accounts))
        for a in self.accounts:
            parse_account(a)
        self.cutoff = cutoff
        self.alert = dict(alert or {})
        self.rates = rates or RateTable.load(DEFAULT_RATES)
        self.store = TxStore(tx_view, cutoff, memory_limit=memory_limit, threads=threads)
        self._lock = threading.RLock()
        self._txs: list[Tx] | None = None
        self._by_id: dict[int, Tx] | None = None
        self._out_of_case: dict[str, int] | None = None
        self._history: dict[str, dict] | None = None

    @classmethod
    def from_case(cls, case: Any, tx_view: str | Path | None = None, **kw: Any) -> CaseScope:
        view = tx_view or case.tx_view
        if not view:
            raise ValueError("no transaction view: pass --tx or open the case with a tx_view")
        return cls(view, case.accounts, case.cutoff, alert=case.alert, **kw)

    def close(self) -> None:
        self.store.close()

    # ---- account keys --------------------------------------------------------------------

    def in_case(self, account: str) -> str | None:
        """The normalised key if ``account`` is a case account, else None. A malformed key
        raises ValueError (an ``invalid_argument`` error that says how to fix it)."""
        bank, acct = parse_account(account)
        key = f"{bank}:{acct}"
        return key if key in self.accounts else None

    # ---- in-case transactions ------------------------------------------------------------

    def _cents(self, amount: float, currency: str) -> int | None:
        try:
            return self.rates.to_cad_cents(amount, currency)
        except (UnknownCurrency, ValueError):
            return None

    def _sql(self, sql: str, params: list | None = None) -> list[tuple]:
        with self.store._lock:
            return self.store.con.execute(sql, params or []).fetchall()

    def _case_table(self) -> None:
        with self.store._lock:
            con = self.store.con
            con.execute("CREATE OR REPLACE TEMP TABLE case_acc (bank VARCHAR, acct VARCHAR)")
            con.executemany(
                "INSERT INTO case_acc VALUES (?, ?)", [parse_account(a) for a in self.accounts]
            )

    def _load(self) -> None:
        with self._lock:
            if self._txs is not None:
                return
            self._case_table()
            rows = self._sql(
                """
                SELECT tx_id, timestamp, from_bank, from_account, to_bank, to_account,
                       amount_paid, payment_currency, amount_received, receiving_currency,
                       payment_format
                FROM tx
                WHERE (from_bank, from_account) IN (SELECT bank, acct FROM case_acc)
                  AND (to_bank, to_account) IN (SELECT bank, acct FROM case_acc)
                ORDER BY timestamp, tx_id
                """
            )
            txs = [
                Tx(
                    tx_id=int(r[0]),
                    ts=r[1],
                    src=f"{r[2]}:{r[3]}",
                    dst=f"{r[4]}:{r[5]}",
                    amount_paid=float(r[6]),
                    payment_currency=r[7],
                    amount_received=float(r[8]),
                    receiving_currency=r[9],
                    payment_format=r[10],
                    paid_cents=self._cents(r[6], r[7]),
                    received_cents=self._cents(r[8], r[9]),
                )
                for r in rows
            ]
            # Defence in depth: the SQL already restricts both ends and the time.
            txs = [
                t
                for t in txs
                if t.src in self.accounts and t.dst in self.accounts and t.ts <= self.cutoff
            ]
            self._by_id = {t.tx_id: t for t in txs}
            self._txs = txs

    @property
    def txs(self) -> list[Tx]:
        """In-case transactions, oldest first."""
        self._load()
        assert self._txs is not None
        return self._txs

    def tx(self, tx_id: int) -> Tx | None:
        self._load()
        assert self._by_id is not None
        return self._by_id.get(int(tx_id))

    def window_start(self, window_days: float | None) -> datetime | None:
        if window_days is None:
            return None
        if window_days <= 0:
            raise ValueError("window_days must be positive (look-back from the alert time)")
        return self.cutoff - timedelta(days=float(window_days))

    def in_window(self, window_days: float | None) -> list[Tx]:
        start = self.window_start(window_days)
        return [t for t in self.txs if start is None or t.ts > start]

    # ---- aggregates over case accounts' whole past history -------------------------------

    def out_of_case_counts(self) -> dict[str, int]:
        """Per case account: past transactions whose counterparty is outside the case."""
        with self._lock:
            if self._out_of_case is None:
                self._load()
                rows = self._sql(
                    """
                    WITH s AS (
                      SELECT from_bank AS b, from_account AS a, to_bank AS ob, to_account AS oa
                      FROM tx WHERE (from_bank, from_account) IN (SELECT bank, acct FROM case_acc)
                      UNION ALL
                      SELECT to_bank, to_account, from_bank, from_account
                      FROM tx WHERE (to_bank, to_account) IN (SELECT bank, acct FROM case_acc)
                    )
                    SELECT b || ':' || a, count(*) FROM s
                    WHERE (ob, oa) NOT IN (SELECT bank, acct FROM case_acc)
                    GROUP BY 1
                    """
                )
                self._out_of_case = {str(k): int(n) for k, n in rows}
            return self._out_of_case

    def history(self) -> dict[str, dict]:
        """Per case account, aggregates over its whole past history (any counterparty).

        Keys: ``n_tx``, ``n_sent``, ``n_counterparties``, ``max_tx_in_one_hour``,
        ``n_tx_last_24h``, ``n_new_counterparties_24h`` (first contact in the 24 hours before
        the alert), ``n_round_sent`` (sent amounts >= 100 that are whole multiples of 100),
        ``volume_cad_cents`` (sent + received, each currency's total converted once).
        """
        with self._lock:
            if self._history is not None:
                return self._history
            self._load()
            since = self.cutoff - timedelta(hours=24)
            sides = """
                SELECT from_bank || ':' || from_account AS acc,
                       to_bank || ':' || to_account AS cp, timestamp, 1 AS sent,
                       amount_paid AS amount, payment_currency AS currency
                FROM tx WHERE (from_bank, from_account) IN (SELECT bank, acct FROM case_acc)
                UNION ALL
                SELECT to_bank || ':' || to_account, from_bank || ':' || from_account, timestamp,
                       0, amount_received, receiving_currency
                FROM tx WHERE (to_bank, to_account) IN (SELECT bank, acct FROM case_acc)
            """
            ts_since = f"TIMESTAMP '{since.isoformat(sep=' ')}'"
            base = self._sql(
                f"""
                WITH s AS ({sides}),
                hr AS (SELECT acc, max(n) AS mx FROM (
                         SELECT acc, date_trunc('hour', timestamp) AS h, count(*) AS n
                         FROM s GROUP BY 1, 2) GROUP BY 1),
                fc AS (SELECT acc, count(*) FILTER (WHERE first_ts > {ts_since}) AS fresh,
                              count(*) AS ncp
                       FROM (SELECT acc, cp, min(timestamp) AS first_ts FROM s
                             WHERE cp <> acc GROUP BY 1, 2) GROUP BY 1)
                SELECT s.acc, count(*), sum(sent),
                       count(*) FILTER (WHERE timestamp > {ts_since}),
                       count(*) FILTER (WHERE sent = 1 AND amount >= 100 AND amount % 100 = 0),
                       any_value(hr.mx), any_value(fc.fresh), any_value(fc.ncp)
                FROM s LEFT JOIN hr USING (acc) LEFT JOIN fc USING (acc)
                GROUP BY s.acc
                """
            )
            cur = self._sql(
                f"WITH s AS ({sides}) SELECT acc, currency, sum(amount) FROM s GROUP BY 1, 2"
            )
            vol: dict[str, int] = {}
            for acc, currency, total in cur:
                c = self._cents(round_amount(total, currency), currency)
                vol[acc] = vol.get(acc, 0) + (c or 0)
            out: dict[str, dict] = {}
            for acc, n, n_sent, n24, n_round, mx, fresh, ncp in base:
                if acc not in self.accounts:
                    continue
                out[acc] = {
                    "n_tx": int(n),
                    "n_sent": int(n_sent or 0),
                    "n_counterparties": int(ncp or 0),
                    "max_tx_in_one_hour": int(mx or 0),
                    "n_tx_last_24h": int(n24 or 0),
                    "n_new_counterparties_24h": int(fresh or 0),
                    "n_round_sent": int(n_round or 0),
                    "volume_cad_cents": vol.get(acc, 0),
                }
            self._history = out
            return out
