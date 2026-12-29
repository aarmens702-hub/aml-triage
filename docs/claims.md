# Claims-first drafts (v3 verification upgrade, docs/research/component-upgrades.md section 2)

The report writer emits **typed claims** plus narrative **sentences that cite them**. Code checks
every claim, renders the narrative, computes each claim's evidence taint, and gives the verifier
the claims (fields only) for **one verdict per claim**. Nothing is decomposed by a model
afterwards, and there is no debate or self-critique pass.

Behind a flag: `OrchestratorConfig(claims_first=True)`. Off (the default), every prompt, schema,
check and report field is the legacy free-text path, byte for byte
(`tests/test_assistant_claims.py::test_legacy_schemas_and_prompts_are_byte_stable` pins the
sha256 of every role's schema and system prompt as they were before this work).

| File | What |
| - | - |
| `assistant/handoffs.py` | Claim models (`FlowClaim` ... `JudgementClaim`), `NarrativeSentence`, `ClaimsDraft` (writer), `ClaimVerdict` / `ClaimVerifierOutput` (verifier), `CheckedClaim` (code's record), `claims_output_schema(role)`, `render_narrative(draft)` |
| `assistant/checker.py` | `check_claims_draft` (per-kind checks, sentences, taint), `EntityFacts`, `claim_verdicts` / `verdict_issues` / `claims_with_verdicts` |
| `assistant/shapes.py` | Deterministic typology shape detectors for `pattern` claims |
| `assistant/agents.py` | `role_spec(role, claims=)`, `system_prompt(..., claims=)`: only the writer and verifier change |
| `assistant/prompts/report_writer_claims.md`, `verifier_claims.md` | Claims-mode prompts (the verifier's has 6 graded examples) |
| `assistant/orchestrator.py` | Dispatch on the flag, the orchestrator's own triage read, typology self-consistency, report fields |
| `tests/test_assistant_claims.py` | 86 tests |

## The claim schema

Every claim has `kind` and `id` (1-40, unique). Extra keys are refused (schema
`additionalProperties: false`); there is **no taint field** a model could fill.

| kind | fields | deterministic check (issue kinds) |
| - | - | - |
| `flow` | from_account, to_account, n_tx, total, currency, window_start, window_end, tx_ids | every id in the evidence ledger and existing (`not_in_ledger`, `not_found`); every record from -> to (`flow_account_mismatch`); n_tx = ids (`flow_count_mismatch`, `flow_duplicate_tx`); total = sum of amount_paid in the records' payment currency, or in Canadian Dollar through the pinned `rules/rates_cad.json` (`flow_total_mismatch`, `flow_currency_mismatch`, `flow_total_unchecked`); window = earliest / latest record to the minute (`flow_window_mismatch`) |
| `pattern` | typology, tx_ids, supports (flow claim ids), k, window_hours | needs flow claims that pass (`pattern_without_flows`, `pattern_bad_support`, `pattern_on_failed_flow`); its ids are theirs (`pattern_tx_not_in_flows`); the records form the typology's shape with measured size >= k (`pattern_shape_mismatch`, `pattern_size_mismatch`) within window_hours (`pattern_window_mismatch`). `none` / `unsure` need no shape. The draft's typology needs a pattern claim of it (`typology_without_pattern_claim`) |
| `duty` | status `obligation` / `none` / `needs_human`, rule_ids, needs_human_kinds | vs the case's duty check (`duties.py`): obligation ids must be duties (`unknown_rule`, `duty_claim_without_rule`), and all obligation claims together are set-equal to the duties found (`duty_omitted`); a judgement item needs a `needs_human` claim of its kind (`needs_human_omitted`, `unknown_needs_human`); `none` fails if the check found a duty or a judgement item, or did not run (`unsupported_no_duty_claim`); any other duty claim without a check is `duty_unchecked`. Code attaches the check's `input_sha256` to the claim record |
| `entity` | relation `paid` / `same_bank` / `same_owner` / `controls`, accounts (2) | both in the case (`entity_out_of_case`); `paid` from ledger records (or a trusted graph `paid` edge), `same_bank` from the account ids, `same_owner` from entity_owner's registry groups or a trusted `same_owner` edge, `controls` from a trusted edge only. Candidate / untrusted edges are dropped. No source = `entity_unchecked`; source says no = `entity_unsupported` |
| `triage` | percentile, reason_features | equal to the triage_score result (`triage_mismatch`, `triage_unchecked`). Context only: never in supports, never in a sentence with an evidence claim (`triage_as_evidence`). Status `context`, flag `model_output`, taint `model_output` |
| `reference` | ref (`ref:<doc>#<section>`) | `ReferenceStore.check_citations` (`unknown_reference`; `unchecked_reference` with no index; an unreadable index fails closed) |
| `judgement` | text (<= 300, untrusted), supports | not checkable. At most 3 (`too_many_judgements`); supports must be existing evidence claims (`judgement_bad_support`, `triage_as_evidence`); model-output or "no duty" wording in the text is caught as in sentences. Status `opinion`, flag `analyst_opinion`: shown to the analyst as opinion, never sent to the verifier |

Shape sizes (`shapes.py`): fan-out / fan-in = distinct receivers / senders (>= 3);
gather-scatter = min(senders in, receivers out) around one hub (>= 2); scatter-gather =
intermediaries with both legs (>= 2); bipartite = smaller of two disjoint groups (>= 2);
stacked-layering = smallest layer, >= 3 layers, every record one layer forward; cycle = longest
simple cycle (>= 2 accounts); random = longest path of an acyclic chain (>= 3 accounts). The
cycle / path search is bounded (20 000 steps) and fails closed.

Malformed input: `malformed_claim` (bad fields or unknown kind), `duplicate_claim`,
`model_set_taint` (a `taint` key is dropped and flagged), `no_claims`, `no_citations` (no flow
claim), `bad_typology`.

## Sentences and the narrative

`sentences: [{text, claim_ids}]`. Code renders `text [c:1][c:2] ...` per sentence, joined by
spaces (`render_narrative`, deterministic); that is `report.json.narrative`. Each sentence must
cite at least one existing claim (`uncited_sentence`, `unknown_claim`) and must not write its own
`[tx:]`, `[c:]`, `rule:` or `ref:` (`citation_in_text`). The legacy prose heuristic runs on every
sentence against the records of the claims it cites, plus flow totals and claim accounts
(`narrative_mismatch`). "No duty" wording needs a passing duty check and a cited `none` claim;
"reportable" wording needs a cited obligation claim (`unsupported_no_duty_claim`,
`duty_sentence_without_claim`). Model-output wording is allowed only in a sentence that cites a
triage claim and no evidence claim (`model_output_as_evidence`).

## Taint (computed by code)

`CheckedClaim.taint`: `memo_text` when any record the claim rests on carries payment-memo text
(`memo` on the record, or its id in the `--memos` overlay); patterns and judgements inherit the
taint of the claims they rest on; `model_output` on triage claims; `writer_judgement` on
judgements. report.md marks a tainted claim "rests on memo-derived evidence". When source taint
(v3 #5) lands, add its labels in `checker._taint`.

## Verifier change

The verifier (claims prompt and schema) gets only `CheckResult.verifier_claims`: the flow,
pattern, duty, entity and reference claims rebuilt from their validated models, **pattern claims
without their typology**, plus `duties.verifier_view`. Never the sentences, judgement claims,
triage claims, triage output or the draft's typology. It returns
`verdicts: [{claim_id, verdict: supported | unsupported | cannot_tell, reason: <enum>}]`, its
own typology and `checked_tx_ids`; enums only, no free text. Code (`claim_verdicts`): the first
verdict per sent id counts, a missing one is `cannot_tell` / `no_verdict`, a malformed one
`cannot_tell` / `bad_verdict`, ids not sent are ignored. Open issues: every `unsupported` claim
(`claim_unsupported`) and `cannot_tell` on a pattern claim (`pattern_cannot_tell`); a typology
different from the draft's is `typology_disagreement` as before. They go back to the writer once
and, if unresolved, escalate (`fail_safe:open_issues`).

## Typology self-consistency (a flag, never a vote)

After a delegated pattern-specialist run, if its confidence is below `typology_low_confidence`
(0.6) or the triage percentile is at or above `typology_top_percentile` (90), the orchestrator
re-runs it with the same task, up to `typology_samples` (3) runs in all, stopping at the first
different typology. A disagreement or a failed re-run becomes the open issue `typology_unstable`
(so the case escalates); the first run stays the specialist's result. Recorded in
`report.json.typology_consistency` and stored in `_CaseRun.outputs` under
`pattern_specialist:typology_consistency`, so the workflow snapshot carries it. The case lead sees
only `typology_stable: bool`.

## The orchestrator's triage read

Triage claims and the trigger above need the triage result whether or not (or when) the case lead read
it. In claims mode the orchestrator reads `triage_score` itself once, before the first draft,
like the duty check: holder `case_lead:triage-read`, signed role `case_lead`, one tool,
read-only, a gateway fronting the triage server only, audited (`every_call_audited` holds). The
case lead's own result, when seen first, is used instead. The writer gets the percentile and reason
features only, labelled model output.

## Report (claims mode only)

New keys: `draft_mode: "claims"`, `claims` (each `CheckedClaim` with `verdict`, `verdict_reason`),
`typology_consistency`. `verification` gains `claims`, and `citations[]` (per cited tx id) gains
`claims`; a tx passes only when every flow/pattern claim on it passed. The case lead's writer result
gains `n_claims` and `n_claims_failed`. Legacy reports are unchanged.

## Integration (for the integration lead; no workflow/* or service/* edits were made)

Status 2026-12-29 (W4b): items 1, 2, 3 and 5 are applied. The graph validates drafts against
`ClaimsDraft` in claims mode (the pinned test now asserts `draft_schema_ok is True`); the `triage`
node does the orchestrator's read in claims mode; `--claims-first` / `--typology-samples` are in
`scripts/investigate.py` and `scripts/serve.py`; `scripts/export_case.py` exports
`report.claims[]` (id, kind, status, verdict, code taint, opinion / model-output flag, tx ids,
issue kinds; no claim text) and `checks[].claims` to the case bundle (`ui/src/bundle.ts` types
them; the claims view itself is UI phase 2).

1. `workflow/graph.py`, `draft` and `revise` nodes (lines ~706 and ~777):
   `"draft_schema_ok": _valid(H.WriterDraft, d)` -> `_valid(H.ClaimsDraft if
   cr.cfg.claims_first else H.WriterDraft, d)`. Everything else in the graph already works in
   claims mode (`_check`, `_verify`, `record_round`, `finish_writer` dispatch on the flag;
   `test_the_workflow_graph_runs_claims_mode_except_its_draft_schema_flag` runs it end to end and
   pins today's `draft_schema_ok is False`; flip that assertion when you change the line).
2. Optional, `workflow/graph.py` `triage` node: call `await cr.read_triage()` there when
   `cr.cfg.claims_first`, so the triage read is its own graph step (today it happens inside the
   `draft` node through `writer_draft`). `snapshot()` / restore may add `cr.triage_seen` to skip a
   second read after a resume (without it, a resumed process reads once more: one extra hop).
3. `scripts/investigate.py` (and the service, if it builds `OrchestratorConfig`): a
   `--claims-first` flag -> `OrchestratorConfig(claims_first=True)`; optionally
   `--typology-samples N`.
4. Cedar / catalog: no new permit. `case_lead:triage-read` uses role `case_lead`'s existing
   `triage_score` permit (tested through the real gateway). If M's context rules key on agent
   ids, treat `case_lead:triage-read` like `case_lead:duty-check`.
5. Dashboard / export (`scripts/export_case.py`): show `claims[]` (status, verdict, taint with
   "rests on memo-derived evidence", judgement flagged as opinion, triage as model output) and
   `verification.citations[].claims`.
6. Health check (N): add claims-mode cases (an unsupported verdict, a `typology_unstable` case, a
   "no duty" claim with an open duty) once the flag is on.
7. Switch: run real cases with `claims_first=True` (not done: no real model runs this sprint),
   then make it the default. The legacy writer/verifier prompts and schemas can be removed after.
