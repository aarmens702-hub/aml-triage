# Investigation agents and orchestrator (Mailo v2, phase 2B)

ML triages, agents investigate and draft, a person decides (docs/archive/assistant-plan.md). This phase
builds the agent team on the **Claude Agent SDK (Python)**, behind the phase 1 gateway, tokens,
Cedar and audit log, with the phase 2A case and tool servers and the phase 3 memory server.

| File | What it is |
| - | - |
| `src/aml_triage/assistant/orchestrator.py` | `investigate(alert_id) -> CaseResult`: opens the case, mints and attenuates tokens, starts one gateway per agent, runs each agent, the writer/verifier loop, report.json/report.md, audit summary, memory seal. |
| `src/aml_triage/assistant/agents.py` | Roles: tools, upstream servers, turn budgets, output schemas, prompts, task messages. |
| `src/aml_triage/assistant/prompts/*.md` | One system prompt per role, plus shared typology and memory sections. |
| `src/aml_triage/assistant/checker.py` | Deterministic citation checker (no model), plus the duty, `ref:` and model-output claim rules. |
| `src/aml_triage/assistant/shapes.py`, `prompts/*_claims.md` | Claims-first drafts behind `claims_first` (typed claims checked by code, per-claim verifier verdicts, typology self-consistency): docs/claims.md. |
| `src/aml_triage/assistant/duties.py` | The mandatory duty check's typed result, what the writer / verifier / case lead see of it, and the fail-safe rule. |
| `src/aml_triage/assistant/sdk_runner.py` | One clean SDK query per agent run (subscription only, no ambient context). |
| `scripts/investigate.py` | CLI. |
| `tests/test_assistant.py`, `test_assistant_checker.py`, `test_assistant_gateway.py`, `test_assistant_fakes.py` | 35 tests (fake SDK layer, checker, integration with real gateway processes). |
| `tests/test_security_review.py` | 61 regression tests for docs/security-review.md (checker, case lead view, verifier input, taint, redaction, PII detector, triage fail-safe, case ids, files, audit anchor). |

Dependency added: `claude-agent-sdk==0.2.193` (`uv add claude-agent-sdk`). It bundles Claude Code
2.1.346, which is what the runs use unless `--cli-path` is given.

## Running it

```bash
cd aml-triage
nice -n 10 uv run python scripts/investigate.py --alert-id 812710 [--model haiku]
```

Output in `outputs/cases/<case_id>/`: `report.json`, `report.md`, `case.json` (2A), `ledger/`
(the transaction tools' evidence ledgers), `draft.json` (the case lead's `save_draft`), `audit.jsonl`
(every gateway decision and every delegation, hash-chained), `traces.jsonl` (OTel spans) and
`runs/<seq>_<role>_<purpose>/` (`transcript.jsonl`, `options.json`, `stderr.txt`) per agent run.

Options: `--model`, `--key-dir`, `--cases-root`, `--max-delegations` (default 6), `--cli-path`,
`--digest-key-file` (recommended for real runs: HMAC audit digests).

## The team

| Role | Kind | Tools (through its gateway) | Upstreams its gateway fronts | Token |
| - | - | - | - | - |
| case_lead | LLM | triage_score, list_evidence, get_evidence, save_draft, memory_search/get/write, reporting_obligations, memory_facts, graph_neighbours, graph_paths, graph_crosscase, episode_search, reference_search/get; plus `delegate` (in-process) | triage, evidence, memory (trusted session, `--graph-candidates`), obligations | writable |
| transaction_analyst | LLM | account_summary, list_transactions, counterparties, get_transaction, memory_search/get/write, reporting_obligations, the 6 analytics tools, memory_facts, graph_neighbours, graph_paths, graph_propose_edge, reference_search/get | tx (ledger `ledger/transaction_analyst.jsonl`), memory (untrusted), obligations (`ledger/obligations.jsonl`), analytics | writable (memory notes, edge candidates) |
| pattern_specialist | LLM | list_evidence, get_evidence, memory_search/get/write, case_timeline, flow_summary, structuring_scan, memory_facts, graph_neighbours, graph_paths, graph_propose_edge, episode_search, reference_search/get | evidence, memory (trusted, `--graph-candidates`), analytics | writable (memory notes, edge candidates) |
| report_writer | LLM | list_evidence, get_evidence, memory_search/get, memory_facts, reference_search/get | evidence, memory (untrusted) | read-only |
| verifier | Python checker + LLM | list_evidence, get_evidence, the 4 tx tools, memory_search/get, reporting_obligations, the 6 analytics tools, graph_neighbours, graph_paths, reference_search/get | evidence, tx (its own ledger under `runs/`, not evidence), memory (untrusted, no graph candidates), obligations (its own log under `runs/`), analytics | read-only |
| (orchestrator) duty check | code, no model | reporting_obligations only | obligations (`ledger/obligations.jsonl`) | read-only, holder `case_lead:duty-check`, role `case_lead` |

The non-memory tools of each role equal `core.policy.ROLE_TOOLS` (tested), and every memory v2
tool a role holds is permitted by `policies/memory-v2.cedar` (tested by calling each one through
the real gateway). The verifier never holds `triage_score`, `episode_search`, `graph_crosscase`
or `memory_facts`, and its gateway fronts no triage server. `episode_reflect` is granted to no
role yet (no case lead run follows the seal).

Cedar (`roles.cedar`, `memory.cedar`) narrows each call further: for example the verifier may only
read `bank_knowledge` in memory, and only the transaction analyst writes customer facts. The report writer
gets no `memory_write`, because `memory.cedar` gives it no write permit; granting it would widen
the token and make it non-read-only for nothing.

Each role's output is structured (`output_format` JSON schema, `agents.py`): the transaction analyst returns
accounts, flows, a candidate typology and cited tx ids; the specialist a typology, confidence and
supporting ids; the writer a typology, a narrative with `[tx:ID]` citations and `cited_evidence`
(the fields it states per cited id); the verifier its own typology, issues and checked ids; the
case lead the recommendation, typology, a summary and key ids.

## Tokens: one root, one signed hop per agent run

```
Authority ──mint──> root (holder case_lead, role case_lead, all 11 case tools, case accounts, 2 h)
                     │  held only by the orchestrator process
                     ├─ hop, signed by case_lead's key ─> case_lead      (its own 7 tools)
                     ├─ hop, signed by case_lead's key ─> transaction_analyst (7 tools, 30 min)
                     ├─ hop, signed by case_lead's key ─> pattern_specialist  (5 tools, 30 min)
                     ├─ hop, signed by case_lead's key ─> report_writer       (4 tools, read-only)
                     └─ hop, signed by case_lead's key ─> verifier            (8 tools, read-only)
```

- **Delegation authority is not use authority.** The root holds every tool any agent may need,
  so the case lead can delegate the transaction analyst's tools; but the case lead's own connection gets a self-hop
  with only the case lead's tools. So the case lead can ask for transactions to be read, and cannot read
  them itself. Tested three ways: not offered by its gateway, denied when called anyway (its
  gateway fronts no transaction server: `unknown-tool`), and `tool_not_allowed` at the token.
- Every hop is a Biscuit third-party block signed with the case lead's agent key
  (`attenuate(..., signer=lead_key, role=<role>)`), so the chain is `[case_lead, <role>]` with
  `hop_signed == (True,)`, and the role Cedar sees is the signed `role` fact (2A's identity
  change). Gateways run with signed hops required.
- Each run gets a **fresh** hop (the writer's revision and each verifier pass included), recorded
  in report.json (`hops`: token id, chain, tools, read-only, expiry; never the token) and as a
  `delegation` event in the case's audit log.
- **How the token reaches the gateway.** The orchestrator writes it to a 0600 file in a private
  temp dir (mode 0700) and passes `--token-file`. It is deleted when the run ends. Not the
  `env` of the MCP config: the SDK passes the MCP config to the CLI as a command-line argument,
  so a token there would be visible in `ps` to other users. The model has no file tools, and the
  case lead's MCP config holds only its own token path.

## Delegation

The case lead's `delegate(role, task)` is an in-process SDK tool (`create_sdk_mcp_server`) whose
handler calls `_CaseRun.delegate` in the orchestrator. It:

- accepts only `transaction_analyst`, `pattern_specialist`, `report_writer` (enum in the tool
  schema, checked again in Python); the verifier is not delegable, because it runs on every draft
  and the case lead must not be able to skip it;
- caps delegations (`--max-delegations`, default 6); later calls return "budget used up";
- serialises specialists (one at a time, for the 8 GB laptop), even if the model issues
  parallel tool calls;
- returns only typed, non-free-text fields to the case lead (`agents.lead_view`;
  docs/security-review.md, finding 2). From the transaction analyst: in-case account ids with an enum role,
  flows (in-case accounts, count, total, enum currency, tx ids), the candidate typology and cited
  ids. From the specialist: typology, confidence and supporting ids. From the writer: typology,
  cited ids, `checker_ok`, the verifier's typology, `revised`, `n_open_issues` and
  `open_issue_kinds`. Summaries, notes, gaps, reasoning, the narrative and issue texts are never
  passed to the case lead; the narrative goes into report.json directly. Specialists read
  attacker-controlled text, and the case lead runs a trusted memory session and makes the
  recommendation.

What each specialist sees: the alert (whitelisted fields only, never labels or scores, see
`agents.describe_alert`), the case lead's task text, and for the writer the transaction analyst's and specialist's
structured outputs.

## Verification (ELMI's design, cited)

Fu, "ELMI: Evidence-Ledger Multi-agent Investigation for AML", Preprints.org 202610.1948 (Oct
2026); notes in docs/archive/elmi-notes.md. We borrow three pieces: the evidence ledger that drafts may
cite from, a deterministic field checker, and a verifier.

1. **Evidence ledger.** The transaction server logs each call's returned ids to
   `ledger/<agent>.jsonl`. Evidence = those ids plus the alert, kept only if
   both accounts are in the case (the evidence server's rule, re-implemented in
   `_ledger_ids` so the checker and `list_evidence` agree). The verifier's own queries go to a
   ledger under `runs/`, so they never become evidence.
2. **Deterministic checker** (`checker.py`, plain Python):
   - every `[tx:ID]` in the narrative and every `cited_evidence` id must be in the evidence, and
     the record must exist (past-only view);
   - citations must be well formed, with ASCII digits only;
   - every narrative citation needs a `cited_evidence` entry, and each id may appear there only
     once (`duplicate_citation`);
   - each entry must state at least one field (`no_fields_stated`). Every stated field must be
     well formed (the writer schema's patterns and enums, `malformed_field`) and equal the record
     (amounts within 0.01);
   - in each narrative sentence that cites a record, account ids and amounts must match the
     records cited in that sentence (`narrative_mismatch`; the heuristic is documented in
     `checker.py`);
   - the typology must be a known label.
3. **LLM verifier.** Sees the alert and, for each cited id the checker compared, the
   well-formed fields the draft states (`CheckResult.verified_entries`: one entry per id, rebuilt
   by the checker, never the writer's raw entries). Never the narrative, the writer's or
   transaction analyst's reasoning, the claimed typology, or any label. It re-queries the records itself and
   names the typology on its own; the orchestrator compares it with the draft's in Python.
4. **One revision round.** Any checker issue, verifier issue or typology disagreement goes back to
   the writer once (with the previous draft and the issue list), then checker and verifier run
   again. What remains becomes `open_issues` in report.json.

## The mandatory duty check and the claim rules (wiring round, 2026-12-29)

Before the first draft (or after the case lead, if it never asks for one), the orchestrator calls
`reporting_obligations` through its own gateway with a one-tool hop (docs/workflow.md, "The duty
check"). The typed result goes to the writer (cite duties as `rule:<id>`), the verifier (duty
facts only), the case lead (counts and ids in the writer result), the checker, the fail-safe and
`report.json.obligations` / the report.md "Reporting duties" section. Data warnings
(`eftr_international_unknown`, `scope_incomplete`) are reported and never block (decision 1).

The checker adds, on top of the ledger checks (patterns in `checker.py`):

- `unsupported_no_duty_claim`: a sentence saying there is no reporting duty ("no reporting duty",
  "no LCTR is required", "not reportable", "does not trigger an LCTR", ...) when the duty check
  found duties or judgement items, or did not run. Structuring language ("just below the
  10,000 threshold") is not such a claim.
- `duty_claim_without_rule` / `unknown_rule`: "is reportable" without a `rule:<id>`, or a
  `rule:<id>` that is not a duty of this case's check.
- `unknown_reference` / `unchecked_reference`: a `ref:<doc>#<section>` that does not resolve in
  the reference store (`ReferenceStore.check_citations`), or any `ref:` when no index is built.
- `model_output_as_evidence` / `model_output_citation`: a sentence that cites a record, rule or
  reference and leans on triage scores, model or SHAP reasons, the calibrated probability or
  similar alerts; or a bracketed citation of them. Uncited context sentences may mention them.

Each issue goes back to the writer once and, if it remains, becomes an open issue (escalation).

## The recommendation (never clear or close)

`report.json.recommendation` is `escalate_for_review` or `low_priority_for_review`: a queue
position for a human. The case lead's schema allows only these two, and the orchestrator applies a
deterministic fail-safe on top (`recommendation_source` says which applied):

- no valid case lead recommendation -> `escalate_for_review` (`fail_safe:no_valid_lead_recommendation`);
- no draft, or the final draft fails the citation check -> escalate
  (`fail_safe:draft_failed_citation_check`);
- the duty check did not run or failed -> escalate (`fail_safe:duties_not_checked`); it found
  open duties or judgement items -> escalate (`fail_safe:reporting_duties`). Data
  warnings never escalate on their own;
- any open issue -> escalate (`fail_safe:open_issues`);
- the case lead says `low_priority_for_review` but the triage `reranker_percentile` is at or above
  `agents.FAILSAFE_TRIAGE_PERCENTILE` (90.0, the top 10% of alerts;
  `OrchestratorConfig.failsafe_triage_percentile`, `None` turns it off), or is missing ->
  escalate (`failsafe_triage`; `policy.triage_top`, the same answer the gateway gives). The
  percentile comes from the case lead's own `triage_score` call (the tool result, which the model
  cannot change). The threshold is written into report.json (`failsafe_triage_percentile`);
- a low-priority recommendation that survives all of the above must also pass the gateway:
  the orchestrator rewrites the authenticated `case_facts.json` (duty facts + percentile) and calls
  `recommend_low_priority` through a fresh gateway (`--case-facts ... --recommendation-tool`,
  hop holder `case_lead:low-priority`, not read-only, 5 min). Cedar (`policies/low-priority.cedar`)
  decides; a denial or a gateway that does not start escalates with source `policy:<rule ids>`
  (`report.json.low_priority_gate`). Python stays the second line.

`validate_report` refuses to write a report with any other value. No role holds `close_alert`,
`file_report` or a communication tool, and `draft-only.cedar` forbids them anyway.

## Swarm-3 pieces in the live path (2026-12-29)

| Piece | What the orchestrator does | report.json |
| - | - | - |
| Workspace (docs/workspace.md) | `init_workspace` in `attach()`; gateways get `--case-dir` / `--offload-bytes`; transaction analyst gets `ws_read`/`ws_write`, verifier `ws_read` (`workspace` upstream, `--read-results`, verifier `--no-write`) | `workspace` |
| Skills (docs/skills.md) | `skill_list`/`skill_get` for all five roles (`skills` upstream, `--role` = the hop's role, `--playbooks` for case lead/transaction analyst/specialist when set); `prompts/skills.md` after `reference.md`; `--skills-dir` only when not the repo tree | |
| Identity (docs/core-identity-audit.md) | ephemeral per-run case lead key in `<case_dir>/keyring.json`, txn facts in the root, `--agent-keyring` / `--revocations` / `--txn`, every hop revoked at its end, root revoked at run end | `identity` |
| Context rules (docs/core-gateway.md) | authenticated `case_facts.json` after the duty check and before the gate; the low-priority gate (above); `--session-taint upstream` when an agent's input is tainted | `case_facts`, `low_priority_gate`, `session_taint` |
| A2A vendor (docs/a2a.md) | `screen_vendor()` after the case lead session: `assistant/vendor_server.py` (wraps `a2a.client.screen_async`, one account per call) behind a fresh gateway per party; `OrchestratorConfig.vendor` / `--vendor AS_URL,VENDOR_URL` | `vendor_screening` |
| Model per role (docs/health-check.md) | `OrchestratorConfig.model_per_role` / `--model-per-role role=model,...` | `models` |
| Claims-first (docs/claims.md) | `--claims-first` in `scripts/investigate.py` and `scripts/serve.py` | `draft_mode`, `claims` |

## Clean subscription runs (lessons from docs/agent-harness.md)

Every agent run is one `claude_agent_sdk.query` with:

| Setting | Why |
| - | - |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and parent-session vars removed from `os.environ` for the whole investigation | The SDK copies `os.environ` into the CLI's env, and `options.env` can only add or override, never remove. Restored afterwards. |
| init check: `apiKeySource == "none"`, offered tools ⊆ allowlist + `StructuredOutput`, only our MCP servers, all `connected` | Any failure raises `CleanRunError` and stops the whole investigation. |
| `setting_sources=[]` | No user/project/local settings, so no user plugins, hooks or CLAUDE.md. |
| `env`: `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `MCP_TIMEOUT=90000`, `MCP_TOOL_TIMEOUT=1800000` | The last two: gateways start their upstreams before answering, and `delegate` runs whole agents. |
| `tools=[]` (CLI `--tools=`), `strict_mcp_config=True`, `permission_mode="dontAsk"`, exact `allowed_tools` | No built-in tools; only the gateway (and the case lead's delegate server). |
| `cwd` = a fresh empty temp dir, deleted after the run; `--no-session-persistence` | No project files, no saved sessions. |
| `system_prompt` = ours (replaces Claude Code's), `output_format` = the role's schema, `max_turns` per role, `model="haiku"` by default | |
| never `--bare` | Bare mode reads only API keys, never the claude.ai login. Asserted, and a test checks the CLI command line the SDK builds. |
| usage limit (`RateLimitEvent` status `rejected`) | `UsageLimitError` stops everything. |

## Tracing and audit

- Spans (`core.tracing`, `outputs/cases/<id>/traces.jsonl`): `investigate` > `agent_run` (role,
  agent id, purpose, token id, chain, turns, cost, wall, gateway calls) and `delegation` (seq,
  role, task length; never the task text, which can hold account ids). Delegation spans are
  re-parented under the case lead's `agent_run` span (the SDK runs tool handlers in its own task).
  The SDK also passes the W3C trace context to each CLI.
- Dashboard contract (docs/dashboard.md): `agent_run` spans carry `aml.kind`, `agent.id`,
  `agent.parent` (left out for the case lead), `agent.chain` (JSON list) and `token.tools`,
  `token.read_only`, `token.expires_at`, `token.hop_signed`, `token.accounts` (count). Each
  gateway call gets an `aml.kind=tool_call` span (`tool.name`, `decision`, `policy.reasons`,
  `audit.seq`), timed from the transcript and linked to its audit record. report.json also has
  `citations` and `verification` (`checked_by`, per-citation pass/fail with `fields_checked`
  and `mismatches`, `typology_check`, `open_issues`) in the dashboard's shape.
- The gateways write the case's `audit.jsonl`; the orchestrator adds one `delegation` event per
  hop to the same chain. At the end, `report.json.audit` holds: chain verification
  (`core.audit.verify`), the head `(seq, hash)` to anchor elsewhere, `tool_call` events vs gateway
  tool calls seen in the transcripts (per agent; `every_call_audited`), delegation events and every
  denial with its policy reasons.

## Memory (phase 3) wiring

- Tokens: case lead, transaction analyst, pattern specialist get `memory_search/get/write`; writer and verifier
  `memory_search/get`. Cedar decides per layer.
- Each gateway gets `python -m aml_triage.agent.memory_server --case-id --case-accounts
  --agent-id --session-label` as an extra upstream; `trusted` only for the case lead and
  pattern specialist (they read only typed results), `untrusted` (the default) otherwise, and
  every session `untrusted` when a memo overlay is on (Amendment A1). A trusted session becomes
  untrusted for the rest of its run once it reads an untrusted memory item (taint on read,
  docs/core-memory.md).
  `--analyst-id` goes to the case lead and writer when `OrchestratorConfig.analyst_id` is set.
- Prompts (`prompts/memory.md`, `memory_verifier.md`) say: cite `derived_from` (`tx:<id>`,
  `memo:<tx_id>`, item ids), use `source="untrusted_text"` for memo content, treat
  `[UNTRUSTED]` items as claims, and that memory is context, not evidence.
- When the agents are done, the orchestrator seals the case's memory notes
  (`MemoryStore.seal_case(case_id, by="orchestrator")`; `report.json.memory`). A human still
  promotes anything to bank knowledge.
- Memory v2 (docs/memory-v2.md): `--graph-candidates` for the case lead and pattern specialist only
  (never the verifier); `--reference-index` when `OrchestratorConfig.reference_index` is set.
  After report.json is written, `close_case()` ingests the case's ledgers into the entity graph,
  then `EpisodeStore.seal_and_record` records the case's episode; the outcome is in
  `case_close.json`.

## Case ids, files and the audit head (docs/security-review.md)

- **Opaque case ids.** `aml_triage.case` names cases `case-<UTC stamp>-<12 hex>`. The orchestrator
  refuses a case id that contains the alert id (the raw `edge_id`, whose row order leaks
  labels), and appends `{case_id, alert_id, alert_tx_id, case_dir, opened_at}` to the private
  `<cases_root>/case_index.jsonl` (0600). Agents, tokens, memory and the audit log see only the
  case id. `triage_score` no longer returns the alert id, and the `investigate` span carries
  `alert_tx_id`. The edge_id remains in orchestrator-private places only: the triage server's
  launch argument, `case.json`, `report.json`/`report.md` and the case index.
- **Private files.** The investigation runs under `umask 077`, so the case directory and `runs/`
  are 0700 and every file in them is 0600 (case.json, ledgers, transcripts, traces, drafts,
  audit log, reports). The gateway and the memory, evidence and transaction servers set the same
  umask when started on their own. Memory layer files are 0600.
- **Audit head anchor.** At the end of a run, the audit head is appended (HMAC'd with the audit
  digest key) to `<cases_root>/audit_heads.jsonl`, outside the case directory, and the log is
  checked against every head anchored for it (`verify_audit_anchor`). The result is
  `report.json.audit.anchor` (`file`, `seq`, `hash`, `mac`, `ok`, `reason`). Later, cutting
  records off the end of the log shows up as `ok: false`.

## Tests

`nice -n 10 uv run pytest tests/test_assistant*.py` (35 tests, about 15 s),
`tests/test_security_review.py` (61 tests, about 3 s) and `tests/test_wiring.py` (34 tests, about
10 s: per-role upstreams and tokens, the duty check and its fail-safe, the claim rules,
sealing, live events, crash resume, the W1 catalog and W2 memory v2 interfaces). The fakes include
an obligations server (scriptable result or error) and an analytics server;
`FakeSDK.tool_client` serves the orchestrator's own gateway calls through the real gateway.

- `test_assistant.py`: a fake SDK query layer (`test_assistant_fakes.FakeSDK`) that scripts the
  model and nothing else. It builds the real `Gateway` in-process from the exact CLI args the
  orchestrator generated (real tokens, Cedar, audit, memory server), and calls the case lead's real
  in-process `delegate` server over MCP. Covers: token narrowing per hop (chain, signature, role,
  tools, accounts, read-only, replay through another agent's gateway), each agent gets only its
  gateway and upstreams, the case lead cannot reach specialist tools, writer citations outside the
  ledger caught and revised, unresolved issues becoming open issues and forcing escalation,
  typology disagreement, the verifier never seeing the writer's reasoning or labels, never a
  clear/close recommendation, delegation budget and unknown roles, failed specialists, API key
  stripping and the `apiKeySource` stop, clean options, and the CLI flags the SDK builds.
- `test_assistant_checker.py`: the checker alone.
- `test_assistant_gateway.py`: every gateway a real subprocess started from the generated MCP
  config, with the real transaction server on the fixture data, 2A's real evidence server on a
  real `open_case` case, the real memory server, and a stand-in triage server.

## Real runs (2026-12-14, subscription, haiku = `claude-haiku-5-5`)

The first two alerts of `outputs/sample_ids.txt`. Costs are the SDK's list-price estimates, not
charges. Wall time for the case lead includes the specialists it waited on (they run nested).

| | Run 1: alert 812710 | Run 2: alert 1936582 |
| - | - | - |
| Case | `case-812710-20261214T045443Z-29a2` | `case-1936582-20261214T045821Z-3c35` |
| Recommendation | escalate_for_review (case_lead) | escalate_for_review (case_lead) |
| Typology (draft / verifier) | gather-scatter / gather-scatter | gather-scatter / gather-scatter (transaction analyst: unsure) |
| Citations | 15, checker ok (120 fields), no revision | 28, checker ok (224 fields), no revision |
| Open issues | none | none |
| Total | $0.0315, 33 turns, 115.5 s | $0.0301, 27 turns, 115.6 s |
| Audit | 23 records, chain ok; 18/18 tool calls audited; 5 delegation events | 18 records, chain ok; 13/13 audited; 5 delegation events |
| Denials | 1: case_lead `memory_search` with no `layer` (default-deny, correct) | none |
| `apiKeySource` | none (every run) | none (every run) |
| Memory | sealed | sealed |

Per agent (turns / list-price $ / wall s / gateway calls):

| Agent | Run 1 | Run 2 |
| - | - | - |
| transaction_analyst | 10 / 0.0104 / 42.1 / 7 | 8 / 0.0086 / 33.9 / 5 |
| pattern_specialist | 6 / 0.0045 / 14.8 / 3 | 4 / 0.0042 / 11.8 / 2 |
| report_writer | 3 / 0.0070 / 27.5 / 1 | 3 / 0.0089 / 41.1 / 1 |
| verifier | 6 / 0.0053 / 11.8 / 4 | 4 / 0.0045 / 10.6 / 2 |
| case_lead (incl. waiting) | 8 / 0.0044 / 115.1 / 3 (+3 delegate) | 8 / 0.0040 / 114.9 / 3 (+3 delegate) |

**Found by the runs:**

- **Parallel tool calls fail in the tool servers.** Haiku sometimes sends 2–3 tool calls in one
  turn; the second and later fail with "Error executing tool ..." (4 in run 1, 2 in run 2). The
  cause: `TxStore` holds one DuckDB connection, and `MCPServer` runs sync tools in worker
  threads, so concurrent calls raise `duckdb.ResourceInUseException` ("connection is busy").
  Reproduced directly against `agent.server.build_server`. It also hits the evidence server
  (`get_evidence`). Failed calls write no ledger line, so evidence is never corrupted, but the
  agents lose those lookups and list them as gaps. Fix (owner of `agent/store.py`): a lock around
  queries, or a `con.cursor()` per call. Mitigation here: every prompt asks for one call at a
  time (run 2 still had 2 such errors).
- Structured-output retries: the transaction analyst and specialist exceeded schema limits once each, and
  the CLI retried successfully. The limits were raised after run 2.
- The dashboard exporter (`scripts/export_case.py`) bundles both cases cleanly. Run 2 (current
  code) links all 13 tool-call spans to their audit records and shows tokens, parents and
  verification. Run 1 predates the span and verification changes. Transaction fields need
  `--tx data/processed/agent_tx.parquet`, because the transaction server's ledger lines do not
  carry `records` or `audit_seq` yet.
