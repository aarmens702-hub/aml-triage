# Dashboard: case replay (Mailo v2, phase 5)

A static web page that replays one investigation: the case board (with ML triage scores), the
money-flow graph, the live trace of agents and tool calls (policy denials in red), the draft
report with clickable citations and verifier results, and the audit-chain check. It is the
public demo, so it reads a recorded **case bundle** and never calls a model.

| File | What it is |
| - | - |
| `scripts/export_case.py` | Bundles a case folder into one `case-bundle.json`. This is the adapter between the orchestrator's output and the UI. |
| `tests/test_export_case.py` | 23 pytest tests: the fixture case, the fixture rewritten in the orchestrator's real key spellings, and a hygiene scan of every shipped bundle. |
| `ui/` | Vite + React + TypeScript app. `npm run build` writes static files to `ui/dist/`. |
| `ui/src/bundle.ts` | TypeScript types for the bundle, plus `parseBundle()` (checks a loaded file and fills defaults). |
| `ui/fixtures/make_fixture_case.py` | Writes the **synthetic** fixture case folder (`ui/fixtures/case-fixture-001/`). |
| `ui/public/cases/` | Bundles shipped with the static build: `index.json`, two recorded runs and the fixture (below). |

## Data flow

```
outputs/cases/<case_id>/   --scripts/export_case.py-->   case-bundle.json   --UI-->   page
(case.json, report.json, report.md, audit.jsonl,      (one file, no labels,       (file picker, or
 audit.head, ledger/*.jsonl, spans.jsonl)              opaque ids only)            ui/public/cases/)
```

```bash
cd aml-triage
# export one case and add it to the static demo
nice -n 10 uv run python scripts/export_case.py outputs/cases/<case_id> \
  --out ui/public/cases/<case_id>.json --index ui/public/cases/index.json
# optional: --tx data/processed/agent_tx.parquet   fills tx fields the ledger does not carry
#           --expected-head <hash>                  audit head stored elsewhere (else audit.head,
#                                                   case.json audit_head, report.json audit.head)
#           --fixture                               mark the bundle as synthetic
#           --default                               (with --index) the case the page opens first

# UI (Node 20.19+; nvm use 20)
cd ui && npm ci && npm run build        # type-check (tsc) + static build -> ui/dist/
npm run dev                             # local dev server on 127.0.0.1:5173 (stop it when done)
```

**GitHub Pages:** `vite.config.ts` sets `base: "./"`, so `ui/dist/` works from any sub-path.
Publish the contents of `ui/dist/` (for example with `actions/upload-pages-artifact` +
`actions/deploy-pages`, path `ui/dist`). The page fetches `cases/index.json` relative to
itself.

**URL parameters** (for demo links and GIF recording): `?case=<case_id>` picks a case from the
index, `?step=<n>` opens the replay at step n, `?speed=0.5|1|2|4|8` sets the replay speed,
`?guide=0|1` hides or shows the "How to read this" strip, and `?theme=light|dark` overrides the
system theme. Keyboard: space plays or pauses, and the left and right arrow keys step.

## Shipped cases

| File in `ui/public/cases/` | What it is |
| - | - |
| `case-tx4344122-20261214T045821Z-3c35.json` | **Default.** Recorded run (haiku, 5 agent runs, 116 s) on HI-Small alert tx 4344122: gather-scatter, 79 transactions, 28 citations all pass, 0 denials, audit verified. Source `outputs/cases/case-1936582-20261214T045821Z-3c35/`. |
| `case-tx4455549-20261214T045443Z-29a2.json` | Recorded run on alert tx 4455549: gather-scatter, 89 transactions, 15 citations, 1 denial (`default-deny` on the lead's `memory_search`). It predates per-call spans and the per-citation verification table, so its calls are `audit_only` and its citation results come from report.json's last checker and verifier rounds (no per-field list). Source `outputs/cases/case-812710-20261214T045443Z-29a2/`. |
| `case-fixture-001.json` | The synthetic fixture (below). |

To re-export the recorded runs:

```bash
nice -n 10 uv run python scripts/export_case.py outputs/cases/case-1936582-20261214T045821Z-3c35 \
  --tx data/processed/agent_tx.parquet --index ui/public/cases/index.json --default \
  --out ui/public/cases/case-tx4344122-20261214T045821Z-3c35.json
nice -n 10 uv run python scripts/export_case.py outputs/cases/case-812710-20261214T045443Z-29a2 \
  --tx data/processed/agent_tx.parquet --index ui/public/cases/index.json \
  --out ui/public/cases/case-tx4455549-20261214T045443Z-29a2.json
```

The bundle's `case_id` replaces the orchestrator's `alert_id` (an `edge_id`, see below) with
the alert's opaque `tx_id`, so the file names use `case-tx<alert tx>-...`.

## The fixture (synthetic)

`ui/fixtures/make_fixture_case.py` hand-writes a realistic but **made-up** scatter-gather case:
one account splits USD ~39k across four intermediaries, which pay it on to a collector the
next day, with every leg under USD 10,000. It has 6 agents, 22 tool calls and 3 denials:

- `case-scope`: the analyst asks about an account outside the case set.
- `no-pii-to-external`: the demo news agent puts an account id in a web search.
- `default-deny`: the report writer tries to read a raw transaction.

The verifier fails one citation, which gives 2 open issues. The audit log is a real hash chain
written with `aml_triage.core.audit.AuditLog`, and `audit.head` stores its head. The bundle
sets `"fixture": true`, and the UI shows a "Synthetic fixture" banner. To rebuild it:

```bash
nice -n 10 uv run python ui/fixtures/make_fixture_case.py ui/fixtures
nice -n 10 uv run python scripts/export_case.py ui/fixtures/case-fixture-001 \
  --out ui/public/cases/case-fixture-001.json --index ui/public/cases/index.json
```

## Case folder the exporter reads (for the orchestrator owner)

The exporter reads loosely: every file is optional, and where noted it accepts other key
spellings. Matching this contract gives the full dashboard. `ui/fixtures/case-fixture-001/`
is a complete example.

| File | Keys read (alternatives in brackets) |
| - | - |
| `case.json` | `case_id`, `alert_id` (only to strip it from the case id), `created_at`, `fixture`, `note`, `alert{tx_id, timestamp, from_account, to_account, amount [amount_paid], currency [payment_currency], amount_received, receiving_currency, payment_format}`, `accounts` [`case_accounts`] (the case account set), `triage{detector_score, reranker_score, percentile [reranker_percentile], rank, of, detector, reranker}`, `audit_head`, `open_issues`. Not copied: `tx_view` (a server path), `hop_stats`, `cutoff`. |
| `report.json` | `recommendation`, `typology` (a string, or `{name [label], confidence, named_by}`), `typology_views{<agent>: name}`, `typology_agreed_by_verifier`, `narrative_md` [`narrative`], `citations` (tx ids), `verification{checked_by (string or list), citations:[{tx_id, status: pass/fail [ok: bool], fields_checked, mismatches:[{field, cited, record}]}], typology_check{name, agrees}, open_issues}`; without `verification`, the last `checks[]` (`cited_ids`, `issues`) and `verifications[]` (`checked_tx_ids`, `issues`) rounds give pass (covered, no issue names it), fail (an issue names it) or unchecked. Also `open_issues:[{id, severity: high/medium/low, raised_by, text}]` (plain strings also work), `triage` (fallback), `hops[]` (token tools, read-only, expiry, signed hop, for runs whose spans lack `token.*`), `audit.head` (`[seq, hash]`, the expected head), `model`, `totals{n_agent_runs, wall_s}`, `revised`. Never copied: `lead_summary`, `cited_evidence`, `agents`, token ids, `audit.path`. |
| `report.md` | The narrative, used if `report.json` has none. `[tx:ID]` marks a citation. |
| `verification.json` | Fallback for `report.json.verification`. |
| `audit.jsonl` | The gateway's hash-chained log, checked with `core.audit.verify`. `tool_call` records give the authoritative `agent_id`, `chain`, `tool`, `decision` and `policy_reasons`. |
| `audit.head` | Expected head hash, used to catch truncation (or pass `--expected-head`, or set `case.json.audit_head`). |
| `ledger/<agent_id>.jsonl`, `runs/<agent_id>_ledger_<n>.jsonl` | The evidence ledger per agent (the tool server's `--log`), and the verifier's own query ledgers (not evidence, but what it retrieved). Each line: `seq`, `tool`, `args`, `returned_tx_ids`, `returned_accounts`, `truncated`, and ideally `records` (the returned transactions as `agent_tx` rows: `tx_id, timestamp, from_bank, from_account, to_bank, to_account, amount_paid, payment_currency, amount_received, receiving_currency, payment_format`) and `audit_seq`. Without `audit_seq`: if spans mark failed calls (`is_error`), lines go in order to the calls that did not fail (the server logs only successful calls); with the audit log only, line `seq` k is the agent's k-th transaction-tool call in audit order (when the tools agree), and a gap in `seq` marks that call `is_error`; otherwise lines match by (agent, tool) in order. Without `records`, pass `--tx agent_tx.parquet`. `"event": "start"` lines (server paths) are skipped. An `agent_id` field overrides the file name. |
| `spans.jsonl` (also `traces.jsonl`, `trace.jsonl`, `*.spans.jsonl`, `spans/*.jsonl`) | Spans in `core/tracing.py`'s JSONL format. See below. |

**Span conventions** (attribute names; `aml.kind` is the clearest signal):

- **Agent run:** `aml.kind="agent_run"` (or span name `agent_run` / `agent:<id>`), `agent.id`
  [`agent_id`], `agent.parent`, `agent.chain` [`chain`] (a list or a JSON list; the lead's
  self-hop `[case_lead, case_lead]` is shown as `[case_lead]`), `ok` (gives the status), and the
  token on that hop: `token.tools` (a list), `token.read_only`, `token.expires_at` (ISO),
  `token.hop_signed` (a bool, a list of bools, or that list as a JSON string), `token.accounts` (a
  count or a list). Without `agent.parent`, the parent is the nearest `agent_run` up the span tree
  (through delegation spans), else the second-last hop of the chain. `token.id` is never copied.
- **Tool call:** `aml.kind="tool_call"`, `agent.id`, `tool.name`, `decision`, `policy.reasons`,
  `audit.seq` (links the span to its audit record; the audit record wins if they differ, and the
  UI flags the mismatch), `is_error` (the tool failed after the gateway allowed it).
- **No spans at all:** the timeline is built from the audit log alone (audit `ts`), and agents
  and parents come from each record's `chain`.

## Bundle schema: `mailo-case-bundle/1`

The UI reads only this file. Times in `trace` are milliseconds relative to the first trace
event. Every field shown is always present (it may be `null` or empty).

```jsonc
{
  "schema": "mailo-case-bundle/1",
  "generated_at": "2026-12-13T21:50:00Z",
  "fixture": true,                                  // UI shows a "Synthetic fixture" banner
  "case": {
    "case_id": "case-fixture-001",
    "created_at": "2026-12-13T15:00:00Z",
    "note": "SYNTHETIC FIXTURE: ...",               // only kept when fixture is true
    "alert": {"tx_id": 5121702, "timestamp": "2022-09-06 16:05:00",
              "from_account": "0451:80E2A6C70", "to_account": "0070:81F4B0D30",
              "amount": 9750.0, "currency": "US Dollar", "payment_format": "ACH"},
    "accounts": ["0118:80A11C2F0", "..."],         // the case account set
    "triage": {"detector_score": 0.913, "reranker_score": 0.968, "percentile": 99.2,
               "rank": 14, "of": 1830,
               "detector_model": "XGBoost detector", "reranker_model": "XGBoost re-ranker"},
    "recommendation": "escalate_for_review",       // or "low_priority_for_review"; nothing else
    "typology": {"name": "scatter-gather", "confidence": 0.82, "named_by": "pattern_specialist",
                 "verifier_name": "scatter-gather", "verifier_agrees": true,
                 "views": {"case_lead": "scatter-gather", "verifier": "scatter-gather"}},  // may be {}
    "open_issues": [{"id": "OI-1", "severity": "high", "raised_by": "verifier", "text": "..."}],
    "run": {"model": "haiku", "n_agent_runs": 5, "wall_s": 115.6, "revised": false}  // nulls for the fixture
  },
  "graph": {
    "accounts": [{"id": "0070:81F4B0D30", "in_case": true, "alert_party": true, "n_tx": 6}],
    "transactions": [{
      "tx_id": 5121548, "timestamp": "2022-09-06 14:27:00",
      "from": "0213:80D0F9B20", "to": "0070:81F4B0D30",      // null if fields unknown
      "amount_paid": 9800.0, "payment_currency": "US Dollar",
      "amount_received": 9800.0, "receiving_currency": "US Dollar", "payment_format": "ACH",
      "retrieved_by": ["transaction_analyst", "verifier"],
      "first_seen_event": 5,          // trace event idx that first returned it (null: alert only)
      "cited": true, "is_alert": false}],
    "links": [{                         // counterparties() results: accounts, no transactions
      "id": "cp-1", "from": "0070:81F4B0D30", "to": "0099:8104E7A50", "kind": "counterparty",
      "first_seen_event": 6, "retrieved_by": ["transaction_analyst"]}]
  },
  "trace": {
    "agents": [{
      "agent_id": "transaction_analyst", "role": "transaction_analyst", "parent": "case_lead",
      "chain": ["case_lead", "transaction_analyst"],
      "token": {"tools": ["account_summary", "..."], "read_only": true,
                "expires_at": "2026-12-13T15:20:03Z", "hop_signed": true, "n_accounts": 6},
      "start_ms": 3000.0, "end_ms": 47000.0, "status": "OK"}],
    "events": [                        // sorted by t_ms; idx = position
      {"idx": 0, "t_ms": 0.0, "kind": "agent_start", "agent_id": "case_lead",
       "target": "case_lead", "chain": ["case_lead"], "token": {"...": "..."}},
      {"idx": 2, "t_ms": 3000.0, "kind": "delegation", "agent_id": "case_lead",
       "target": "transaction_analyst", "chain": ["case_lead", "transaction_analyst"],
       "token": {"...": "..."}},
      {"idx": 9, "t_ms": 21000.0, "kind": "tool_call", "agent_id": "news_agent",
       "chain": ["case_lead", "news_agent"], "tool": "web_search",
       "decision": "deny", "policy_reasons": ["no-pii-to-external"],
       "denial": [{"rule": "no-pii-to-external", "reason": "the arguments look like ..."}],
       "args": {}, "returned_tx_ids": [], "returned_accounts": [], "truncated": null,
       "audit_seq": 7, "audit_match": "ok",   // ok | missing | mismatch | audit_only
       "is_error": false,                      // null when unknown
       "duration_ms": 350.0},
      {"idx": 33, "t_ms": 96000.0, "kind": "agent_end", "agent_id": "case_lead",
       "chain": ["case_lead"], "status": "OK"}
    ]
  },
  "report": {
    "narrative_md": "## Summary\n... [tx:5121548] ...",
    "citations": [5121702, 5121540],
    "checks": [{"tx_id": 5121548, "status": "fail",          // pass | fail | unchecked
                "fields_checked": ["from", "to", "amount", "time"],
                "mismatches": [{"field": "amount", "cited": "USD 9,850", "record": "USD 9,800"}]}],
    "verifier": {"checked_by": "verifier", "n_pass": 7, "n_fail": 1, "n_unchecked": 0}  // checked_by may be a list
  },
  "audit": {"present": true, "verified": true, "n_events": 22, "head_seq": 22,
            "head_hash": "<64 hex>", "expected_head": "<64 hex or null>",
            "first_bad_seq": null, "reason": null, "n_allow": 19, "n_deny": 3},
  "policies": {"no-pii-to-external": "the arguments look like ...", "default-deny": "..."}
}
```

`tool_call.args` holds only these keys: `account`, `counterparty`, `direction`, `tx_id`,
`limit`, `before_tx_id`, `evidence_id` and `case_id`. They come from the ledger, so a denied
call has none. The audit log stores only digests.

`index.json` is `{"cases": [{case_id, file, fixture, recommendation, typology, alert_tx,
generated_at, default?}]}`. The page opens `?case=`, else the entry with `"default": true`, and
lists recorded runs before the fixture.

## Rules the exporter enforces (and the tests check)

- **No labels.** The exporter copies only allow-listed fields, then scans the whole bundle and
  refuses to write it if any of these keys appear: `is_laundering`, `label(s)`, `ground_truth`,
  `true_typology`, `edge_id`, `alert_id`, `from_id`, `to_id`, `pattern_id`. `edge_id` and
  `alert_id` are dropped because the row order in HI-Small leaks labels
  (`docs/agent-harness.md`). `--tx` refuses a parquet file with label columns. Case ids from before
  2026-12-14 embed the `alert_id` (`case-<alert_id>-<stamp>-<hex>`), so the exporter swaps it
  for `tx<alert tx_id>`. Newer case ids are opaque (`case-<stamp>-<hex>`) and are kept as they
  are. Either way the exporter refuses any bundle with the `alert_id` in a string.
- **No raw PII beyond the opaque ids.** Accounts appear only as the `<bank>:<account>` strings
  the agents saw. Free-text tool arguments (such as a web-search query) are never copied, and
  server paths (the ledger's start line, `case.json tx_view`, `report.json audit.path`) are
  dropped. Token ids, `args_digest` and `result_digest` are never copied; the only long hex
  string in a bundle is the audit head hash. `test_every_shipped_bundle_is_clean` scans every
  bundle in `ui/public/cases/` for all of this.
- **Never "cleared" or "closed".** The recommendation is `escalate_for_review` or
  `low_priority_for_review`. `escalate` and `low_priority` are accepted as aliases. Anything
  else (`close`, `cleared`, missing, ...) is written as `escalate_for_review` and adds an
  exporter open issue. `parseBundle()` in the UI applies the same rule to hand-edited bundles.
- **Cited but never retrieved.** A `[tx:ID]` that no tool returned (other than the alert)
  adds an open issue, and that citation shows as `unchecked`.
- **The audit is verified, not trusted.** `verified` comes from `core.audit.verify` with the
  stored head. An edited, reordered or cut log shows ✗ with the first bad record.

## What the UI shows

- **Banner and guide:** a "Recorded run" banner (model, agent runs, wall time; replayed, no
  model called) or the yellow "Synthetic fixture" banner, then a dismissible four-step "How to
  read this" strip (ML triages, agents investigate, the money flow grows, a person decides).
- **Case board:** the alert, the "ML triages, agents investigate" tiles (detector, re-ranker and
  re-ranker percentile with rank), a one-line headroom note (agent AUROC 0.48 vs re-ranker 0.95
  at telling detector false alarms from true alerts, `outputs/headroom_report.md`; a constant in
  `CaseBoard.tsx`), the agents' draft recommendation ("Agents draft. A person decides."), the
  typology with each agent's own call and the verifier's blind re-check, the citation pass/fail
  count, and the open issues by severity.
- **Money flow** (Cytoscape.js, loaded as its own chunk): only accounts some transaction or link
  touches are drawn (a real case set has ~100 accounts), plus the two alert parties. Up to 14
  accounts use a left-to-right breadthfirst layout; larger graphs use a deterministic radial
  layout with the payer on the left and the payee on the right, each with its counterparties
  fanned out on its own side and further hops on outer rings. Alert parties and hubs (5+
  neighbours) keep bold labels at any zoom; other labels appear when zoomed in. Case accounts
  are solid, accounts outside the case are dashed, alert parties have an orange ring. The alert
  transaction is orange and labelled, cited transactions are blue, other retrieved ones grey,
  and counterparty links (a `counterparties()` result with no transaction pulled) are dashed and
  hidden once a drawn transaction joins the same two accounts. Click a node or an edge for
  details: amounts, which agent retrieved it, the replay step where it first appeared, and any
  verifier mismatch. During a replay the alert is always shown, other transactions and links
  appear when first retrieved, and the newest ones glow. "Fit" zooms to what is shown.
- **Live trace:** play, pause, step, scrub and speed (0.5× to 8×) controls. The agent tree shows each hop's
  token (tools, read-only, account count, signed hop, expiry) and its state (waiting, active,
  done). Each tool call shows its token chain (`case lead → transaction analyst`), its
  arguments, allow or **DENIED**, and the audit seq. Denials are red with `rule: denied` and
  the plain-language reason. A call the gateway allowed but the tool failed shows "tool error".
  A "Denials only" filter is available. A run without per-call spans says its calls come from
  the audit log.
- **Draft report:** the narrative (a small Markdown subset), with each `[tx:ID]` as a button
  colored by the verifier result (✓, ✗ or ?). Clicking one selects and frames that transaction
  in the graph, and jumps the replay to the end if needed. Below it is the per-citation verifier
  table.
- **Audit log:** chain verified ✓ or ✗ (with the bad record and the reason), the number of
  events with allowed and denied counts, the head seq and hash (copyable), and whether the
  stored head matches.
- Light and dark themes (system by default, with a toggle that is remembered when storage is
  allowed). The layout has 3 columns from 1140px, 2 from 760px and 1 on phones (checked at
  390px).

## Dependencies (exact versions, `ui/package.json` + `package-lock.json`, `.npmrc save-exact`)

| Package | Version | Why |
| - | - | - |
| react, react-dom | 19.3.1 | UI |
| cytoscape | 3.35.0 | graph (ships its own types; no React wrapper) |
| vite | 8.4.0 | build and dev server (needs Node ^20.19 or >=22.12) |
| @vitejs/plugin-react | 6.3.0 | JSX and fast refresh |
| typescript | 6.0.3 | `tsc --noEmit` type-check in `npm run build` |
| @types/react / @types/react-dom | 19.3.3 / 19.3.0 | types |

`npm install` pulls 24 packages. The build is about 265 kB of JS for the app plus 441 kB for
the cytoscape chunk (about 82 kB and 140 kB gzipped), and it builds in under 1 s.

## Open items

- **The orchestrator's output is not final.** When it settles, compare one real case against
  the table above. Most differences need only a new key spelling in `export_case.py`'s `_first(...)`
  calls, with no UI change.
- **Denied calls have no arguments** (the ledger only sees allowed calls, and the audit log
  stores digests). If the demo should show *what* was denied (for example "an account id in a
  web search"), the gateway could add a redacted summary span attribute such as
  `tool.args_redacted`.
- **Run 812710 is older.** It has no tool-call spans and no per-citation `verification`, so its
  trace times are audit decision times and its citations have no per-field list. Re-running it
  with the current orchestrator would give the full view.
- **Bank prefixes in account ids.** The `<bank>:<account>` ids are the agent view's opaque ids;
  the case set is shipped whole (103 and 79 ids). If the published demo should show fewer,
  the exporter could drop case accounts no tool touched (the UI already hides them).
- **No UI unit tests** beyond `tsc` and the build. The adapter logic that matters (labels,
  recommendation, audit) is in Python and tested there. `parseBundle()` repeats the
  recommendation guard.
