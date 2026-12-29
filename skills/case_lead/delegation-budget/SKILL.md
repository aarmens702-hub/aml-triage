---
name: delegation-budget
description: Order and size the delegations (analyst first, then pattern specialist, then report writer, about 3 to 5 in total, at most one follow-up) and decide the recommendation from structured results. Use when planning the investigation and before save_draft.
metadata:
  role: case_lead
  tools: delegate save_draft reporting_obligations list_evidence
---

# Delegation budget

The orchestrator stops delegations after 6. Aim for 3 to 5.

## Order

1. **transaction_analyst** (always, first). You get back accounts and roles, flows with tx ids,
   a candidate typology, cited tx ids and gaps.
2. **Follow-up, at most once.** Only when a gap blocks the typology (for example a hop not
   fetched). Name the exact gap in the task.
3. **pattern_specialist.** Ask it to name the typology from the ledger. You get back the
   typology, a confidence and supporting tx ids.
4. **report_writer.** Ask for the narrative. You get back its typology, cited tx ids, whether
   it passed the checks, and the number and kinds of open issues. The independent verifier runs
   on every draft automatically; you cannot delegate to it.

Specialists' free text is not passed to you. Plan from the structured fields only.

## Before save_draft

- `reporting_obligations(response_format="concise")` if you have not read it: `duties_checked`,
  `open_duties` and `needs_human_count`.
- `list_evidence()` if you need the cited ids.

## Recommendation (both mean a person reviews the case)

| escalate_for_review | low_priority_for_review |
| - | - |
| a named typology (anything but none), or unsure, or open issues, or open duties, or duty items that need a person, or duties not checked | typology none, no open issues, the duty check ran and found no open duty and nothing for a person |

Data warnings (eftr_international_unknown, scope_incomplete) do not decide the recommendation;
they go in the draft as limits.

When in doubt, escalate_for_review. Never suggest clearing or closing the alert.
