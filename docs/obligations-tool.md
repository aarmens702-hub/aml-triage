# `reporting_obligations`: FINTRAC duties tool

Status: built 2026-12-28 (swarm 2, agent E). Architecture v3 piece #6, step 5. The rules
themselves are agent D's Lean `AmlRules` checker (`docs/fintrac-rules.md`); this doc covers the
Python side around it: field mapping, currency conversion, the MCP server, the tests, and the
integration steps the lead applies.

**Read this first.** These are Canadian reporting rules applied to *synthetic* data (IBM AML
HI-Small) as a demonstration. The exchange rates are **illustrative**, implied by the synthetic
data, not Bank of Canada rates. The tool states what the modelled rules require. It files
nothing, and filing stays a human action under `draft-only`.

## Files

| File | What it is |
| - | - |
| `src/aml_triage/rules/mapping.py` | Agent-view record → AmlRules transaction. CAD conversion (`RateTable`) and the holiday calendar (`Calendar`) |
| `src/aml_triage/rules/rates_cad.json` | Pinned CAD rate table (illustrative, synthetic-data-implied) |
| `src/aml_triage/rules/calendar_ca.json` | Pinned holiday calendar for the working-day deadlines (illustrative) |
| `src/aml_triage/rules/checker.py` | Builds the checker's JSON input, runs the binary, re-checks certificates |
| `src/aml_triage/rules/obligations.py` | Past-only, case-scoped loader and the tool's result for one case |
| `src/aml_triage/agent/obligations_server.py` | MCP stdio server (`ContractServer`) with the one tool |
| `tests/test_obligations.py` | Mapping, conversion, scope, past-only, interface round trip, failures, MCP |
| `tests/test_obligations_reference.py` | Pure-Python reference implementation (**tests only**) plus its self-tests |
| `tests/test_obligations_differential.py` | Lean vs reference on randomized cases. Skips if Lean isn't built |

## Field mapping

The mapping is part of the trusted base. The Lean theorems don't cover it, so it is tested, not
proved.

| AmlRules field | From the agent view (`agent_tx.parquet`) | Note |
| - | - | - |
| `id` | `tx_id` (as a string) | Opaque id, never `edge_id` |
| `ts_minute` | `timestamp` → minutes since 1970-01-01 | The data has no time zone. It is treated as the entity's local clock |
| `kind` | `payment_format`: `Cash` → `cash`, `Bitcoin` → `virtual_currency`, `Wire` → `eft`, **everything else → `other`** | `international` stays `false`, so the checker never returns an EFTR on HI-Small (see EFTR below). `ACH` stays `other` |
| `amount_cents` | `amount_received` in `receiving_currency`, converted to CAD cents | The entity *receives* the funds. Cash and Bitcoin rows in HI-Small always have equal payment and receiving currencies |
| `conductor` | `from_account` (`"<bank>:<account>"`) | The sending account conducts the transaction |
| `beneficiary` | `to_account` | |
| `on_behalf_of` | always `null` | The data has no third parties |
| `international` | always `false` | **Unavailable**: HI-Small has no countries |
| `directive_country` | always `null` | **Unavailable**: no countries |
| `exempt_beneficiary`, `from_financial_entity_or_public_body`, `eft_intermediary` | always `false` | No such data |

Assumptions to state wherever results are shown:

- The 24-hour rule's "if you know" (same conductor / beneficiary) becomes "the data links them
  by account". HI-Small has no person separate from the account holder.
- The reporting entity is the institution holding `to_account`, and every transaction counts as
  received by it.
- **EFTR is not evaluated.** Without countries the international condition is unknown. `Wire`
  maps to `eft` (as in D's interface) with `international` left at `false`, so the checker can't
  return an EFTR. That alone would read as a silent "no EFTR", so the tool also emits a
  `data_warnings` item (before 2026-12-29: a `needs_human` item) `eftr_international_unknown`
  with reason `data_unavailable`. It lists every
  in-case `Wire` and `ACH` transfer (largest CAD amount first, at most 50 ids, with a count). ACH
  is domestic clearing in practice and stays `other`, but it is still an EFT, so it is listed too.
  Once an overlay supplies a real or synthetic `international` flag, set it in `map_record`.
- **The Iran directive is not evaluated** (no countries). It is listed under `not_evaluated`,
  not `needs_human`, because it applies to every transaction in the dataset, not to this case. As
  a `needs_human` item it would block `recommend_low_priority` on every case. **Decision for the
  lead**: move it to `needs_human` if you prefer that.
- **STR** is always `not_evaluated` with reason `judgement`.

## Currency conversion

`rates_cad.json` (id `hi-small-implied-2022-09`) pins `units_per_usd` for all 15 HI-Small
currencies. HI-Small makes every cross-currency transfer at one fixed rate per currency. Each
value is `sum(amount_received) / sum(amount_paid)` over US Dollar → X transfers above 100,000
(all of them for Bitcoin), measured on `data/processed/agent_tx.parquet` on 2026-12-28. The
values are about mid-2020 market levels, e.g. USD/CAD 1.3193 and 1 BTC ≈ USD 11,882.

- CAD = amount ÷ `units_per_usd[currency]` × `units_per_usd["Canadian Dollar"]`. The arithmetic
  is decimal (no binary floats). A float is read through `repr`, which is its CSV text. The result
  is rounded to whole cents with ROUND_HALF_UP.
- The tool reads **raw** amounts from the past-only view. (Agent-facing records now keep 8
  decimals for Bitcoin and 2 for fiat; before 2026-12-29 they rounded everything to 2, which
  showed about 24k small Bitcoin amounts as 0.00.)
- The output carries the table id and SHA-256, so a verifier's `flow`/`duty` claim checks can
  use the same table. The `normalise_amounts` tool planned in component-upgrades.md §6 should
  load this file too, so all of them share one table.
- **FINTRAC wants the Bank of Canada rate for cash and the entity's normal rate for virtual
  currency. These rates are neither.** They are illustrative, for synthetic data only.

Deadlines use `calendar_ca.json` (id `ca-federal-2022-2023`): weekends plus observed federal
holidays for 2022–23, including Labour Day 2022-09-05 and 2022-09-19. These are illustrative,
provincial holidays are not modelled, and "working" and "business" days are treated as the same.

## The tool

Start one server per case:

```
python -m aml_triage.agent.obligations_server --case-dir outputs/cases/<case_id> \
    [--checker lean/.lake/build/bin/amlrules] [--window-start-minute 0] \
    [--log outputs/cases/<case_id>/ledger/obligations.jsonl]
```

The accounts, cutoff and agent view come from `case.json` (`--tx` overrides the view). The
checker path is `--checker`, then `$AML_RULES_CHECKER`, then `lean/.lake/build/bin/amlrules`.
`--window-start-minute` is the entity's window policy (0 = midnight windows). It changes answers
and is recorded in the output.

`reporting_obligations(response_format="detailed"|"concise")` takes no case, account or id
argument, so an agent can't point it at another case.

- **Past-only.** It reads through `TxStore` at the case cutoff (`timestamp <= alert time`), the
  same view as the transaction tools. `build_server` refuses a store with no cutoff or a
  different one.
- **Case-scoped.** A transaction is checked only when both accounts are in the case, which is the
  gateway's `filter_payload` rule. Cash/Bitcoin transactions with exactly one in-case side are
  counted, never listed, and raise a `scope_incomplete` `data_warnings` item. A duty on an
  in-case account could rest on them.
- **The rules run in Lean.** Python maps, converts, calls the binary over JSON stdin/stdout and
  then **re-checks the certificates**: each obligation's `total_cents` is the sum of its
  transactions, every id was in the input, the window is 1,440 minutes at the policy offset and
  holds every transaction, the total is at or above $10,000 and the duty matches the kind. Output
  that fails these checks is rejected. A missing "no" can't be certificate-checked, so completeness
  rests on D's theorem 2.
- **Failure is never "no duty".** If the binary is missing, times out or returns bad output, the
  tool returns `internal_error` with "Reporting duties are NOT checked for this case; do not
  state that there is no reporting duty", and the ledger line has `duties_checked: false`.
- **Idempotent.** The result is computed once per server and cached. Case, cutoff, data and
  checker are fixed.
- **Size cap.** The checker is quadratic (D: about 1.7 s for 3,000 transactions). Rows of kind
  `other` with no directive country can't produce an obligation or a `needs_human` item (Lean
  `other_never_reported`), so they are not sent. `scope.sent_to_checker` reports how many were.
  More than `--max-transactions` (default 5,000) rows refuses with `too_large` and "duties NOT
  checked". It never truncates. Real HI-Small cases send about 100–150 rows: the three cases in
  `outputs/cases/` took about 1 s end to end, with the checker at 40–190 ms.

Result (detailed). Text and `structuredContent` are the same JSON (tool contract):

| Key | Meaning |
| - | - |
| `status` | `obligations_found` or `no_obligation_found`. The second is **not** "no duty" when `needs_human` is non-empty |
| `duties_checked`, `open_duties`, `needs_human_count` | The case facts for Cedar context (see Integration) |
| `data_warnings_count` | Number of `data_warnings` (never blocks) |
| `duties[]` | `id`, `cite` (`rule:<id>`), `duty` (LCTR/LVCTR), `transaction_ids`, `total_cents`, `total_cad`, `single_transaction`, `aggregation` (`basis:party` keys), `window` (`start`, `end_exclusive`, minutes), `receipt_date`, `deadline`, `deadline_rule`, `rule_refs` (FINTRAC URL + `docs/fintrac-rules.md`), `theorems` |
| `needs_human[]` | Judgement items only (decision 1, 2026-12-29), from Lean: `window_straddle` (also `directive_high_risk` and `exemption_relied_on`, which can't fire on HI-Small). Each has `kind`, `reason`, `transaction_ids`, `rule_refs` and `source: amlrules`. They block `low_priority_for_review` |
| `data_warnings[]` | Missing-data items from the tool: `eftr_international_unknown`, `scope_incomplete`. Same fields, `source: tool`. Stated in the report, **never block** |
| `not_evaluated[]` | `IRAN_DIRECTIVE` (`data_unavailable`), `STR` (`judgement`) |
| `scope` | Accounts, transactions checked, counts by kind (`cash`, `virtual_currency`, `eft`, `other`) and by format, rows sent to the checker, excluded one-sided cash/Bitcoin count |
| `transactions[]` | Every cited transaction with both accounts, the raw amount, `kind` and CAD. The gateway's case filter can check these |
| `provenance` | Checker path + SHA-256, `amlrules_version`, `theorems`, `input_sha256` (canonical input, order-free), `window_start_minute`, rate table and calendar ids + hashes |
| `disclaimer` | The synthetic-data / illustrative-rates / human-files statement |

Concise mode trims duties to `id, cite, duty, transaction_ids, total_cad, window, deadline`,
`needs_human` and `data_warnings` to `kind, reason, transaction_ids, n_transactions`, transactions to
`tx_id, timestamp, from_account, to_account, cad`, and provenance to the version and two hashes.
Ids and both accounts are always kept.

Ledger (`--log`): one JSONL line per call with `duties_checked`, `status`, `open_duties`,
`needs_human`, `data_warnings`, `duty_ids`, `needs_human_kinds`, `data_warning_kinds`, `returned_tx_ids`, `input_sha256` and
`checker_sha256`, or with `error` and `duties_checked: false` on failure.

## Tests

- `test_obligations.py` (27 tests) covers: the format mapping; roles and unavailable flags;
  exact decimal conversion, including the CAD 10,000.00 boundary and half-cent rounding; unknown
  currency and bad amounts; the pinned and illustrative rate table and calendar; scope (both
  sides in case, one-sided cash counted); past-only (at the cutoff kept, one minute after dropped,
  no-cutoff store refused); the full round trip with the reference as a fake executable (LCTR
  aggregate, LVCTR single, Labour Day deadline, straddle, EFTR/scope items, provenance); the
  window-start policy; order-free input hash; missing binary; six kinds of bad checker output
  rejected; certificate window and threshold checks; the size cap (`too_large`, not checked); the real Lean binary on the fixture case equal to the reference; and over MCP the contract (text equals
  `structuredContent`, no case argument, no leak keys), concise mode, a missing checker reported
  as "NOT checked" with `duties_checked: false`, and schema errors.
- `test_obligations_reference.py` (5 tests) pins the reference to the guidance: the boundary,
  the straddle against a 9:00 window, kind exclusivity, exemptions, the directive, deadlines
  over weekends and holidays, and that no `src/` file imports it.
- `test_obligations_differential.py` (4 tests, **skips until the binary is built**) runs Lean and
  the reference on 150 seeded random cases per domain (`mapped` = the production domain, `full` =
  every input field) and compares order-free normal forms. It also checks that permuting the input
  changes nothing (theorem 6 from the outside) and the boundary and straddle cases on the binary.
  Set `AML_RULES_DIFF_N` for more cases. Every Lean output is also certificate-checked.

**Results (2026-12-28, against D's built binary, `amlrules_version` 0.1.0, 43 theorems
listed):** all 36 obligations tests pass. The differential tests pass at the default 150 cases
per domain and at 400 per domain (`AML_RULES_DIFF_N=400`, about 100 s), with no disagreement in
either domain. The full suite: 820 passed (before the Wire → `eft` change; the obligations files
were re-run after it).

The reference follows `lean/AmlRules/{Basic,Rules,Deadlines}.lean` as read on 2026-12-28: groups
by (duty, window, basis, party), identical sets merged, receipt day = earliest transaction,
LCTR +15 calendar days, LVCTR/EFTR +5 working days, and straddles from each counted transaction's
1,440-minute interval. The comparison ignores obligation ids, wording and the order of duplicate
straddle items.

## Integration (for the lead to apply)

**1. Gateway catalog** (`core/policy.py`, `TOOL_CATALOG`):

```python
    # reporting-obligations server (agent/obligations_server.py)
    "reporting_obligations": ToolSpec("read", ("obligations",), filter_results=True),
```

`filter_results=True` makes the case filter check `transactions[]`. Every record there is
in-case already, so this is defence in depth. The Lean exporter then adds the tool to
`Generated.lean`, and `least_privilege` covers it.

**2. Cedar permit** (append to `policies/roles.cedar`, same style as the role permits there).
Per research brief B3 the readers are the transaction analyst, the case lead and the verifier.
If `ToolGroup` entities are declared anywhere (schema or exporter), add `ToolGroup::"obligations"`
there too:

```cedar
// Reporting obligations (FINTRAC duties from the Lean AmlRules checker): read by the analyst,
// the case lead and the verifier. Nobody files; draft-only still forbids file_report.
@id("role-obligations-read")
@reason("the transaction analyst, case lead and verifier may read FINTRAC reporting duties")
permit (principal, action == Action::"read", resource in ToolGroup::"obligations")
when {
  principal.role == "transaction_analyst" ||
  principal.role == "case_lead" ||
  principal.role == "verifier"
};
```

The report writer doesn't need it, because it cites `rule:<id>` from the handoff. Add a policy
test that the pattern specialist, report writer, screening and news agents are denied, and a
link-theorem target: the only roles that can read obligations are those three, and none of them
can `file_report`.

**3. Case facts for Cedar context** (component-upgrades.md §1). The gateway reads the result,
never an agent, and sets `context.case`:

- `duties_checked` = the result's `duties_checked` (`false` when the tool erred or never ran);
- `open_duties` = `open_duties`;
- `needs_human` = `needs_human_count`.

`duty-blocks-low-priority` and `duties-must-be-checked` then work as specified. Since the
2026-12-29 split, `needs_human` counts judgement items only, so missing data
(`eftr_international_unknown` on any in-case Wire/ACH, `scope_incomplete` on truncated
neighbourhoods) no longer blocks a low-priority recommendation; it is in `data_warnings` and
must be stated in the report.

**4. Orchestrator / workflow graph** (agent C). `reporting_obligations` is a mandatory node, not
a model choice. Launch the server with `--case-dir <case dir>` and
`--log <case dir>/ledger/obligations.jsonl`, and put the result in the lead's handoff and the
verifier's input.

**5. Verifier `duty` claim check** (component-upgrades.md §2):

- A `duty` claim with status `obligation` must cite `rule:<id>`. The id must be in the result's
  `duties[].id` for the same `input_sha256`, and the claimed transaction ids and total must equal
  that duty's.
- A "no reporting duty" claim fails when `duties` is non-empty, when `needs_human` is non-empty,
  or when the ledger has no `duties_checked: true` line.
- The draft checker rejects any sentence stating that something is reportable without a
  `rule:` citation.

**6. Build the checker** (D): `cd lean && nice -n 10 ~/.elan/bin/lake build amlrules`, then run
`pytest tests/test_obligations_differential.py` so the differential tests run instead of skipping.
