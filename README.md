# AML investigation assistant

An assistant for an anti-money-laundering (AML) analyst. Machine learning ranks the alert queue.
For the alert the analyst opens, a team of Claude agents investigates it, cites every transaction
it relies on, checks Canadian FINTRAC reporting duties with rules written and proved in Lean, and
drafts a case file for a person to decide on. The agents never file, close or contact anyone: the
only outputs are a draft and a queue position (`escalate_for_review` or `low_priority_for_review`).

**All data is synthetic** (IBM AMLworld HI-Small), so no real customer is involved. **The FINTRAC
rules are a model and the CAD exchange rates are illustrative**, implied by the synthetic data and
not Bank of Canada rates. Nothing here is compliance advice. This is Mailo v2: it rebuilds the
managed pieces of AWS Bedrock AgentCore (gateway, policy, identity, memory, observability) as
local code.

## Try it

Requires Python 3.12, [uv](https://docs.astral.sh/uv/) and Node 20.19+. The commands assume a
laptop with 8 GB of RAM, so heavy steps run under `nice`, one at a time.

### 1. Setup

```bash
uv sync                                   # deps from uv.lock into .venv
uv run pytest -q                          # fixture data only: no dataset, network or Claude login
cd ui && npm ci && npm run build && cd ..  # the workspace UI (ui/dist)
```

No data yet? `cd ui && npm run dev` serves the static replay page with the recorded cases in
`ui/public/cases/` (no backend, no model).

### 2. Data: IBM AML HI-Small (~0.48 GB)

```bash
scripts/download.sh             # -> data/raw/HI-Small_Trans.csv, HI-Small_Patterns.txt
```

It fetches only the HI-Small files of the Kaggle dataset
[`ealtman2019/ibm-transactions-for-anti-money-laundering-aml`](https://www.kaggle.com/datasets/ealtman2019/ibm-transactions-for-anti-money-laundering-aml),
never the full 41.6 GB. Kaggle credentials go in `~/.kaggle/kaggle.json` (mode 0600),
`~/.kaggle/access_token` or `KAGGLE_API_TOKEN`. `--accounts` also fetches the account registry for
the `entity_owner` tool.

### 3. Pipeline (detector, re-ranker, agent view, triage scores)

```bash
scripts/run_all.sh                                                  # prepare -> features -> XGBoost detector
nice -n 10 uv run python -m aml_triage.reranker --inclusive-past    # re-ranker
nice -n 10 uv run python -c "from aml_triage.agent.store import build_agent_view; \
  build_agent_view('data/processed/transactions.parquet')"          # past-only, label-free agent view
nice -n 10 uv run python scripts/precompute_triage.py               # scores, calibration, SHAP reasons
cd lean && nice -n 10 ~/.elan/bin/lake build && cd ..               # Lean proofs + the FINTRAC checker
```

Without the Lean build the duty check cannot run, so every case escalates (fail-safe). Column
types are in [docs/data-schema.md](docs/data-schema.md).

### 4. The analyst workspace

```bash
nice -n 10 uv run python scripts/serve.py                  # http://127.0.0.1:8765/
nice -n 10 uv run python scripts/serve.py --runner graph   # real agent runs
```

- The default **replay runner** calls no model. It plays recorded real investigations as live
  events, so you can click through the queue, the live view and the case file for free.
- **`--runner graph`** runs the real workflow on your Claude subscription through the Claude Agent
  SDK (about 4 minutes per case). It never needs an API key: log in to Claude Code once with a
  Pro or Max account. Do not set `ANTHROPIC_API_KEY`. The orchestrator removes it for the run and
  stops unless every session reports `apiKeySource: "none"`, and it never passes `--bare`.
- Useful flags: `--model haiku`, `--model-per-role verifier=sonnet`, `--claims-first`,
  `--review optional|required` (default `none`), `--vendor AS_URL,VENDOR_URL` (the demo screening
  vendor from `scripts/run_vendor.py serve`), `--digest-key-file F`.

### 5. One alert from the command line

```bash
nice -n 10 uv run python scripts/investigate.py --engine graph --alert-id 812710
nice -n 10 uv run python scripts/investigate.py --engine graph --resume <case_id>   # after a crash
```

It takes the same flags as `serve.py --runner graph` and writes the case to
`outputs/cases/<case_id>/`. `--engine legacy` (still the default) is the older fixed Python
sequence without checkpoints.

## What the analyst gets

Each case file holds:

- **`report.md` / `report.json`:** the money flow, the typology (fan-in, cycle, scatter-gather,
  ...) and a narrative in which every cited transaction is in the evidence ledger and matches it
  field by field.
- **Reporting duties:** what the modelled FINTRAC rules require of the case's transactions (large
  cash, large virtual currency, the 24-hour rule), with deadlines, judgement items
  (`needs_human`, such as window-straddling deposits) and data warnings. Only duties that involve
  the alert's own sender or receiver can block low priority for review; duties on other case
  accounts are listed as case-set duties.
- **The verifier:** an agent that never sees the writer's narrative names the typology
  on its own and lists open issues. One revision is allowed.
- **A recommendation that is only a queue position.** Any failure escalates: no valid
  recommendation, a failed citation check, an open issue, an open or unchecked duty, a vendor
  screening hit, or triage in the top decile (an unknown percentile counts as top decile).
- **A full trail:** the hash-chained `audit.jsonl`, OpenTelemetry traces, one transcript per agent
  run and a git commit per workflow step.

## Architecture

### Workflow per case

A LangGraph `StateGraph` with SQLite checkpoints (`thread_id = case_id`), so a crashed run
resumes. Nodes pass typed Pydantic handoffs and `{path, sha256}` file references, and each node
writes a `graph_step` record to the audit log.

```mermaid
flowchart LR
  OC["open_case"] --> TR["triage"] --> INV["investigate<br/>case lead + specialists"]
  INV -->|"case lead asks for a draft"| OB["obligations<br/>Lean duty check"]
  OB --> DR["draft<br/>report writer"] --> CK["check<br/>citation + duty rules"] --> VE["verify<br/>verifier"]
  VE -->|"open issues, at most 1"| RV["revise"] --> CK
  VE -->|"typed result to the case lead"| INV
  INV -->|"case lead finished"| VS["vendor_screen<br/>A2A, demo"]
  VS --> FS["failsafe"] --> RC["recommend"]
  RC -->|"review = none (default)"| FI["finalize"]
  RC -.->|"review = optional / required"| HR["human_review"] -.-> FI
```

`obligations` runs once per epoch (before the first draft, or after the case lead finishes if it
never asked for one). `triage`, `obligations`, `check`, `vendor_screen`, `failsafe`, `recommend` and
`finalize` are code, not models. "Finalize" means the case file is complete; nothing is filed or
closed. Details: [docs/workflow.md](docs/workflow.md), [docs/assistant.md](docs/assistant.md).

### Every tool call

Five roles (case lead, transaction analyst, pattern specialist, report writer, verifier) each run
as a clean Agent SDK session: no built-in tools, no user settings, an empty temp directory. Each
session can reach only its own MCP gateway process, which holds the agent's token. The model never
sees a token.

```mermaid
flowchart LR
  AG["Agent session<br/>Claude Agent SDK"] --> B
  subgraph GW["Per-agent MCP gateway"]
    direction LR
    B["Biscuit token<br/>signature, expiry, tools,<br/>accounts, revocation"] --> C["Cedar<br/>default deny; taint and<br/>authenticated case facts"]
    C --> A["Hash-chained<br/>audit record"] --> F["Forward"] --> S["Case-scope filter<br/>on the result"] --> T["Taint the session<br/>on untrusted text"]
  end
  F --> TS
  subgraph TS["Tool servers (local MCP)"]
    direction TB
    TX["transactions<br/>past-only DuckDB view, evidence ledger"]
    AN["analytics<br/>timeline, flows, structuring, same owner"]
    RO["reporting_obligations<br/>compiled Lean checker"]
    EV["evidence, triage"]
    ME["memory"]
    WS["workspace"]
    SK["skills"]
  end
  ORCH["Orchestrator node"] -->|"OAuth token exchange"| VEN["Outside screening vendor<br/>A2A, synthetic lists"]
```

| Piece | What is built | Docs |
| - | - | - |
| ML triage | XGBoost detector on past-only graph features (test minority-class F1 59.83 vs 63.23 published for GFP + XGBoost), XGBoost re-ranker, isotonic calibration, TreeSHAP top reasons, PSI drift check. Scores reach agents as labelled model output, never as evidence. | [triage-explanations.md](docs/triage-explanations.md) |
| Gateway + Cedar | One gateway per agent; Cedar policies, one rule per file; any evaluation error denies. Results are filtered on both MCP channels. | [core-gateway.md](docs/core-gateway.md) |
| Identity | Biscuit capability tokens that only narrow; each hop signed by the delegator. Root keyring with rotation, ephemeral per-run agent keys, per-case revocation list, Transaction-Token-shaped facts. | [core-identity-audit.md](docs/core-identity-audit.md) |
| Audit + tracing | Hash-chained JSONL with keyed digests (per-case keys), case heads anchored and checked at the end of each run; OpenTelemetry spans. | [core-identity-audit.md](docs/core-identity-audit.md) |
| FINTRAC rules | `lean/AmlRules`: LCTR, LVCTR, EFTR, the fixed-window 24-hour rule, exemptions, deadlines, ministerial directives; served by the read-only `reporting_obligations` tool. | [fintrac-rules.md](docs/fintrac-rules.md), [obligations-tool.md](docs/obligations-tool.md) |
| Memory | Four SQLite layers (case, customer, bank knowledge, analyst preferences) with computed trust levels; v2 adds an entity graph built by code, an episode recorded when each case is sealed, time-valid customer facts and a pinned reference corpus of FINTRAC guidance. | [core-memory.md](docs/core-memory.md), [memory-v2.md](docs/memory-v2.md) |
| Workspace | `outputs/cases/<id>/`: one writer per path, git commit per step, large results stored as files with a handle, Cedar rules on files. | [workspace.md](docs/workspace.md) |
| Skills | 17 role skills in Agent Skills (`SKILL.md`) format, hash-pinned, served read-only behind the gateway. | [skills.md](docs/skills.md) |
| Claims-first drafts | Optional (`--claims-first`): typed claims each checked by code, one verifier verdict per claim. Off by default. | [claims.md](docs/claims.md) |
| A2A vendor | Sanctions/PEP screening by a fictional outside vendor: A2A, signed Agent Card, RFC 8693 token exchange, minimised data, results marked untrusted. | [a2a.md](docs/a2a.md) |
| Analyst workspace | Starlette backend + React UI: ML-ranked queue, live view over an SSE event stream, case files, review screen only when review is on. | [workspace-app.md](docs/workspace-app.md) |

## Security properties

Everything below is enforced in code outside the model. "Proved" means Lean or Cedar SymCC.
"Tested" means pytest.

| Property | How | Checked by |
| - | - | - |
| Draft-only | No role is permitted `close_alert`, `file_report`, `send_email` or `notify_customer`, in any context. | Lean `draft_only`; SymCC `guarded`; tests |
| Least privilege, separation of duties | Each role gets exactly its intended tools. The drafter cannot read raw transactions; the verifier writes nothing and cannot read the other agents' notes. | Lean `least_privilege`, `permitted_iff`, `sod_*` |
| Case scope | Every account a call names must be in the case; results naming other accounts are withheld. | Lean `case_scope`; gateway tests |
| No PII out, no tipping off | External tools are denied customer-looking arguments; no communication tool is ever permitted. | Lean `no_pii_to_external`, `no_communication` |
| Session taint | Once a session reads untrusted text (payment memos, external or untrusted memory results), it loses external tools, the vendor and trusted memory writes. | Lean `tainted_*`; gateway tests |
| Low priority needs nothing open | `recommend_low_priority` is a Cedar decision over case facts authenticated with an HMAC: duties checked, no open duty or judgement item for the alert's parties, triage below the 90th percentile. A bad or missing facts file counts as unchecked. | Lean `low_priority_requires_clear_case`; tests |
| FINTRAC rules | 12 theorems over the rules the checker runs: it never misses a reportable set, every report is justified, the $10,000.00 boundary, order independence, monotonicity, deadlines, and a proved window-straddle counterexample (returned as `needs_human`). The checker rejects a "no duty" sentence unless the check ran and found none, and any stated duty must cite a `rule:<id>` the check returned. | Lean `AmlRules`; tests incl. a Lean-vs-Python differential |
| Narrowing tokens | A delegation chain never grants a tool or account the root lacks, and read-only is sticky. Hops are signed by ephemeral per-run keys and revoked when the run ends. | Lean `Token.chain_*`; identity tests |
| Tamper-evident audit | Every call, delegation and graph step is chained; edits, deletions, reordering and truncation are detected; if the audit write fails, the result is withheld. | audit tests |
| Policy analysis in CI | SymCC proves over every request the schema allows that no policy can error, guarded tools are always denied, and nothing is wider than the pinned baseline; mutation tests check the checks. | `.github/workflows/cedar.yml`; [cedar-analysis.md](docs/cedar-analysis.md) |

The Lean policy proofs cover Cedar's decision table, exported for 9 roles × 54 tools × 256
contexts (124,416 requests); a test fails if the table drifts from the policies
([lean-proofs.md](docs/lean-proofs.md)). The OWASP Top 10 for Agentic Applications (2026) mapping,
with a residual rating per risk, is in [owasp-agentic.md](docs/owasp-agentic.md). An earlier
security review is in [security-review.md](docs/security-review.md).

### What this does not guarantee

- **Correct drafts.** The gateway controls actions, not content. A planted payment memo can still
  steer a narrative or typology while every policy holds (OWASP ASI01, rated High). The
  memo-injection benchmark is planned but not run.
- **The Python around the proofs.** Lean proves the decision table, not that `gateway.py` builds
  the context as modelled, nor the taint scanner, the regex PII detector, the tool labels or
  Biscuit itself. Those are tested.
- **The data mapping for FINTRAC.** HI-Small has no countries, so EFTRs and the Iran directive are
  not evaluated (listed as data warnings). Suspicious transaction reports need judgement and are
  not modelled: "no duty found" never means "nothing to report".
- **A compromised trust base.** The orchestrator, gateways and keys are trusted.
- **Real-world validity.** Synthetic data, generated memos, a fictional vendor.

## Why ML triages and agents investigate

Before building the agents, a pre-registered headroom test asked whether an agent can tell the
detector's false alarms from real laundering. On 200 frozen alerts, a Claude Haiku agent with
past-only tools scored AUROC 0.48 (chance), against 0.95 for a cheap XGBoost re-ranker. So
ranking stays with ML, and the agents do what a ranker cannot: gather evidence, name the pattern,
check duties and draft a case a person can verify. Plan, report and write-up:
[docs/archive/](docs/archive/README.md).

## Status

- **Built and wired into the workflow:** everything above. On 2026-12-29: full suite 1,719
  passed, ruff clean, Lean build with every theorem proved (no `sorry`), Cedar SymCC 127 checks
  with no unintended widening.
- **Real runs through the app:** three alerts on the subscription (2026-12-29). An ACH alert took
  4 minutes end to end: 15 steps, 34 tool calls, 0 denials, 24 citations passed, escalated.
  Those runs led to the rule that only duties involving the alert's parties block low priority.
- **In progress:** the product health check ([health-check.md](docs/health-check.md)), graded in
  code against the IBM pattern labels (typology accuracy, evidence recall, citation faithfulness,
  pass^k), then a model per role chosen from it.
- **Next:** make claims-first the default if it scores at least as well; trace and cost panel,
  claims and reporting-duty views in the UI; signed analyst decisions when review is on.

Design and build order: [docs/architecture-v3.md](docs/architecture-v3.md).

## Repo layout

```
src/aml_triage/
  data.py split.py features.py baseline.py reranker.py   ML triage (HI-Small -> XGBoost alerts)
  triage_explain.py drift.py                             calibration, SHAP reasons, drift
  core/        gateway, policy, identity, audit, tracing, memory, entity_graph, episodes,
               reference_store, workspace
  agent/       MCP tool servers: transactions, evidence, triage, analytics, obligations,
               memory, workspace, skills
  assistant/   orchestrator, agents and prompts, checker, duties, handoffs, claims shapes
  workflow/    LangGraph graph engine
  rules/       FINTRAC field mapping, CAD rates (illustrative), checker wrapper
  a2a/         demo screening vendor, token exchange
  service/     workspace backend: queue, runs, event stream
  evals/       quality (health check); injection (research, archived)
policies/      Cedar schema and policies (one rule per file, @id + @reason)
lean/          AmlPolicy (policy proofs), AmlRules (FINTRAC rules + checker binary)
skills/        role skills (SKILL.md) + MANIFEST.json
reference/     pinned FINTRAC guidance summaries
scripts/       download, pipeline, serve, investigate, health_check, run_vendor, cedar_analysis, ...
ui/            Vite + React + TypeScript workspace and replay UI
docs/          design notes per component; research/ briefs; archive/ research material
```

The domain's words (case file, reporting duty, judgement item, recommendation vs analyst
decision, and the words the product never uses) are defined once in [GLOSSARY.md](GLOSSARY.md).

## Data licence and citations

**Code.** Apache License 2.0 ([LICENSE](LICENSE)).

**Data.** IBM Transactions for Anti-Money Laundering (AMLworld), HI-Small: fully synthetic,
generated by a multi-agent simulator, licensed CDLA-Sharing-1.0. Raw and processed data are not
committed; small derived files that are (`outputs/sample.json`, the headroom report) are shared
under the same terms.

- E. Altman et al. "Realistic Synthetic Financial Transactions for Anti-Money Laundering Models."
  NeurIPS 2023 Datasets and Benchmarks. [arXiv:2306.16424](https://arxiv.org/abs/2306.16424).
- B. Egressy et al. "Provably Powerful Graph Neural Networks for Directed Multigraphs." AAAI-24.
  [arXiv:2306.11586](https://arxiv.org/abs/2306.11586). Source of the temporal split and the
  published baselines.
- K. Fu. "Evidence-Ledger Multi-Agent Investigation for Traceable Anti-Money-Laundering
  Reporting" (ELMI). Preprints.org 202610.1948, Oct 2026,
  [doi:10.20944/preprints202610.1948.v1](https://doi.org/10.20944/preprints202610.1948.v1),
  CC BY 4.0. We borrow and cite its read-only tool design, evidence ledger, deterministic field
  checker and independent verifier ([notes](docs/archive/elmi-notes.md)).
- Related work, cited but not claimed: Pirmorad ([arXiv:2507.14785](https://arxiv.org/abs/2507.14785)),
  Torres et al. ([arXiv:2604.19755](https://arxiv.org/abs/2604.19755)), Nitarach et al.
  ([arXiv:2610.13627](https://arxiv.org/abs/2610.13627)). Survey:
  [docs/archive/prior-art.md](docs/archive/prior-art.md).
- FINTRAC guidance pages used for the rules are linked in [docs/fintrac-rules.md](docs/fintrac-rules.md).
- Building blocks: [Cedar](https://www.cedarpolicy.com) (`cedarpy`, SymCC),
  [Biscuit](https://www.biscuitsec.org), the [Model Context Protocol](https://modelcontextprotocol.io)
  Python SDK, the Claude Agent SDK, [LangGraph](https://github.com/langchain-ai/langgraph),
  [Lean 4](https://lean-lang.org), the [A2A](https://a2a-protocol.org) SDK, DuckDB, XGBoost and
  OpenTelemetry.
