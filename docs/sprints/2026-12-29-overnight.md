# Overnight goal (2026-12-29 → when Aarmen is back)

Aarmen is asleep and delegated every judgement call to the lead. Product, not paper. Goal: the
assistant is **completely wired, green, and runs a real case end to end in the app**; after that,
keep improving it in small, tested, committed steps.

## Definition of done (phase 1)

1. Every swarm-3 piece is wired into the live workflow (no "Integration: nothing applied" left that
   is meant for the product path): workspace, skills, case facts + low-priority hop, identity
   (run keys, revocation, per-case digest keys), A2A vendor screening node, claims-first flag,
   model per role, obligations step in the UI event stream.
2. Full test suite, `ruff check .`, `ruff format --check src tests scripts`, Lean build, SymCC
   (no unintended widening) all green.
3. Recorded cases / bundles / `ui/public/cases` regenerated under opaque aliases; no raw ids or
   labels anywhere an agent or the UI reads.
4. One real investigation on the subscription through `scripts/serve.py` (graph runner), and a
   browser check of the UI (queue → live view → case file).
5. README matches what is built.

## Phase 2: keep improving (in order, each one tested + committed)

1. Health check on a small sample (K=1), then pick a model per role from it.
2. Fix whatever the real run / health check shows is weakest (prompts, tools, checker).
3. Claims-first as the default if it passes the health check at least as well as legacy.
4. UI polish: trace/cost panel, claims view, obligations view.
5. Demo GIF + README refresh.

## Decisions made by the lead (Aarmen delegated these, 2026-12-29)

- **Taint and outside lookups:** keep the strict rule (a tainted session never reaches an
  outside or vendor tool). Each outside lookup runs in its own fresh session; vendor screening is
  an orchestrator-run node, not an agent tool call.
- **Session taint:** taint-on-read is always on inside the gateway. `--session-taint WHY` (start
  tainted) is passed only when the agent's own input carries tainted content (an upstream session
  was tainted or handed-off evidence is memo-derived); sessions with code-generated prompts start
  clean. (Corrected 2026-12-29: an earlier "always pass it" would have blocked every trusted write.)
- **Missing triage percentile = top decile** in both Python and the gateway (fail-safe: low
  priority is blocked when the percentile is unknown).
- **Skills** are reviewed by a lead review agent and pinned `--pin-by lead-review` (not
  `aarmen`: that attestation stays Aarmen's). The reference corpus keeps its existing pin.
- **No paid API spend.** Real runs use the Max subscription only (no `ANTHROPIC_API_KEY`, no
  `--bare`).
- Commits have no Claude attribution lines; nothing is backdated; pushes go to the private repo.

## How the work runs

- 8 GB laptop: at most two agents at once, disjoint files, `nice`, own tests only; the lead runs
  the full suite once per round. One real model run at a time.
- Round W4a (policy/gateway side) and W4b (orchestration side) in parallel with the interface
  fixed below; then the lead integrates, runs the suite, regenerates cases, runs the real case.

### Fixed interface between W4a and W4b

Gateway CLI flags (W4a adds the missing ones; existing ones keep their names):
`--case-dir PATH` (workspace root for ws_* tools and result offload), `--offload-bytes N`,
`--skills-dir PATH` (default `skills/`), `--agent-keyring PATH`, `--revocations PATH`,
`--case-facts PATH`, `--recommendation-tool`, `--session-taint`.
Catalog: `ws_read`, `ws_write`, `skill_list`, `skill_get`, `vendor_screen` as specified in
docs/workspace.md, docs/skills.md, docs/a2a.md Integration sections.

## Progress log

- Wiring W4a (gateway/policy) + W4b (workflow) landed: dfeb42f, e123523. Full suite 1668 passed.
- Skills review: 15 of 19 files fixed, re-pinned `lead-review` (3eb126b).
- Cleanup W5 (vendor AS per-case run keys, workspace rows, model_per_role, claims triage hop): 5d0cf65.
- First real runs through the app (graph runner, subscription), 3 alerts:
  - ACH, top rank: 4 min end to end, 15 steps, 34 tool calls, 0 denials, escalate. Narrative
    good; citations 24 pass. Case file showed "chain NOT verified": the finalize step record is
    appended after the anchored head. Fixed (anchor checked at its seq).
  - Cash, 34th pctl: 534 open duties / 1688 judgement items from the wider case set; checker
    misread a rule id as an account; escalate via fail-safe.
  - Cheque, 34th pctl: 329 open duties from the case set, so low priority unreachable.
- **Lead decision:** only duties / judgement items involving the alert's sender or receiver
  feed the Cedar case facts and the fail-safe; case-set duties are informational ("routine
  large-cash reporting for other case accounts"). Fact names, Cedar and Lean unchanged.
- Duty relevance + checker fixes: 1a3a066 (suite 1705 passed). README rewrite; OWASP mapping refresh.
- Health check started: sample-s30 (16 laundering, 2 per typology + 8 clean), K=1, haiku.
- Queued after the health check (src frozen while it runs):
  1. **Close the ASI01 gap:** the lead can read memo text via evidence records and its taint
     does not reach the low-priority gate. Plan: the gate's gateway starts tainted when the lead
     session was tainted, and a new Cedar forbid `taint-no-low-priority` (narrowing only; Lean
     regen + SymCC).
  2. Fix the orchestrator `session_taint` comment (says every gateway starts tainted).
  3. Revision keeps the typology unless an open issue is about it (prompt tweak).
