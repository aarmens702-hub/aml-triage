# Architecture v3: proposal

Drafted 2026-12-28 from three research briefs in `docs/research/` (agents-meta-2026, workflows-durable-
workspaces, memory-and-lean-policies). Status: proposal, for Aarmen to decide piece by piece.

Goal: a usable AML investigation assistant (product, not paper). Mailo v1 contributes only the
framework ideas. The injection benchmark and headroom write-up move to `docs/archive/` and are not on the
critical path.

## Target shape

```
 Analyst workspace (web UI) ── live event stream (SSE, AG-UI-shaped) ──┐
        │ queue ranked by ML · open case · review · signed decision    │
        ▼                                                              │
 Backend service (queue + runs)                                        │
        ▼                                                              │
 LangGraph workflow per case (SQLite checkpoints, thread = case_id) ───┘
   open_case → triage → investigate (lead + specialists) → draft → check → verify
   → revise (≤1) → failsafe → recommend → [human_review, optional] → finalize
        │ each node: fresh signed hop token, typed state + {path, sha256} refs only
        ▼
 Per-agent MCP gateway (Biscuit verify → Cedar → audit → forward → case filter → taint)
        ▼
 Tool servers: transactions · evidence · triage · memory · workspace · reporting_obligations (Lean)
                                                     └─ optional A2A "outside vendor": screening
```

## Human review is optional (decided 2026-12-28)

Aarmen won't do human reviews, so nothing depends on them. Config `review = none | optional |
required`, default **none**: the graph finalizes with the system's recommendation and a complete case
file. With `optional`/`required`, the `human_review` interrupt and signed analyst decisions switch on.
Consequences:
- Durability still earns its place for crash-resume, the queue and replay/rewind, not for long waits.
- Agents stay draft-only either way: nothing is ever filed or closed automatically; "finalize" means
  the case file is complete, not that an action was taken.
- Memory promotion: code-derived trusted facts (entity graph, episodes from the audit log) are stored
  automatically; LLM-written lessons stay candidates unless review is on. Untrusted items are never
  promoted in any mode.

## Pieces

| # | Piece | What it adds | Source brief | Effort* |
|---|---|---|---|---|
| 1 | **Workflow graph + durability** | LangGraph StateGraph, SQLite checkpointer, human-review interrupt, idempotent side effects (`op_id` on writes), `graph_step` audit events | workflows | 3–4 d |
| 2 | **Per-case workspace** | `cases/<id>/` with one writer per path, git commit per node, orchestrator-written `handoff/`, large tool results stored as files + summary handle, Cedar `File` rules, reading untrusted files taints | workflows | 2 d |
| 3 | **Analyst workspace UI** | ML-ranked queue, live investigation view, finished case file; optional review screen with decisions signed by the analyst's Ed25519 key and audited (only when review is on) | workflows + earlier plan | 2–3 d |
| 4 | **Memory v2** | entity graph built by code from tool results (time-valid `paid` edges, k-hop recursive SQL); episodes written at seal; promoted playbooks (procedural); time validity + supersession on customer facts; reference store (curated FINTRAC guidance, `ref:` citations) = Mailo's "RAG + second memory"; keyword + AML synonyms, embeddings only if a recall test shows a gap; offline "dreaming" pass that checks notes against transcripts | memory | 5–7 d |
| 5 | **Taint at the source** | tool servers tag free-text fields; gateway taints the session when one reaches an agent (FIDES-style labels on every result) | memory + meta | 2 d |
| 6 | **Lean-verified FINTRAC rules** | `AmlRules` compiled Lean: large cash (Cash format), large virtual currency (Bitcoin format), 24-hour rule (fixed window), exemptions, deadlines, Iran directive; 12 theorems (never misses a reportable set, every report justified, order-independent, monotone, $10,000.00 boundary, proved window-straddle counterexample…); read-only `reporting_obligations(case)` tool; drafts can't claim a duty the tool didn't return; judgement items returned as `needs_human` | memory/Lean | 6–9 d |
| 7 | **Quality eval (product health check)** | code-graded against IBM pattern labels: typology accuracy, evidence recall, citation faithfulness; pass^3; used to compare prompts/models, not a paper | meta | 2 d |
| 8 | **Model per role** | pick Haiku/Sonnet per agent from #7; byte-stable prompts for caching | meta | 0.5 d |
| 9 | **Standards refresh** | MCP 2026-07-28 (stateless core, routing headers, tasks extension for `delegate`); end-to-end trace context; identity doc maps Biscuit hops to RFC 10092 / Transaction Tokens; OWASP Agentic Top 10 mapping | meta + workflows | 2–3 d |
| 10 | **A2A at one boundary** | screening agent as an "outside vendor" A2A server, signed Agent Card, OAuth token exchange | meta | 2–3 d |

*Effort = focused days as estimated in the briefs; AI-agent builds are usually faster.

## Data facts that shape #6

- HI-Small payment formats: Cheque 1.86M, Credit Card 1.32M, ACH 0.60M, **Cash 0.49M**, Reinvestment
  0.48M, Wire 0.17M, **Bitcoin 0.15M** (checked 2026-12-28). So large-cash and large-virtual-currency
  rules can run on real (synthetic) rows. No countries or international flag: EFT/travel-rule duties
  need a stated field mapping or synthetic flags. Mixed currencies need a pinned rate table.

## Corrections found by the research

- `no-tipping-off.cedar` comment and core-gateway.md overstate s.8 (FINTRAC describes it as requiring
  intent to prejudice an investigation). The policy is stricter than the law; fix the comment (done 2026-12-28).
- The DuckDB parallel-tool-call bug both briefs mention was fixed on 2026-12-13.


## Component upgrade pass (2026-12-28, docs/research/component-upgrades.md)

Brings the thinner components up to the memory/orchestration level.

| Component | Upgrade | Effort |
|---|---|---|
| Access policies (Cedar) | Gateway-computed context: session taint + case facts (open reporting duties, `needs_human`, duties-checked, triage percentile). Tainted session loses external tools and trusted memory writes. New `recommend_low_priority` action refused with an open/unchecked duty or top-decile triage (fail-safe moves from Python into policy, so Lean covers it). CI with `cedar symcc` (never-errors, always-denies for close/file/send, change-impact = no widening) plus mutation tests. Safety rules stay static (SymCC ignores templates) | 3–4 d |
| Verification | Claims-first drafts: typed claims (flow, pattern, duty, entity, triage, reference, judgement) each checked by code; "no reporting duty" fails if the Lean tool found one, flagged `needs_human`, or never ran. Claims carry evidence taint; verifier gives per-claim verdicts. Typology self-consistency (3 runs) only on low-confidence/high-triage cases, disagreement = open issue. Skip LLM claim decomposition and debate | 3–4 d |
| ML triage | TreeSHAP top-5 reasons in `triage_score` (labelled model output, never evidence, hidden from the verifier); isotonic calibration; PSI drift checks; k-nearest similar alerts for memory. Optional: GFP features under Rosetta, MEGA-GNN on the GPU. Never retrain on agent outcomes (feedback loop) | 2–3 d (+opt) |
| Identity | Ephemeral per-run agent keys, root keyring with rotation, per-case revocation list, per-case HKDF digest keys; Transaction-Token-shaped facts in the Biscuit authority block; RFC 10092 only at the A2A boundary; skip SPIFFE | 2.5 d |
| Agents & context | Skills in SKILL.md format served by a read-only skills MCP server behind the gateway (Cedar per role, audited, hash-pinned) — the SDK's native skills would break clean runs; ~15 role skills; playbooks routed by role + typology; Pydantic handoff models as the single source for schemas, graph state and the case lead's view; typed plan node after the health check; keep 5 roles (privilege separation) | 3–4 d |
| Tools | Contract pass on every tool (examples, concise/detailed, actionable errors); new code-derived tools: `entity_owner` (AMLworld account→entity registry, `HI-Small_accounts.csv`, leakage-check entity ids first), `case_timeline`, `flow_summary`, `counterparty_risk`, `normalise_amounts`, `structuring_scan`; MCP 2026-07-28: case filter must cover `structuredContent` too | 4–5 d |
| Audit & observability | Signed checkpoints per graph step (separate audit key); hash-chained log of case heads anchored daily to the private repo (opt. OpenTimestamps); GenAI span names; per-case trace viewer + cost/health panel in the UI; Phoenix as a dev tool only | ~3 d |

### Merged build order (supersedes "Suggested order")

0. Cleanup (research leftovers to `docs/archive/`, README reframed)
1. Tool contract pass
2. v3 #1–#3 (graph, durability, workspace, analyst UI) built with strict handoff models + signed checkpoints
3. SHAP reasons + calibration
4. v3 #7–#8 (health check, model per role) + cost panel
5. v3 #6 Lean FINTRAC rules + duty-conditioned Cedar + claims-first drafts + SymCC CI
6. v3 #5 source taint + Cedar taint rules
7. New tools, memory v2, skills server, plan node
8. Identity upgrades, standards refresh, MCP upgrade
9. Drift, graph features, A2A; GNN last (optional)

Core ≈ 25 focused days; optional ≈ 7–9 more.

## Suggested order (original, superseded)

1. Cleanup (move research leftovers, README reframed) — 0.5 d
2. #1 + #2 + #3: the product loop (graph, durability, workspace, analyst UI)
3. #7 + #8: health check, then tune models
4. #6: Lean FINTRAC rules (the distinctive piece)
5. #4 + #5: memory v2 and source taint
6. #9 + #10: standards and A2A

## Skipped (from the briefs)

Temporal/second durability engine, cloud sandboxes, Agent SDK file tools/SessionStore, code mode /
programmatic tool calling, generative UI, registries, hosted runtimes, dynamic model routers.

## Decisions log

- 2026-12-28: human review optional, default off.
- 2026-12-29: needs_human split — only real open duties and judgement items block low priority;
  missing-data items are `data_warnings`. Cross-case counts: case lead only. Reference corpus awaits
  Aarmen's review.
- 2026-12-29 (integration lead, after real cases with 534 duties / 1,688 straddle items and 329 / 1,323 on a
  34th-percentile Cheque alert): duty relevance. Only duties and judgement groups with relevance
  `alert_party` (the alert's sender or receiver is the duty's aggregation party, or for
  `window_straddle` any transaction involves an alert party) become the Cedar case facts
  `open_duties` / `needs_human`. Other in-case duties are routine reporting for other case
  accounts, reported as `case_set_open_duties` / `case_set_needs_human`, and never block. Straddle
  items are grouped per party; `needs_human` counts groups. Cedar policies and Lean unchanged
  (docs/obligations-tool.md, "Relevance and presentation").
