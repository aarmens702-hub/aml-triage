# Headroom test: analysis plan (frozen before any run)

Written 2026-12-13, before any data was downloaded or any agent run. Only the analyses below count for
the go/kill decision. Anything else is labelled exploratory.

## Inputs

- Data: IBM AML HI-Small, temporal split as in Egressy et al. AAAI-24 (exact rule in the repo code).
- Detector: XGBoost + graph features, trained on train, threshold chosen on val for **90% recall**.
- Alerts: test-set transactions above that threshold.

## Sample

- Random seed 13. From test alerts: **100 false positives** and **100 true positives**, sampled uniformly.
- Same 200 alerts for every method below.

## Methods compared

1. **Agent**: one agent, Claude Haiku via `claude -p` (subscription), clean run (empty folder, own
   system prompt, only our MCP tools, no memory). Tools: SQL/graph queries over transactions with
   timestamp ≤ the alert's timestamp (past-only, enforced in the tool, not the prompt). Max 15 turns.
   Output JSON: decision (clear / escalate), confidence of laundering 0–1, typology, evidence ids, rationale.
2. **Cheap re-ranker**: second XGBoost with richer neighbourhood features, trained on **val-set** alerts
   only (never on the 200 test alerts), scoring the same 200.

## Primary metric

- **FP cleared at ≤ 2% TP lost**: sweep each method's score; at the largest threshold where ≤ 2 of the
  100 TPs would be cleared, the share of the 100 FPs cleared.
- Also AUROC (TP vs FP) for each method. 95% bootstrap CIs (2,000 resamples) for both.

## Decision rules

- **Kill** if the agent clears < 15% of FPs at ≤ 2% TP lost.
- **Kill (no added value)** if the re-ranker's FP-cleared is ≥ the agent's minus 5 points.
- **Kill (leakage / tool bug)** if, on a 50-alert subset, past-only results differ from all-data results
  by > 50% relative in FP cleared. The main run is always past-only.
- **Flag (not kill)** if decisions flip on > 15% of a 50-alert subset across 3 repeated runs.
- **Go** if none of the kill rules fire.

## Known limits (state them, don't fix them post hoc)

- 100 TPs makes "≤ 2% lost" a 2-case threshold, so the CI will be wide. This test is a go/no-go
  screen, not a reported result; the full evaluation (500–1,000 alerts) is the result.
- Haiku only. Other models are exploratory.

## Usage check (subscription)

- Record `/usage` before and after the first 10 agent runs; extrapolate to 200 + 50 + 100 runs before
  continuing.

## Amendment 1 (2026-12-13, before any sample was drawn or agent run)

- Sample only from test alerts with timestamp **before 2022-09-11 00:00** (Sep 9–10: 810 true positives,
  29,493 false positives). From Sep 11 the data is a sparse tail that is almost all laundering
  (647 TP vs 84 FP), a simulator artifact. Approved by Aarmen.
- Baseline facts at freeze: XGBoost (own past-only graph features) test minority F1 59.83; 90%-recall
  val threshold 0.0167 → 31,034 test alerts (1,457 TP).

## Amendment 2 (2026-12-13, before the frozen sample was drawn and before any agent run on real data)

Approved by Aarmen.

- **Disclosure:** while testing the code, the analysis agent computed test-label metrics on a throwaway
  sample (seed 999, same pool, not the frozen sample): re-ranker cleared ~45% of FPs at ≤ 2 TPs lost
  (AUROC 0.94); detector score alone ~16% (0.90). No rule below was changed because of these numbers.
- **Re-ranker for the kill rule** includes the detector score (strictest bar), fixed hyperparameters
  (depth 4, lr 0.05, rounds by 5-fold CV on val), trained on all val alerts. A no-score re-ranker is
  reported as exploratory.
- **Past-only rule:** agent tools and re-ranker both see transactions with timestamp ≤ the alert's
  (same minute included), as in the original wording. The XGBoost baseline features stay strictly earlier.
- **Leakage check becomes a flag, not an automatic kill:** on 25 TPs "≤ 2% lost" allows zero misses, so
  one noisy run could fire it. If it fires, inspect the tool logs by hand before deciding.
- **Defaults:** failed or max-turns runs count as escalate (never cleared) and are listed; an alert
  exactly at the threshold is not cleared; agent score = p_laundering of past-mode run 0, binary
  decision reported as a separate operating point; bootstrap resamples within class with the same
  indices for both methods, rules use point estimates; a run with any missing repeat counts as unstable
  for the flip flag; INCOMPLETE if a kill rule or the leakage check cannot be evaluated.
- **Agent setup:** Claude Haiku (claude-haiku-5-5) via `claude -p` with default thinking; never sees the
  detector score; sees an opaque tx_id and `<bank>:<account>` ids (raw edge_id / account ids leak the
  label through row order, found by the harness agent).
