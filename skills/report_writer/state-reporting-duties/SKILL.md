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
> on the sentence. The rest of this skill still applies.

The duty check comes from a Lean-verified checker that the orchestrator runs. You are given its
result in your task. Copy from it; do not work duties out yourself.

## Decide which case you are in

| The check you were given | Write |
| - | - |
| missing, or `duties_checked` false | "Reporting duties were not checked for this case." Nothing else about duties. |
| duties listed | one sentence per duty, cited `rule:<id>` |
| no duties, but `needs_human` items | "The duty check found N items that need a person's decision" and name their kinds. No sentence saying there is no duty. |
| no duties, no `needs_human` items | "The duty check found no reporting duty. It covers large cash and large virtual currency transaction reports only; electronic funds transfer reports could not be assessed on this data, and whether there are reasonable grounds to suspect is a person's decision (ref:fintrac-str#threshold)." |

Then, in every case where the check ran, list each `data_warnings` item as a limit.

The checks fail a sentence that says there is no duty unless the check ran and found no duty
and nothing for a person, and a sentence that says something is reportable without a
`rule:<id>`.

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
  Write it as a possible-structuring item for a person, never as a finding.
- `exemption_relied_on` or `directive_high_risk`: name the kind and its tx ids as an item for a
  person; do not explain or decide it.
- `eftr_international_unknown`: the data has no country field, so electronic funds transfer
  duties were not evaluated (ref:fintrac-eftr#data-note).
- `scope_incomplete`: some cash or Bitcoin payments between a case account and an account
  outside the case were not checked and not counted in any total, so a duty resting on them
  would not appear in this check.

Never write that a report was, will be or should be filed. Filing is a person's action.
