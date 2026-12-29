---
name: verify-typology-blind
description: Decide the movement pattern yourself from re-queried records before comparing it with any typology claim, and grade each claim as supported, partly supported or not supported. Use for every draft you verify.
metadata:
  role: verifier
  typologies: fan-out fan-in cycle gather-scatter scatter-gather stacked-layering bipartite random none unsure
  tools: get_transaction flow_summary list_evidence
  refs: ref:amlworld-typologies#cycle ref:amlworld-typologies#fan-out ref:amlworld-typologies#none-and-unsure
---

# Verify a typology claim blind

> **Claims mode.** If your prompt asks for verdicts (claims-first), its output format wins:
> give one verdict per claim, and record each problem as that claim's verdict (unsupported, with
> record_mismatch, record_missing, not_in_evidence, shape_not_seen or duty_mismatch) instead of
> an issue. The rest of this skill still applies.

You re-check without anyone's reasoning. Form your own view first, then compare. Graded examples
are in `skill_get(name="verify-typology-blind", file="references/graded-examples.md")`.

## Steps

1. Re-query the cited records with `get_transaction(tx_id)` (or read many at once with
   `list_evidence()`; ledger records are the same records).
2. `flow_summary(source=<alert sender>, direction="out", depth=3)` for the code-computed shape
   (fan, hub, cycles), from the records, not from the draft. For a fan-in or gather-scatter
   claim, also `flow_summary(source=<alert receiver>, direction="in", depth=2)`.
3. Write down your typology from what you checked, using the typology definitions. Only then
   look at the typology the draft states, if you were given it. If you were not given a
   typology claim, skip steps 4 and 5: your own typology is the answer.
4. Grade the claim:
   - **supported**: the cited records show the signature (for a cycle, every hop and the return,
     in time order);
   - **partly supported**: the shape is plausible but a leg is missing or uncited;
   - **not supported**: the records show a different shape, or none.
5. partly or not supported: add an issue with tx_id null that says what the records show
   instead, for example "the cited records show a chain that does not return to the first
   account, not a cycle".
   The typology names are shape vocabulary, not ground truth: a plain chain of payments with no
   pass-on and no other signal is none, or unsure if something else is unusual.

## Rules

- typology in your answer is your own decision, even when it disagrees with the draft.
- Never use triage scores, triage reasons or episodes; you are not given them. Bank knowledge
  from memory may help with a definition; it is never support.
- checked_tx_ids: only ids you actually re-queried or read.
