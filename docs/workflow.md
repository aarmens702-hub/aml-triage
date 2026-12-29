# Investigation workflow graph (v3 step 2, first half)

`src/aml_triage/workflow/graph.py` runs an investigation as a LangGraph `StateGraph` with a
SQLite checkpointer. It is the same investigation as `Orchestrator.investigate` (docs/assistant.md):
the same agent runs in the same order, with the same prompts, tokens, caps, checker, verifier and
report. What the graph adds is checkpoints, resume after a crash, an optional human-review
interrupt and a `graph_step` record per node in the audit log.

| File | What it is |
| - | - |
| `src/aml_triage/workflow/graph.py` | `GraphEngine` (start / resume / state), `build_graph`, the nodes |
| `src/aml_triage/assistant/handoffs.py` | Pydantic handoff models, the `{path, sha256}` handoff files, the case lead's projected view |
| `src/aml_triage/assistant/orchestrator.py` | `_CaseRun` split into callable steps (`attach`, `writer_draft`, `check_and_verify`, `record_round`, `writer_revision`, `finish_writer`, `failsafe_inputs`, `recommend`, `write_report`) and a `writer_hook`; `run()` composes them as before |
| `scripts/investigate.py` | `--engine legacy` (default for now) or `--engine graph`; `--review`, `--resume`, `--decision` |
| `tests/test_workflow.py` | 19 tests with the fake SDK |
| `tests/test_wiring.py` | 34 tests for the wiring round (duty check, claim checks, sealing, live events, crash resume, W1/W2 interfaces) |

Dependencies: `langgraph` 1.3.6 and `langgraph-checkpoint-sqlite` 3.2.0 (`AsyncSqliteSaver`).

## Running it

```bash
nice -n 10 uv run python scripts/investigate.py --engine graph --alert-id 812710
# with human review on: the run stops at human_review and prints the review request
nice -n 10 uv run python scripts/investigate.py --engine graph --review required --alert-id 812710
nice -n 10 uv run python scripts/investigate.py --engine graph --resume <case_id> \
    --decision escalate --approver analyst-7
# after a crash: continue from the last checkpoint
nice -n 10 uv run python scripts/investigate.py --engine graph --resume <case_id>
```

Checkpoints are kept in `<cases_root>/workflow.sqlite` (0600), with `thread_id = case_id` and
`durability="sync"`, so each checkpoint is written before the next node starts.

## The graph

```
                 ┌──────────────────────────── typed writer result ◄────────────────────┐
                 ▼                                                                      │
open_case ─► triage ─► investigate ─(delegate(report_writer))─► [obligations] ─► draft ─► check ─► verify
                          │                                                       ▲              │
                          │                                            revise ◄───┼─ issues, ≤1 ─┤
                          │                                              └────────┘              │
                          │ (lead finished)                                                      │
                          ▼                                        (no issues / revised) ────────┘
                    [obligations] ─► vendor_screen ─► failsafe ─► recommend ─┬─(review = none)─► finalize ─► END
                                                            └─(optional/required)─► human_review ─┘
                                                                                    (interrupt)
```

`[obligations]` is the mandatory duty check. It runs once per epoch: the first time the case lead asks
for a draft (before `draft`), or right after the case lead finishes if it never asked for one. When it
already ran in this epoch, `investigate` routes straight to `draft` or `vendor_screen`.

| Node | Kind | What it does | Writes to state | Retry |
| - | - | - | - | - |
| `open_case` | deterministic | `attach()`: id check, 0700 dirs, case index (once), accounts file; `handoff/case.json` | `case_ref` | 3× on OSError |
| `triage` | deterministic | legacy drafts: pass-through (the case lead reads `triage_score` itself). Claims-first: the orchestrator's own `triage_score` read (`case_lead:triage-read`), stored in `handoff/triage_read.json` (result, hop, call count); the case lead session keeps the hop in the report's hop list and a resumed process never reads triage again (also restored from the case lead snapshot) | `triage_source`, `triage_ref` | 3× |
| `investigate` | agentic | first visit: mint the root token, start the case lead; later visits: hand the writer result to the case lead, which is waiting in its `delegate` call | `epoch`, `phase`, `task_ref` or `investigate_ref` | none (a crash starts a new epoch) |
| `obligations` | deterministic (gateway call, no model) | `_CaseRun.check_obligations()`: `reporting_obligations` through an orchestrator-run gateway, then the authenticated `case_facts.json` (duty facts + triage percentile, code output only); the typed duty check goes to `handoff/e<epoch>_obligations.json` with its hop, call count and facts | `obligations_ref`, `obligations_epoch`, `duties_checked`, `open_duties`, `needs_human_count`, `n_data_warnings` | none (re-running it is safe: the tool is idempotent) |
| `draft` | agent (writer) | writer run with a fresh hop; the writer's input carries the duty check | `draft_ref`, `draft_schema_ok` | none |
| `check` | deterministic | citation checker on the draft read back from `draft_ref`, plus the duty, `ref:` and model-output claim rules | `check_ref`, `check_ok`, `n_check_issues` | 3× |
| `verify` | agent (verifier) | verifier run with a fresh hop; issue list | `verify_ref`, `issues_ref`, `n_writer_issues`, `writer_issue_kinds` | none |
| `revise` | agent (writer) | the one revision round (`revisions` lives in state, so the cap survives a resume) | `draft_ref`, `revisions` | none |
| `vendor_screen` | deterministic (gateway calls, no model) | `_CaseRun.screen_vendor()`: the alert's two parties with the outside vendor over A2A (docs/a2a.md), one fresh gateway session and one 5-minute `vendor_screen` hop per party (holder `case_lead:vendor-screen`, no launch taint). The untrusted reply goes to `handoff/screening.json` and the report, never to an agent. Not configured / unreachable / refused: `unavailable` + a `vendor_screening_unavailable` data warning; it never blocks. A hit is an open issue (escalates) | `vendor_ref`, `vendor_epoch`, `vendor_status` | none |
| `failsafe` | deterministic | open issues (a vendor hit included), the case lead's triage result, `draft_saved` | `failsafe_ref`, `n_open_issues`, `triage_percentile` | 3× |
| `recommend` | deterministic + one gateway call | the fail-safe rules over the case lead's recommendation (duty rules included; a missing percentile counts as top decile); a low-priority recommendation that survives them is asked of the gateway (`recommend_low_priority`, holder `case_lead:low-priority`, not read-only, 5 min, `--case-facts --recommendation-tool`); a denial or an unreachable gateway escalates (`policy:<rule ids>`). Then the run's keys and root token end | `recommendation`, `recommendation_source`, `low_priority_ref` | 3× |
| `human_review` | interrupt | only if `review != none`; one `interrupt()` with a typed `ReviewRequest` | `review` | n/a |
| `finalize` | deterministic | memory seal, audit summary + head anchor, report.json / report.md, then the memory v2 seal | `report_ref` | 3× |

### The duty check (`obligations`)

- **How it is called.** `_CaseRun.check_obligations` mints a hop from the root token for holder
  `case_lead:duty-check` with signed role `case_lead`, tools `[reporting_obligations]`,
  read-only, 30 min. It starts a gateway (`--upstream` = the obligations server only:
  `--case-dir <case_dir> --log <case_dir>/ledger/obligations.jsonl`), calls the tool once over
  MCP (no model), and deletes the token file. The hop is in `report.json.hops`, the delegation and
  the tool call are in the audit log, and the call counts toward `every_call_audited`
  (`_CaseRun.direct_calls`). Cedar's `role-obligations-read` permits it as the case lead.
- **The typed result** (`assistant/duties.py`, `summarise`): `ran`, `duties_checked`, `status`,
  `open_duties`, `needs_human_count`, `n_data_warnings`, `duties[]` (`id, cite, duty,
  transaction_ids, total_cad, deadline`), `needs_human[]`, `data_warnings[]`, `not_evaluated[]`,
  `input_sha256`, `checker_sha256`, `amlrules_version`, `error`, `decision`, `audit_seq`,
  `agent_id`. A denial, a tool error, or a gateway that does not start gives
  `duties_checked: false` with the reason in `error`.
- **Decision 1.** Only real open duties and judgement items (`window_straddle`) block.
  `eftr_international_unknown` and `scope_incomplete` are data warnings: shown in the report,
  never blocking. A server that still lists them under `needs_human` has them moved.
- **Who sees what.** The writer gets `duties.writer_view` (duties with `rule:<id>`, judgement-item
  kinds, data-warning kinds); the verifier gets `duties.verifier_view` (duty ids, tx ids, totals,
  kinds; no triage, no agent text); the case lead gets `duties.lead_view` inside the writer result
  (`duties_checked`, `open_duties`, `needs_human`, `n_data_warnings`, `duty_ids`).
- **Fail-safe.** After the citation-check rule: a case lead `low_priority_for_review` becomes
  `escalate_for_review` with `fail_safe:duties_not_checked` (no check, or it failed) or
  `fail_safe:reporting_duties` (open duties or judgement items).
- **Report.** `report.json.obligations` holds the whole check; `report.md` has a "Reporting
  duties" section listing duties, judgement items and data warnings ("NOT CHECKED" when it
  did not run).

### Seal (memory v2)

`finalize` (and legacy `run()`) call `_CaseRun.close_case()` after report.json is written:
`EntityGraph.ingest_ledger(<case_dir>/ledger, case_id, accounts)`, then
`EpisodeStore.seal_and_record(MemoryStore, case_dir, review_mode=..., analyst_decision=...)`.
The outcome goes to `<case_dir>/case_close.json` (not report.json, whose hash the episode pins).
An existing episode is kept (`already_recorded: true`), so a retried finalize does not record a
second one. Errors are recorded there and never fail the case. Off when `seal_memory` or
`close_case` is off.

### Why the writer loop goes back into `investigate`

The case lead is agentic. It calls `delegate(report_writer)` in the middle of its own run and
uses the typed result (checker ok, open-issue count and kinds) for `save_draft` and its
recommendation. Running the writer after the case lead finished would change what the case lead does. So the
case lead's SDK query stays open: `_CaseRun.writer_hook` makes the `delegate` call wait on a future, the
`investigate` node returns, `draft` → `check` → `verify` → (`revise` → `check` → `verify`) run as
nodes, and the next `investigate` visit resolves the future with the same typed result the legacy
`_write_and_verify` returns. The case lead then saves the draft and finishes. A case lead that delegates to
the writer twice goes round the loop twice.

The open case lead session is the only process-local part. If the process dies while it is open
(anywhere from the first `investigate` until the case lead finishes), a resume starts a new *epoch*:
`investigate` restarts the case lead session from scratch. This is option (a) from
docs/research/workflows-durable-workspaces.md ("re-run the node, about 2 min"). The report and
its audit summary then cover the epoch that finished. The earlier epoch's records stay in the
audit log. Once the case lead has finished, everything the later nodes need is in
`handoff/e<epoch>_investigate.json`, so a crash after that point re-runs no agent.

## State rules

- **State holds typed fields and `{path, sha256}` references only.** Free text (the case lead's task
  for the writer, drafts, issue texts, the verifier's output, review notes) is written to
  `<case_dir>/handoff/*.json` (atomic, 0600, `{schema_version, kind, data}`). Nodes read it back
  through `read_handoff`, which checks the hash and the kind, so an edited handoff stops the run
  (`HandoffIntegrityError`).
- **No tokens in state, checkpoints or handoffs.** The root token is minted when an epoch starts
  and is held only in process memory. Every agent run inside a node mints its own fresh signed
  hop, passed to its gateway by a 0600 file as before. A test checks that none of the run's five
  tokens appears in the SQLite file or in any handoff file.
- `revisions`, `writer_n` and `epoch` live in state, so the caps survive a resume. The delegation
  cap (6) is enforced by the case lead's `delegate` as before.

## Handoff models (`assistant/handoffs.py`)

One Pydantic model per agent output (`LeadOutput`, `AnalystOutput`, `PatternOutput`,
`WriterDraft`, `VerifierOutput`). `output_schema(role)` generates the structured-output JSON
schema, and a test pins it to the hand-written schema in `agents.py`. All five are currently
equal, so `agents.py` can switch to `handoffs.output_schema` in one line. Free-text fields carry
`x-untrusted`. `project(role, output)` drops them (a list becomes `n_<field>`), and
`handoffs.lead_view` gives the same result as `agents.lead_view` (also tested). `ReviewRequest`
and `ReviewDecision` type the interrupt and the analyst's answer. The graph validates each draft
against `WriterDraft` (`draft_schema_ok`) but does not reject one that fails, because legacy does
not.

## Audit

Every node attempt appends `{"type": "graph_step", "node", "visit", "attempt", "epoch",
"checkpoint_id", "engine": "langgraph"}` to the case's hash-chained `audit.jsonl` before its side
effects. `attempt` is counted from the audit log itself, so a retry after a crash shows as
attempt 2 and is never hidden. `investigate` events also carry `action` (`start_lead` /
`return_writer_result`). `human_review` adds a `review_decision` event (decision, approver,
`signed: false`). `graph_step` events are not tool calls or delegations, so `every_call_audited`
and the delegation count work as before.

## Retry safety of side effects

| Side effect | On a retried node |
| - | - |
| handoff files | content-addressed: the same content is a no-op, a change is an atomic replace |
| case index line | written once per case id |
| memory seal | `seal_case` is a no-op on a sealed case |
| audit head anchor | skipped when `(log, seq, hash)` is already anchored. A retried `finalize` records its own `graph_step` first, so it anchors the new head, and the earlier anchor still verifies |
| report.json / report.md | overwritten |
| `save_draft`, `memory_write` | done by agents inside the case lead session. They run again only when that session restarts (a crash while it was open), never on a crash after it |

## Review modes

`review = none | optional | required`, default `none` (docs/architecture-v3.md: human review is
optional). With `none` the graph never interrupts. With `optional` or `required`, `human_review`
interrupts with a `ReviewRequest`, and `resume(case_id, decision)` answers it. `skip` is accepted
only when the mode is `optional`. The decision is recorded in `report.json.workflow.review` and in
the audit log. The system's recommendation is not changed. Agents still never file or close
anything.

## Live events (`on_event`)

`GraphEngine(..., on_event=callback)`, or per call `start(alert_id, on_event=...)` /
`resume(case_id, decision, on_event=...)`, emits the runner block of `mailo-events/1`
(docs/workspace-app.md) as plain dicts: `case_opened` (alert's whitelisted fields, accounts),
`step_started` (`step`, `visit`, `attempt`, `epoch`) and `step_finished` (`status` `ok` /
`error` / `interrupted`) for every node, `agent_started` (agent id, role, parent, chain, purpose,
token tools / read-only / expiry / `hop_signed` / `n_accounts`) and `agent_finished` (`OK` /
`ERROR` / `CAPPED`) for every agent run and the duty check, `tool_call` for every gateway call
(decision, first denying rule and `denial[{rule, reason}]`, policy reasons, chain, allow-listed
`args`, `audit_seq` linked to the audit record, `is_error`, `duration_ms`, and for transaction
tools the ledger line's in-case `records` as `agent_tx` rows with `<bank>:<account>` ids plus
`returned_tx_ids`, `returned_accounts`, `truncated`), `review_requested` (with `options`; `skip`
only when review is `optional`), `review_recorded`, and `report_updated` (recommendation,
citations, typology, open issues) when the case file is ready. The service adds the envelope
(`seq`, `run_id`, `ts`) and the `run_*` events itself. Events hold typed fields only, never
tokens or free text (`ToolCall.args` keeps only the allow-listed keys), and a callback that raises
never stops a case. `service/runners.py` `GraphRunner` passes the service's `on_event` straight
through.

**Crash resume in the service.** `GraphRunner` first looks for an unfinished case of the same
alert (the private `case_index.jsonl`, no report.json, a checkpoint with a pending node). If there
is one it emits `case_opened` from that case's case.json and calls `engine.resume(case_id)`
instead of opening a new case. A finished case is never resumed.

## Workspace commits, identity and session taint (swarm 3, wired 2026-12-29)

- **Workspace.** `attach()` runs `workspace.init_workspace(case_dir)` (dirs + git repo). Every
  finished node attempt (`ok` or `interrupted`) is `workspace.commit_step(case_dir, node, attempt,
  checkpoint_id, visit=...)`, then a `workspace_commit` audit event (it lands in the next step's
  commit). A git failure is audited with `error` and never fails the case. `step_finished`
  carries `commit`; `workspace.step_diff(case_dir, commit)` is the per-step diff.
- **Identity.** `_mint_root` (once per epoch, and again in a resumed process that needs a hop)
  opens `auth.run_keys(run_id, keyring=<case_dir>/keyring.json)`: the case lead signs hops with a
  fresh in-memory key, audited as `key_registered`. The root carries `txn=run_id`,
  `scope=aml_investigation`, `requesting_workload=orchestrator`, `audience=aml-triage` and
  `rctx{trigger, alert_tx}`. Every gateway gets `--agent-keyring`, `--revocations
  <case_dir>/revoked.jsonl` and `--txn <run_id>`. Each hop is revoked (and audited) when its run
  or one-call gateway ends; `recommend` (or `_drive`'s `finally`) closes the run keys and
  revokes the root. Hops, the duty check, the vendor calls and the gate are re-applied after a
  `restore` from their handoffs (`apply_obligations`, `apply_vendor`, `apply_low_priority`).
- **Session taint.** The gateway taints a session on every untrusted read. An agent's gateway
  also starts tainted (`--session-taint upstream`) when its own input carries tainted content:
  the specialists when the case lead's session is tainted (their task is the case lead's text), the
  writer when the case lead, transaction analyst or pattern specialist was, the verifier when the writer was or a
  cited record carries memo text. The case lead and the orchestrator's one-call gateways start clean.
  Per-run taint is in `report.json` (`session_taint`) and in the case lead session snapshot.

## Not done yet (next half of step 2)

- No `op_id` on `save_draft` / `memory_write`. This only matters when a new epoch starts
  after a crash. It needs the evidence and memory servers (owned elsewhere).
- Review decisions are not signed yet (v3 phase 4: the analyst's Ed25519 key).
- Checkpoints are not pruned. The plan node comes later (component upgrades §5).
- `--engine graph` is not the default yet.
- `episode_reflect` (the case lead's one reflection after seal) is not wired: no case lead run follows the
  seal.
- In claims mode the `triage` node's read happens before the case lead session, so its hop and audit
  record fall outside that session's audit window and hop list (a resumed process reads once more).
