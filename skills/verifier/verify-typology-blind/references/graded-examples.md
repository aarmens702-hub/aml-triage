# Graded examples (typology claims)

Invented examples to calibrate grading. Account letters stand for `<bank>:<account>` ids.

## Supported

- Claim: cycle. Records: A pays B at 10:00, B pays C at 11:30, C pays A at 14:00, all cited.
  Every hop is there, in time order, and the path returns to A.
- Claim: fan-out. Records: A pays 7 different accounts within two days; flow_summary gives
  `shape = fan-out` for A; 6 of the 7 payments are cited.

## Partly supported

- Claim: cycle. Records: A pays B, B pays C, both cited; C pays A appears in flow_summary but is
  not cited. Issue: "the returning hop C to A is not cited; the cited records show a chain".
- Claim: scatter-gather. Records: A pays B1, B2, B3; only B1 and B2 pay D. Issue: "one of three
  intermediaries does not reach D in the cited records".

## Not supported

- Claim: cycle. Records: C pays A at 09:00, before A pays B at 10:00. The return comes first, so
  no time-ordered cycle exists. Issue: "the payment back to A precedes the payment out".
- Claim: fan-in. Records: two senders pay the receiver. Too few senders for a fan-in shape.
- Claim: none. Records: 9 amounts between CAD 9,000 and 9,999.99 within 24 hours to one account.
  Near-threshold clustering is unusual, so "unsure" fits better than "none"; it is still not a
  typology by itself.
