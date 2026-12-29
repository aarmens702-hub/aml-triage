# AML investigation agent vs XGBoost: full plan

Drafted 2026-12-13. Reuses Mailo's ideas (specialist agents, Cedar gateway, memory, judge).
Related: `docs/prior-art.md`, `docs/early-failure-signs.md`, `docs/scoop-check.md`, `docs/elmi-notes.md`.
Status: plan only. Nothing built. Kill gate after the headroom test (Phase 2).

## What it is

Most student banking projects train XGBoost on a Kaggle dataset and stop. This one asks what an agent
team adds **after** the detector, the way banks actually work:

- **A.** XGBoost (graph features) alone: the baseline.
- **B.** XGBoost flags alerts → a multi-agent LLM investigator follows the money, names the laundering
  pattern, writes an evidence-cited case draft, and recommends clear or escalate.
- **C.** Agent alone on a sample: shows why the agent should not do first-pass detection.

Plus an injection benchmark: hidden instructions in payment memos try to get alerts cleared, flip the
pattern, slant the draft or leak private data, with a Cedar policy layer outside the model.

Data: IBM synthetic AML dataset, HI-Small (Altman et al., NeurIPS 2023). Baselines from Egressy et al.
AAAI-24: XGBoost+graph features 63.23 minority F1, Multi-PNA+EU 68.16.

## What is new (from the prior-art check)

- Open: B vs A on IBM AML, false alarms cleared at fixed recall (90/95%). Injection testing against an
  AML investigator agent. A measured policy layer in this domain.
- Already done, so cited, not claimed: typology naming (Pirmorad 2025, ELMI 2026), cited narratives
  (ELMI, arXiv 2604.19755), multi- vs single-agent (ELMI).
- Read ELMI's full text before building (only seen via snippets).

## Honest constraint

IBM AML has only transactions: no customer files, names, news or memos. So in the **measured**
experiment the agents use transaction and graph tools only. Screening / news / customer-profile agents
appear in the demo with synthetic data but never in the metrics (synthetic KYC would be circular: the
labels came from the simulator, not from those documents). Memos for the injection half are synthetic,
modelled on ISO 20022 remittance fields.

## Phases and time (AI-agent build)

| # | Phase | Time | Output |
|---|---|---|---|
| 0 | Setup: read ELMI + last 4 weeks of arXiv, download HI-Small, count pattern labels, **write thresholds and analyses down before running** | 0.5 day | Go / pivot; frozen analysis plan |
| 1 | Baseline: XGBoost + graph features (IBM Multi-GNN repo, temporal split), on the laptop. GNN not trained: cite Egressy et al. (68.16 HI-Small) | 1 day | Baseline numbers |
| 2 | **Headroom test (kill gate)**: one agent via `claude -p`, DuckDB tools over a local MCP server, past-only data; 100 false alarms + 100 real cases; 50 alerts × 3 reruns; leakage check; cheap non-LLM re-ranker (second XGBoost with richer neighbourhood features) | 1–2 days incl. run time | Pass / kill |
| 3 | Full agent system: case lead, transaction analyst, pattern specialist, report writer, reviewer; case/customer/bank memory layers; Cedar gateway; per-hop tokens; tamper-evident audit log | 3–4 days | Working pipeline |
| 4 | Full evaluation: 500–1,000 alerts at 90/95% recall; false alarms cleared, recall lost, pattern accuracy, citation grounding, cost/time per alert | 2–3 days incl. runs | Results table |
| 5 | Injection benchmark: synthetic memos, 4 attacker goals, model-only defence vs policy layer, "misleading but draft-only" measured by judge + own spot checks | 2–3 days | Second results table |
| 6 | Dashboard: case board, money-flow graph, live trace, blocked actions in red, results charts; recorded runs replayable | 2 days | Demo + GIF |
| 7 | Lean (optional): separation of duties + no path from private data to outside tools, over the policy model | 1–2 days | Proof badge |
| 8 | Write-up: README, results, post draft (Aarmen rewrites) | 2 days | Launch |
| + | Optional workshop paper, framed on decision integrity under injection, not on the policy layer | +4 days–1 week | Submission |

**Total: ~15–20 working days ≈ 3–4 weeks.** Kill gate at day ~3–4. Paper adds about a week.

## Cost

| Item | Subscription route | API route (cheap model) |
|---|---|---|
| Headroom test (~400–550 runs) | $0 extra, uses plan limits | ~$10–20 |
| Full evaluation | $0 extra if usage allows | ~$30–60 |
| Injection benchmark | $0 extra if usage allows | ~$10–30 |
| Compute | Laptop only (GPU skipped) | same |
| Data, Cedar, DuckDB, Langfuse | Free | Free |
| Demo hosting | Recorded replays on GitHub Pages / HF Spaces: free | A live public demo needs an API key |
| **Total** | **~$0** | **~$50–100** (or < $50 with one model, 500 alerts) |

Subscription notes (Claude Code docs, checked 2026-12-13):
- `claude -p` works on the subscription login. Do **not** set `ANTHROPIC_API_KEY` (headless uses it
  silently) and do **not** use `--bare` (API keys only).
- Terms: subscription is for "ordinary, individual usage"; products use API keys. A few hundred
  personal research runs is reasonable; thousands or anything public-facing → API key.
- Pro/Max limits are not published. Measure: 10 runs, compare `/usage` before and after, extrapolate.
  Run serially, spread across 5-hour windows or overnight. Ignore `total_cost_usd` (list-price estimate).
- Clean runs: empty working folder, `--system-prompt`, `--strict-mcp-config --mcp-config`,
  `--no-session-persistence`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, `--max-turns`, `--json-schema`.
- Report the setup honestly: "Claude <model> via Claude Code headless".

## Storage and machine

- ~5–10 GB of the 30 GB free. HI-Small only (~0.5 GB); never the large versions.
- 8 GB RAM: DuckDB/polars, not pandas. One heavy job at a time.
- To install: xgboost, duckdb, polars, cedarpy. No torch / GNN (decided 2026-12-13: skip the RTX 2000 Ada, cite published GNN numbers).

## Deliverables

1. Repo with the pipeline, baseline, evaluation harness and injection suite.
2. Dashboard with replayable cases (GIF for the post).
3. Two results tables: triage (B vs A vs re-ranker) and injection (model-only vs policy layer).
4. Post (Aarmen writes it); optional workshop paper.

## Kill gates

See `early-failure-signs.md`. The project stops or pivots if, in Phase 2:
- the agent clears < ~15–20% of false alarms at ≤ 2% recall lost, or
- a cheap non-LLM re-ranker matches it, or
- its performance collapses on past-only data.
Pivot options: keep only the injection benchmark, or switch to the attack-path scanner.

## Needed from Aarmen

- Kaggle account for the download.
- Subscription route: nothing else. API route: a key and a spend cap.
- Decision on the paper (yes / later) after Phase 4.
