Laundering typologies (the movement pattern of the funds around the flagged transaction; paraphrased
from the eight AMLworld patterns, Altman et al., NeurIPS 2023 Datasets and Benchmarks)
- fan-out: one account sends funds to many different accounts.
- fan-in: many different accounts send funds to one account.
- cycle: funds move along a chain of accounts and come back to the account they started from.
- gather-scatter: many accounts send to one account (fan-in), which then sends out to many accounts
  (fan-out).
- scatter-gather: one account sends to several intermediary accounts, which all send on to one single
  destination account.
- bipartite: a group of source accounts sends to a group of destination accounts.
- stacked-layering: two or more bipartite layers in a row (group A -> group B -> group C).
- random: funds hop through a chain of accounts without returning to the start.
- none: no laundering pattern is visible in the evidence.
- unsure: something looks unusual, but the pattern is unclear from the evidence.
