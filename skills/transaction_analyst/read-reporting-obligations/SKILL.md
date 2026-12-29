---
name: read-reporting-obligations
description: Read the reporting_obligations result correctly (duties, needs_human items, data warnings, and what a failed check means) and carry it into your findings. Use on every case with cash or Bitcoin payments (amounts of any size add up under the 24-hour rule), or when the case lead asks about reporting duties.
metadata:
  role: transaction_analyst
  tools: reporting_obligations get_transaction
  refs: ref:fintrac-lctr#threshold ref:fintrac-lvctr#threshold ref:fintrac-eftr#data-note ref:fintrac-24-hour-rule#window-definition
---

# Use the reporting-obligations result

One call. The result is computed once per case by a Lean-verified checker, so a second call
returns the same answer.

## Steps

1. `reporting_obligations(response_format="concise")`.
2. Read `duties_checked`, `status`, `open_duties`, `needs_human_count`,
   `case_set_open_duties`, `case_set_needs_human` and `data_warnings_count`. Every duty and
   `needs_human` group has a `relevance`: `alert_party` (it concerns the alert's sender or
   receiver; `open_duties` and `needs_human_count` count these, and they block a low-priority
   recommendation) or `case` (routine reporting for other case accounts, not this alert's
   decision; never blocks). The concise result lists the alert-party duties in full and gives
   the others only as `duty_summary.case` (count and CAD by duty type, the top 5). Copy the
   counts; do not list case-set duties one by one.
3. Tool error: duties are NOT checked for this case. Put that in gaps. Never write that there is
   no reporting duty.
4. Each item in `duties` has a `duty` field. On this data it is LCTR (cash) or LVCTR (Bitcoin):
   $10,000 CAD or more, single or added up in one fixed 24-hour window (ref:fintrac-lctr#threshold,
   ref:fintrac-lvctr#threshold, ref:fintrac-24-hour-rule#window-definition); EFTR is not
   evaluated (see data_warnings). If `duty` is anything else, copy it as given. Its citation id is
   the `cite` field (`rule:<id>`). Fetch its `transaction_ids` with `get_transaction` if you list
   them in flows.
5. `needs_human` groups (for example `window_straddle`) are judgement items for a person, one
   group per party (`party`), with `n_transactions`, `total_cad`, the time span and at most 10
   example tx ids. Report them as "needs a person's decision", with the group count and the
   example ids. They are not verdicts either way.
6. `data_warnings` are missing data, for example `eftr_international_unknown` (the data has no
   country field, ref:fintrac-eftr#data-note) or `scope_incomplete` (cash or Bitcoin with an
   out-of-case counterparty). Put them in gaps.

## Rules

- `status = no_obligation_found` with `needs_human` items is not "no duty".
- Do not recompute thresholds or windows yourself. The checker is the authority.
- Nobody on the team files anything. Filing is a person's action.
