# Investigation workflow graph (v3 step 2, first half)

`src/aml_triage/workflow/graph.py` runs an investigation as a LangGraph `StateGraph` with a
SQLite checkpointer. It is the same investigation as `Orchestrator.investigate` (docs/assistant.md):
the same agent runs in the same order, with the same prompts, tokens, caps, checker, verifier and
report. What the graph adds is checkpoints, resume after a crash, an optional human-review
interrupt and a `graph_step` record per node in the audit chain.

| File | What it is |
| - | - |
| `src/aml_triage/workflow/graph.py` | `GraphEngine` (start / resume / state), `build_graph`, the nodes |
| `src/aml_triage/assistant/handoffs.py` | Pydantic handoff models, the `{path, sha256}` handoff files, the lead's projected view |
| `src/aml_triage/assistant/orchestrator.py` | `_CaseRun` split into callable steps (`attach`, `writer_draft`, `check_and_verify`, `record_round`, `writer_revision`, `finish_writer`, `failsafe_inputs`, `recommend`, `write_report`) and a `writer_hook`; `run()` composes them as before |
| `scripts/investigate.py` | `--engine legacy` (default for now) or `--engine graph`; `--review`, `--resume`, `--decision` |
| `tests/test_workflow.py` | 19 tests with the fake SDK |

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
                 ┌──────────────────── typed writer result ◄────────────────────┐
                 ▼                                                              │
open_case ─► triage ─► investigate ──(lead calls delegate(report_writer))──► draft ─► check ─► verify
                          │                                                     ▲                │
                          │                                          revise ◄───┼── issues, ≤1 ──┤
                          │                                            └────────┘                │
                          │ (lead finished)                                                      │
                          ▼                                       (no issues / revised) ─────────┘
                       failsafe ─► recommend ─┬─(review = none)──────────────► finalize ─► END
                                              └─(optional/required)─► human_review ─┘
                                                                     (interrupt)
```

| Node | Kind | What it does | Writes to state | Retry |
| - | - | - | - | - |
| `open_case` | deterministic | `attach()`: id check, 0700 dirs, case index (once), accounts file; `handoff/case.json` | `case_ref` | 3× on OSError |
| `triage` | deterministic | pass-through for now (see "Not done yet") | `triage_source` | 3× |
| `investigate` | agentic | first visit: mint the root token, start the lead; later visits: hand the writer result to the lead, which is waiting in its `delegate` call | `epoch`, `phase`, `task_ref` or `investigate_ref` | none (a crash restarts the lead span) |
| `draft` | agent (writer) | writer run with a fresh hop | `draft_ref`, `draft_schema_ok` | none |
| `check` | deterministic | citation checker on the draft read back from `draft_ref` | `check_ref`, `check_ok`, `n_check_issues` | 3× |
| `verify` | agent (verifier) | verifier run with a fresh hop; issue list | `verify_ref`, `issues_ref`, `n_writer_issues`, `writer_issue_kinds` | none |
| `revise` | agent (writer) | the one revision round (`revisions` lives in state, so the cap survives a resume) | `draft_ref`, `revisions` | none |
| `failsafe` | deterministic | open issues, the lead's triage result, `draft_saved` | `failsafe_ref`, `n_open_issues`, `triage_percentile` | 3× |
| `recommend` | deterministic | the fail-safe rules over the lead's recommendation | `recommendation`, `recommendation_source` | 3× |
| `human_review` | interrupt | only if `review != none`; one `interrupt()` with a typed `ReviewRequest` | `review` | n/a |
| `finalize` | deterministic | memory seal, audit summary + head anchor, report.json / report.md | `report_ref` | 3× |

### Why the writer loop goes back into `investigate`

The case lead is agentic. It calls `delegate(report_writer)` in the middle of its own run and
uses the typed result (checker ok, open-issue count and kinds) for `save_draft` and its
recommendation. Running the writer after the lead finished would change what the lead does. So the
lead's SDK query stays open: `_CaseRun.writer_hook` makes the `delegate` call wait on a future, the
`investigate` node returns, `draft` → `check` → `verify` → (`revise` → `check` → `verify`) run as
nodes, and the next `investigate` visit resolves the future with the same typed result the legacy
`_write_and_verify` returns. The lead then saves the draft and finishes. A lead that delegates to
the writer twice goes round the loop twice.

The open lead session is the only process-local part. If the process dies while it is open
(anywhere from the first `investigate` until the lead finishes), a resume starts a new *epoch*:
`investigate` restarts the lead span from scratch. This is option (a) from
docs/research/workflows-durable-workspaces.md ("re-run the node, about 2 min"). The report and
its audit summary then cover the epoch that finished. The earlier epoch's records stay in the
audit chain. Once the lead has finished, everything the later nodes need is in
`handoff/e<epoch>_investigate.json`, so a crash after that point re-runs no agent.

## State rules

- **State holds typed fields and `{path, sha256}` references only.** Free text (the lead's task
  for the writer, drafts, issue texts, the verifier's output, review notes) is written to
  `<case_dir>/handoff/*.json` (atomic, 0600, `{schema_version, kind, data}`). Nodes read it back
  through `read_handoff`, which checks the hash and the kind, so an edited handoff stops the run
  (`HandoffIntegrityError`).
- **No tokens in state, checkpoints or handoffs.** The root token is minted when an epoch starts
  and is held only in process memory. Every agent run inside a node mints its own fresh signed
  hop, passed to its gateway by a 0600 file as before. A test checks that none of the run's five
  tokens appears in the SQLite file or in any handoff file.
- `revisions`, `writer_n` and `epoch` live in state, so the caps survive a resume. The delegation
  cap (6) is enforced by the lead's `delegate` as before.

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
| `save_draft`, `memory_write` | done by agents inside the lead span. They run again only when the lead span restarts (a crash while it was open), never on a crash after it |

## Review modes

`review = none | optional | required`, default `none` (docs/architecture-v3.md: human review is
optional). With `none` the graph never interrupts. With `optional` or `required`, `human_review`
interrupts with a `ReviewRequest`, and `resume(case_id, decision)` answers it. `skip` is accepted
only when the mode is `optional`. The decision is recorded in `report.json.workflow.review` and in
the audit chain. The system's recommendation is not changed. Agents still never file or close
anything.

## Live events (`on_event`)

`GraphEngine(..., on_event=callback)` emits the runner block of `mailo-events/1`
(docs/workspace-app.md) as plain dicts: `case_opened` (alert's whitelisted fields, accounts),
`step_started` (`step`, `visit`, `attempt`, `epoch`) and `step_finished` (`status` `ok` /
`error` / `interrupted`) for every node, `review_requested` (with `options`; `skip` only when
review is `optional`), `review_recorded`, and `report_updated` (recommendation, citations,
typology, open issues) when the case file is ready. The service adds the envelope (`seq`,
`run_id`, `ts`) and the `run_*` events itself. Events hold typed fields only, never tokens, and a
callback that raises never stops a case. `agent_started` / `agent_finished` / `tool_call` are not
emitted yet: they need a hook in `_CaseRun._run` / `_tool_span` (next step).

## Not done yet (next half of step 2)

- `triage` is a pass-through. The lead still reads `triage_score` inside `investigate`, and the
  fail-safe uses that tool result, as in legacy. Making it a real gateway call adds a hop and an
  audit record, which is a report change, so it is left for later.
- No `op_id` on `save_draft` / `memory_write`. This only matters when the lead span restarts
  after a crash. It needs the evidence and memory servers (owned elsewhere).
- Review decisions are not signed yet (v3 phase 4: the analyst's Ed25519 key).
- Checkpoints are not pruned. Per-case workspace, git commit per node and the plan node come
  later (v3 #2, component upgrades §5).
- `--engine graph` is not the default yet.
