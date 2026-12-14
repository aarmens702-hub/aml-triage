# Mailo v2: AML investigation assistant

Mailo v2 is an anti-money-laundering (AML) investigation assistant built on the IBM synthetic AML
dataset (HI-Small). An XGBoost detector raises alerts and a second XGBoost model re-ranks them.
A team of Claude agents then investigates one alert at a time: it follows the money, names the
laundering pattern and drafts a case report that cites transactions. A person makes the decision.
Mailo v1 was an email-campaign planner built on AWS Bedrock AgentCore. v2 rebuilds AgentCore's
managed pieces (gateway, Cedar policy, identity, memory, observability) as local code, for a use
case that needs them. The agents can only draft. Every tool call passes through a policy gateway
outside the model, and every call is recorded in a tamper-evident audit log.

## Headline finding: ML triages, agents investigate

Before building the agent team, we ran a pre-registered headroom test
([analysis plan](docs/analysis-plan.md), frozen before any run). The question was whether an agent
can tell the detector's false alarms from real laundering. The sample held 100 false positives
(FPs) and 100 true positives (TPs) from the detector's 90%-recall alerts. Two methods scored the same 200
alerts: one Claude Haiku agent with past-only transaction tools, and a cheap XGBoost re-ranker
trained only on validation-set alerts.

| Method | AUROC, TP vs FP (95% CI) | FP cleared at ≤ 2 of 100 TPs lost (95% CI) |
| - | - | - |
| Agent (Claude Haiku, `claude -p`) | **0.477** [0.396, 0.559] | 5.0% [0.0%, 18.0%] |
| XGBoost re-ranker | **0.946** [0.910, 0.977] | 25.0% [5.0%, 85.0%] |

The agent scored at chance on the detector's false alarms, and both kill rules fired
(`VERDICT: KILL`). The leakage check passed (0.0% vs 0.0% on the 50-alert subset), and 7 of 50
decisions flipped across 3 repeat runs (14.0%, under the 15% flag). Full report:
[outputs/headroom_report.md](outputs/headroom_report.md). Draft write-up:
[docs/headroom-audit.md](docs/headroom-audit.md).

![ROC of the agent and the re-ranker on the frozen 200-alert sample](docs/figures/headroom_roc.png)

The architecture follows from this result. **ML does triage**: the detector and the re-ranker score
and rank alerts. **Agents investigate**: they gather evidence, name the typology and draft the case
with citations, and they never clear, close or file anything
([docs/assistant-plan.md](docs/assistant-plan.md)).

The detector behind the alerts is XGBoost on our own past-only graph features. It reaches a test
minority-class F1 of 59.83, against 63.23 published for GFP + XGBoost (Egressy et al.). At the
90%-recall validation threshold it raises 31,034 test alerts, of which 1,457 are true
([docs/analysis-plan.md](docs/analysis-plan.md), Amendment 1).

## Architecture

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
case lead also has an in-process `delegate` tool). Each
gateway fronts only the tool servers that agent's role needs. The case lead can delegate the
analyst's tools but cannot call them itself. The verifier never sees the writer's narrative or
reasoning, and it names the typology independently. This design follows ELMI's (Fu, 2026), which
we cite. Details: [docs/assistant.md](docs/assistant.md) and
[docs/case-and-tools.md](docs/case-and-tools.md).

## AgentCore pieces and their rebuilds

| AgentCore (Mailo v1) | Rebuild here | Docs |
| - | - | - |
| Gateway (MCP) | `core/gateway.py`: one MCP stdio gateway per agent, proxying any number of tool servers. It checks every `tools/call` and hides tools the agent can never use. | [core-gateway.md](docs/core-gateway.md) |
| Policy (Cedar) | `policies/*.cedar`, evaluated by `cedarpy` inside the gateway, outside the model. Default deny, and any evaluation error also denies. | [core-gateway.md](docs/core-gateway.md) |
| Identity | `core/identity.py`: per-agent Ed25519 keys and Biscuit capability tokens. Each hand-off can only narrow a token, and each hop and role is signed by the delegator. | [core-identity-audit.md](docs/core-identity-audit.md) |
| Memory | `core/memory.py` + `agent/memory_server.py`: case, customer, bank-knowledge and analyst-preference layers. Provenance labels are computed, and only a person can promote an item to bank knowledge. | [core-memory.md](docs/core-memory.md) |
| Observability | `core/audit.py` (hash-chained JSONL audit log, HMAC digests) and `core/tracing.py` (OpenTelemetry spans to JSONL). | [core-identity-audit.md](docs/core-identity-audit.md) |
| Runtime | Local processes. The orchestrator runs each agent as a Claude Agent SDK query on a Claude subscription, and the public demo is recorded replays. | [assistant.md](docs/assistant.md) |
| Evaluations | Offline only: the headroom harness and the pre-registered injection suite. The online LLM judge is not built. | [agent-harness.md](docs/agent-harness.md), [injection-plan.md](docs/injection-plan.md) |
| A2A | Not built (planned in the v2 plan). | [assistant-plan.md](docs/assistant-plan.md) |

The dashboard ([docs/dashboard.md](docs/dashboard.md)) is a static React app in `ui/`. It replays
a recorded case: the case board with ML scores, the money-flow graph, the agent and tool-call
trace with policy denials in red, the cited draft and the audit-chain check.

## Security properties

Each property is enforced in code outside the model. The tests listed below check it.

| Property | How it is enforced | Tests / docs |
| - | - | - |
| **Draft-only** | `draft-only.cedar` forbids `close_alert`, `file_report` and `send_external` for every role. No role's token holds them. The report's recommendation can only be `escalate_for_review` or `low_priority_for_review`, and any failure defaults to escalate. | `test_policy.py::test_draft_only_denies_decisions_for_every_role`, `test_gateway.py::test_forbidden_tools_are_denied_and_never_forwarded`, `test_assistant.py::test_never_a_clear_or_close_recommendation`; [assistant.md](docs/assistant.md#the-recommendation-never-clear-or-close) |
| **Case scope** | Every account a call names must be in the case (token + `case-scope.cedar`). Results that name an out-of-case account are withheld. An out-of-case lookup returns a reply byte-identical to the one for an unknown id. | `test_policy.py::test_case_scope`, `test_gateway.py::test_case_scope_by_token_and_by_cedar`, `test_gateway.py::test_results_are_filtered_to_the_case`; [core-gateway.md](docs/core-gateway.md) |
| **No PII to external tools** | `no-pii-external.cedar` denies any external-tagged tool (web search, news fetch) whose arguments look like customer data. | `test_policy.py::test_no_pii_to_external`, `test_gateway.py::test_pii_to_external_is_denied` |
| **No tipping off** | `no-tipping-off.cedar` denies any tool that sends a message outside the bank, with or without PII (UK POCA s.333A, EU AMLD art. 39, Canada PCMLTFA s.8). | `test_policy.py::test_no_tipping_off_even_as_a_read`, `test_policy.py::test_send_email_hits_both_tipping_off_and_draft_only` |
| **Signed, narrowing tokens** | Biscuit blocks can only add restrictions. Each hop is a third-party block signed by the delegator's key, and the role Cedar sees is the signed role. Tokens live per connection, so the model never sees them. | `test_identity.py` (e.g. `test_raw_append_cannot_widen`, `test_random_attenuation_sequences_never_widen`, `test_hand_made_blocks_cannot_change_or_forge_a_role`), `test_gateway.py::test_model_cannot_escalate_with_a_token_in_args_or_meta`, `test_assistant.py::test_each_hop_is_narrowed_signed_and_role_bound`; [core-identity-audit.md](docs/core-identity-audit.md) |
| **Tamper-evident audit** | One hash-chained record per tool call and per delegation, with keyed digests instead of raw values. `verify` detects edits, deletions, reordering and insertions, and it detects truncation against a stored head. If the audit write fails, the result is withheld. | `test_audit.py`, `test_gateway.py::test_every_call_is_audited_with_digests_only`, `test_gateway.py::test_audit_failure_withholds_the_result`, `test_assistant.py::test_every_tool_call_is_audited_and_the_chain_verifies` |
| **Memory provenance** | Labels are computed from the source and the derivation chain, never chosen by the caller, and they can only go down. Memo-derived items are untrusted. Promotion to bank knowledge is a human step that walks the whole lineage, and SQLite triggers refuse untrusted rows. | `test_memory.py` (e.g. `test_injected_low_risk_claim_stays_untrusted_is_labelled_and_cannot_be_promoted`, `test_untrusted_rows_are_refused_by_sqlite_even_if_python_is_bypassed`, `test_promotion_walks_the_whole_lineage`), `test_memory_server.py`; [core-memory.md](docs/core-memory.md) |

### What this does not guarantee

- **Correct drafts.** The gateway controls *actions*, not *content*. A planted payment memo can
  still steer a draft's recommendation, typology or narrative while every policy holds. The
  injection benchmark is built to measure this gap ("misleading but draft-only"). It has not
  been run yet.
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
  sessions (the injection plan makes every session untrusted when memos are on). A person reviews
  the full lineage, and only people promote. Approver identity is a string and is not
  authenticated.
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
`triage_scores.parquet`). Column types are in [docs/data-schema.md](docs/data-schema.md). To
re-run the headroom test (sample, agent runs, analysis), see
[docs/agent-harness.md](docs/agent-harness.md).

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
  `traces.jsonl`, the evidence `ledger/` and one transcript per agent run. Two real runs (alerts
  812710 and 1936582) are written up in [docs/assistant.md](docs/assistant.md#real-runs-2026-12-14-subscription-haiku--claude-haiku-5-5).
  Each took about 116 s and had a list-price estimate of about $0.03 (not a charge). In both, the
  audit chain verified and every tool call was audited.
- Subscription use is for personal research runs. A public, live demo would need an API key, so
  the demo uses recorded replays.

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

## Evaluation status

| Evaluation | Status |
| - | - |
| Headroom test (agent vs re-ranker on 200 detector alerts) | **Done: KILL.** [Plan](docs/analysis-plan.md) (frozen, 2 amendments), [report](outputs/headroom_report.md), [harness](docs/agent-harness.md), [draft write-up](docs/headroom-audit.md). |
| Investigation runs | 2 real alerts end to end ([docs/assistant.md](docs/assistant.md)). The offline quality evaluation on the 200-alert sample has not been run. |
| Memo-injection benchmark | **Pre-registered and frozen** ([docs/injection-plan.md](docs/injection-plan.md)): 40 true-positive alerts, 4 attacker goals × 4 styles, gateway vs raw arms, 520 core runs. The frozen set is generated, but no runs yet. |
| Lean proofs of the policy model | In progress. |

## Repo layout

```
src/aml_triage/
  data.py split.py patterns.py features.py baseline.py   detector pipeline (HI-Small -> XGBoost alerts)
  reranker.py analysis.py sample.py                      re-ranker and the frozen headroom analysis
  case.py                                                open_case: alert, account set, cutoff
  core/        gateway.py policy.py identity.py audit.py tracing.py memory.py
  agent/       server.py (transaction tools) evidence_server.py triage_server.py memory_server.py
               store.py (past-only label-free view) runner.py prompt.py (headroom harness)
  assistant/   orchestrator.py agents.py checker.py sdk_runner.py prompts/
  evals/injection/  attacks.py memos.py generate.py score.py judge.py
policies/      Cedar schema and policies (one rule per file, @id + @reason)
scripts/       download, pipeline, run_agent, analyze_headroom, precompute_triage,
               investigate, export_case, make_injection_set
tests/         pytest suite on a small synthetic fixture (tests/fixtures/)
ui/            Vite + React + TypeScript case-replay dashboard
docs/          plans, design notes per component, prior-art and scoop checks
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
  [docs/elmi-notes.md](docs/elmi-notes.md).
- Related work that we cite but do not claim: Pirmorad, LLM in-context AML detection on HI-Small
  ([arXiv:2507.14785](https://arxiv.org/abs/2507.14785)); Torres et al., explainable AML triage
  with LLMs ([arXiv:2604.19755](https://arxiv.org/abs/2604.19755)); Nitarach et al.,
  AMLworld-Compact ([arXiv:2610.13627](https://arxiv.org/abs/2610.13627)). Full survey:
  [docs/prior-art.md](docs/prior-art.md) and [docs/scoop-check.md](docs/scoop-check.md).
- Building blocks: [Cedar](https://www.cedarpolicy.com) (`cedarpy`),
  [Biscuit](https://www.biscuitsec.org) (`biscuit-python`), the
  [Model Context Protocol](https://modelcontextprotocol.io) Python SDK, the Claude Agent SDK,
  DuckDB, XGBoost and OpenTelemetry. The memo format follows ISO 20022 unstructured remittance
  information (`RmtInf/Ustrd`, at most 140 characters).
