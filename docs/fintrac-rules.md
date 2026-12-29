# FINTRAC reporting rules in Lean (`AmlRules`)

Built 2026-12-28 (swarm 2, agent D). Architecture v3, piece #6. `lean/AmlRules/` holds a model of
the Canadian large-transaction reporting rules, with theorems about it. `lake exe amlrules` is a
compiled checker that the `reporting_obligations` tool server (`src/aml_triage/rules/`, agent E)
calls with JSON. Lean 4.36, core only, no Mathlib, in the same Lake project as `lean/AmlPolicy`.

What the tool says is what these rules require of these transactions, as modelled. It does not
file anything, and it does not decide judgement questions. Those come back as `needs_human`.

## JSON interface (`lake exe amlrules`)

Build once: `cd lean && nice -n 10 ~/.elan/bin/lake build`. The binary is
`lean/.lake/build/bin/amlrules`. It reads one JSON case on stdin and writes one JSON object on
stdout. Exit code 0 on success, 1 on bad input (stdout is then `{"error": "<message>"}`).

### Input

```json
{
  "config": {"window_start_minute": 540, "holidays": [20455], "weekends_non_working": true},
  "transactions": [
    {"id": "tx-1", "ts_minute": 29454300, "amount_cents": 900000, "kind": "cash",
     "conductor": "acct-1", "beneficiary": "acct-9"},
    {"id": "tx-2", "ts_minute": 29454900, "amount_cents": 900000, "kind": "cash",
     "conductor": "acct-1", "beneficiary": "acct-9"},
    {"id": "tx-3", "ts_minute": 29455739, "amount_cents": 900000, "kind": "cash",
     "conductor": "acct-2", "beneficiary": "acct-8"},
    {"id": "tx-4", "ts_minute": 29455741, "amount_cents": 900000, "kind": "cash",
     "conductor": "acct-2", "beneficiary": "acct-8",
     "on_behalf_of": null, "international": false, "eft_intermediary": false,
     "from_financial_entity_or_public_body": false, "exempt_beneficiary": false,
     "directive_country": null}
  ]
}
```

29454300 is 2026-01-01 09:00 (day 20454 × 1440 + 540). tx-1 and tx-2 are in the 9:00 window; tx-3
(8:59 on 2026-01-02) and tx-4 (9:01) straddle the next boundary.

| Field | Required | Meaning |
| - | - | - |
| `config.window_start_minute` | no, default 0 | Minute of the day (0–1439, larger values taken mod 1440) at which the entity's fixed 24-hour window starts. 540 = 9:00, so windows run 9:00 to 8:59 the next day. |
| `config.holidays` | no, default `[]` | Non-working days, as day numbers (days since 1970-01-01). |
| `config.weekends_non_working` | no, default `true` | Saturday and Sunday are non-working days. |
| `id` | yes | Transaction id, any string. Echoed back in outputs. |
| `ts_minute` | yes | Minutes since 1970-01-01 00:00 **in the entity's local clock** (the clock its window policy is written in). Day number = `ts_minute // 1440`. Must be ≥ 1440. |
| `amount_cents` | yes | Non-negative integer, **CAD cents after conversion** (Bank of Canada rate for cash, the entity's normal rate for virtual currency). Conversion is done before Lean and is trusted input. |
| `kind` | yes | `"cash"`, `"virtual_currency"`, `"eft"` or `"other"`. `eft` = electronic funds transfer (map IBM `Wire` here). |
| `conductor` | yes | Party id of the person who conducts the transaction (IBM: `from_account`). |
| `beneficiary` | yes | Party id of the beneficiary (IBM: `to_account`). |
| `on_behalf_of` | no, default `null` | Third-party id, if the conductor acts on behalf of someone. |
| `international` | no, default `false` | EFT only: the transfer crosses the border. EFTR needs `true`. |
| `eft_intermediary` | no, default `false` | EFT only: the entity is an intermediary, not the initiator or final receiver (no EFTR). |
| `from_financial_entity_or_public_body` | no, default `false` | Cash or VC received from a financial entity or public body: LCTR/LVCTR exception, never counted. |
| `exempt_beneficiary` | no, default `false` | Beneficiary is a public body, very large corporation or pension fund administrator: the 24-hour rule does not aggregate the amount, but an amount of $10,000 or more on its own is still reported. |
| `directive_country` | no, default `null` | `"IR"`, `"KP"` or `"RU"` when the transaction is from or bound for that country (ministerial directives). |

Unknown fields are ignored. Party ids are compared as exact strings.

### Output

```json
{
  "amlrules_version": "0.1.0",
  "obligations": [
    {
      "id": "LCTR:20455:beneficiary:acct-9",
      "duty": "LCTR",
      "transaction_ids": ["tx-1", "tx-2"],
      "total_cents": 1800000,
      "window": {"index": 20455, "start_minute": 29454300, "end_minute": 29455740},
      "aggregation": ["beneficiary:acct-9", "conductor:acct-1"],
      "single_transaction": false,
      "receipt_day": 20454,
      "receipt_date": "2026-01-01",
      "deadline_day": 20469,
      "deadline_date": "2026-01-16",
      "deadline_rule": "15 calendar days after the day the cash is received",
      "rule_ref": "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lctr-doie/lctr-doie-eng"
    }
  ],
  "needs_human": [
    {
      "kind": "window_straddle",
      "transaction_ids": ["tx-3", "tx-4"],
      "total_cents": 1800000,
      "reason": "same-party transactions of one report type totalling $10,000 or more within 24 hours, split across fixed windows so no single report covers them: possible structuring (an STR is a human judgement)",
      "rule_ref": "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/24hour/1-eng"
    }
  ],
  "theorems": ["AmlRules.window_unique", "AmlRules.window_span", "..."]
}
```

This is the real output for the input above (theorem list cut). Keys within an object come out
in alphabetical order.

**`obligations[]`** (what the modelled rules require; empty list = no duty found):

| Field | Meaning |
| - | - |
| `id` | Stable id `DUTY:window:<first entry of aggregation>` (directive: `IRAN_DIRECTIVE:<txn id>`). Cite it as `rule:<id>`. Same input multiset, same ids. |
| `duty` | `"LCTR"`, `"LVCTR"`, `"EFTR"` or `"IRAN_DIRECTIVE"`. |
| `transaction_ids` | The transactions the report covers, in input order. A certificate: `total_cents` is their sum. |
| `total_cents` | Sum of `amount_cents` of `transaction_ids`. Always ≥ 1,000,000 for LCTR/LVCTR/EFTR; any amount for the directive. |
| `window` | The fixed 24-hour window: `index`, `start_minute` (inclusive), `end_minute` (exclusive, = start + 1440). `null` for the directive. |
| `aggregation` | Sorted list of `basis:party` keys that each produce exactly this transaction set (`conductor`, `on_behalf_of`, `beneficiary`). When several keys give the same set, one report suffices, so they are merged. Overlapping but different sets are separate reporting duties (FINTRAC: all overlapping reports are required). |
| `single_transaction` | `true` when the report covers one transaction. |
| `receipt_day` / `receipt_date` | Day number / ISO date of the **earliest** transaction in the report (conservative: gives the earliest deadline). A window from 9:00 to 8:59 spans two calendar days. |
| `deadline_day` / `deadline_date` | LCTR: receipt day + 15 calendar days. LVCTR and EFTR: the 5th working day after the receipt day, under the config's calendar. Directive: `null`. |
| `deadline_rule` | The deadline in words, with the day type (calendar vs working). |
| `rule_ref` | FINTRAC guidance URL for the duty. |

**`needs_human[]`** (judgement items, never verdicts; the tool does not decide them):

| `kind` | Raised when |
| - | - |
| `window_straddle` | Same-kind, same-party transactions (counted ones) within 24 consecutive hours of the first total $10,000 or more, but fall in more than one fixed window, so no single report covers them all. Possible structuring; an STR needs a human. |
| `directive_high_risk` | A transaction has `directive_country` `IR`, `KP` or `RU`: high-risk under a ministerial directive, enhanced due diligence. For `IR` there is also an `IRAN_DIRECTIVE` reporting duty. |
| `exemption_relied_on` | A cash, VC or EFT transaction was left out of aggregation because of `from_financial_entity_or_public_body` or `exempt_beneficiary`. A human must confirm the exempt status. |

`transaction_ids`, `total_cents`, `reason` and `rule_ref` appear on every `needs_human` item.

**`theorems`**: names of the Lean theorems the build checked (see "Theorem status").

Errors (exit 1): invalid JSON, a missing required field, an unknown `kind` or
`directive_country`, `ts_minute` < 1440, duplicate transaction ids.

Determinism: the set of reporting duties (ids, transaction sets, totals) depends only on the input as a
multiset of transactions (theorem 6). Only the order of `obligations`, `needs_human` and
`transaction_ids` follows input order. Sort on your side before hashing.

Cost: quadratic in the number of transactions. 3,000 random transactions take about 1.7 s on
the M3; per-case inputs are far smaller.

**What E must re-check in Python** (the checker's output is a certificate): every reporting duty's
`transaction_ids` are input ids, their `amount_cents` add up to `total_cents`, and `total_cents`
≥ 1,000,000 unless the duty is `IRAN_DIRECTIVE`.

## Files

| File | What it is |
| - | - |
| `lean/AmlRules/Basic.lean` | Types (`Txn`, `Config`, `Kind`, `Duty`, `Basis`, `Key`), the fixed window (`windowOf`, `windowLo`), `dutyOf`, the exceptions (`counts`), the aggregation keys (`keysOf`). |
| `lean/AmlRules/Rules.lean` | `obligations` (LCTR, LVCTR, EFTR under the 24-hour rule), `Covered`, the sliding-window reading (`SlidingCovered`, for theorem 7), `directiveObligations` (Iran), `needsHuman`. |
| `lean/AmlRules/Deadlines.lean` | Working-day calendar (weekends + holiday list) and `deadlineDay`. |
| `lean/AmlRules/Theorems.lean` | The theorems, and `theoremNames` (the list the executable reports). |
| `lean/AmlRulesMain.lean` | The executable: JSON in, JSON out. Trusted glue, not proved (see below). |
| `lean/lakefile.toml` | Adds `lean_lib AmlRules` and `lean_exe amlrules` to the existing project. Default targets are now `AmlPolicy`, `AmlRules`, `amlrules`. |
| `tests/test_amlrules_lean.py` | Builds, then runs the binary on 12 hand-made cases (boundary, 24-hour aggregation, straddle, overlapping sets, kinds and deadlines, exemptions, Iran, order independence, certificates, bad input). Skips without `lake`. |

Build and test:

```bash
cd aml-triage/lean && nice -n 10 ~/.elan/bin/lake build     # checks every theorem, builds the exe
cd .. && nice -n 10 uv run pytest tests/test_amlrules_lean.py
```

A clean build of `AmlRules` + the exe takes about 10 s plus linking (the binary links Lean's JSON
library and is about 100 MB, in the gitignored `lean/.lake/`).

## Rules modelled

From FINTRAC guidance pages, read 2026-12-28 (quotes in `docs/research/memory-and-lean-policies.md`, B1).

| Rule | In the model | Source |
| - | - | - |
| Large cash transaction report (LCTR) | `kind = cash`: a single amount of $10,000 or more, or 2+ amounts in one 24-hour window that total $10,000 or more under one aggregation type. Deadline: receipt day + 15 calendar days. | [LCTR guidance](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lctr-doie/lctr-doie-eng) |
| Large virtual currency transaction report (LVCTR) | `kind = virtual_currency`, same threshold and aggregation. Deadline: 5th working day after receipt. | [LVCTR guidance](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lvctr/lvctr-eng) |
| Electronic funds transfer report (EFTR) | `kind = eft`, `international = true`, not `eft_intermediary`; same threshold and aggregation. Deadline: 5th working day ("5 business days", same calendar). | [EFTR guidance](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/eft-dt/eft-dt-eng) |
| 24-hour rule | A **fixed** window that the entity defines (`window_start_minute`), 1440 minutes long, partitioning time; not a sliding window. Amounts of any size are aggregated. Three aggregation types: same conductor, same third party (`on_behalf_of`), same beneficiary. Each type and party is its own group, so overlapping groups give separate reports ("all overlapping reports are required"), and keys giving the identical set are merged into one report ("one report suffices"). Kinds never mix. | [24-hour rule](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/24hour/1-eng) |
| Exceptions | Cash or VC received from a financial entity or public body is not counted. An `exempt_beneficiary` amount under $10,000 is not aggregated; one of $10,000 or more is still reported alone. Each relied-on exception is returned as `exemption_relied_on`. | LCTR / LVCTR / 24-hour rule pages |
| Iran ministerial directive | Every transaction with `directive_country = IR` gives an `IRAN_DIRECTIVE` reporting duty, at any amount, of any kind. | [Directives](https://fintrac-canafe.canada.ca/obligations/directives-eng), [2026-07-15 advisory](https://fintrac-canafe.canada.ca/notices-avis/avs/2026-07-15-eng) |
| DPRK and Russia directives | High-risk (enhanced due diligence, records), no "report all" duty: `directive_high_risk` only. | Directives page |

## What is simplified

- **Inputs are trusted.** Currency conversion to CAD cents, the mapping from data to roles
  (conductor, third party, beneficiary), the `international` flag, the exemption flags and the
  directive country all come from Python. Lean checks the rules given these facts, not the facts.
  On IBM HI-Small (no countries, no separate conductor, no international flag) this is "Canadian
  reporting rules applied to synthetic data as a demonstration": `Cash` → cash received by
  `to_account` with conductor `from_account`, `Bitcoin` → VC, `Wire` → EFT, plus synthetic flags.
- **"If you know" (24-hour rule).** The guidance aggregates only where the entity *knows* the
  same person or beneficiary is involved. The model aggregates exactly where the party ids match.
- **Different roles.** The guidance says a person who is conductor in one transaction and third
  party in another is not aggregated unless the beneficiary matches. The model only groups within
  one aggregation type, so cross-role pairs are never grouped by role; they group only through a
  shared beneficiary, which matches.
- **Receipt day for an aggregate** is the day of the earliest transaction in it (gives the
  earliest deadline). The guidance does not say which day starts the clock for a 24-hour
  aggregate; a human should check close calls.
- **Days.** Day boundaries are midnight in the entity's local clock (`ts_minute // 1440`). Working
  days = not Saturday/Sunday (if `weekends_non_working`) and not in `holidays`. Provincial holiday
  calendars are the caller's job. "Business days" (EFTR) and "working days" (LVCTR) are treated
  as the same thing.
- **EFTR.** Only the threshold, direction (initiate / final receive, not intermediary) and 24-hour
  aggregation. EFTR-specific exceptions, the travel rule, and the 5-year record keeping are not
  modelled. The `exempt_beneficiary` 24-hour exception is applied to EFTs as well; the financial
  entity / public body exception only to cash and VC.
- **Iran directive deadline and form.** The advisory says to report all such transactions; the
  brief records no deadline or report form, so `deadline_day` is `null` and the item is also
  flagged `directive_high_risk`.
- **Window boundary in the output.** For window `w`, `start_minute = w·1440 + offset − 1440`.
  Inputs before minute 1440 are rejected so every window has a real start.
- **Not modelled at all:** STR (no threshold, judgement), travel rule, record keeping, the
  proposed Bill C-2 cash ban, attempted transactions, reports that are already filed.

## Theorem status

All 12 theorems in the brief are proved; nothing is pending (there is no `Pending.lean`). No
`sorry`, no `native_decide`. `#print axioms` shows only `propext`, `Quot.sound` and, for the
`omega` window proofs, `Classical.choice` (Lean's standard axioms). Concrete examples are closed
by `decide`; the general ones by induction and core list lemmas.

| # | Brief's theorem | Lean names | Statement as proved |
| - | - | - | - |
| 1 | Window partition | `window_unique`, `window_span`, `window_contains`, `window_lt_day`, `window_succ` | Minute `t` is in window `w` iff `windowOf t = w` (exactly one). For `w ≥ 1` the window is `[windowLo w, windowLo w + 1440)`. Two minutes in one window are < 1440 apart; `t + 1440` is in the next window. Plus a `decide` example that 8:59/9:00 split and 9:00–8:59 next day do not. |
| 2 | Completeness (never misses) | `complete`, `complete'` | For any sublist `S` of the input whose members all share one key (duty, window, aggregation type, party, none excepted) with `total S ≥ $10,000`, some reporting duty with that key contains all of `S`. |
| 3 | Soundness (every report justified) | `obligation_sound`, `obligation_nonempty` | Every reporting duty has total ≥ $10,000, total = the sum of its transactions, and every transaction in it is in the input, has the same duty, is counted, is in its window and has its party under its aggregation type. |
| 4 | $10,000.00 boundary | `single_reportable`, `boundary_exact`, `boundary_below`, `boundary_9999_99` | A counted transaction of exactly 1,000,000 cents (or more) is always reported; one under (999,999) alone gives no reporting duty. `decide` example on concrete cash. |
| 5 | Monotone | `covered_mono`, `coveredBy_mono`, `covered_append` | If `txs` is a sublist of `txs'` (appending, prepending, interleaving), every transaction covered for `txs` is covered for `txs'`, per duty. |
| 6 | Order independent | `covered_perm`, `coveredBy_perm`, `obligations_perm` | For a permutation of the input, coverage per duty is unchanged, and every reporting duty has a counterpart with the same key, same total and a permuted transaction list. |
| 7 | Static vs sliding | `static_le_sliding`, `static_ne_sliding` | Everything the fixed-window rule reports is reported under the sliding reading; the converse fails (witness: the straddle case). |
| 8 | Straddle counterexample | `straddle_no_obligation`, `straddle_two_minutes`, `straddle_sliding_covered`, `straddle_flagged` | Two $9,000 cash deposits, same conductor and beneficiary, at 8:59 and 9:01 (9:00 window start): $18,000 two minutes apart and **no** reporting duty. The sliding reading would report both, and the checker returns them as a `window_straddle` item. |
| 9 | Exemptions | `exempt_small_never_reported`, `all_exempt_small_none`, `exempt_large_still_reported`, `fe_exception` | An exempt-beneficiary amount under $10,000 is never in any report; an input of only such amounts gives none however large the sum; an exempt-beneficiary amount ≥ $10,000 (not from a financial entity) is still reported; cash/VC from a financial entity or public body is never reported. |
| 10 | Disjoint duties | `duty_kind`, `duty_unique`, `lctr_lvctr_disjoint`, `eftr_needs_international`, `other_never_reported` | LCTR members are cash, LVCTR members VC, EFTR members international non-intermediary EFTs. A transaction is covered by at most one duty. Kind `other` never gives a threshold report. |
| 11 | Deadlines | `deadline_after`, `deadline_mono`, `deadline_lctr`, `deadline_working`, `deadline_skips` | The deadline is after the receipt day and monotone in it. LCTR = +15. For LVCTR/EFTR the deadline is a working day (unless the calendar has no working day for 400 days running) and at least 5 days on, and each step passes only over non-working days. `decide` example with a holiday. |
| 12 | Iran directive | `iran_reported`, `iran_any_amount`, `iran_mono`, `iran_sound`, `directive_flagged` | Every Iran-linked input transaction is a directive report at any amount (1 cent included), monotone under adding transactions, and only those; every IR/KP/RU transaction is also flagged for a human. |

The executable reports these names in `theorems`.

### The trusted gap between the theorems and the binary

The theorems are about `obligations`, `directiveObligations`, `needsHuman` and `deadlineDay`, and
the binary calls exactly those functions. What is **not** proved:

- `AmlRulesMain.lean`: JSON parsing, the interning of string ids to numbers, `mergeObligations`
  (drops repeats of a key and merges keys giving an identical set; it never drops a set), the
  ISO date conversion, the `needs_human` de-duplication. The pytest covers them.
- `needs_human` items are only partly specified: `straddle_flagged` and `directive_flagged` prove
  they fire in the cases named; nothing proves the straddle scan finds every near-boundary split.
- Lean's compiler is not verified. "Lean-compiled checker" means the code the theorems are about,
  compiled by a trusted compiler.
- The deadline count is not proved to be *exactly* 5 working days, only that each of the 5 steps
  lands on the next working day and skips only non-working days, which implies it.

## What can't be formalised (returned as `needs_human` or left to people)

- **Reasonable grounds to suspect** (STR): weighs facts, context and indicators together. Window
  straddles are returned as possible indicators, never as a verdict. STR has no threshold, so
  "no reporting duty" from this tool never means "nothing to report".
- **"Knows"** in the 24-hour rule and **reasonable measures** (third-party determination,
  missing travel-rule fields): judgement. The model treats matching ids as knowledge.
- **Exempt status** (public body, very large corporation, pension fund, financial entity):
  a fact about the counterparty, flagged `exemption_relied_on` for confirmation.
- **Enhanced due diligence** under the directives: `directive_high_risk`.
- **As soon as practicable**, the risk-based approach, and the directive's reporting form.

## Integration (for the integration lead)

- E's tool server calls `lean/.lake/build/bin/amlrules` with the JSON above and should return the
  binary's output plus its own input hash and the binary's git SHA (architecture v3, #6).
- A claims-first draft that says "no reporting duty" must fail when `obligations` is non-empty,
  when `needs_human` is non-empty, or when the tool never ran.
- No changes to `core/policy.py`, `policies/*` or `AmlPolicy` from this piece. The catalog entry
  and Cedar permit for `reporting_obligations` belong to E's integration notes.
