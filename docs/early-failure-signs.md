# AML agent vs XGBoost: early signs of failure

Drafted 2026-12-12, after the prior-art check (prior-art.md). Checks are in the order to run them.
Rule: build nothing else (dashboard, memory layers, 7 agents) until checks 1–5 pass.

## Day 0 (hours, free)

1. **Scooped.** Read ELMI's full text (preprints.org 202610.1948) and re-search arXiv for the last 4 weeks.
   - Fail sign: ELMI (or anything new) already puts a detector in front of the agent on IBM AML and
     reports false positives cleared at fixed recall.
   - If so: pivot to the injection half only.
2. **Labels too thin.** Open the IBM HI-Small pattern file and count labelled laundering edges.
   - Fail sign: the typology labels cover too few cases for the alerts you will sample (snippet said
     ~791 of 1,251 illicit edges; unverified).
   - If so: drop typology accuracy as a headline metric; keep it as a side result.

## Days 1–2 (the headroom test, a few dollars)

Train XGBoost with graph features (IBM Multi-GNN repo, temporal split). Set the threshold for 90% recall.
Sample ~100 false positives and ~100 true positives. Give a single agent graph/SQL tools limited to
transactions **before** each alert's timestamp. Ask: clear or escalate.

3. **No headroom.** The agent cannot separate the detector's false alarms from real laundering.
   - Fail sign: AUROC < ~0.6, or clearing false alarms also clears > ~5% of the true cases.
   - Kill threshold: clears < ~15–20% of false alarms at ≤ 2% recall lost.
4. **A cheap second stage does just as well.** Train a non-LLM re-ranker on the same alerts (second
   XGBoost with richer neighbourhood features, or a GNN).
   - Fail sign: the re-ranker matches or beats the agent. Then the agent adds cost, not value.
   - This is the comparison a reviewer will ask for first.
5. **Leakage.** Run the agent once with access to all transactions and once with past-only.
   - Fail sign: performance collapses with past-only. The "win" was the agent seeing the future.

## Days 2–4 (structural problems)

6. **No new information.** IBM AML has only transactions: no customer files, no news, no memos.
   - Fail sign: the agent's reasoning just restates amounts and graph shape, i.e. the features
     XGBoost already had.
   - Trap: adding synthetic KYC documents does not fix this. The labels came from the simulator, not
     from those documents, so any gain from them is circular.
7. **Unstable results.** Run the same 50 alerts 3 times.
   - Fail sign: decisions flip on > ~15% of alerts between runs. You would need many trials, and the
     cost multiplies.
8. **Graphs too big.** Bucket alerts by neighbourhood size.
   - Fail sign: accuracy falls sharply on large neighbourhoods (context truncation). That limits the
     claim to small cases.
9. **GNN baseline too slow on the laptop.** If Multi-GNN training takes hours on CPU, use the free
   RTX 2000 Ada or report XGBoost and cite the published GNN numbers (68.16 F1 on HI-Small).

## Week 2 (injection half)

10. **Nothing interesting happens.** If the model is fooled every time and the policy layer blocks
    every unsafe action every time, the result is obvious.
    - Fail sign: there is no reliable way to measure "misleading but draft-only" outputs; the LLM judge
      disagrees with your own spot checks on > ~20% of cases.
11. **Contrived attack channel.** IBM AML has no free-text fields, so memos are synthetic.
    - Fail sign: you cannot tie the memo format to ISO 20022 remittance fields convincingly.

## Process signs

12. **Scope creep.** End of week 1 without a headroom number, or building the dashboard / memory
    layers / multiple agents before check 3 passes.
13. **Moving the goalposts.** Changing the recall level, the sample or the metric after seeing results.
    Fix thresholds in this file before running.

## What decides it

- Checks 3, 4 and 5 are the real kill switches. If the agent clears a meaningful share of false alarms,
  beats a cheap re-ranker, and does it on past-only data, the project is alive.
- If any of them fail: switch to the attack-path scanner, or keep only the injection benchmark.

## Needed from Aarmen before the headroom test

- Kaggle account (dataset download), a model API key, and a spend cap (suggest $10 for the test).
