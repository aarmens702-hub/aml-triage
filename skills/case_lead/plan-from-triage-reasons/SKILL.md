---
name: plan-from-triage-reasons
description: Turn triage reason families (cycle, fan, amount, velocity, currency, format, timing, bank, detector) into concrete analyst tasks without treating them as evidence. Use right after reading triage_score, before the first delegation.
metadata:
  role: case_lead
  tools: triage_score delegate skill_list
---

# Plan from triage reasons

Triage reasons, the calibrated probability and similar alerts are model output. They tell you
where to look. They never show that anything happened, and they never go into the draft as facts.

## Steps

1. `triage_score()`. Read the `family` of each reason, and its `text`.
2. Map each family to a task for the transaction analyst:

| family | Task to give | Analyst skill to name |
| - | - | - |
| cycle | trace whether funds from the sender return to it within 3 hops; fetch each hop | trace-cycle |
| fan | map the sender's (or receiver's) counterparties and fetch the largest payments | trace-fan-out |
| amount, velocity | check flows and amounts in the alert window; look for amounts just under $10,000 | structuring-check |
| currency, format | convert the flows to CAD and note currency or format changes; if Cash or Bitcoin appears, read the reporting-duty check | currency-normalise, read-reporting-obligations |
| timing, bank, detector | review the sender's and receiver's history and counterparties | none needed |

3. Add the reason `text` lines to the analyst task as a checklist to confirm or rule out, not
   as findings.
4. If `skill_list()` shows `playbook:<id>` entries whose description matches the case, name the
   playbook id in the task.

## Write the task

- Short and concrete: "Trace whether funds from <sender> return to it within 3 hops, fetch one
  payment per hop with get_transaction, and use skill trace-cycle."
- Do not write "the model thinks this is a cycle". Write what to check.
- Never ask anyone to clear, close or file the alert, or to contact the customer.
