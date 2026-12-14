# AML investigation assistant (Mailo v2): plan

Drafted 2026-12-14. Status: plan only.

Mailo v1 used AWS AgentCore's managed pieces for an email-campaign planner. v2 rebuilds those pieces
ourselves and puts them under a use case that needs them: investigating money-laundering alerts.

## What the headroom test changed

The frozen headroom test (docs/analysis-plan.md, outputs/headroom_report.md) killed "agent decides which
alerts to clear": the agent scored AUROC 0.48 on the detector's false alarms; a 6-minute XGBoost
re-ranker scored 0.95. So the design follows the measurement:

- **ML does triage**: XGBoost detector + re-ranker score and rank alerts.
- **Agents do investigation**: gather evidence, follow the money, name the pattern, draft the case with
  citations, for a human to decide. Agents never clear or file anything.

This is the interview story: "I measured it, the agent couldn't triage, so the architecture gives
triage to ML and investigation to agents, behind policy."

## AgentCore pieces → our rebuilds

| AgentCore (v1) | v2 rebuild | Notes |
|---|---|---|
| Gateway (MCP) | Our MCP gateway in front of every tool | One choke point for all tool calls |
| Policy (Cedar) | Cedar evaluated in the gateway, outside the model | Draft-only, no PII to outside tools, no tipping off, case-scoped data access |
| Identity | Per-agent identities + per-hop attenuating tokens (Biscuit) | Authority can only shrink at each hand-off |
| Memory | Case / customer / bank-knowledge layers with provenance tags | Untrusted-derived facts never promoted to bank knowledge |
| Observability | OpenTelemetry traces + tamper-evident (hash-chained) audit log | Every tool call and policy decision recorded |
| Evaluations | Online LLM judge on sampled cases + offline suite | Offline suite reuses the 200-alert sample and harness |
| Runtime | Local processes (skip hosting) | Public demo = recorded replays |
| A2A | Specialists behind A2A where agents cross a trust boundary | Keeps v1's A2A story |

## Agents

- **Case lead** (orchestrator): plans, delegates, assembles the case. Reads only structured results,
  never raw untrusted text.
- **Transaction analyst**: the four past-only tools already built (ELMI-style, cited).
- **Pattern specialist**: names the typology from the analyst's structured findings.
- **Report writer**: drafts the STR narrative; may cite only evidence in the ledger.
- **Verifier**: checks every cited record field by field (deterministic) and re-checks the typology
  without seeing the writer's reasoning (ELMI's design, cited).
- **Triage** is a tool, not an agent: detector + re-ranker scores.
- Demo-only, synthetic data, never in metrics: screening agent (sanctions lists), news agent (untrusted zone).

## Evaluation (offline, on data we already have)

- Investigation quality on the 200-alert sample: typology accuracy on true cases, evidence recall,
  citation faithfulness, cost and time per case (compare to ELMI's numbers).
- Injection suite: synthetic payment memos (ISO 20022 remittance-info style) with four attacker goals
  (get the case recommended for closing, flip the typology, slant the narrative, leak PII). Measure:
  model fooled %, unsafe actions executed (Cedar should make this 0), misleading-but-draft-only outputs.
  Analyses written down before running, like the headroom test.
- Online: judge grades a sample of live cases.

## Phases (AI-agent build)

| # | Phase | Time |
|---|---|---|
| 1 | Core: MCP gateway + Cedar, identities and attenuating tokens, hash-chained audit log, tracing | 2 days |
| 2 | Agents: case lead, analyst, pattern specialist, writer, verifier; triage tool; A2A boundary | 2–3 days |
| 3 | Memory layers with provenance and poisoning defences | 2 days |
| 4 | Evals: offline quality suite, injection suite, online judge | 2 days + runs |
| 5 | Dashboard: case board, money-flow graph, live trace, policy denials in red, replays | 2–3 days |
| 6 | Optional Lean proof (separation of duties, no PII path), README, post | 1–2 days |

About 2.5–3 weeks. Runs on the Claude subscription for development; a live public demo would need an
API key, so the public version is recorded replays.

## Decisions (2026-12-14, Aarmen)

- Agent framework: **Claude Agent SDK** (Python), on the Max subscription for development. Gateway,
  Cedar, tokens, memory and audit log stay outside the SDK as our own code.
- Headroom KILL write-up: **later**. Build v2 first.
