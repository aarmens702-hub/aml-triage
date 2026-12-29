---
name: recheck-duties-and-amounts
description: Recompute duty, total, near-threshold and same-owner claims from code (reporting_obligations, normalise_amounts, structuring_scan, flow_summary, entity_owner) instead of trusting the draft. Use when a draft states a reporting duty, a CAD total, a structuring lead or that two accounts share an owner.
metadata:
  role: verifier
  tools: reporting_obligations normalise_amounts structuring_scan flow_summary entity_owner
  refs: ref:fintrac-lctr#threshold ref:fintrac-24-hour-rule#window-definition
---

# Recheck duties and amounts

> **Claims mode.** If your prompt asks for verdicts (claims-first), its output format wins:
> give one verdict per claim, and record each problem as that claim's verdict (unsupported, with
> record_mismatch, record_missing, not_in_evidence, shape_not_seen or duty_mismatch) instead of
> an issue. The rest of this skill still applies.

Pick only the claims the draft makes. Each recheck is one call.

| Draft claim | Recheck | Issue when |
| - | - | - |
| a duty `rule:<id>` | `reporting_obligations(response_format="concise")` | the id is not in `duties` or `duty_summary.case.top`, or its total, window or tx ids differ |
| "no reporting duty" | same | `duties_checked` is false, or `open_duties` or `needs_human_count` is not 0, or it does not say "for the alert parties" while `case_set_open_duties` is not 0 |
| duties not mentioned | same | `open_duties` or `needs_human_count` is not 0 |
| a number of duties or groups | same | it is not `open_duties`, `case_set_open_duties` or their sum (groups: `needs_human_count`, `case_set_needs_human`) |
| a CAD total or conversion | `normalise_amounts(tx_ids=[...])` | the CAD sum of the cited records differs |
| amounts just under $10,000 | `structuring_scan(account=..., direction="in")`, or `direction="out"` when the draft says the amounts were sent | no such cluster, or a different count or total |
| a flow total between two accounts | `flow_summary(source=..., depth=1)` | the hop's `n_tx` or `cad` differs |
| two accounts share an owner | `entity_owner(account=...)` | they are not in the same `owner_group` |

## Rules

- `reporting_obligations` failing means duties are not checked; a draft that says "no duty" is
  then an issue.
- Duties with `relevance: case` are other case accounts' routine reporting: a draft may
  summarise them by count; listing them is not required.
- `needs_human` items (such as `window_straddle`) are for a person. A draft that calls them a
  duty, or a finding of structuring, is an issue.
- Thresholds and windows come from the checker (ref:fintrac-lctr#threshold,
  ref:fintrac-24-hour-rule#window-definition). Do not recompute them by hand.
- Use tx_id null for issues that are not about one transaction.
