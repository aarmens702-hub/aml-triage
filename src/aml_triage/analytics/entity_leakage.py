"""Offline leakage check for the AMLworld account -> entity registry (``HI-Small_accounts.csv``).

**Offline only.** This module reads the laundering label from ``transactions.parquet``. No tool
server imports it (a test checks this). It answers one question before ``entity_owner`` may ship:
do the registry's entity ids, entity names or row order encode the label, the way ``edge_id``
(the raw CSV row index) did (docs/agent-harness.md)?

An account counts as *laundering-linked* when it sends or receives at least one laundering
transaction. For each candidate channel the check reports the ROC AUC of that channel as a
score for laundering-linked vs other accounts (0.5 = no information; the ``edge_id`` leak was far
from 0.5), and the Spearman correlation with the account's first row in the transaction CSV
(``min(edge_id)``), the row order that leaked:

- ``entity_id_int``: the hex entity id read as an integer;
- ``entity_name_num``: the number in the entity name (``"Corporation #33520"`` -> 33520);
- ``registry_row``: the account's row in the registry file;
- ``entity_size``: accounts per entity (structure, not numbering: real KYC information);
- ``account_int``: the hex account number (already shown to agents, for reference).

``auc_within_activity_strata`` repeats the AUC inside 20 equal-size strata of the account's
transaction count (laundering-linked accounts are busier), so it shows what a channel adds
beyond activity.

Entity type shares (the word before ``#``) are compared too.

Run:  python -I -m aml_triage.analytics.entity_leakage \\
          [--accounts data/raw/HI-Small_accounts.csv] [--tx data/processed/transactions.parquet]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ACCOUNTS = REPO_ROOT / "data" / "raw" / "HI-Small_accounts.csv"
DEFAULT_TX = REPO_ROOT / "data" / "processed" / "transactions.parquet"

CHANNELS = ("entity_id_int", "entity_name_num", "registry_row", "entity_size", "account_int")


def _auc(score, label) -> float:
    """ROC AUC by mid-ranks (ties count half), without sklearn."""
    import numpy as np
    from scipy.stats import rankdata

    score = np.asarray(score, dtype=float)
    label = np.asarray(label, dtype=bool)
    n1, n0 = int(label.sum()), int((~label).sum())
    if n1 == 0 or n0 == 0:
        return float("nan")
    r = rankdata(score)
    return float((r[label].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def _strata_auc(score, label, strata_by, k: int = 20) -> float:
    """AUC within ``k`` equal-size strata of ``strata_by`` (activity), weighted by pair count:
    the information ``score`` adds beyond how busy an account is."""
    import numpy as np

    order = np.argsort(strata_by, kind="stable")
    num = den = 0.0
    for part in np.array_split(order, k):
        y = np.asarray(label, dtype=bool)[part]
        w = float(y.sum()) * float((~y).sum())
        if w:
            num += _auc(np.asarray(score)[part], y) * w
            den += w
    return num / den if den else float("nan")


def account_frame(accounts_csv: Path, tx_parquet: Path, memory_limit: str = "1GB"):
    """One row per transaction account: registry fields, first CSV row, laundering-linked flag."""
    from aml_triage.db import connect, q

    con = connect(":memory:", memory_limit=memory_limit, threads=2)
    try:
        tbl = con.sql(
            f"""
            WITH reg AS (
              SELECT row_number() OVER () - 1 AS registry_row, *
              FROM read_csv({q(accounts_csv)}, all_varchar = true, header = true)
            ),
            sides AS (
              SELECT from_bank AS bank, from_account AS acct, edge_id, is_laundering
              FROM read_parquet({q(tx_parquet)})
              UNION ALL
              SELECT to_bank, to_account, edge_id, is_laundering FROM read_parquet({q(tx_parquet)})
            ),
            acc AS (
              SELECT bank, acct, min(edge_id) AS first_row, max(is_laundering) AS laundering,
                     count(*) AS n_tx
              FROM sides GROUP BY 1, 2
            ),
            size AS (SELECT "Entity ID" AS eid, count(*) AS entity_size FROM reg GROUP BY 1)
            SELECT acc.bank, acc.acct, acc.first_row, acc.laundering, acc.n_tx, reg.registry_row,
                   reg."Entity ID" AS entity_id, reg."Entity Name" AS entity_name,
                   regexp_extract(reg."Entity Name", '^(.*) #', 1) AS entity_type,
                   TRY_CAST(regexp_extract(reg."Entity Name", '#([0-9]+)$', 1) AS BIGINT)
                     AS entity_name_num,
                   size.entity_size
            FROM acc
            LEFT JOIN reg ON reg."Account Number" = acc.acct
                         AND ltrim(reg."Bank ID", '0') = ltrim(acc.bank, '0')
            LEFT JOIN size ON size.eid = reg."Entity ID"
            """
        ).pl()
    finally:
        con.close()
    return tbl


def leakage_report(accounts_csv: Path = DEFAULT_ACCOUNTS, tx_parquet: Path = DEFAULT_TX) -> dict:
    import numpy as np
    import polars as pl
    from scipy.stats import spearmanr

    df = account_frame(Path(accounts_csv), Path(tx_parquet))
    n_all = df.height
    df = df.filter(pl.col("entity_id").is_not_null())
    df = df.with_columns(
        pl.col("entity_id")
        .map_elements(lambda s: float(int(s, 16)), return_dtype=pl.Float64)
        .alias("entity_id_int"),
        pl.col("acct")
        .map_elements(lambda s: float(int(s, 16)), return_dtype=pl.Float64)
        .alias("account_int"),
    )
    y = df["laundering"].to_numpy().astype(bool)
    first = df["first_row"].to_numpy()
    deg = df["n_tx"].to_numpy()
    channels = {}
    for c in CHANNELS:
        v = df[c].to_numpy().astype(float)
        ok = ~np.isnan(v)
        rho = spearmanr(v[ok], first[ok]).statistic
        channels[c] = {
            "auc_laundering_linked": round(_auc(v[ok], y[ok]), 4),
            "auc_within_activity_strata": round(_strata_auc(v[ok], y[ok], deg[ok]), 4),
            "spearman_vs_first_csv_row": round(float(rho), 4),
        }
    # Entities whose accounts are all laundering-linked vs mixed (structure, for the doc).
    ent = df.group_by("entity_id").agg(pl.len().alias("n"), pl.col("laundering").sum().alias("n_l"))
    multi = ent.filter(pl.col("n") > 1)
    types = (
        df.group_by("entity_type")
        .agg(pl.len().alias("accounts"), pl.col("laundering").mean().alias("share_linked"))
        .sort("accounts", descending=True)
    )
    return {
        "accounts_in_transactions": n_all,
        "accounts_matched_in_registry": df.height,
        "laundering_linked_accounts": int(y.sum()),
        "base_rate_linked": round(float(y.mean()), 5),
        "channels": channels,
        "entity_types": [
            {
                "type": r["entity_type"],
                "accounts": r["accounts"],
                "share_linked": round(r["share_linked"], 5),
            }
            for r in types.iter_rows(named=True)
        ],
        "multi_account_entities": multi.height,
        "multi_account_entities_with_linked": int((multi["n_l"] > 0).sum()),
        "multi_account_entities_all_linked": int((multi["n_l"] == multi["n"]).sum()),
    }


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Entity registry label-leakage check (offline).")
    p.add_argument("--accounts", type=Path, default=DEFAULT_ACCOUNTS)
    p.add_argument("--tx", type=Path, default=DEFAULT_TX)
    a = p.parse_args(argv)
    print(json.dumps(leakage_report(a.accounts, a.tx), indent=2))


if __name__ == "__main__":
    main()
