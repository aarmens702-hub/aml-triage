# Analyst workspace: backend service + UI (v3 step 2b, piece #3)

Built 2026-12-28 (swarm 2, agent I). The analyst's local web app: the ML-ranked alert queue, a live
investigation view fed by an AG-UI-shaped event stream, finished case files, and a review screen
that exists only when review is on (`review = none` is the default, architecture-v3). Agents only
draft: no screen, event or API says an alert is cleared or closed, and nothing is filed.

| File | What it is |
| - | - |
| `src/aml_triage/service/events.py` | The `mailo-events/1` contract: types, per-type allow-lists, `clean_payload()`, `from_audit_record()` |
| `src/aml_triage/service/alert_queue.py` | `AlertQueue.load()`: triage scores + calibrated probability + SHAP reasons, `edge_id` -> opaque `tx_id` |
| `src/aml_triage/service/runs.py` | `RunManager`: one-at-a-time worker, history, SSE fan-out, review wait, persistence; `RunOutcome`, `RunContext`, `Runner` protocol |
| `src/aml_triage/service/runners.py` | `ReplayRunner` (default, replays recorded real bundles, no model) and `GraphRunner` (wraps the LangGraph `GraphEngine`) |
| `src/aml_triage/service/app.py` | Starlette app: `/api/*` + the built UI |
| `scripts/serve.py` | Starts backend + UI on 127.0.0.1:8765 |
| `ui/src/live.ts`, `ui/src/api.ts`, `ui/src/workspace.tsx`, `ui/src/CaseView.tsx` | Event fold into a partial bundle, API client, queue / live / case-file / review screens, the shared case panels |
| `tests/test_service.py` | 17 tests (below) |

Dependencies: none added. Starlette 1.10.0, uvicorn 0.56.0 and httpx 0.29.0 are already in
`uv.lock` (through `mcp`); see Integration for pinning them as direct dependencies.

## Event schema: `mailo-events/1`

One investigation run produces one ordered stream of events. The runner (today a replay of a
recorded case, later the LangGraph workflow) calls `on_event(payload)` with a plain dict; the
service stamps the envelope, cleans the payload (allow-listed fields only, see "Hygiene") and
fans it out over SSE. Names follow AG-UI's event types in lower snake case.

### Envelope (added by the service; a runner never sets these)

| Field | Type | Meaning |
| - | - | - |
| `schema` | `"mailo-events/1"` | |
| `seq` | int | 0-based, strictly increasing per run, no gaps. Also the SSE `id:` line, so a reconnect with `Last-Event-ID` (or `?after=<seq>`) resumes exactly |
| `type` | string | one of the types below |
| `run_id` | string | opaque service id, `run-<UTC stamp>-<8 hex>` |
| `case_id` | string or null | null until `case_opened` |
| `ts` | ISO 8601 UTC | when the service received the event |
| `t_ms` | float | milliseconds since `run_started` |

### Types

The service itself emits `run_queued`, `run_started`, `review_requested`, `review_recorded`,
`run_finished` and `run_error` (a runner that sends one has it dropped); the runner emits the rest.
A runner asks for a review by awaiting `ctx.wait_for_review(request)`, which emits
`review_requested`, waits for the analyst (or the timeout) and emits `review_recorded`.

| Type | AG-UI analogue | Payload fields (all optional unless **bold**) |
| - | - | - |
| `run_queued` | (none) | `position` (0 = next), `alert_tx` |
| `run_started` | `RUN_STARTED` | **`alert_tx`**, **`review`** (`none` / `optional` / `required`), **`runner`** (`replay` / `graph`), `replay_of` (case id of the recorded bundle a replay runner plays; absent for real runs) |
| `case_opened` | `STATE_SNAPSHOT` | **`case_id`**, `case`: `{alert{tx_id, timestamp, from_account, to_account, amount, currency, payment_format}, accounts[], triage{detector_score, reranker_score, percentile, rank, of, calibrated_probability, reasons[]}}` |
| `step_started` | `STEP_STARTED` | **`step`** (a graph node: `open_case`, `triage`, `investigate`, `obligations`, `draft`, `check`, `verify`, `revise`, `vendor_screen`, `failsafe`, `recommend`, `human_review`, `finalize`), `visit`, `attempt`, `epoch` |
| `step_finished` | `STEP_FINISHED` | **`step`**, `visit`, `attempt`, `status` (`ok` / `error` / `interrupted`), `commit` (the case workspace's git commit for this step, when there is one) |
| `agent_started` | (custom; AG-UI has no agent span) | **`agent_id`**, `role`, `parent`, `chain` (token chain, list), `purpose`, `token{tools[], read_only, expires_at, hop_signed, n_accounts}` |
| `agent_finished` | (custom) | **`agent_id`**, `chain`, `status` (`OK` / `ERROR` / `CAPPED`) |
| `tool_call` | `TOOL_CALL_START`+`END`+`RESULT` in one | **`agent_id`**, **`tool`**, **`decision`** (`allow` / `deny`), `rule` (the first denying rule, null when allowed), `policy_reasons[]`, `denial[{rule, reason}]`, `chain`, `args{}` (only `account, counterparty, direction, tx_id, limit, before_tx_id, evidence_id, case_id`), `returned_tx_ids[]`, `returned_accounts[]`, `records[]` (returned transactions as `agent_tx` rows: `tx_id, timestamp, from_account, to_account, amount_paid, payment_currency, amount_received, receiving_currency, payment_format`; lets the money-flow graph grow live), `truncated`, `audit_seq`, `is_error`, `duration_ms` |
| `report_updated` | `STATE_DELTA` (snapshot per field) | any of `narrative_md`, `citations[]`, `typology{name, confidence, named_by, verifier_name, verifier_agrees, views{}}`, `recommendation`, `open_issues[{id, severity, raised_by, text}]`, `checks[]` (bundle `report.checks` rows), `verifier{checked_by, n_pass, n_fail, n_unchecked}`. Each field present **replaces** the previous value |
| `review_requested` | `CUSTOM` (interrupt) | **`recommendation`**, `recommendation_source`, `n_open_issues`, `review_mode`, `options[]` (subset of `accept`, `escalate`, `low_priority`, `skip`) |
| `review_recorded` | `CUSTOM` | **`decision`**, `approver`, `signed` (bool) |
| `run_finished` | `RUN_FINISHED` | **`status`** (`case_file_ready`), `recommendation`, `case_file` (API path of the case bundle) |
| `run_error` | `RUN_ERROR` | **`message`** (≤ 300 chars, no server paths), `step` |

Ordering guarantees the UI relies on (and `tests/test_service.py` checks):

1. `run_queued` (if it waited) < `run_started` < everything the runner emits < exactly one of
   `run_finished` / `run_error`, which is always last; the SSE stream closes after it.
2. `seq` has no gaps. A subscriber that connects late first gets the full history, then live events.
3. A `tool_call` for an agent comes after that agent's `agent_started`. `step_finished` for a step
   comes after its `step_started`.

### Hygiene (enforced by the service, whatever the runner sends)

- Only the fields listed above survive; anything else is dropped.
- These keys are removed at any depth: `is_laundering`, `laundering`, `label(s)`, `ground_truth`,
  `true_typology`, `typology_true`, `true_label`, `edge_id`, `alert_id`, `from_id`, `to_id`,
  `pattern_id` (the same list as `scripts/export_case.py`).
- The run's internal alert id (the HI-Small `edge_id`, a label leak) is masked in every string.
  The UI and the API only ever see the alert's opaque `tx_id` (`alert_tx`).
- `recommendation` is only ever `escalate_for_review` or `low_priority_for_review`; anything else
  becomes `escalate_for_review`. No event, screen or API says "cleared" or "closed".
- Free-text tool arguments (web-search queries and the like) are not part of `args`.

Malformed runner events (unknown type, missing required field, bad `decision`) are dropped and
counted (`n_dropped_events` on the run), never forwarded.

## Runner interface

```python
async def run_investigation(alert_id: int, on_event: Callable[[dict], None], ctx: RunContext) -> RunOutcome
# alert_id: the internal id the orchestrator takes (edge_id); never put it in an event
# on_event: plain function, safe from any thread; payload = {"type": ..., <fields above>}
# ctx: run_id, alert_tx (opaque), wait_for_review(request) -> {"decision", "approver", "note"}
# RunOutcome(case_id, bundle=<mailo-case-bundle/1 dict>) or RunOutcome(case_id, case_dir=<path>)
#   (case_dir is exported with scripts/export_case.py build_bundle, --tx agent_tx.parquet)
```

A runner object also has `name` (shown in the UI) and `review` (`none`/`optional`/`required`).
The finished bundle is refused (the run ends in `run_error`) if it has a forbidden key or the
internal alert id anywhere in a string. The recommendation is coerced to the two draft values.

## HTTP API (all JSON except the SSE stream; local only, no login)

| Method + path | What |
| - | - |
| `GET /api/health` | `{ok, events_schema, runner, review, busy, queued, n_alerts}`; the UI uses it to switch from the static replay page to the workspace |
| `GET /api/queue?offset&limit` | ranked alerts (limit ≤ 500): `rank, of, alert_tx, timestamp, from_account, to_account, amount, currency, payment_format, detector_score, reranker_score, percentile, calibrated_probability, reasons[{text, feature, contribution}], status, run_id, case_id, recorded`; `columns{calibrated_probability, reasons}` says which optional columns exist |
| `POST /api/investigations {"alert_tx": n}` | 202 + run (queued), 200 + the existing run if that alert is already queued/running, 404 unknown alert, 400 bad body |
| `GET /api/runs`, `GET /api/runs/{run_id}` | run records: `status` = `queued` / `running` / `awaiting_review` / `case_file_ready` / `error` |
| `GET /api/runs/{run_id or case_id}/events` (also `/api/cases/{id}/events`) | SSE: `id: <seq>` + `data: <event json>`; history first, then live; closes after the terminal event; `Last-Event-ID` or `?after=` resumes; keepalive comment every 15 s |
| `GET /api/cases` | workspace case files (newest first) plus the recorded bundles in `ui/public/cases/` |
| `GET /api/cases/{case_id}` | the case bundle (`mailo-case-bundle/1`); 409 while the run is still going |
| `POST /api/runs/{id}/review {"decision", "approver", "note"}` | only when review != none (else 409); `decision` must be one of the request's `options`; approver `[A-Za-z0-9_.:@-]{1,64}` |
| `GET /api/cases/{case_id}/decisions` | the analyst's decisions on a case file: `decision{decision, analyst, ts, note, draft_recommendation}` (latest final call) or null, `assignee`, `records[]`, `log_verified` |
| `POST /api/cases/{case_id}/decisions {"decision", "analyst", "note"}` | always on. `decision` = `escalate` / `no_further_action` / `assign` / `note`; analyst `[A-Za-z0-9_.:@-]{1,64}`; note ≤ 2,000 characters, required for `note`; 404 unknown case. Appended to `<store>/decisions.jsonl`, a hash-chained `core.audit.AuditLog`; a later call supersedes an earlier one and the history stays. `/api/cases` and `/api/queue` rows carry `decision` and `assignee` |

**Queue source.** `outputs/triage_scores.parquet` (agent H now writes `p_laundering` = the
isotonic-calibrated probability, and `reasons` = TreeSHAP structs with `text`), joined with
`agent_tx_map.parquet` (edge_id -> tx_id) and `agent_tx.parquet` (the alert's own fields). An
optional `outputs/triage_explain.parquet` keyed by `alert_id` is joined too. The calibrated column
is the first of `p_laundering, calibrated_probability, calibrated_p, p_calibrated,
calibrated_score, probability`; reasons the first of `reasons, top_reasons, shap_reasons,
reason_codes` (list of str, list of structs, or JSON). A scores file with a label column is refused;
a reason whose feature is a forbidden key is dropped; `similar_alerts` is not served. Loading
30,303 alerts takes ~0.2 s and ~210 MB RSS. The re-ranker order is the queue order.

**Runs.** One worker takes runs in submit order (8 GB laptop); the rest wait with `run_queued.position`.
Events go to `<store>/runs/<run_id>/events.jsonl` and `run.json`, bundles to
`<store>/cases/<case_id>.json` (default store `outputs/service/`). On restart, finished runs reload;
a run that was mid-flight ends with `run_error` "the service restarted during this run" (the graph
engine's own `resume` is the way to continue it; not wired, see Integration). A pending review can
time out (`--review-timeout`) to the safe default `escalate` by `system:review-timeout`.

## How to run

```bash
cd aml-triage
cd ui && npm ci && npm run build && cd ..          # once (or add --build below)
nice -n 10 uv run python scripts/serve.py          # http://127.0.0.1:8765/  (Ctrl-C stops it)
#   --review optional|required   turn the review screen on (default none)
#   --speed 4                    replay speed-up; --store DIR; --port N; --no-ui (API only)
#   --runner graph [--model haiku --digest-key-file F]   REAL agent runs through the workflow
# UI development: scripts/serve.py --no-ui, then `cd ui && npm run dev` (proxies /api to :8765)
nice -n 10 uv run pytest tests/test_service.py -q
```

The built `ui/dist/` still works as the static demo (GitHub Pages): with no backend,
`/api/health` fails and the app shows the About page and the recorded runs only. It opens on About.

## UI

Built on the GOV.UK Design System (`govuk-frontend` 6.6.0) and its caseworking extension, the
MOJ Design System (`@ministryofjustice/frontend` 13.1.0), compiled from their Sass in
`ui/src/app.scss`. Mailo is not a GOV.UK service, so it uses the generic header (no crown) and
Arial instead of the GDS Transport font, as the design system asks of other services. Pages use
its components as written: service navigation, breadcrumbs, summary lists, tables, tags, buttons,
notification banners, the error summary, details, warning text and pagination; from MOJ, page
header actions (the decision buttons), sub-navigation (the case tabs), the ticket panel (the
decision form) and the timeline (agent activity and decision history). One light theme.
The one deliberate exception: GOV.UK has no diagram component, so the case page's money picture
(`.app-flow`) and the About page's diagrams (`.app-steps`) are plain black boxes and arrows in
`app.scss`, in the design system's colours, type scale and spacing.

- **About** (`#/about`, the start page without a backend; `AboutView.tsx`): what Mailo is and
  how it is built, for developers and reviewers. Two box-and-arrow diagrams (payment to
  decision, tagged by who acts: ML, person, agents, code; and one tool call through the
  gateway), the five agents and their limits, what only a person can do, proved / tested / not
  guaranteed, the holdout health check, the headroom test that failed, and the stack. Its
  numbers come from README.md, docs/health-check.md and docs/case-and-tools.md (the alert
  count) and must be updated with them.
- **Alerts** (`#/queue`, the start page when the backend is up): alert and method, amount (the
  model scores are its tooltip), parties, date, the main model signal (the full SHAP list is the
  cell's tooltip), status (the analyst's decision when there is one), owner (only when someone
  took a case), and Investigate / Watch / View case links. Polls every 3 s while something is active.
- **Case page** (`#/case/<id>`, `#/runs/<run_id>` while it runs, `#/replay` for recorded runs):
  the alert as caption, the amount as title, the case status tag ("Awaiting decision",
  "Escalated", "No further action"), and the analyst's actions top right (Escalate, No further
  action, then Change decision and Next case; Assign to me and add a note as links). A decision
  opens a form under the header (analyst ID, reason; GOV.UK error messages) and ends on a success
  banner. Accounts are named by role on the whole page (Sender and Receiver for the alert's
  parties, then Account A, B, C... in order of money moved, ranked on a rough USD scale that is
  never shown; a live run letters them in order of appearance so names never shift); the alias
  is the tooltip. Bare 8-digit bank ids in the draft map to an account only when one case account
  has that bank. Two tabs:
  - **Summary** (`ui/src/overview.ts` builds it, `CaseOverview` renders it; tested in
    `overview.test.ts`): the agents' recommendation and a link to what needs judgement; a money
    picture (the alert, the biggest flow into the sender, the two biggest out of the sender and
    the three biggest out of the receiver, grouped by payer, payee, currency and method;
    self-transfers left out); "What stands out" (at most four ledger facts: the largest flow
    touching a party, a currency conversion by a party within an hour of the alert, a fan of 3+
    other accounts in the 24 hours before, model risk only when in the top 10% or missing);
    "Needs your judgement" (pattern disagreement with the blind re-check; problems by who raised
    them, the citation checker's or the verifier's, with their wording folded; judgement items
    with their true count, saying when an older case file cannot tell which involve the alert's
    parties; vendor hits once); "Reports owed" (the alert parties' duties grouped by party and
    report type, from `n_alert_party_duties`; other accounts' duties as one line). Folded below:
    the agents' full draft with numbered citations and sources, the money-flow graph (mounted
    when opened, and opened by any citation or account click) and every reporting duty. The
    decision history shows on the right once there is one. While a run is still going (the live
    view) the Summary shows only the money so far: no recommendation, judgement or reports.
  - **Investigation log:** one line per agent saying what it looked at in words, with its own
    calls folded under it; then every step folded (open while a run is live, for a `?step=` link,
    or after a jump from the graph) with the replay player, each agent's typology call and the
    raw scores, the workflow controls, the audit log and the case details.
  The decision buttons are off while a run is still going and on the static build (no backend).
- **Case files** (`#/cases`): status, alert, the agents' recommendation, owner, source, finished;
  "Next case" walks the files that have no decision yet.
- **Review** (only when `review != none` and a `review_requested` is pending): the in-run gate,
  unchanged.

The UI never says a case is cleared or closed (`test_ui_never_says_cleared_or_closed`); the
analyst's own call is "No further action".

Unit tests: `cd ui && npm test` (Vitest, in CI) runs `src/**/*.test.ts` against the recorded
cases in `public/cases`: the account names and the Summary's overview, with expected values read
off the ledgers by hand. `ui/.npmrc` sets `legacy-peer-deps`: npm 10 crashes on the optional
peer loop vite 8 -> @vitejs/devtools -> vitest.

Checked with Playwright (Chrome for Testing) on 2026-12-29: queue, Investigate to a finished
run, the decision form's errors, No further action with a reason, the success banner and
decision history, Investigation log, case list, 390 px width (no horizontal scroll); no console
errors.

## Tests (`tests/test_service.py`, 24)

Queue ranking, opaque ids and paging; parquet loading (tx-id mapping, reasons, label-column
refusal, forbidden reason features); the real queue (skipped without data); start validation; a full
replay run over SSE (seq has no gaps, `run_queued` < `run_started` < ... < one `run_finished`,
`agent_started` before its tool calls, steps nest, `after=` resume, case-id alias, listing,
persistence); a replay of an unrecorded alert names its source; recorded cases served without path
traversal; one-at-a-time (3 runs, max concurrency 1, order kept, duplicate start returns the same
run, positions 0/1/2); a leaky runner (labels, edge ids, service-only types, `cleared`, free-text
args, token ids) is cleaned; a bundle with an edge id and a failing runner end in `run_error`
without leaking the id or server paths; the UI source never says cleared/closed; review flow and
review timeout; restart reload; audit-record conversion and the audit tail.

## Integration (for the integration lead; I did not edit these files)

Status after the wiring round (2026-12-29, W3): items 1 and 3 are done in
`workflow/graph.py`, `assistant/orchestrator.py` and `service/runners.py`.

1. **Workflow events (done).** `GraphEngine.start(alert_id, *, on_event=None)` and
   `resume(case_id, decision=None, *, on_event=None)` take the service's `on_event`, and
   `GraphRunner` passes it straight through (no audit tailing). The engine emits `case_opened`,
   `step_started` / `step_finished` for every node (including the new `obligations` node),
   `agent_started` / `agent_finished` for every agent run and the orchestrator's duty check
   (agent `case_lead:duty-check`), one `tool_call` per gateway call with allow-listed `args`,
   `audit_seq`, the first denying `rule` and `denial[{rule, reason}]`, and for transaction tools
   the ledger line's in-case `records` (agent_tx rows, `<bank>:<account>` ids),
   `returned_tx_ids`, `returned_accounts` and `truncated`; and `report_updated` at the end. Every
   payload passes `events.clean_payload` (tested). Done 2026-12-29 (W4b): `obligations` and
   `vendor_screen` are in `STEPS` and in the UI step strip (shown once they run, like `revise`,
   so older recordings still look right), and `step_finished` may carry `commit`. Still open:
   an `obligations` field on `report_updated` (duties, judgement items, data warnings) so the
   live view shows the duty check; the engine's own
   `review_requested` / `review_recorded` are service types and are dropped (the service emits
   them through `ctx.wait_for_review`).
2. **Review (C).** When `start` returns `awaiting_review`, `GraphRunner` awaits
   `ctx.wait_for_review(review_request)` and calls `engine.resume(case_id, decision)` with
   `{decision, approver, note}` (matches `handoffs.ReviewDecision`). Signed decisions (approver
   Ed25519) are still for the review_decision audit event in `human_review`.
3. **Crash resume (done).** A new run for an alert whose case stopped part-way (no report.json,
   a checkpoint with a pending node, found through the private `case_index.jsonl`) continues it
   with `engine.resume(case_id)` and emits `case_opened` from its case.json. The run that the
   restart cut still ends in `run_error` (`service/runs.py`); starting the alert again resumes it.
4. **pyproject.** Optionally pin the transitive packages the service imports as direct deps:
   `uv add starlette==1.10.0 uvicorn==0.56.0` (and `httpx==0.29.0` to the dev group for
   `TestClient`). Same versions as the lockfile, so nothing changes today.
5. **Agent H.** `p_laundering` is shown as "Calibrated p" and labelled model output; `reasons[].text`
   is shown verbatim, `contribution` gives the ▲/▼. If H renames columns, add the name to
   `CALIBRATED_COLS` / `REASON_COLS` in `alert_queue.py`.
6. **docs/dashboard.md** could link here; its "Open items" about live views are now covered.
