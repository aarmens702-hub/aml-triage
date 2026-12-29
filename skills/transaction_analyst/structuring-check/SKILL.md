---
name: structuring-check
description: Look for amounts just under $10,000 CAD that cluster within 24 hours (a possible-structuring lead) with structuring_scan, and line them up with the reporting duty check. Use when triage reasons name amounts or velocity, or deposits sit just under the threshold.
metadata:
  role: transaction_analyst
  tools: structuring_scan get_transaction reporting_obligations normalise_amounts flow_summary case_timeline
  refs: ref:fintrac-24-hour-rule#what-is-aggregated ref:fintrac-24-hour-rule#which-reports-use-it ref:fintrac-lctr#aggregation-24-hour-rule ref:fintrac-str#threshold
---

# Check for structuring near $10,000

About 3 to 5 tool calls. The scan finds leads. Duties come only from `reporting_obligations`, and
deciding that something is suspicious is a person's judgement (ref:fintrac-str#threshold).

## Steps

1. `structuring_scan(account=<alert receiver>, direction="in")`. Defaults: an amount counts when
   its CAD value is 9,000.00 to 9,999.99, a cluster is at least 2 such amounts within 24 hours of
   the cluster's first one. For money coming in it uses the received amount. For cash only, add
   `payment_format="Cash"`.
2. Run it on the sender too: `structuring_scan(account=<alert sender>, direction="out")`.
3. For each cluster read `n_tx`, `total_cad`, `reaches_threshold` and `straddles_fixed_window`.
   A straddle is a cluster that reaches the threshold but spans more than one fixed 24-hour
   window, so no single report covers it.
4. Fetch the cluster's tx ids with `get_transaction(tx_id)` (the largest cluster first).
5. `reporting_obligations(response_format="concise")` gives the duty view. A straddling cluster
   of Cash (or Bitcoin) amounts to the same receiver should also appear there as a
   `window_straddle` item in `needs_human`. A cluster in other formats (Wire, ACH, Cheque, Credit
   Card, Reinvestment) never does: the checker aggregates only cash and virtual currency. Where
   the two disagree, report both; duties come only from reporting_obligations.
6. Mixed currencies: `normalise_amounts(tx_ids=[...])` before adding amounts up.

## How to word it

- Write "N amounts between CAD 9,000 and 9,999.99 within 24 hours, total CAD X", with the tx ids.
- Do not write "structuring" as a finding. It is a lead for the human analyst.
- Splitting amounts to stay under the threshold does not avoid the duty when they fall in one
  window (ref:fintrac-24-hour-rule#which-reports-use-it). Which amounts are added up depends on
  the same conductor, third party or beneficiary (ref:fintrac-24-hour-rule#what-is-aggregated).
  The checker applies this; do not recompute duties yourself.
- The scan counts only in-case transactions and does not report out-of-case activity. Read
  `out_of_case_tx` from `flow_summary(source=<account>, depth=1)` or
  `case_timeline(account=<account>)`; if it is above 0, say the picture may be incomplete.
  reporting_obligations reports cash or Bitcoin across the case boundary as a `scope_incomplete`
  data warning.
