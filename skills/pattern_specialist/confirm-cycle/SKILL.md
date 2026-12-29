---
name: confirm-cycle
description: Decide from the evidence ledger alone whether funds go round a time-ordered chain of accounts and come back to the start (a cycle), and how confident to be. Use when the analyst's candidate typology is cycle or flow_summary lists cycles.
metadata:
  role: pattern_specialist
  typologies: cycle random
  tools: list_evidence get_evidence flow_summary
  refs: ref:amlworld-typologies#cycle ref:amlworld-typologies#random
---

# Confirm a cycle

About 3 to 5 tool calls. You cannot query new transactions; support comes from ledger records.

## Steps

1. `list_evidence()` to see the ledger records.
2. `flow_summary(source=<the account the cycle should start from>, direction="out", depth=3)`.
   Its `cycles` are code-computed and time-respecting. They tell you where to look.
3. In the ledger, find one record per hop of the cycle. Check:
   - each hop pays the account the next hop starts from;
   - each hop's timestamp is at or after the previous hop's;
   - the last hop pays the account the first hop started from;
   - there are at least 2 hops.
4. Read individual records with `get_evidence(tx_id)` only when the list does not show the
   field you need.

## Deciding

| What the ledger shows | typology | confidence |
| - | - | - |
| Every hop of a returning path, in time order | cycle | 0.7 to 0.9 |
| A returning path with one hop missing from the ledger | cycle | 0.4 to 0.6, say which hop |
| A time-ordered chain that never returns, each hop passing on most of what it received (flow_summary `retained_vs_previous` near 1) soon after | random | by how many hops are in the ledger |
| A plain chain of payments that never returns, with no pass-on and no other signal | none, or unsure if something else is unusual | low |
| The return happens before the money left (out of time order) | not cycle; unsure if nothing else fits | low |

These bands are this team's guide, not a rule from the data set. The typology names are shape
vocabulary for describing the records; they are not ground truth, and most chains of unrelated
payments are not laundering.

- A two-hop A to B to A pair with near-equal amounts can also be a payment and its reversal.
  Keep confidence at the low end unless more hops or repeats support it.
- supporting_tx_ids: the ledger ids of the hops, nothing else.
- Triage reasons, memory items and earlier episodes are context. They are never support.
