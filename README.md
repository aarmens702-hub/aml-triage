# aml-triage

Phase 0–1 of "AML investigation agent vs XGBoost": an XGBoost detector with past-only graph
features on the IBM synthetic AML dataset (HI-Small). Its alerts at 90% recall become the input
for the agent headroom test (Phase 2). Plan: `../projects/aml-agent-vs-xgboost.md`.

## Setup

```bash
cd aml-triage
~/.local/bin/uv sync          # Python 3.12, deps from uv.lock into .venv
.venv/bin/pytest -q           # 16 tests on a tiny synthetic fixture, ~2 s
.venv/bin/ruff check .
```

## Download (HI-Small only, ~0.48 GB)

Kaggle dataset `ealtman2019/ibm-transactions-for-anti-money-laundering-aml` (version 8,
2025-07-08). The script fetches only `HI-Small_Trans.csv` (475,664,283 bytes) and
`HI-Small_Patterns.txt` (323,844 bytes). It never fetches the full 41.6 GB dataset or the Medium
or Large files.

```bash
scripts/download.sh            # -> data/raw/
```

Kaggle CLI 2.2.5 lists this dataset's files without logging in, and its code allows
`datasets download` without login too. If the download still asks for credentials:

1. Sign in at kaggle.com and open **Settings → API**.
2. Use the button that creates a legacy API key. It downloads `kaggle.json`
   (`{"username": ..., "key": ...}`). Then run:
   ```bash
   mkdir -p ~/.kaggle && mv ~/Downloads/kaggle.json ~/.kaggle/ && chmod 600 ~/.kaggle/kaggle.json
   ```
   Or click **Generate New Token** and save the token string to `~/.kaggle/access_token`
   (or `export KAGGLE_API_TOKEN=...`).
3. Run `scripts/download.sh` again.

## Run

```bash
scripts/run_all.sh             # the three steps below, niced, one at a time
uv run python scripts/prepare_data.py    # CSV -> Parquet, typology join, temporal split
uv run python scripts/build_features.py  # past-only graph features
uv run python scripts/train_baseline.py  # XGBoost -> outputs/
```

Outputs:
- `data/processed/transactions.parquet`: clean columns, `edge_id` = raw row index (as Multi-GNN
  EdgeID), numeric `from_id`/`to_id` in Multi-GNN first-appearance order, parsed timestamps.
- `data/processed/typology.parquet` and `typology_report.json`: attempt and typology per
  laundering edge. `prepare_data.py` prints how many laundering transactions have a typology.
- `data/processed/split.parquet` and `split.json`: train/val/test per edge.
- `outputs/metrics.json`: test minority F1 (threshold tuned on val), PR-AUC, and
  thresholds (`threshold_recall_90`, `threshold_recall_95`) and test metrics at 90% and 95%
  val recall.
- `outputs/alerts.parquet` (test) and `outputs/alerts_val.parquet` (val): edges flagged at the
  90%-recall threshold, with score, label, typology and transaction details. Test alerts feed
  the headroom test, and val alerts train the cheap re-ranker. Column types are in
  `docs/data-schema.md`.
- `outputs/scores.parquet`: val and test scores.

## Method notes

- **Split.** This is the rule from IBM/Multi-GNN `data_loading.py`
  (https://github.com/IBM/Multi-GNN/blob/main/data_loading.py). Transactions are bucketed into
  whole days counted from the earliest timestamp. The code picks the day cuts (i, j) that
  minimise the largest relative error from a 60/20/20 transaction share. Train is days [0, i),
  val is [i, j) and test is [j, end). See `src/aml_triage/split.py`. The test checks it against a
  line-for-line port of their loop.
- **Features.** IBM Snap ML's Graph Feature Preprocessor (used for the published 63.23 XGBoost
  baseline) has no macOS arm64 wheel. `src/aml_triage/features.py` builds our own features with
  DuckDB, using only transactions strictly earlier than each edge. Features cover sender and
  receiver in/out counts, USD sums and distinct counterparties (fan-in/out) over 6/24/72 h. They
  also include all-past degrees, time since last activity, past pair count, reverse edges
  (2-cycles), same-amount repeats and time-ordered 3-cycles. A test checks that nothing changes
  when future data is deleted.
- **Machine.** DuckDB is capped at 2 GB (`AML_DUCKDB_MEMORY`) and 2 threads, and spills to disk.
  On a 5M-row synthetic graph with heavy hubs, the feature build took 108 s at 1.9 GB peak RSS.
  XGBoost training took 2.0 GB peak.
- **Data caveat.** The Kaggle page says HI-Small runs Sep 1–10, 2022, but a few transactions fall
  after Sep 10 and all of those are laundering. The Multi-GNN split puts those days in test, and
  this repo keeps that rule for comparability.

## Status (2026-12-13)

First run on real HI-Small (untuned, `scripts/run_all.sh`, ~4 min total on the M3):
- 5,078,345 transactions, 5,177 laundering, 515,088 accounts. These match the Kaggle stats.
- Typology labels: 3,209 / 5,177 laundering transactions (62%) are in one of 370 attempts. All
  3,209 pattern rows match exactly one transaction. 1,968 laundering transactions have no pattern.
- Split (Multi-GNN rule): train = days 0–5, 3,248,921 tx (64.0%), 2,530 laundering. Val = days
  6–7, 965,524 tx (19.0%), 1,036 laundering. Test = days 8–17, 863,900 tx (17.0%), 1,611
  laundering, of which 655 fall in the sparse post-Sep-10 tail.
- XGBoost: test minority F1 **59.83**. The published GFP + XGBoost score is 63.23. Test PR-AUC
  0.613, ROC-AUC 0.981.
- At the 90%-recall val threshold (0.0167), test has 31,034 alerts: 1,457 true and 29,577 false
  (precision 4.7%, recall 90.4%). Val alerts: 56,383 (933 true). At 95% (0.0045), test has
  51,741 alerts and 92.6% recall.

Next: freeze the Phase 2 analysis plan, then run the headroom test on `outputs/alerts.parquet`.
