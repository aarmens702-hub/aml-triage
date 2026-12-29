---
name: none-or-unsure
description: Decide when the honest answer is none (no laundering pattern in the records) or unsure (something is unusual but the pattern is unclear), and set a calibrated confidence. Use before giving any typology when the ledger is thin or the shapes disagree.
metadata:
  role: pattern_specialist
  typologies: none unsure
  tools: list_evidence flow_summary structuring_scan episode_search
  refs: ref:amlworld-typologies#none-and-unsure
---

# None, unsure, and confidence

## Choose

- **none**: the ledger records show ordinary movement and no shape from the typology list. Say
  what you checked (for example "no fan, hub or cycle in flow_summary, no near-threshold cluster").
- **unsure**: something is unusual (a burst, near-threshold amounts, a new counterparty), but the
  records do not fit one typology, or two typologies fit equally.
- A named typology: its signature is visible in ledger records.

## Steps

1. `list_evidence()`. Count the records. A handful of records cannot carry a multi-account
   typology.
2. `flow_summary()` from the alert sender, and `structuring_scan(account=<alert receiver>)` if
   amounts sit just under $10,000 CAD. A near-threshold cluster is not a typology; mention it.
3. `episode_search(typology=<candidate>)` shows redacted earlier cases of a typology. Use it to
   see what the shape looked like before. Never use it as support.

## Confidence (this team's guide)

| Evidence | confidence |
| - | - |
| Every leg of the shape is in the ledger | 0.7 to 0.9 |
| Most legs are there | 0.5 to 0.7 |
| A few legs, or two shapes fit | below 0.5, or unsure |
| Thin ledger | unsure, 0.1 to 0.3 |

Do not take the typology from triage reasons, the analyst's opinion, memory or episodes. If they
disagree with the records, the records win.
