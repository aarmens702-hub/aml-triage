# Triage explanations, calibration, similar alerts and drift

Architecture-v3 step 3 (docs/research/component-upgrades.md, section 3, items 1 to 4). Code:
`src/aml_triage/triage_explain.py`, `src/aml_triage/drift.py`, `scripts/precompute_triage.py`.
Tests: `tests/test_triage_explain.py`.

Everything here is **model output** from the val-trained re-ranker (`outputs/reranker/`) and its
label-free, past-only features (`aml_triage.reranker`). None of it is evidence about an alert,
and none of it is derived from a label. Test labels are never read: the precompute loads only
`edge_id, split, ts, timestamp, score, threshold` from `outputs/alerts.parquet`.

## Run

```
nice -n 10 uv run python scripts/precompute_triage.py   # scores + explanations
nice -n 10 uv run python -m aml_triage.drift            # PSI drift report
```

`--scores-only` runs the old four-column path (`triage_server.precompute_triage`).

Run of 2026-12-28 on HI-Small (30,303 test alerts before 2022-09-11, 2 threads, DuckDB cap
1500 MB):

| job | wall time | peak RSS | peak footprint |
|---|---|---|---|
| precompute (scores, SHAP, calibration, reasons, neighbours) | 52.5 s | 1.64 GB | 1.79 GB |
| drift report (5.08M-row SQL pass + alert PSI + volume) | 18.8 s | 0.45 GB | 0.32 GB |

The old four-column precompute took 29.1 s and peaked at 1.86 GB RSS. The extra ~23 s is the
5-fold cross-fit for calibration (~2 s), reasons (~3 s) and the neighbour search (~14 s).

**The existing columns are unchanged.** `alert_id, detector_score, reranker_score,
reranker_percentile` in the new file are bit-identical to the 2026-12-13 file
(`DataFrame.equals` is True, the schema matches, and the max absolute difference is 0.0 on every
column, over 30,303 rows). The re-ranker also still reproduces `outputs/reranker/scores.parquet`
exactly on the 200-alert sample. The test `test_existing_scores_unchanged` checks the same thing
on the fixture against `triage_server.precompute_triage` itself.

## Outputs

`outputs/triage_scores.parquet` keeps its four columns first and adds four:

| column | type | meaning |
|---|---|---|
| `p_laundering` | f64 | isotonic-calibrated probability from the val alerts (below) |
| `shap_base` | f64 | TreeSHAP bias (log-odds); `shap_base + sum(all contributions)` = margin |
| `reasons` | list[struct] | top 5 TreeSHAP contributions, typed (below) |
| `similar_alerts` | list[struct{similar_id: str, similarity: f64}] | 5 nearest earlier alerts |

Other files written next to it:

- `triage_scores.json`: run stats. These are the old keys plus `columns`,
  `n_val_calibration`, `calibration_ece_cv`, `shap_max_abs_error` (2.5e-6 on the real run),
  `similar_pool`.
- `triage_scores_calibration.json`: isotonic knots (`x`, `y`) and the val reliability report.
- `triage_scores_val_oof.parquet`: val out-of-fold `reranker_score` and `p_laundering`. It has
  no ids and no labels and exists only so the drift report can compare score distributions.
- `triage_scores_similar_map.parquet`: `similar_id -> alert_id`, for **server-side resolution
  only**. It must never be sent to an agent, because the alert id is the raw `edge_id`, whose
  row order leaks labels.
- `outputs/reranker/features_triage.parquet`: the test alerts' label-free re-ranker features.
- `data/keys/triage_similar.key`: the HMAC key for opaque ids (32 random bytes, mode 0600,
  created on the first run; `data/` is gitignored).

### Reasons

XGBoost's own TreeSHAP (`Booster.predict(..., pred_contribs=True)`) gives exact contributions
in margin (log-odds) units. Each alert gets its five largest by absolute value, with ties broken
by feature name and zero contributions dropped:

```json
{"rank": 2, "feature": "u_in_usd_3d", "family": "amount", "value": 66610.04, "level": "high",
 "contribution": 0.976655, "direction": "raises",
 "text": "sender money received in last 3 d: $66,610 (high); raises the score",
 "source": "model_output"}
```

- `text` comes from a fixed dictionary (`feature_info`, which covers all 82 model features) and
  a fixed value formatter. No LLM is involved, so the same input always gives the same text.
- `level` is the value's percentile among the val alerts' features, with the label column
  dropped: `high` is at or above the 90th percentile, `low` is at or below the 10th, and
  anything between is `typical`. Flags, codes and the hour get no level.
- `family` is one of `detector, amount, velocity, fan, cycle, currency, format, timing, bank`.
  Across the real run's 151,515 reasons the counts are amount 89,932, detector 24,726, fan
  11,337, velocity 10,306, format 7,195, currency 4,718, timing 3,151 and cycle 150.
- The re-ranker's windows are 1, 3, 7 and 14 days. The detector's 6 h, 24 h and 72 h features
  are not re-ranker inputs, so they never appear as reasons.

### Calibration

The re-ranker was trained on all 56,383 val alerts, so its in-sample val scores are optimistic.
Five-fold cross-fitting retrains the same config with the same 122 rounds and its own
`scale_pos_weight`. This gives out-of-fold val scores, and isotonic regression is fitted on
them (val only). The deployed model's test scores go through that map to give `p_laundering`,
which is monotone in `reranker_score`. Reliability, printed during the run and stored in
`triage_scores_calibration.json`, all on val:

| check | ECE | Brier |
|---|---|---|
| raw out-of-fold score (`scale_pos_weight` ≈ 59 inflates it) | 0.1198 | 0.04365 |
| isotonic, nested 5-fold CV (fit on 4 folds of OOF scores, score the 5th) | 0.0005 | 0.00729 |
| isotonic fitted on the earlier half of val, checked on the later half | 0.0020 | 0.00873 |

With equal-width bins, the nested-CV observed rates track the predictions. For example,
bin 0.9–1.0 holds 412 alerts with a mean prediction of 0.981 and an observed rate of 0.971.
Bin 0.8–0.9 holds 50 with 0.852 against 0.880.

Caveats the integration lead should know:

1. **The test alerts are a different population** (see Drift below). PSI of the re-ranker score
   between val out-of-fold and test is 2.01, and the median raw score is 0.065 on val against
   0.276 on test. A val-fitted map is only as good as its transfer, and it can't be checked
   without test labels, which this brief rules out. The doc in section 3 asks for a recheck on
   a later labelled window. That is the integration lead's call, on a frozen window.
2. **The top of the map is a plateau at 1.0.** The highest val OOF scores were all laundering,
   so 189 test alerts get `p_laundering = 1.0`, and 584 of 30,303 get ≥ 0.5. Suggest showing it
   as "≥ 0.97" or capping it at the top bin's observed rate (0.971) in the tool text. See
   Integration step 1.

### Similar past alerts

The method is k = 5 nearest neighbours by cosine similarity on a standardised feature vector
(`Standardiser`), fitted on the val alerts with the label dropped:

- counts and USD sums go through `sign·log1p`, then a z-score;
- continuous features get a z-score;
- flags are centred 0/1;
- payment-format and currency codes become centred one-hots;
- the hour is encoded as sin and cos;
- NaN is replaced by 0 (the mean);
- each vector is scaled to unit L2 norm.

The pool is the val alerts plus the precomputed test alerts. A query only sees pool alerts with
`ts` **strictly before** its own timestamp, which is the case cutoff, so same-minute alerts and
the alert itself are excluded. Ties are broken by pool order (`ts`, then opaque id). The output
is `{similar_id, similarity}` only, with no labels, no edge ids and no scores. A `similar_id` is
`sa-` followed by 16 hex characters of `HMAC-SHA256(key, edge_id)`. Without the key it reveals
nothing about row order.

## Drift (`outputs/drift_report.json`, `.md`)

PSI is `Σ (a − e)·ln(a/e)` over the reference's decile cut points (DuckDB `quantile_disc`,
unique values), with one extra bin for null and NaN values and each share floored at 1e-4. The
bands are < 0.1 stable, 0.1–0.25 moderate and ≥ 0.25 major. No labels are used.

1. **Detector features** over all 5.08M transactions, computed in DuckDB SQL. Comparisons are
   val vs train, test vs train and test vs val. Test vs train: 40 stable, 8 moderate, 13 major.
   `weekday` (5.6) is drift by construction, because the splits are different days.
   `*_cnt_all` and `pair_cnt_past` grow with elapsed history (1.2–2.8). `payment_format_code`
   is 1.1 against train but 0.003 test vs val.
2. **Re-ranker features and scores on alerts**, test vs val. Sender-side features are major
   (PSI 1.2–2.5). The val alerts are dominated by hub senders: the median sender outgoing count
   over 7 d is 11,373 on val and 2 on test, and the median sender all-time payees is 1,421 on
   val and 1 on test. The PSI is 2.01 for the re-ranker score and 1.94 for `p_laundering`. This
   is a real population difference between the splits' alerts, not a pipeline mismatch: the
   features come from the same function and settings, and the sample scores reproduce exactly.
3. **Alert volume** at the frozen detector threshold. Val runs at 50–67 alerts per 1,000
   transactions and test days 8–9 at 33–43. Days 10–17 run at 565–727 per 1,000, but they hold
   only 11–396 transactions each (the dataset's tail).

## Integration (for the integration lead / agent B; I did not edit these files)

### 1. `src/aml_triage/agent/triage_server.py` (agent B)

**Applied 2026-12-29 (wiring round W2)** as below, with two hardening details: `reasons` keep
only `rank, family, feature, level, direction, text, source, contribution` (the raw feature
`value` is dropped; `source` is forced to `model_output`), and a `similar_id` that is not
`sa-<16 hex>` is dropped, so nothing but an opaque id can leave the server. The result also
carries `kind: "model_output"`. Tests: `tests/test_triage_server.py` (capped p, labelled
reasons, opaque ids, old four-column files unchanged).

Read the new columns only when they are present, so old files and B's existing tests keep
working. Add:

```python
EXPLAIN_COLUMNS = ("p_laundering", "reasons", "similar_alerts")
P_CAP = 0.97  # isotonic top plateau; show ">= 0.97" instead of 1.0

def _explain_fields(scores: Path, alert_id: int) -> dict[str, Any]:
    import polars as pl
    lf = pl.scan_parquet(scores)
    have = [c for c in EXPLAIN_COLUMNS if c in lf.collect_schema().names()]
    if not have:
        return {}
    r = lf.filter(pl.col("alert_id") == int(alert_id)).select(have).collect()
    if r.height == 0:
        return {}
    r = r.row(0, named=True)
    out: dict[str, Any] = {"kind": "model_output"}
    if "p_laundering" in r:
        out["p_laundering"] = round(min(float(r["p_laundering"]), P_CAP), 3)
    if "reasons" in r:
        out["reasons"] = [
            {k: x[k] for k in ("rank", "family", "feature", "level", "direction", "text",
                               "source")} | {"contribution": round(x["contribution"], 3)}
            for x in r["reasons"]
        ]
    if "similar_alerts" in r:
        out["similar_alerts"] = r["similar_alerts"]  # opaque ids + similarity only
    return out
```

In `triage_record`, for found rows, `rec.update(_explain_fields(scores, alert_id))`. Then append
to `explanation`: `f" Calibrated on validation alerts, that is about a {p:.0%} chance
(≥ 97% shown as 97%)."` when `p_laundering` is present. The `reasons` texts go in as a list, not
in the sentence.

Extend `TRIAGE_DESCRIPTION`: "...plus, when available, `p_laundering` (probability calibrated on
validation alerts), `reasons` (the top 5 TreeSHAP feature contributions as plain text, labelled
model_output: leads to check, not evidence) and `similar_alerts` (opaque ids of the 5 most
similar earlier alerts, with similarity)."

Tests: the fixture `scores` parquet in `test_triage_server.py` has no new columns, so the
`set(sc) == {...}` assertion stays valid. Add one case with the new columns that asserts
`alert_id` is absent and that no `similar_id` equals an edge id.

### 2. Checker, verifier and orchestrator (integration lead / agent C)

- Treat `reasons`, `p_laundering` and `similar_alerts` as `model_output`. The assistant checker
  must refuse them as evidence citations, the same way it handles the raw scores.
- The verifier must not receive the triage output (the independence rule in section 3).
- The case lead can plan from `family`: `cycle` means "ask the transaction analyst to trace the cycle", `fan`
  means "map the counterparties", `amount` and `velocity` mean "check flow and amounts in the
  window". The transaction analyst gets the `text` list as a checklist.

### 3. Similar-alert resolution (memory v2 / analyst workspace, agents G and I)

- Resolve `similar_id -> alert_id` only server-side, from
  `outputs/triage_scores_similar_map.parquet`. Then map `alert_id` to a past case id or a
  `tx_id` through `agent_tx_map.parquet`. Never return `alert_id` or `edge_id` to an agent.
- Reaching a similar alert's transactions must still pass the gateway's need-to-know case scope.

### 4. Catalog / Cedar

No new tool is needed. `triage_score` stays read-only and takes no arguments. If the integration lead
exposes a `resolve_similar` tool later, it needs a Cedar permit scoped to the case lead role, and its
output must be case ids, never alert ids.

### 5. README

Under "Reproduce", add `nice -n 10 uv run python -m aml_triage.drift` after
`scripts/precompute_triage.py`, and list the new outputs. Under "Status", change "ML triage" to
mention the reasons, calibration and drift.
