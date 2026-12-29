---
name: state-reporting-duties
description: Turn the reporting-duty check you are given into the duties paragraph (cite rule ids, flag items that need a person, list data warnings as limits, and say no duty only when that is what the check found). Use for the last paragraph of every narrative.
metadata:
  role: report_writer
  tools: reference_get
  refs: ref:fintrac-lctr#threshold ref:fintrac-lvctr#threshold ref:fintrac-24-hour-rule#window-definition ref:fintrac-eftr#data-note
---

# State the reporting duties

> **Claims mode.** If your prompt asks for claims and sentences (claims-first), its output
> format wins: do not write [tx:ID], rule: or ref: in sentence text. Put tx ids in flow claims,
> duty ids in the duty claim's rule_ids and ref ids in reference claims, and list those claim ids
> on the sentence (so drop the "rule:<id>" part of `summary_sentence`). The rest of this skill
> still applies.

The duty check comes from a Lean-verified checker that the orchestrator runs. You are given its
result in your task. Copy from it; do not work duties out yourself.

## Alert parties and other case accounts

Every duty and every `needs_human` group has a `relevance`:

- `alert_party`: it concerns the alert's sender or receiver. These are in `duties` and
  `counts.alert_party_duties`, in full. They are the alert's reporting duties.
- `case`: another account in the case. Routine reporting that is not this alert's decision. You
  get only `case_set_summary`: the count and CAD total by duty type, the top 5 by amount and a
  ready `summary_sentence`. Summarise them in one sentence; never list them one by one.

## Decide which case you are in

| The check you were given | Write |
| - | - |
| missing, or `duties_checked` false | "Reporting duties were not checked for this case." Nothing else about duties. |
| a few alert-party duties (up to 3) | one sentence per duty, cited `rule:<id>` |
| many alert-party duties | one summary sentence: the counts as given and at least one `rule:<id>` (see below) |
| case-set duties too | add `case_set_summary.summary_sentence`, copied as given |
| no alert-party duties, but `needs_human` groups | "The duty check found N items that need a person's decision" and name their kinds. No sentence saying there is no duty. |
| no alert-party duties or groups, only case-set ones | "The duty check found no reporting duty for the alert parties." Then the case-set summary sentence. |
| no duties at all, no `needs_human` groups | "The duty check found no reporting duty. It covers large cash and large virtual currency transaction reports only; electronic funds transfer reports could not be assessed on this data, and whether there are reasonable grounds to suspect is a person's decision (ref:fintrac-str#threshold)." |

Then, in every case where the check ran, list each `data_warnings` item as a limit.

The checks fail:

- a sentence that says there is no duty, unless the check found no alert-party duty and nothing
  for a person; when other case accounts have duties, it must say "for the alert parties";
- a sentence that says something is reportable, or states a number of duties, without a
  `rule:<id>`;
- a number of duties or `needs_human` groups that is not one the check gives (the alert parties'
  count, the other case accounts' count, or their sum). Copy counts; never estimate ("about 100").

## Many duties: summarise

Copy the counts from `counts` and `case_set_summary.by_duty`, and cite the alert duty that
matters most (the one whose `transaction_ids` hold the alert, else the largest). Example shape:

- "The duty check found 534 LCTR duties on case accounts; for the alert parties: 11 LCTR
  duties, for example rule:<id>, the deadline it gives is D."
- "The duty check also found 523 LCTR duties on other case accounts, routine reporting that is
  not this alert's decision; the largest is rule:<id>." (the `summary_sentence`)

## One duty sentence

Use the duty's fields as given: `duty` (LCTR for cash, LVCTR for Bitcoin), `total_cad`,
`deadline` and `cite`. You are not given the window bounds; do not state them. Example shapes:

- LCTR: "Cash received in the transactions this duty covers totalled CAD X, which meets the
  $10,000 large cash transaction threshold; the deadline the check gives is D [rule:<id>]."
- LVCTR: "Bitcoin received in the transactions this duty covers totalled CAD X, which meets the
  $10,000 large virtual currency transaction threshold; the deadline the check gives is D
  [rule:<id>]."

The threshold is explained in ref:fintrac-lctr#threshold and ref:fintrac-lvctr#threshold, the
24-hour aggregation in ref:fintrac-24-hour-rule#window-definition.
Keep the $10,000 threshold out of sentences that cite [tx:ID]: amounts in those sentences are
checked against the cited records.

## Items for a person and limits

- `window_straddle`: cash (or Bitcoin) amounts between the same parties that total $10,000 or
  more within 24 hours but fall in more than one fixed window, so no single report covers them.
  Each group is one party (`party`: an account or a sender-receiver pair) with its
  `n_transactions`, `total_cad` and time span (`window.first` to `window.last`). Write it as a
  possible-structuring item for a person, never as a finding: "N window_straddle groups need a
  person's decision, the largest on <account>"; give N as the count you were given.
- `exemption_relied_on` or `directive_high_risk`: name the kind and its tx ids as an item for a
  person; do not explain or decide it.
- `eftr_international_unknown`: the data has no country field, so electronic funds transfer
  duties were not evaluated (ref:fintrac-eftr#data-note).
- `scope_incomplete`: some cash or Bitcoin payments between a case account and an account
  outside the case were not checked and not counted in any total, so a duty resting on them
  would not appear in this check.

Never write that a report was, will be or should be filed. Filing is a person's action.
