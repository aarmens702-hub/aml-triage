# Headroom test report

Plan: `docs/analysis-plan.md (frozen 2026-12-13)`. Only the analyses below count for go/kill.

## Verdict

```
VERDICT: KILL (kill_agent_min, kill_reranker)
  [        FIRES] Kill: agent clears < 15% of FPs at <= 2% TP lost :: agent FP cleared 5.0% vs kill below 15%
  [        FIRES] Kill (no added value): re-ranker FP cleared >= agent - 5 points :: re-ranker 25.0% vs agent 5.0% - 5 pts = 0.0%
  [           ok] Flag (leakage, inspect by hand): subset past vs all-data FP cleared differ > 50% relative :: subset FP cleared past-only 0.0% vs all-data 0.0%: relative difference 0.0% (kill above 50%)
  [           ok] Flag: decisions flip on > 15% of the subset across 3 runs :: 7 flipped + 0 with a missing run of 50 = 14.0% (flag above 15%)
```

## Methods (main sample)

100 TPs, 100 FPs; at most 2 TPs cleared. Bootstrap: 2000 resamples, seed 13, within-class, percentile 95% CI.

| Method | FP cleared (95% CI) | TPs cleared | threshold | AUROC (95% CI) | missing |
|---|---|---|---|---|---|
| agent | 5.0% [0.0%, 18.0%] | 1 | 0.2 | 0.477 [0.396, 0.559] | 0 |
| reranker | 25.0% [5.0%, 85.0%] | 2 | 0.1402 | 0.946 [0.910, 0.977] | 0 |

Agent score: p_laundering of the past-only run 0 (mean over runs, with one run); missing or failed runs = escalate (score +inf, never cleared).

Agent binary decision (single operating point, not used by the rules): FP cleared 16.0%, TPs cleared 10 (OVER the 2-TP limit).

## Leakage check (50-alert subset, run 0)

- past: FP cleared 0.0% (0/25), TPs cleared 0 (limit 0), missing runs 0
- all: FP cleared 0.0% (0/25), TPs cleared 0 (limit 0), missing runs 0

## Repeat runs (subset, past-only runs 0-2)

- flipped: 7, missing a run: 0, stable: 43 of 50

## Missing and failed runs

- runs file lines: 350, valid: 350, failed records: 0, duplicates ignored: 0
