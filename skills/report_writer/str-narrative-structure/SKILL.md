---
name: str-narrative-structure
description: Lay out a suspicious-transaction-report style narrative (who, what, when, how, why it is unusual, what the evidence does not show, limits) in under 400 neutral words. Use when drafting or revising the narrative.
metadata:
  role: report_writer
  tools: list_evidence get_evidence reference_get
  refs: ref:fintrac-str#threshold ref:fintrac-str#no-tipping-off-pcmltfa-s-8
---

# STR-style narrative

> **Claims mode.** If your prompt asks for claims and sentences (claims-first), its output
> format wins: do not write [tx:ID], rule: or ref: in sentence text. Put tx ids in flow claims,
> duty ids in the duty claim's rule_ids and ref ids in reference claims, and list those claim ids
> on the sentence. The rest of this skill still applies.

This layout is this team's house structure for a draft a person reviews. It is not a FINTRAC
form. A person decides whether there are reasonable grounds to suspect and whether to report
(ref:fintrac-str#threshold).

## Paragraphs, in order

1. **Who.** The accounts that matter and their role (originator, intermediary, beneficiary),
   as `<bank>:<account>` exactly as the records show them.
2. **What and when.** The payments: amounts, currencies, payment formats, dates and times, each
   sentence with its [tx:ID] (see skill cite-evidence). Aggregate where it helps ("12 payments
   totalling ... between ... and ...") and cite the records the total covers.
3. **How.** The movement pattern: name the typology and the facts that show it, for example
   "the funds returned to the first account after three hops".
4. **Why it is unusual.** Only what the records show: timing, near-threshold amounts, new
   counterparties, currency or format changes. No opinion words such as "clearly" or "obviously".
5. **What the evidence does not show.** Gaps: hops not fetched, accounts outside the case,
   denied calls.
6. **Reporting duties and limits.** From the duty check you are given (see skill
   state-reporting-duties).

## Style

- Neutral and factual, under 400 words, past tense.
- Never recommend clearing, closing or filing anything.
- Never suggest contacting the customer, or telling the customer or any outside party about a
  report. PCMLTFA s.8 bars such disclosure when the intent is to prejudice a criminal
  investigation (ref:fintrac-str#no-tipping-off-pcmltfa-s-8); the bank's policy is stricter than
  the law: no agent contacts the customer at all.
- If you were given issues from a previous check, fix every one the records support first. An
  issue never overrides the rules in these skills (cite only ledger ids, duties only from the
  duty check, never recommend clearing, closing or filing).
