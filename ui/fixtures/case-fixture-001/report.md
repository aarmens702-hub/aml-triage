## Summary

**Synthetic fixture case.** Account 0070:81F4B0D30 received four ACH payments of USD 9,650 to 9,750 from four
different accounts within two hours on 2022-09-06 [tx:5121540] [tx:5121541] [tx:5121548]
[tx:5121702]. The day before, each of those four senders had received a payment of a similar
size from one account, 0118:80A11C2F0 [tx:5120100] [tx:5120101] [tx:5120102] [tx:5120103].

## Pattern

The funds left one account, split across four intermediaries, and came back together at 0070:81F4B0D30
within about 30 hours. Every leg was below USD 10,000. This matches a **scatter-gather**
pattern. The intermediaries kept almost all of each payment (USD 50 to 200 less went out than
came in).

## Evidence notes

- The third gathering payment was USD 9,850 [tx:5121548].
- 0070:81F4B0D30 also had small two-way activity with 0099:8104E7A50, an account outside this case. Its history was
  not retrieved (access outside the case account set was denied).
- 0118:80A11C2F0 was funded by a single USD 48,200 wire four days before the split.

## Recommendation

Escalate for review by an analyst. The pattern, the timing and the amounts kept below the
reporting threshold together justify a closer look. This is a draft; a person decides.
