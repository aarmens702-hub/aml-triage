# ELMI (Fu, Preprints.org 202610.1948, Oct 2026): notes

Read in full 2026-12-13 (PDF: docs/elmi.pdf, CC BY 4.0).

## What they did

- **Same data as us**: AMLworld store of 5,078,345 transactions / 515,080 accounts, which is HI-Small.
- 240 cases: 160 laundering (from the pattern file, 6 typologies) + 80 benign. Benign = accounts in no
  pattern that never touch a laundering-labelled transaction, volume-matched. 2:1 laundering prior.
- **No detector in front.** Benign cases are clean random accounts, not detector false positives.
  No fixed-recall metric, no false alarms cleared. No injection or adversarial test.
- Investigator: ReAct agent, 4 read-only tools scoped to the review window (ACCOUNT_SUMMARY,
  LIST_TRANSACTIONS, COUNTERPARTIES, GET_TRANSACTION), max 50 records per call with a truncation flag,
  24 steps. Laundering labels and pattern files removed from the store.
- Evidence ledger + deterministic field checker + independent verifier (no trace, no label).
- GPT-4.1 main; also Claude Sonnet 4, Llama-3.3-70B. 3 runs per case.

## Numbers worth citing

- Verdict accuracy: Direct 0.71, ReAct 0.77, ELMI 0.88 (all-suspicious baseline = 0.67 on their 2:1 mix).
- Typology accuracy: ReAct 0.56, ELMI 0.67. Stacked layering hardest (0.47).
- Cost: ReAct ~48k tokens / 12 tool calls per case; ELMI ~124k / 19.
- Run-to-run SD up to 0.06.
- They flag contamination: dataset public since 2023, backbones may have seen it.

## What it means for us

1. Our delta holds and gets sharper: their negatives are easy (clean accounts). Ours are the detector's
   **false positives**, the hard negatives a bank actually faces. Their 0.88 verdict accuracy says
   nothing about whether an agent can clear real false alarms. That is the audit framing.
2. Borrow and cite their tool design (4 read-only tools, 50-record cap, truncation flag, labels
   removed). Saves design time and makes results comparable. Ours must also be past-only.
3. Their ledger + checker overlaps with our audit log / cited drafts. Cite it; don't claim it.
4. Budget: ~48k tokens per single-agent case is a useful estimate for the subscription usage check.
5. Copy their contamination caveat.
