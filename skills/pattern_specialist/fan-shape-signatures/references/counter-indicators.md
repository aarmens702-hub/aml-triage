# Fan shapes: counter-indicators

Things in the records that weaken a fan typology. None of them rules a shape out on its own;
each lowers confidence and belongs in your reasoning.

## fan-out

- The receivers are the same few accounts, paid at a steady rhythm over a long period (payroll or
  supplier runs look like this).
- Most of the CAD goes to one receiver; the "many" receivers get token amounts.
- The payer's outgoing count is high but its in-case receivers are few, and `out_of_case_tx` is
  large: the fan is mostly outside the case, so you see only part of it.

## fan-in

- The senders pay the same amount on a regular schedule (subscriptions, rent).
- The receiver then holds the money; nothing in the ledger moves on. Fan-in alone does not need
  an onward leg, but gather-scatter does.

## gather-scatter

- Outgoing payments from the hub come before the incoming ones (not time-ordered).
- The hub pays back the same accounts that paid it (that is closer to a cycle or to reversals).

## scatter-gather

- The intermediaries pay several different destinations, not one.
- Only one intermediary reaches the destination: that is a chain (random), not a gather.

## All four

- Self-transfers (same account both sides, common for Reinvestment) are not counterparties.
- Analytics ids that are not in the ledger cannot support a typology.
