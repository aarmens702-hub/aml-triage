---
name: currency-normalise
description: Convert amounts in several currencies (including Bitcoin) to CAD with normalise_amounts before comparing or adding them, and state the rate table used. Use when flows mix currencies or a payment's paid and received currencies differ.
metadata:
  role: transaction_analyst
  tools: normalise_amounts get_transaction
  refs: ref:fintrac-lctr#foreign-currency ref:fintrac-lvctr#exchange-rate
---

# Normalise currencies to CAD

One or two tool calls.

## Steps

1. Collect the tx ids whose amounts you want to compare (up to 50 per call).
2. `normalise_amounts(tx_ids=[...])`. Per transaction it returns the original amounts and
   currencies, `paid_cad_cents`, `received_cad_cents` and `cad_per_unit_paid`, plus `rate_table`
   (`id`, `sha256`, `status`).
3. Add up or compare CAD values only. Never add raw amounts in different currencies.
4. A payment whose `payment_currency` differs from its `receiving_currency` is a conversion. List
   it as a fact in flows (both currencies). It is not a typology by itself.

## How to word it

- State totals as "CAD X (rate table <id>)". The table is illustrative, implied by the synthetic
  data. It is not the Bank of Canada rate that the LCTR threshold test uses
  (ref:fintrac-lctr#foreign-currency), and virtual currency has no Bank of Canada rate at all
  (ref:fintrac-lvctr#exchange-rate). The duty check uses the same table, so its CAD totals are
  illustrative too.
- Copy original amounts exactly from the record. Bitcoin amounts keep 8 decimals.
- Ids you did not fetch with `get_transaction` are not evidence yet. Fetch the ones you cite.
