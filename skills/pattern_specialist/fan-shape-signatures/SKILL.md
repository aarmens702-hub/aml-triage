---
name: fan-shape-signatures
description: Tell fan-out, fan-in, gather-scatter and scatter-gather apart from ledger records and the code-computed flow shape. Use when one account sends to or receives from many accounts and you must pick among the four fan typologies.
metadata:
  role: pattern_specialist
  typologies: fan-out fan-in gather-scatter scatter-gather
  tools: list_evidence get_evidence flow_summary case_timeline
  refs: ref:amlworld-typologies#fan-out ref:amlworld-typologies#fan-in ref:amlworld-typologies#gather-scatter ref:amlworld-typologies#scatter-gather
---

# Fan shapes

About 3 to 5 tool calls. Counter-indicators for each shape are in
`skill_get(name="fan-shape-signatures", file="references/counter-indicators.md")`.

## Signatures

| Typology | Shape in the records | flow_summary hint |
| - | - | - |
| fan-out | one account pays many different accounts | `shape = fan-out` on the payer, direction out |
| fan-in | many different accounts pay one account | `shape = fan-in` on the receiver |
| gather-scatter | many pay one account (fan-in), which then pays many (fan-out), outgoing after incoming | `shape = hub` on the middle account, or `fan-in` / `fan-out` when one side is at least 5 and at least 3 times the other; check `n_senders` and `n_receivers` |
| scatter-gather | one account pays several intermediaries, which all pay one destination | depth-2 paths from the source all end at the same account |

The code's rules: `fan-out` needs at least 5 receivers and at least 3 times as many receivers as
senders; `fan-in` is the same with the sides swapped; `hub` needs at least 3 senders and at
least 3 receivers. The rules are checked in that order (fan-out, fan-in, hub) and the first that
fires is the shape.

## Steps

1. `list_evidence()`. Count distinct senders and receivers around the alert's accounts.
2. `flow_summary(source=<central account>, direction="out", depth=2)`, and `direction="in"` for
   the other side.
3. For gather-scatter, check time order: the hub's outgoing payments come after its incoming
   ones. `case_timeline(account=<hub>, bucket="hour")` shows it.
4. Pick the typology whose signature the ledger records show. supporting_tx_ids are ledger ids
   for the legs you counted.

If the ledger holds only a few legs of the fan, say so with a lower confidence, or say unsure.
