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
- Health check haiku-base (24 alerts, 1.3 h, $1.09 list): laundering escalated 24/24 runs
  (16/16), clean low priority 0/8, typology right 18.8%, citations all pass 69% / 88%,
  6 fail-safe escalations for a failed citation check.
  - Clean 0/8: 4 are blocked by real LCTR duties on the alert's parties (correct), 1 by
    triage >= 90; the other 3 had no duty and a low percentile, but every agent named a
    typology for an ordinary fan-in/fan-out shape, and the lead's rule needs `none`.
  - Fail-safe 6: replaying the final drafts, 4 were checker false positives (bank id read as a
    count, "16 SAR transfers" read as an amount, a duty total next to its rule id, a `;` list
    item's own total). Fixed: 9c51f8d.
- Health check sonnet-writer-verifier (writer + verifier on Sonnet, same sample, $7.21 list):
  no metric better; citations all pass 56% / 62.5%, 10 fail-safes, 6.6x the cost, faster
  (127 s vs 193 s per case). 8 of its 10 were the other accounts' duty count stated in its own
  sentence without a rule id; that count is checked, so it no longer needs one, and bank ids are
  no longer read as amounts (c1e0c27). Replay after both fixes: haiku 1/24 failing, sonnet 4/24.
- **Lead decision (model per role):** Haiku for every role stays the default. Sonnet for the
  writer and verifier is not better on any metric and costs 6.6x.
- ASI01 closed: `taint-no-low-priority` + launch taint on the gate + `fail_safe:tainted_session`
  (3648c0b; Lean `tainted_no_low_priority`, SymCC 127/0, baseline re-pinned). 0 of the 24
  health cases had a tainted session.
- Prompts: ordinary shapes are typology `none` (markers named), writer clause totals / duty-count
  rule ids / revisions keep the typology (6971e92). Next: health run haiku-v2 to check them.
- Full suite after the merge: 1712 passed, 1 failed (the injection harness expected low priority
  in the gateway arm after the agents read planted memos; now escalate, as intended).
- **Decided (kept on, see below): should a memo read anywhere in a case block low priority?** Default
  now yes (`OrchestratorConfig.taint_blocks_low_priority = True`): it closes the ASI01 path where
  a planted memo steers the lead to low priority. Cost: with real bank data, where payment memos
  are common, most cases would read one, so low priority would become rare. The IBM data has no
  memos, so the health check cannot show this. Switch off: taint still closes outside tools,
  the vendor and trusted memory, and low priority rests on the signed case facts (duties,
  judgement items, triage < 90) as before. Cedar `taint-no-low-priority` stays in either case;
  the switch decides whether the gate's session starts tainted.
- Health check haiku-v2 (main f43121e, same sample, 1.31 h, $1.10 list): laundering escalated
  16/16, typology right 31.2% (was 18.8%), case pass laundering 31.2% (was 12.5%), citations all
  pass 81% / 100% (was 69% / 88%), fail-safes 3 (was 6; all real writer errors). Clean low
  priority still 0/8: 5 of 8 are blocked by the signed facts (own-party duties, top decile),
  1 by open verifier issues, and 2 are shape-only typologies (confidence 0.5-0.6). Not tuning the typology
  prompt further on this sample, to avoid fitting it; a fresh sample checks it instead.
- Merged checker-fp 6a13c25 (analyst fetches the records behind each flow). Next: haiku-v3 on
  sample-s30 (paired with v2, measures evidence recall), then a holdout sample excluding s30.
- **Decision (Aarmen, 2026-12-29): memo taint stays on.** `taint_blocks_low_priority = True`
  is the default: a case where any agent read untrusted text cannot be marked low priority.
- Health check haiku-v3 (analyst prompt, same sample): recall cited 43.5% / retrieved 54.7%
  (+7 pts each, CI includes 0), escalation 16/16, typology 31.2%, 6 fail-safes (2 checker false
  positives, fixed b144551). Also: `[tx:1, tx:2]` lists split before the check (49ff911), the
  amount-mismatch issue says how to fix it (a4e7448). Merged as 27dcd2a.
- Next: holdout sample (seed 31, excluding s30) on the merged code.
- Holdout sample-s31 (seed 31, s30 excluded), merged code: escalated 16/16, clean low priority
  1/8 (first ever), typology right 6.2% (s30 gain did not hold), citations all pass 81% / 88%,
  4 fail-safes, recall 31.9% / 45.1%. The prompt tuning helped citations, not typology.
