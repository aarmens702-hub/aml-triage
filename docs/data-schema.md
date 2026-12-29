# Data schema

Parquet files written by the Phase 0–1 pipeline. Types are DuckDB / Polars types as written.
Join key everywhere is `edge_id` (one transaction = one edge).

## data/processed/transactions.parquet (one row per transaction, 5,078,345 rows for HI-Small)

| column | type | notes |
|---|---|---|
| edge_id | BIGINT / Int64 | 0-based row index in the raw CSV (= Multi-GNN EdgeID). Primary key. |
| timestamp | TIMESTAMP (us) / Datetime | parsed from `YYYY/MM/DD HH:MM`, minute resolution, no time zone |
| ts | BIGINT / Int64 | epoch seconds of `timestamp` (treat as UTC-naive) |
| from_id | INTEGER / Int32 | numeric sender account id (Multi-GNN first-appearance order) |
| to_id | INTEGER / Int32 | numeric receiver account id |
| from_bank | VARCHAR | raw bank code, keeps leading zeros ("010", "03208") |
| from_account | VARCHAR | raw hex account string |
| to_bank | VARCHAR | |
| to_account | VARCHAR | |
| amount_received | DOUBLE | in `receiving_currency` |
| receiving_currency | VARCHAR | 15 values, e.g. "US Dollar", "Euro", "Bitcoin" |
| amount_paid | DOUBLE | in `payment_currency` |
| payment_currency | VARCHAR | |
| payment_format | VARCHAR | ACH, Bitcoin, Cash, Cheque, Credit Card, Reinvestment, Wire |
| is_laundering | TINYINT / Int8 | label, 0/1 |

An account is identified by (bank, account). `from_id`/`to_id` map back through
`accounts.parquet`. Self-loops (`from_id = to_id`, mostly Reinvestment) are common.

## data/processed/accounts.parquet

| column | type |
|---|---|
| account_id | INTEGER / Int32 |
| bank | VARCHAR |
| account | VARCHAR |

## data/processed/typology.parquet (only transactions that appear in a laundering attempt)

| column | type | notes |
|---|---|---|
| edge_id | BIGINT / Int64 | |
| attempt_id | INTEGER / Int32 | 0-based order of the BEGIN block in Patterns.txt |
| typology | VARCHAR | FAN-OUT, FAN-IN, CYCLE, GATHER-SCATTER, SCATTER-GATHER, BIPARTITE, STACK, RANDOM |
| n_attempts | INTEGER / Int32 | attempts matching this edge (always 1 in HI-Small) |

`patterns.parquet` has the parsed Patterns.txt rows: attempt_id, typology, typology_detail,
row_in_attempt, then the 11 raw fields with the same names and types as `transactions.parquet`.

## data/processed/split.parquet

| column | type | notes |
|---|---|---|
| edge_id | BIGINT / Int64 | |
| day | BIGINT / Int64 | whole days since the earliest timestamp |
| split | VARCHAR | "train", "val", "test" (Multi-GNN rule; details in `split.json`) |

## outputs/scores.parquet (all val + test transactions)

| column | type |
|---|---|
| edge_id | Int64 |
| split | String ("val" or "test") |
| ts | Int64 |
| is_laundering | Int8 |
| score | Float32 (XGBoost probability) |

## outputs/alerts.parquet (test) and outputs/alerts_val.parquet (val)

Transactions of that split with `score >= threshold_recall_90`, where the threshold is set on val
so that 90% of val laundering scores at or above it. Both files have identical columns, in this
order, sorted by score descending:

| column | type | notes |
|---|---|---|
| edge_id | Int64 | transaction id |
| split | String | "test" or "val" |
| ts | Int64 | epoch seconds |
| is_laundering | Int8 | ground-truth label |
| score | Float32 | |
| timestamp | Datetime(us) | |
| from_id | Int32 | |
| to_id | Int32 | |
| from_bank | String | |
| from_account | String | |
| to_bank | String | |
| to_account | String | |
| amount_paid | Float64 | |
| payment_currency | String | |
| amount_received | Float64 | |
| receiving_currency | String | |
| payment_format | String | |
| attempt_id | Int32, null | null if the edge is in no pattern attempt |
| typology | String, null | null for legitimate edges and laundering outside the 8 patterns |
| threshold | Float64 | the 90%-recall threshold used |

## outputs/metrics.json (keys other code may read)

- `threshold_recall_90`, `threshold_recall_95`: val-set score thresholds (float).
- `thresholds`: `best_val_f1`, `val_recall_90`, `val_recall_95`.
- `test_minority_f1`: test metrics at the best-val-F1 threshold.
- `val_at` / `test_at`: for each threshold, alerts / tp / fp / fn / precision / recall / f1.
- `alerts_files`: `test` and `val` entries with path, threshold, rows, true/false positives.

## data/processed/agent_tx.parquet and its private maps (agent view)

Built by `python -m aml_triage.agent.store` (`build_agent_view`). Columns `tx_id, timestamp,
from_bank, from_account, to_bank, to_account, amount_paid, payment_currency, amount_received,
receiving_currency, payment_format`, where the bank and account columns hold **aliases**: bank =
8-digit alias, account = `acct` + 12 hex (docs/agent-harness.md, "Account aliases"). No label,
`edge_id` or numeric id. Private siblings: `agent_tx_map.parquet` (`tx_id, edge_id`) and
`agent_account_map.parquet` (`alias, bank_alias, account_alias, bank, account`, mode 0600).
`agent_entities.parquet` (`account, owner, owner_type`) feeds `entity_owner`. `agent_tx.json`
records the alias scheme and key fingerprint. Amounts shown to agents are rounded to 8 decimals
for Bitcoin and 2 for fiat (`store.round_amount`); rules and CAD conversion use the raw values.

## Past-only rule for agent tools

Graph features use only transactions with `ts` strictly less than the alert's `ts` (same-minute
transactions excluded). Agent tools and the re-ranker see transactions with `timestamp <= alert timestamp` (same minute included; Amendment 2). The baseline features use strictly earlier transactions.
