# Investigation analytics tools (v3 step 7, swarm 2 agent F)

Six read-only tools. Code computes each one from the label-free agent view, with no LLM. They
see only transactions at or before the case cutoff and only the case's accounts. They replace
long chains of `list_transactions` calls with one structured answer.

| File | What it is |
| - | - |
| `src/aml_triage/analytics/scope.py` | `CaseScope`: the case's past-only, in-case view (wraps `TxStore`), CAD cents, history aggregates |
| `src/aml_triage/analytics/tools.py` | `case_timeline`, `flow_summary`, `counterparty_risk`, `normalise_amounts`, `structuring_scan` |
| `src/aml_triage/analytics/entities.py` | `load_owner_groups`, `entity_owner` (opaque same-owner groups) |
| `src/aml_triage/analytics/entity_leakage.py` | Offline leakage check of the entity registry. It reads labels, and no server imports it |
| `src/aml_triage/agent/analytics_server.py` | MCP stdio server (`aml-analytics`), built on `contract.ContractServer` |
| `scripts/download.sh --accounts` | Also fetches `HI-Small_accounts.csv` (34,053,187 bytes) into `data/raw/` if it is missing |
| `tests/test_analytics.py`, `tests/test_analytics_server.py` | 46 tests |

There are no new dependencies. Currency conversion reuses agent E's `aml_triage.rules.mapping.RateTable` and
`rules/rates_cad.json`, so the tools, the claim checks and `reporting_obligations` share one
pinned table, one id and one sha256.

## What the tools may and may not return

- **Scope.** An *in-case transaction* has both its sender and its receiver in the case's account set,
  and its timestamp is at or before the cutoff (`TxStore`'s view, same minute included). Records,
  `tx_id`s and account keys appear only for in-case transactions and case accounts.
- **Aggregates.** Counts and totals over a case account's whole past history are allowed, the
  same way `account_summary` already returns them. This includes `out_of_case_tx`, the number of the
  account's transactions with counterparties outside the case. The ids of those counterparties
  are never returned.
- **Never returned.** Labels, typologies, scores, `edge_id`, numeric account ids, anything after
  the cutoff, raw entity ids or names, bank names.
- **Out of case = unknown.** An account outside the case gets exactly the reply an account that
  does not exist gets, `{"found": false, "message": ...}`. The account is not echoed, so the two
  replies are byte-identical (tested). Out-of-case or future `tx_id`s go into `not_found`,
  together with unknown ones.
- **CAD.** A transaction's CAD value is its `amount_paid` in CAD cents (decimal, ROUND_HALF_UP,
  `RateTable.to_cad_cents`). `structuring_scan` uses the side's own amount (`amount_received` for
  money coming in). The table is illustrative: the synthetic data implies it, and it is never for
  real reporting.

The tool contract (`agent/contract.py`) applies to every tool. Each description has one example
call. Each result has text and `structuredContent` (equal). Every tool takes
`response_format` = `detailed` (default) or `concise`. Errors are `invalid_argument` (with the
example call appended), `too_large` (with the fix), or `refused`. Concise mode keeps every id and
account key.

## Tools

### `case_timeline(account=None, bucket="day", window_days=None)`

This tool buckets in-case transactions, oldest first, for one account or the whole case.
`bucket` is `15min`, `hour`, `6h` or `day`. `window_days` looks back from the cutoff.

- Per bucket: `start`, `n_tx`, `total_cad`, `burst`, `n_accounts`, `payment_formats`, up to 20 `tx_ids`.
  For one account it also gives `n_in`, `n_out` and `n_self`.
- `burst` marks a bucket with `n_tx >= max(3, 3 × median non-empty bucket)`.
- `longest_gaps` lists the 3 longest quiet periods between consecutive transactions.
- `out_of_case_tx` is a count only.
- Only non-empty buckets are returned, at most 200. Above that the tool returns `too_large` and
  names the next bigger bucket.
- Concise mode keeps `start, n_tx, total_cad, burst` per bucket.

### `flow_summary(source=alert sender, direction="out", depth=2, window_days=None, top_k=10)`

This tool follows money paths over in-case transactions, excluding self-transfers, for up to
3 steps.

- **Time-respecting.** Going `out`, a step u→v uses all u→v transactions at or after the earliest
  transaction of the previous step. The next step starts from the earliest of those. Going `in`, the
  rule runs backwards: each earlier step uses transactions at or before the latest transaction of
  the next step. So a payment made before the money arrived never extends a path (tested).
- **Per step:** `n_tx`, `cad`, `first`, `last`, up to 20 `tx_ids`, and `retained_vs_previous`
  (this step's CAD over the previous step's).
- **Per path:** `accounts`, `bottleneck_cad` (smallest step) and `retained_end_to_end`.
- **Ranking and caps.** Paths are ranked by bottleneck, then length. The search keeps the best
  500 partial paths per depth.
- **Cycles.** A path that returns to the source after 2 or more steps is reported under `cycles`.
- **Shape of the source.** The source's in-case senders and receivers, rules checked in order:
  - `fan-out`: at least 5 receivers, and at least 3 times as many receivers as senders;
  - `fan-in`: the same rule with senders and receivers swapped;
  - `hub`: at least 3 senders and at least 3 receivers;
  - `pass-through`: it sent 0.8 to 1.05 times what it received.

  `shape_rule` says which rule fired. The output also has `received_cad`, `sent_cad`, `net_cad`
  and `accounts_reached_per_hop`.

### `counterparty_risk(account, top=20)`

For each in-case counterparty of `account`, this tool reports the relationship (n_tx, CAD each
way, first, last) and the counterparty's past activity (aggregates over its whole history).
It also sets five flags with fixed thresholds:

| Flag | Fires when |
| - | - |
| `new_relationship` | the first in-case contact with `account` is within 24 h of the cutoff |
| `high_velocity` | the counterparty made at least 10 transactions in one clock hour |
| `many_new_counterparties` | the counterparty made at least 5 first contacts in the 24 h before the cutoff |
| `round_amounts` | at least 50% of at least 3 sent amounts are multiples of 100 (amount at least 100) |
| `high_volume` | the counterparty's past CAD volume is at or above the 90th percentile of the case's accounts |

`n_flags` counts the flags that fired, and `level` is high (3 or more), medium (1–2) or low (0).
The output is ordered by `n_flags`, then by the relationship's CAD. These are heuristics, not
a model score. The field is not called `score`, so it cannot be mistaken for the detector.
Round amounts are rare in HI-Small (0.012% of rows), so that flag seldom fires. Concise mode
keeps `account, n_flags, level, flags`.

Not built yet: the component doc's "prior sealed-case count". It needs the memory brief's
`memory_graph_crosscase` permit.

### `normalise_amounts(tx_ids, to="CAD")`

This tool takes 1 to 50 tx_ids. For each in-case transaction it returns the original amounts and
currencies, `paid_cad_cents`, `received_cad_cents` and `cad_per_unit_paid`. It also returns
`rate_table` = `{id, sha256, status, rounding}`. The only target is CAD.

### `structuring_scan(account, direction="in", threshold_cad=10000, margin_pct=10, window_hours=24, min_count=2, payment_format=None, window_start_minute=0)`

- **Near-threshold amounts.** An amount counts when its CAD value is in
  `[threshold × (1 − margin), threshold)`, which is CAD 9,000.00 to 9,999.99 by default.
  Self-transfers are excluded.
- **Clusters.** The scan walks the amounts oldest first. A run takes every amount within
  `window_hours` of the run's first amount, and the run is kept if it has at least `min_count`
  amounts.
- **Per cluster:** `n_tx`, `total_cad`, `reaches_threshold`, `fixed_windows`, and
  `straddles_fixed_window`. `straddles_fixed_window` is true when the cluster reaches the
  threshold but spans more than one fixed 24-hour window.
- **Fixed windows.** They match agent D's `AmlRules`: they start at `window_start_minute`, with
  the same default of 0. This is the `window_straddle` situation in `docs/fintrac-rules.md`, so
  scan leads and Lean `needs_human` items line up. The scan reports leads only. Reporting duties
  come from `reporting_obligations`.
- **Out-of-case deposits** are not counted (tested). `out_of_case_tx` in other tools tells the
  agent when the case may be too narrow.

### `entity_owner(account=None)`

This tool reports same-owner groups among the case's accounts, from AMLworld's account→entity
registry. Without `account` it lists every group with 2 or more case accounts, largest first.
With `account` it returns that account's group and its same-owner case accounts. Each group has
an opaque `owner_group` (`owner-1`, `owner-2`, …) and an `owner_type` (Corporation,
Partnership, Sole Proprietorship, Individual, Country, Direct). `not_in_registry` lists case
accounts with no registry row. Out-of-case members and the entity's size outside the case are
never shown.

## Leakage check (entity registry)

**Result.** The raw entity id numbering leaks weakly. The grouping does not. So `entity_owner`
ships **enabled** and exposes opaque per-case group ids only.

**Method.** `python -I -m aml_triage.analytics.entity_leakage` was run on 2026-12-28 on the full
HI-Small data. It takes about 2 s and about 640 MB peak. All 515,088 transaction accounts match
the registry when bank ids are compared without leading zeros (the registry writes `"010"` as
`10`). The check marks 6,357 accounts (1.23%) as *laundering-linked* because they send or
receive at least one laundering transaction. For each channel it reports:

- the ROC AUC as a score for laundering-linked accounts against the rest (0.5 = no information);
- the same AUC inside 20 strata of transaction count, because laundering-linked accounts are
  busier (degree alone has AUC 0.69);
- the Spearman correlation with the account's first row in the transaction CSV, the row order
  that leaked through `edge_id`.

| Channel | AUC | AUC within activity strata | Spearman vs first CSV row |
| - | - | - | - |
| raw entity id (hex as integer) | **0.429** | **0.468** | 0.15 |
| entity name number (`#33520`) | 0.495 | 0.498 | 0.41 |
| registry file row | 0.500 | 0.499 | 0.00 |
| entity size (accounts per entity) | 0.414 | 0.482 | 0.19 |
| account hex (already shown to agents) | 0.411 | 0.414 | 0.14 |

- **Raw entity id.** Lower entity ids hold more laundering-linked accounts: 2.0% in the lowest
  decile against 0.95% in the highest. Activity explains only part of this, so the numbering
  carries generator order, the same kind of artifact as `edge_id`. A second check gave an AUC of
  0.446 inside 20 strata of the account hex, so part of the signal is not in what agents already
  see. Raw entity ids are therefore never exposed.
- **Entity name number and registry row.** No signal, but they are not needed, so they are not
  exposed either. The registry rows are shuffled: the entity changes on 513,204 of 515,088
  consecutive rows.
- **Grouping itself.** Among accounts in multi-account entities, an account whose same-owner
  sibling is laundering-linked is no more likely to be linked itself (0.94% against 1.08%).
  Only 2 of 63,236 multi-account entities are entirely laundering-linked. Ownership is a fact
  about the bank's customers, not a proxy for the label.
- **Entity type.** Linked shares are close to the 1.23% base rate for the three big types. The
  exception is `Country` (0.48%, 6,692 accounts). Type is ordinary KYC information, so it is
  exposed.
- **Entity size outside the case.** This has a small residual signal (0.482), so the tool shows
  only `n_accounts_in_case`.

**Mitigation as built.** `load_owner_groups` reads only the case's registry rows. It replaces
each entity id with `owner-<k>` at load time, numbering groups by their smallest member account
key, which agents already see. The raw id, name, number, row and bank name never leave the
loader. A test checks that none of them appear in any output.

**Update 2026-12-29 (wiring round W2): fixed.** Agents now see opaque HMAC account aliases,
and `entity_owner` reads the aliased `data/processed/agent_entities.parquet` (`account` alias,
keyed-hash `owner`, `owner_type`) instead of the raw CSV; the CSV is refused for aliased
accounts so it can't silently match nothing. `--registry` defaults to the entity view. Owner
groups are still numbered by smallest member key, which is now an alias (random order). See
docs/agent-harness.md, "Account aliases", for the design and the leakage check (bank and
account aliases at AUC 0.50). Amount fields in records keep 8 decimals for Bitcoin, and
`counterparty_risk`'s CAD volume is converted from unrounded totals.

**Side finding (2026-12-28, now fixed): the account hex leaks too.** The hex account number in every
`"<bank>:<account>"` key agents already see has AUC 0.41, and 0.414 after controlling for
activity. AMLworld appears to number accounts in generation order. An LLM is unlikely to exploit
it, but it is the same kind of channel as `edge_id`. It is worth a note in
`docs/agent-harness.md`, and maybe opaque account aliases in a later pass (agent B's area).

## Measured

These numbers come from real cases (2022-09-09). The cases have 79 to 103 accounts, about 700–900 in-case
transactions and about 248k transactions touching hub accounts.

- Building the scope plus all six tools takes about 1.0 s wall at 260 MB RSS.
- `counterparty_risk` takes 0.55 s on the first call, which builds the history aggregates.
  Later calls take under 10 ms.
- `entity_owner` takes 0.15 s on the first call, which reads the registry.
- Two of the three real cases have 2 same-owner groups each. Across the whole data, 70,122
  transactions run between different accounts of the same owner.

## Tests

`tests/test_analytics.py` (14 tests) uses a hand-built case with known answers:

- a time-violating step (C→D before A→B) is never part of a path;
- the cycles A→B→C→A and A→D→A are found;
- two CAD 9,500 deposits at 23:00 and 01:00 straddle the fixed window, but not with
  `window_start_minute=1320`;
- out-of-case and post-cutoff decoys never appear;
- the CAD cents match `RateTable`;
- an out-of-case registry sibling is never shown.

`tests/test_analytics_server.py` (32 tests) covers:

- `tools/list` order and the examples;
- every tool in both modes: text equals `structuredContent`, no forbidden key, no out-of-case
  account, no out-of-case or future `tx_id`, no raw registry text;
- out-of-case replies byte-identical to unknown replies, for all five account tools;
- error codes and messages (`invalid_argument` with the example, `too_large`, `refused`);
- that the server never imports the label-reading module;
- a full `open_case` pipeline case on the fixture CSV;
- the real CLI over stdio.

## Integration (for the integration lead to apply)

**1. Catalog, in `core/policy.py` `TOOL_CATALOG`.** Account arguments are single strings, so the
gateway's `_named_accounts` and Cedar `case-scope` check them as they are. A list argument would
need gateway support, which is why every tool takes one account.

```python
    # analytics server (agent/analytics_server.py): code-derived, read-only, case-scoped
    "case_timeline": ToolSpec("read", ("analytics", "analytics_patterns"), account_args=("account",)),
    "flow_summary": ToolSpec("read", ("analytics", "analytics_patterns"), account_args=("source",)),
    "counterparty_risk": ToolSpec(
        "read", ("analytics",), account_args=("account",), filter_results=True
    ),
    "normalise_amounts": ToolSpec("read", ("analytics",), filter_results=True),
    "structuring_scan": ToolSpec(
        "read", ("analytics", "analytics_patterns"), account_args=("account",), filter_results=True
    ),
    "entity_owner": ToolSpec("read", ("analytics",), account_args=("account",)),
```

`filter_results=True` marks the three tools whose results use the gateway-filtered keys
(`counterparties`, `transactions`). The server already restricts them, so the filter is a second
layer. The other results nest accounts in paths and groups, which the gateway filter does not
walk. The server's own scope is the guarantee there, and the tests check it.

**2. Roles, in `ROLE_TOOLS` and `policies/roles.cedar`.** This is the recommended set. Each role
keeps its existing tools.

| Role | Add | Why |
| - | - | - |
| `transaction_analyst` | all 6 | Its job is following the money. These tools are summaries of the same data it already reads. |
| `verifier` | all 6 | It must re-check flow, structuring, duty-amount and same-owner claims from the same code. |
| `pattern_specialist` | `case_timeline`, `flow_summary`, `structuring_scan` | Typology naming needs shape, cycles and timing. These return derived structure and ids, not raw records. Optional: leave it out to keep the specialist evidence-only. |
| `case_lead`, `report_writer` | none | They work from evidence. |

```cedar
// Analytics (code-derived summaries of past, in-case transactions; no labels, no model).
@id("role-analytics")
@reason("transaction analysts and verifiers may read the code-derived case analytics")
permit (principal, action == Action::"read", resource in ToolGroup::"analytics")
when { principal.role == "transaction_analyst" || principal.role == "verifier" };

// Optional: the pattern specialist reads the shape tools only.
@id("role-pattern-specialist-analytics")
@reason("pattern specialists may read flow shape, timeline and structuring summaries")
permit (principal, action == Action::"read", resource in ToolGroup::"analytics_patterns")
when { principal.role == "pattern_specialist" };
```

The existing test that compares `ROLE_TOOLS` with Cedar's decision for every role and tool will
catch a mismatch. After the change, rerun `scripts/export_policy_model.py` and the Lean build,
because the export walks `TOOL_CATALOG` and `ROLE_TOOLS`.

**3. Upstream for those roles' gateways.** Append this to the launch in
`docs/case-and-tools.md`:

```python
an_up = shlex.join([py, "-m", "aml_triage.agent.analytics_server",
                    "--case-dir", str(case.case_dir)])   # tx view, cutoff and accounts from case.json
```

Add `--no-entity-owner` to turn that tool off (it then answers `refused`). If
`data/processed/agent_entities.parquet` is missing, `entity_owner` answers `refused` with the
build command (`python -m aml_triage.agent.store --registry data/raw/HI-Small_accounts.csv`).
The other five tools are unaffected.

**4. Evidence.** The analytics server writes no ledger. Its `tx_id`s become evidence only after
the agent fetches them with `get_transaction` or `list_transactions`, as the server's
instructions say. This keeps the evidence ledger's rule unchanged: a cited id must have been
returned by the transaction server.

**5. Possible follow-ups (not built).**

- Agent G's entity graph could store `entity_owner` groups as trusted, code-derived `same_owner`
  facts.
- Claims-first drafts could check `flow` and `pattern` claims against `flow_summary` and
  `structuring_scan`.
- `counterparty_risk` could add the cross-case count once the `memory_graph_crosscase` permit
  exists.
