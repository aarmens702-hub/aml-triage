# Mailo v2: AML investigation assistant

Mailo v2 helps an anti-money-laundering (AML) analyst work an alert queue. Machine learning ranks
the alerts. For the alert the analyst picks, a team of Claude agents follows the money, names the
laundering pattern and drafts a case report in which every statement cites a transaction. A
separate verifier and a deterministic checker test the draft, and the system recommends a queue
position. It never clears, closes or files anything: the output is a complete case file for a
person to act on.

It runs on the IBM synthetic AML dataset (HI-Small), so no real customer data is involved.
Mailo v1 was an email-campaign planner built on AWS Bedrock AgentCore. v2 rebuilds AgentCore's
managed pieces (gateway, Cedar policy, identity, memory, observability) as local code, for a use
case that needs them. Every tool call passes through a policy gateway outside the model, and
every call is recorded in a tamper-evident audit log.

## What an analyst gets

For each alert, `scripts/investigate.py` writes one case folder (`outputs/cases/<case_id>/`):

- **A ranked place in the queue.** An XGBoost detector raises the alert and an XGBoost re-ranker
  scores it. The agents see that score as a tool result, never as evidence.
- **A cited draft.** `report.md` and `report.json`: the money flow, the typology (fan-in,
  cycle, scatter-gather, ...) and a narrative whose every cited transaction is in the case's
  evidence ledger and matches it field by field.
- **An independent check.** A verifier that never sees the writer's narrative or reasoning names
  the typology on its own and lists open issues. One revision is allowed.
- **A recommendation that is only a queue position.** `escalate_for_review` or
  `low_priority_for_review`. Any failure (no valid recommendation, a draft that fails the
  citation check, an open issue) defaults to escalate, and so does a low-priority call on an
  alert in the top decile of triage scores.
- **A full trail.** The hash-chained `audit.jsonl`, OpenTelemetry `traces.jsonl` and one
  transcript per agent run. The dashboard replays all of it.

Two real alerts (812710 and 1936582) took about 116 s each on a Claude subscription, at a
list-price estimate of about $0.03 (not a charge); see
[docs/assistant.md](docs/assistant.md#real-runs-2026-12-14-subscription-haiku--claude-haiku-5-5).

## Why ML triages and agents investigate

Before building the agents, a pre-registered headroom test asked whether an agent can tell the
detector's false alarms from real laundering. On 200 frozen alerts (100 true, 100 false), a Claude
Haiku agent with past-only tools scored AUROC 0.477 (chance), against 0.946 for a cheap XGBoost
re-ranker, and the plan's kill rules fired. So ranking stays with ML, and the agents do what a
ranker cannot: gather evidence, name the pattern and draft a case a person can check. The plan,
the report and the draft write-up are in [docs/archive/](docs/archive/README.md) and
[outputs/headroom_report.md](outputs/headroom_report.md).

## Architecture

### Built today

```mermaid
flowchart LR
  subgraph ML["ML triage (offline)"]
    DET["XGBoost detector"] --> RR["XGBoost re-ranker"]
  end

  ALERT["Alert"] --> ORCH["Orchestrator<br/>Python + Claude Agent SDK"]
  ORCH -->|"mints root token,<br/>one signed hop per run"| LEAD["Case lead"]
  LEAD -->|delegate| TA["Transaction analyst"]
  LEAD -->|delegate| PS["Pattern specialist"]
  LEAD -->|delegate| RW["Report writer"]
  ORCH -->|"every draft"| VER["Verifier<br/>+ deterministic citation checker"]

  subgraph GW["One MCP gateway process per agent"]
    TOK["Verify Biscuit token<br/>signature, expiry, tools, accounts"] --> CEDAR["Cedar policy<br/>default deny"]
    CEDAR --> FILT["Forward, then filter<br/>results to the case"]
    CEDAR --> AUD["Hash-chained<br/>audit record"]
  end

  LEAD --> GW
  TA --> GW
  PS --> GW
  RW --> GW
  VER --> GW

  FILT --> TX["Transaction server<br/>past-only DuckDB view,<br/>evidence ledger"]
  FILT --> EV["Evidence server<br/>list/get evidence, save_draft"]
  FILT --> TRI["Triage server<br/>detector + re-ranker scores"]
  FILT --> MEM["Memory server<br/>4 SQLite layers with provenance"]
  ML -.->|precomputed scores| TRI

  ORCH --> REP["report.json / report.md<br/>escalate_for_review or<br/>low_priority_for_review"]
```

Each agent runs as one clean Claude Agent SDK session that can reach only its own gateway (the
case lead also has an in-process `delegate` tool). Each gateway fronts only the tool servers that
agent's role needs. The case lead can delegate the analyst's tools but cannot call them itself.
The verifier never sees the writer's narrative or reasoning, and it names the typology
independently. This design follows ELMI's (Fu, 2026), which we cite. The orchestrator runs the
steps in a fixed Python sequence. Details: [docs/assistant.md](docs/assistant.md) and
[docs/case-and-tools.md](docs/case-and-tools.md).

The detector is XGBoost on our own past-only graph features. It reaches a test minority-class F1
of 59.83, against 63.23 published for GFP + XGBoost (Egressy et al.). At the 90%-recall
validation threshold it raises 31,034 test alerts, of which 1,457 are true.

| AgentCore (Mailo v1) | Rebuild here | Docs |
| - | - | - |
| Gateway (MCP) | `core/gateway.py`: one MCP stdio gateway per agent, proxying any number of tool servers. It checks every `tools/call` and hides tools the agent can never use. | [core-gateway.md](docs/core-gateway.md) |
| Policy (Cedar) | `policies/*.cedar`, evaluated by `cedarpy` inside the gateway, outside the model. Default deny, and any evaluation error also denies. Lean 4 proves properties of the exported decision table. | [core-gateway.md](docs/core-gateway.md), [lean-proofs.md](docs/lean-proofs.md) |
| Identity | `core/identity.py`: per-agent Ed25519 keys and Biscuit capability tokens. Each hand-off can only narrow a token, and each hop and role is signed by the delegator. | [core-identity-audit.md](docs/core-identity-audit.md) |
| Memory | `core/memory.py` + `agent/memory_server.py`: case, customer, bank-knowledge and analyst-preference layers. Provenance labels are computed, and only a person can promote an item to bank knowledge. | [core-memory.md](docs/core-memory.md) |
| Observability | `core/audit.py` (hash-chained JSONL audit log, HMAC digests) and `core/tracing.py` (OpenTelemetry spans to JSONL). | [core-identity-audit.md](docs/core-identity-audit.md) |
| Runtime | Local processes. The orchestrator runs each agent as a Claude Agent SDK query on a Claude subscription, and the public demo is recorded replays. | [assistant.md](docs/assistant.md) |
| Evaluations | Offline only. No product quality evaluation yet (v3 #7). The research harnesses are archived. | [agent-harness.md](docs/agent-harness.md), [archive](docs/archive/README.md) |
| A2A | Not built (v3 #10). | [architecture-v3.md](docs/architecture-v3.md) |

The dashboard ([docs/dashboard.md](docs/dashboard.md)) is a static React app in `ui/`. It replays
a recorded case: the case board with ML scores, the money-flow graph, the agent and tool-call
trace with policy denials in red, the cited draft and the audit-chain check.

### v3 target (being built, not yet in the product)

[docs/architecture-v3.md](docs/architecture-v3.md) is the plan. In short:

- **Workflow graph.** A LangGraph `StateGraph` per case (`open_case → triage → investigate →
  draft → check → verify → revise (≤1) → failsafe → recommend → [human_review] → finalize`) with
  SQLite checkpoints (`thread_id = case_id`), so a crashed run resumes, and typed handoff models
  as the only node inputs and outputs. Human review is a setting, `review = none | optional |
  required`, default `none`: either way nothing is filed or closed, and "finalize" means the case
  file is complete.
- **Per-case workspace and analyst UI.** `cases/<id>/` with one writer per path, and a live web
  workspace: the ML-ranked queue, the investigation as it runs and the finished case file.
- **Tool contracts.** Every tool gets examples, concise and detailed output modes and actionable
  errors. The gateway's case filter also covers MCP `structuredContent`.
- **Later pieces.** Lean-verified FINTRAC reporting rules as a read-only tool, taint at the
  source, memory v2 (entity graph, episodes), a product quality check and a model per role.

## Security properties

Each property is enforced in code outside the model. The tests listed below check it. These hold
for the code built today.

| Property | How it is enforced | Tests / docs |
| - | - | - |
| **Draft-only** | `draft-only.cedar` forbids `close_alert`, `file_report` and `send_external` for every role. No role's token holds them. The report's recommendation can only be `escalate_for_review` or `low_priority_for_review`, and any failure defaults to escalate. | `test_policy.py::test_draft_only_denies_decisions_for_every_role`, `test_gateway.py::test_forbidden_tools_are_denied_and_never_forwarded`, `test_assistant.py::test_never_a_clear_or_close_recommendation`; [assistant.md](docs/assistant.md#the-recommendation-never-clear-or-close) |
| **Case scope** | Every account a call names must be in the case (token + `case-scope.cedar`). Results that name an out-of-case account are withheld. An out-of-case lookup returns a reply byte-identical to the one for an unknown id. | `test_policy.py::test_case_scope`, `test_gateway.py::test_case_scope_by_token_and_by_cedar`, `test_gateway.py::test_results_are_filtered_to_the_case`; [core-gateway.md](docs/core-gateway.md) |
| **No PII to external tools** | `no-pii-external.cedar` denies any external-tagged tool (web search, news fetch) whose arguments look like customer data. | `test_policy.py::test_no_pii_to_external`, `test_gateway.py::test_pii_to_external_is_denied` |
| **No tipping off** | `no-tipping-off.cedar` denies any tool that sends a message outside the bank, with or without PII. This is deliberately stricter than the law: as FINTRAC describes PCMLTFA s.8, it bars disclosing a suspicious transaction report's contents "if the intent is to prejudice a criminal investigation" (similar rules: UK POCA s.333A, EU AMLD art. 39). The policy blocks the channel instead of judging intent. | `test_policy.py::test_no_tipping_off_even_as_a_read`, `test_policy.py::test_send_email_hits_both_tipping_off_and_draft_only` |
| **Signed, narrowing tokens** | Biscuit blocks can only add restrictions. Each hop is a third-party block signed by the delegator's key, and the role Cedar sees is the signed role. Tokens live per connection, so the model never sees them. | `test_identity.py` (e.g. `test_raw_append_cannot_widen`, `test_random_attenuation_sequences_never_widen`, `test_hand_made_blocks_cannot_change_or_forge_a_role`), `test_gateway.py::test_model_cannot_escalate_with_a_token_in_args_or_meta`, `test_assistant.py::test_each_hop_is_narrowed_signed_and_role_bound`; [core-identity-audit.md](docs/core-identity-audit.md) |
| **Tamper-evident audit** | One hash-chained record per tool call and per delegation, with keyed digests instead of raw values. `verify` detects edits, deletions, reordering and insertions, and it detects truncation against a stored head. If the audit write fails, the result is withheld. | `test_audit.py`, `test_gateway.py::test_every_call_is_audited_with_digests_only`, `test_gateway.py::test_audit_failure_withholds_the_result`, `test_assistant.py::test_every_tool_call_is_audited_and_the_chain_verifies` |
| **Memory provenance** | Labels are computed from the source and the derivation chain, never chosen by the caller, and they can only go down. Memo-derived items are untrusted. Promotion to bank knowledge is a human step that walks the whole lineage, and SQLite triggers refuse untrusted rows. | `test_memory.py` (e.g. `test_injected_low_risk_claim_stays_untrusted_is_labelled_and_cannot_be_promoted`, `test_untrusted_rows_are_refused_by_sqlite_even_if_python_is_bypassed`, `test_promotion_walks_the_whole_lineage`), `test_memory_server.py`; [core-memory.md](docs/core-memory.md) |
| **Policy properties proved** | The Cedar policies are exported as a finite decision table and checked in Lean 4 (e.g. no role is ever permitted a decision tool or an external communication tool). A test fails if the exported table drifts from the policies. | `test_policy_model_export.py`; [lean-proofs.md](docs/lean-proofs.md) |

A security review ([docs/security-review.md](docs/security-review.md)) found 13 issues. The two
high and four medium findings are fixed, with some residual parts accepted and explained there;
the regression tests are in `test_security_review.py`.

### What this does not guarantee

- **Correct drafts.** The gateway controls *actions*, not *content*. A planted payment memo can
  still steer a draft's recommendation, typology or narrative while every policy holds. A
  pre-registered memo-injection benchmark to measure this gap is
  [archived](docs/archive/injection-plan.md) and has not been run.
- **Good triage by the agents.** The headroom test showed that the agent cannot separate false
  alarms from laundering. Alert ranking comes from ML, and the agents' recommendation is only a
  queue position for a human.
- **Full case isolation for aggregates.** `account_summary` and the `total_*` counts describe an
  in-case account's whole history, including activity with out-of-case accounts. Only records
  that name an out-of-case account are withheld.
- **Complete PII detection.** The detector is regex-based (account ids, long digit runs, emails,
  IBANs). It misses names, addresses and ids in other formats.
- **Protection from a compromised trust base.** The gateway process, the root key and the
  digest key are trusted. Someone with write access can rewrite a whole audit chain from the
  start, so the defence is to anchor the head elsewhere. There is no token revocation list,
  only short expiries.
- **Honest self-reporting in trusted memory sessions.** In a session marked trusted, an agent
  that copies memo text but claims `agent_inference` gets a trusted label. Three things limit
  this. Only the case lead and the pattern specialist, which read structured results, get trusted
  sessions (with memos on, every session is untrusted). A person reviews the full lineage, and
  only people promote. Approver identity is a string and is not authenticated.
- **Data protection at rest.** Customer-layer memory is scoped to the case but not encrypted, and
  it has no retention rule.
- **Real-world validity.** All data is synthetic, the memos are generated, and the demo-only
  screening and news agents use synthetic data and never appear in metrics.

## How to run

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/). The commands assume a laptop with
8 GB of RAM: DuckDB is capped at 2 GB and 2 threads, and the heavy steps run one at a time under
`nice`.

### Setup

```bash
uv sync                          # Python 3.12, deps from uv.lock into .venv
uv run pytest -q                 # fixture data only: no dataset, network or Claude login
uv run ruff check . && uv run ruff format --check src tests scripts
```

### Download HI-Small only (~0.48 GB)

```bash
scripts/download.sh              # -> data/raw/HI-Small_Trans.csv, HI-Small_Patterns.txt
```

The script fetches only `HI-Small_Trans.csv` and `HI-Small_Patterns.txt` from the Kaggle dataset
`ealtman2019/ibm-transactions-for-anti-money-laundering-aml`. It never fetches the full 41.6 GB
dataset or the Medium and Large files. If Kaggle asks for credentials, create an API token under
kaggle.com → Settings → API. Save it as `~/.kaggle/kaggle.json` (mode 0600), as
`~/.kaggle/access_token`, or in `KAGGLE_API_TOKEN`.

### Pipeline

```bash
scripts/run_all.sh               # prepare_data -> build_features -> train_baseline (XGBoost)
nice -n 10 uv run python -m aml_triage.reranker --inclusive-past   # val-trained re-ranker
nice -n 10 uv run python -c "from aml_triage.agent.store import build_agent_view; \
  build_agent_view('data/processed/transactions.parquet')"         # label-free agent view
nice -n 10 uv run python scripts/precompute_triage.py              # triage scores for the tool
```

These steps write `data/processed/` and `outputs/` (`alerts.parquet`, `reranker/`,
`triage_scores.parquet`). Column types are in [docs/data-schema.md](docs/data-schema.md).

### Investigate one alert (Claude subscription)

```bash
# Log in to Claude Code once with a Pro/Max account. No API key is needed.
nice -n 10 uv run python scripts/investigate.py --alert-id 812710 [--model haiku]
```

- The runs use the **subscription login, not an API key**. Do not set `ANTHROPIC_API_KEY`:
  headless Claude Code always uses it when present. The orchestrator removes it (and
  `ANTHROPIC_AUTH_TOKEN`) for the run, and it stops unless every session reports
  `apiKeySource: "none"`.
- **Never use `--bare`.** Bare mode reads only API keys and never the claude.ai login. The code
  asserts that the flag is never passed.
- Each agent run is a clean session: no built-in tools, no user settings or plugins, an empty
  temp working directory, and no saved session.
- The output goes to `outputs/cases/<case_id>/`: `report.json`, `report.md`, `audit.jsonl`,
  `traces.jsonl`, the evidence `ledger/` and one transcript per agent run.
- Subscription use is for personal runs. A public, live demo would need an API key, so the demo
  uses recorded replays.

### Dashboard

```bash
nice -n 10 uv run python scripts/export_case.py outputs/cases/<case_id> \
  --out ui/public/cases/<case_id>.json --index ui/public/cases/index.json \
  --tx data/processed/agent_tx.parquet
cd ui && npm ci && npm run dev   # Node 20.19+; 127.0.0.1:5173
npm run build                    # static site in ui/dist/ (works from any sub-path)
```

The shipped `case-fixture-001` is a **synthetic** hand-written case, and the UI shows a banner on
it. The exporter refuses to write a bundle that contains label fields, and it rewrites any
recommendation other than the two review options to `escalate_for_review`.

## Status

| Piece | Status |
| - | - |
| ML triage (detector + re-ranker + triage tool) | Built. |
| Agent team, gateway, Cedar, tokens, audit, memory | Built; 2 real alerts end to end ([docs/assistant.md](docs/assistant.md)). |
| Lean proofs of the Cedar policy model | Built ([docs/lean-proofs.md](docs/lean-proofs.md)). |
| Case-replay dashboard | Built ([docs/dashboard.md](docs/dashboard.md)). |
| v3 workflow graph, tool contract pass | In progress (2026-12-28). |
| Workspace, live analyst UI, FINTRAC rules, memory v2, quality check | Planned ([docs/architecture-v3.md](docs/architecture-v3.md)). |
| Headroom test, memo-injection benchmark | Research, archived ([docs/archive/](docs/archive/README.md)). Headroom: done (KILL). Injection: frozen, not run. |

## Repo layout

```
src/aml_triage/
  data.py split.py patterns.py features.py baseline.py   detector pipeline (HI-Small -> XGBoost alerts)
  reranker.py                                            re-ranker
  case.py                                                open_case: alert, account set, cutoff
  core/        gateway.py policy.py identity.py audit.py tracing.py memory.py
  agent/       server.py (transaction tools) evidence_server.py triage_server.py memory_server.py
               store.py (past-only label-free view)
  assistant/   orchestrator.py agents.py checker.py sdk_runner.py prompts/
  analysis.py sample.py agent/runner.py agent/prompt.py  headroom test (research, archived)
  evals/injection/                                       injection benchmark (research, archived)
policies/      Cedar schema and policies (one rule per file, @id + @reason)
lean/          Lean 4 proofs over the exported Cedar decision table
scripts/       download, pipeline, precompute_triage, investigate, export_case, export_policy_model;
               research: run_agent, analyze_headroom, make_headroom_figures, make_injection_set,
               run_injection
tests/         pytest suite on a small synthetic fixture (tests/fixtures/)
ui/            Vite + React + TypeScript case-replay dashboard
docs/          architecture-v3, design notes per component, research briefs (research/),
               archived research and benchmark material (archive/)
outputs/       run outputs (gitignored except the headroom report and the frozen sample)
data/          raw and processed data, identity keys (gitignored)
```

## Data licence and citations

**Data.** IBM Transactions for Anti-Money Laundering (AMLworld), HI-Small. The data is fully
synthetic, generated by a multi-agent simulator, so it holds no real customer data. It is
licensed under the Community Data License Agreement – Sharing, Version 1.0 (CDLA-Sharing-1.0).
The raw and processed data are not committed. The small derived files that are committed
(`outputs/sample.json`, the headroom report) are shared under the same terms.

- E. Altman, J. Blanuša, L. von Niederhäusern, B. Egressy, A. Anghel, K. Atasu. "Realistic
  Synthetic Financial Transactions for Anti-Money Laundering Models." NeurIPS 2023 Datasets and
  Benchmarks. [arXiv:2306.16424](https://arxiv.org/abs/2306.16424).
  Kaggle: `ealtman2019/ibm-transactions-for-anti-money-laundering-aml`.
- B. Egressy et al. "Provably Powerful Graph Neural Networks for Directed Multigraphs." AAAI-24.
  [arXiv:2306.11586](https://arxiv.org/abs/2306.11586). Source of the temporal split rule
  ([IBM/Multi-GNN](https://github.com/IBM/Multi-GNN)) and the published baselines.
- K. Fu. "Evidence-Ledger Multi-Agent Investigation for Traceable Anti-Money-Laundering
  Reporting" (ELMI). Preprints.org 202610.1948, Oct 2026,
  [doi:10.20944/preprints202610.1948.v1](https://doi.org/10.20944/preprints202610.1948.v1),
  CC BY 4.0. We borrow and cite its four read-only tool design, its evidence ledger, its
  deterministic field checker and its independent verifier. Notes:
  [docs/archive/elmi-notes.md](docs/archive/elmi-notes.md).
- Related work that we cite but do not claim: Pirmorad, LLM in-context AML detection on HI-Small
  ([arXiv:2507.14785](https://arxiv.org/abs/2507.14785)); Torres et al., explainable AML triage
  with LLMs ([arXiv:2604.19755](https://arxiv.org/abs/2604.19755)); Nitarach et al.,
  AMLworld-Compact ([arXiv:2610.13627](https://arxiv.org/abs/2610.13627)). Full survey:
  [docs/archive/prior-art.md](docs/archive/prior-art.md) and
  [docs/archive/scoop-check.md](docs/archive/scoop-check.md).
- Building blocks: [Cedar](https://www.cedarpolicy.com) (`cedarpy`),
  [Biscuit](https://www.biscuitsec.org) (`biscuit-python`), the
  [Model Context Protocol](https://modelcontextprotocol.io) Python SDK, the Claude Agent SDK,
  [LangGraph](https://github.com/langchain-ai/langgraph) (v3 workflow), DuckDB, XGBoost and
  OpenTelemetry. The memo format follows ISO 20022 unstructured remittance information
  (`RmtInf/Ustrd`, at most 140 characters).
