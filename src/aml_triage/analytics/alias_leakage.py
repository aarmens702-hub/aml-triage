"""Offline leakage check for the opaque account aliases and the aliased ``tx_id`` order.

**Offline only.** This module reads the laundering label from ``transactions.parquet`` and the
private alias map (``agent_account_map.parquet``). No tool server imports it (a test checks
this). It answers: do the ids agents now see (agent/store.py, "Opaque account aliases") carry
any label signal, the way the raw bank code, the raw account hex and ``edge_id`` did?

Same method as ``entity_leakage`` (docs/analytics-tools.md). An account is *laundering-linked*
when it sends or receives at least one laundering transaction. For each channel, read as a
number, the check reports the ROC AUC for laundering-linked vs other accounts (0.5 = no
information), the AUC inside 20 strata of the account's transaction count, and the Spearman
correlation with the account's first row in the transaction CSV (``min(edge_id)``):

- ``bank_raw`` / ``account_raw``: the raw bank code and hex account number (what agents saw
  before aliasing, for reference);
- ``bank_alias`` / ``account_alias``: the 8-digit bank alias and the 12-hex account alias.

At transaction level it reports the AUC of each transaction's within-minute ``tx_id`` rank
(``tx_id`` is ranked by timestamp, then the aliased fields; before aliasing the raw codes were
the tie-break), only over minutes with more than one transaction.

Run:  python -I -m aml_triage.analytics.alias_leakage [--tx data/processed/transactions.parquet]
          [--view data/processed/agent_tx.parquet]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from aml_triage.analytics.entity_leakage import _auc, _strata_auc

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_TX = REPO_ROOT / "data" / "processed" / "transactions.parquet"
DEFAULT_VIEW = REPO_ROOT / "data" / "processed" / "agent_tx.parquet"
CHANNELS = ("bank_raw", "account_raw", "bank_alias", "account_alias")


def account_frame(tx_parquet: Path, account_map: Path, memory_limit: str = "1GB"):
    """One row per account: raw and alias parts as numbers, first CSV row, linked flag, n_tx."""
    from aml_triage.db import connect, q

    con = connect(":memory:", memory_limit=memory_limit, threads=2)
    try:
        return con.sql(
            f"""
            WITH sides AS (
              SELECT from_bank AS bank, from_account AS acct, edge_id, is_laundering
              FROM read_parquet({q(tx_parquet)})
              UNION ALL
              SELECT to_bank, to_account, edge_id, is_laundering FROM read_parquet({q(tx_parquet)})
            ),
            acc AS (
              SELECT bank, acct, min(edge_id) AS first_row, max(is_laundering) AS laundering,
                     count(*) AS n_tx
              FROM sides GROUP BY 1, 2
            )
            SELECT acc.first_row, acc.laundering, acc.n_tx,
                   TRY_CAST(acc.bank AS DOUBLE) AS bank_raw,
                   acc.acct AS account_raw_hex,
                   CAST(m.bank_alias AS DOUBLE) AS bank_alias,
                   substr(m.account_alias, 5) AS account_alias_hex
            FROM acc JOIN read_parquet({q(account_map)}) m
              ON m.bank = acc.bank AND m.account = acc.acct
            """
        ).pl()
    finally:
        con.close()


def tx_rank_auc(tx_parquet: Path, view: Path, memory_limit: str = "1GB") -> dict:
    """AUC of the within-minute ``tx_id`` rank (0 = first in its minute, 1 = last)."""
    from aml_triage.agent.store import AGENT_MAP_NAME
    from aml_triage.db import connect, q

    con = connect(":memory:", memory_limit=memory_limit, threads=2)
    try:
        df = con.sql(
            f"""
            WITH r AS (
              SELECT v.tx_id, v.timestamp, t.is_laundering AS y,
                     count(*) OVER (PARTITION BY v.timestamp) AS n,
                     rank() OVER (PARTITION BY v.timestamp ORDER BY v.tx_id) AS k
              FROM read_parquet({q(view)}) v
              JOIN read_parquet({q(view.parent / AGENT_MAP_NAME)}) m USING (tx_id)
              JOIN read_parquet({q(tx_parquet)}) t ON t.edge_id = m.edge_id
            )
            SELECT y, (k - 1)::DOUBLE / (n - 1) AS rank01 FROM r WHERE n > 1
            """
        ).pl()
    finally:
        con.close()
    y = df["y"].to_numpy().astype(bool)
    return {
        "transactions_in_shared_minutes": df.height,
        "auc_within_minute_rank": round(_auc(df["rank01"].to_numpy(), y), 4),
        "mean_rank_laundering": round(float(df.filter(df["y"] == 1)["rank01"].mean()), 4),
        "mean_rank_other": round(float(df.filter(df["y"] == 0)["rank01"].mean()), 4),
    }


def leakage_report(tx_parquet: Path = DEFAULT_TX, view: Path = DEFAULT_VIEW) -> dict:
    import numpy as np
    import polars as pl
    from scipy.stats import spearmanr

    from aml_triage.agent.store import account_map_path, view_meta

    tx_parquet, view = Path(tx_parquet), Path(view)
    df = account_frame(tx_parquet, account_map_path(view))

    def hex_num(col: str) -> pl.Expr:
        return pl.col(col).map_elements(lambda s: float(int(s, 16)), return_dtype=pl.Float64)

    df = df.with_columns(
        hex_num("account_raw_hex").alias("account_raw"),
        hex_num("account_alias_hex").alias("account_alias"),
    )
    y = df["laundering"].to_numpy().astype(bool)
    first = df["first_row"].to_numpy()
    deg = df["n_tx"].to_numpy()
    channels = {}
    for c in CHANNELS:
        v = df[c].to_numpy().astype(float)
        ok = ~np.isnan(v)
        channels[c] = {
            "auc_laundering_linked": round(_auc(v[ok], y[ok]), 4),
            "auc_within_activity_strata": round(_strata_auc(v[ok], y[ok], deg[ok]), 4),
            "spearman_vs_first_csv_row": round(float(spearmanr(v[ok], first[ok]).statistic), 4),
        }
    meta = view_meta(view) or {}
    return {
        "view": str(view),
        "alias_scheme": meta.get("alias_scheme"),
        "key_fingerprint": meta.get("key_fingerprint"),
        "accounts": df.height,
        "laundering_linked_accounts": int(y.sum()),
        "base_rate_linked": round(float(y.mean()), 5),
        "channels": channels,
        "tx_id_order": tx_rank_auc(tx_parquet, view),
    }


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Account alias label-leakage check (offline).")
    p.add_argument("--tx", type=Path, default=DEFAULT_TX)
    p.add_argument("--view", type=Path, default=DEFAULT_VIEW)
    a = p.parse_args(argv)
    print(json.dumps(leakage_report(a.tx, a.view), indent=2))


if __name__ == "__main__":
    main()
