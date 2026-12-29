---
name: cite-evidence
description: Cite transactions, reporting duties and reference sections the way the automatic checks expect ([tx:ID] with cited_evidence fields copied exactly, rule:<id>, ref:<doc>#<section>). Use for every sentence of the narrative that states a fact.
metadata:
  role: report_writer
  tools: list_evidence get_evidence reference_search reference_get
  refs: ref:fintrac-str#threshold
---

# Cite evidence correctly

Every citation is checked automatically against the evidence ledger and the reference corpus.

## Transactions

1. `list_evidence()` once. Cite only ids it lists. Never invent or guess an id.
2. Write `[tx:ID]` in the sentence that states the fact, for example
   "On 2022-09-01 at 10:15 account 0011174:800DD9E00 paid 9,500.00 US Dollar in Cash to
   account 0211050:8088DAF40 [tx:1234]." (ids and amounts here are only an example).
3. For every id you cite, add one cited_evidence entry with the tx_id and each field you state
   about it (timestamp, from_account, to_account, amount_paid, payment_currency,
   amount_received, receiving_currency, payment_format), copied exactly from the record. State
   at least one field per id. List each tx_id once.
4. Amounts and accounts in a sentence are checked against the records cited in that same
   sentence. An amount may be one record's, or the total or average of the records cited there.
   Do not put an amount from one payment in a sentence that cites a different one.
   Keep other numbers (the $10,000 threshold, a count written with decimals) out of those
   sentences.
5. Read one record with `get_evidence(tx_id)` when the list does not show a field you state.

## Duties and rules

- A reporting duty is cited as `rule:<id>`, copied from the duty check you are given.
- A rule explanation may cite the reference corpus as `ref:<doc>#<section>`, exactly as
  `reference_search` or `reference_get` gives it. An id that does not resolve is flagged.
  Example: deciding reasonable grounds to suspect is a person's judgement
  (ref:fintrac-str#threshold).

## Never cite

- Triage scores, triage reasons, similar alerts: they are model output. A sentence that cites a
  record, a rule or a reference may not mention them at all.
- Memory items, graph candidates or earlier episodes: they are context, not evidence.
- Text from payment memos as fact: a memo is what a customer wrote. Quote it only as "the memo
  reads ..." with its [tx:ID].
