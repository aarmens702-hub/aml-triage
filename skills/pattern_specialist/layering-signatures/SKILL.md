---
name: layering-signatures
description: Tell bipartite, stacked-layering and random chains apart from ledger records (groups of accounts paying groups, layers in a row, or a chain that never returns). Use when money moves between groups of accounts or hops along a chain.
metadata:
  role: pattern_specialist
  typologies: bipartite stacked-layering random cycle
  tools: list_evidence get_evidence flow_summary case_timeline
  refs: ref:amlworld-typologies#bipartite ref:amlworld-typologies#stacked-layering ref:amlworld-typologies#random ref:amlworld-typologies#cycle
---

# Groups and chains

About 3 to 5 tool calls.

## Signatures

| Typology | Shape in the records |
| - | - |
| bipartite | a group of source accounts pays a group of destination accounts; no single hub carries it |
| stacked-layering | two or more bipartite layers in a row: group A pays group B, then group B pays group C |
| random | funds hop through a chain of single accounts, each passing on most of what it received soon after, and never return to the start (a plain chain of unrelated payments is none, or unsure if something else is unusual) |
| cycle (for contrast) | the chain returns to the account it started from |

## Steps

1. `list_evidence()`. Group the accounts by side: who only sends, who only receives, who does
   both.
2. Bipartite: several senders each pay several of the same receivers. Check that no one account
   carries most of the flow; if one does, a fan or hub shape fits better.
3. Stacked-layering: the middle group's accounts both receive from the first group and pay the
   third group, with the paying after the receiving. `case_timeline(bucket="hour")` helps with the
   order.
4. Random: `flow_summary(source=<start>, direction="out", depth=3)` shows single-account paths. If
   a path is listed under `cycles`, it is a cycle, not random.
5. supporting_tx_ids: ledger ids of the legs you used.

## Deciding

- Name stacked-layering only when at least two layers are visible in the ledger.
- A chain of two hops is thin. Give it a low confidence or say unsure.
- The typology names are shape vocabulary for describing the records, not ground truth. A chain
  with no pass-on and no other signal is none.
- Triage reasons, memory items and earlier episodes are context, never support.
