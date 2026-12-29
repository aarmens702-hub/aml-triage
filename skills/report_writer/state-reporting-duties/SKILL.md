---
name: state-reporting-duties
description: Turn the reporting-duty check you are given into the duties paragraph (cite rule ids, flag items that need a person, list data warnings as limits, and say no duty only when that is what the check found). Use for the last paragraph of every narrative.
metadata:
  role: report_writer
  tools: reference_get
  refs: ref:fintrac-lctr#threshold ref:fintrac-lvctr#threshold ref:fintrac-24-hour-rule#window-definition ref:fintrac-eftr#data-note
---

# State the reporting duties

The duty check comes from a Lean-verified checker that the orchestrator runs. You are given its
result in your task. Copy from it; do not work duties out yourself.

## Decide which case you are in

| The check you were given | Write |
| - | - |
| missing, or `duties_checked` false | "Reporting duties were not checked for this case." Nothing else about duties. |
| duties listed | one sentence per duty, cited `rule:<id>` |
| no duties, but `needs_human` items | "The duty check found N items that need a person's decision" and name their kinds. No sentence saying there is no duty. |
| no duties, no `needs_human` items | "The duty check found no reporting duty." |

Then, in every case where the check ran, list each `data_warnings` item as a limit.

The checks fail a sentence that says there is no duty unless the check ran and found no duty
and nothing for a person, and a sentence that says something is reportable without a
`rule:<id>`.

## One duty sentence

Use the duty's fields: kind (LCTR for cash, LVCTR for Bitcoin), CAD total, its 24-hour window
and its deadline, cited `rule:<id>`. Example shape: "Cash received totalled CAD X in the window
from A to B, which meets the large cash threshold of $10,000 [rule:<id>]." The threshold is
explained in ref:fintrac-lctr#threshold and ref:fintrac-lvctr#threshold, the window in
ref:fintrac-24-hour-rule#window-definition.
Keep the $10,000 threshold out of sentences that cite [tx:ID]: amounts in those sentences are
checked against the cited records.

## Items for a person and limits

- `window_straddle`: amounts that reach $10,000 within 24 hours but fall in more than one fixed
  window. Write it as a possible-structuring item for a person, never as a finding.
- `eftr_international_unknown`: the data has no country field, so electronic funds transfer
  duties were not evaluated (ref:fintrac-eftr#data-note).
- `scope_incomplete`: cash or Bitcoin with an account outside the case was counted but not
  checked in full.

Never write that a report was, will be or should be filed. Filing is a person's action.
