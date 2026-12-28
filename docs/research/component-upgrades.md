# Component upgrade pass: the seven thinner pieces

Written 2026-12-28, alongside `docs/architecture-v3.md`. Memory, orchestration and the Lean FINTRAC
rules already have full designs in the three briefs next to this file. This note brings the other
seven components up to the same level. It is a product plan, not a study. The only checks it
proposes are small ones that settle a design choice.

Tags on claims:

- **[V]** checked today against a primary or official source (docs, spec, PyPI, arXiv).
- **[B]** taken from the 2026-12-28 briefs, which cite their own sources.
- **[U]** unverified. Check before relying on it.

Fixed constraints for every design below: 8 GB M3 laptop, CPU only by default (an RTX 2000 Ada is
optional), Claude subscription runs, a small budget, and `review = none` as the default, so no
design may depend on a person checking its output.

---

## 1. Access policies (Cedar)

**Current state.** Nine policy files (role permits, draft-only, case scope, no PII to external
tools, no tipping off, read-only, memory layers), evaluated by `cedarpy` in the gateway. Lean proves
19 properties over the 1,944-request decision table that the exporter generates.

**What is current.**

- **Cedar symbolic analysis exists and is usable from a CLI.** [V] The Cedar Symbolic Compiler
  (`cedar-policy-symcc`, crate 0.1.3, 2025-11-10) compiles policies to SMT-LIB. The experimental
  build of `cedar-policy-cli` (4.11–4.12) exposes 11 `cedar symcc` subcommands. They cover
  `never-errors`, `always-matches` and `never-matches` for one policy, then `matches-equivalent`,
  `matches-implies` and `matches-disjoint` for two policies, `always-allows` and `always-denies`
  for a set, and `equivalent`, `implies` and `disjoint` for two sets. Each run needs a
  principal type, action and resource type, and prints a counterexample request on failure. It
  needs the cvc5 solver at runtime (the crate's tests use cvc5 1.3.1). Templates are ignored with a
  warning. AWS's Cedar Analysis CLI (`cedar-lean-cli analyze compare`) classifies two policy sets as
  equivalent, more permissive, less permissive or incomparable.
- **The production precedent is AgentCore Policy.** [V] It went GA on 2026-03-03. It enforces Cedar
  on agent-to-tool calls at the gateway, and it checks LLM-drafted policies with Cedar Analysis. That
  is Mailo v1's platform, so the rebuild story stays parallel.
- **cedarpy 4.12.3 (2026-12-21)** [V] adds template linking (`with_linked`), experimental partial
  evaluation (`is_authorized_partial`), batch authorisation and `validate_policies`. It has no
  symbolic analysis, so analysis runs through the Rust CLI.
- **Information-flow labels as policy inputs** (FIDES, 2026-05-20; Meta's Rule of Two) [B].

**Upgrade design.**

*Schema.* Add two context records that the gateway computes and the model cannot set.

```cedar
type Session = { tainted: Bool, sources: Set<String> };   // "memo", "news", "untrusted_memory"
type CaseFacts = { duties_checked: Bool, open_duties: Long, needs_human: Long,
                   triage_pct: Long };                     // percentile × 10, Cedar has no decimals
```

`session` comes from v3 piece #5 (taint at the source). `case` facts come from the
`reporting_obligations` tool result, read by the gateway (never by an agent), and from
`triage_score`. Add one action, `recommend_low_priority`. The `failsafe` graph node asks Cedar
before it writes that value, with principal = the case lead.

*New policies* (one file each, `@id` + `@reason`, as now):

| `@id` | Rule |
| - | - |
| `taint-no-external` | `forbid` any `external` tool when `context.session.tainted`. Today `no-pii-to-external` relies on a regex. This adds the Rule of Two at session level. |
| `taint-no-trusted-write` | `forbid` `write_draft` to `memory_customer` and to graph-edge assertions when tainted. The memory server already lowers the label. This makes the gateway refuse the write outright. |
| `duty-blocks-low-priority` | `forbid recommend_low_priority` when `open_duties > 0 \|\| needs_human > 0`. |
| `duties-must-be-checked` | `forbid recommend_low_priority unless context.case.duties_checked`. A case where the Lean tool failed or never ran cannot be marked low priority. |
| `triage-blocks-low-priority` | Moves the Python `FAILSAFE_TRIAGE_PERCENTILE` rule into Cedar (`triage_pct >= 900`). Python keeps its copy as a second line. |
| `file-*` | The workspace `File` rules from v3 #2. |

The recommendation fail-safe then lives in policy, so the exporter and Lean cover it.

*Analysis in CI* (`scripts/policy_check.sh`, runs before `lake build`):

1. `validate_policies` strict against the schema (already possible through cedarpy).
2. `cedar symcc never-errors` on every policy. An erroring `forbid` is skipped by Cedar. The gateway
   already denies on any error, but this proves it never happens.
3. `cedar symcc always-denies` on the policy set for `close_alert`, `file_report` and
   `send_external`. This holds over **all** principals, role strings and account sets, not just the
   9 roles the exporter enumerates.
4. **Change impact.** `cedar symcc implies --policies1 new/ --policies2 old/` per (principal,
   action, resource) type triple. If the new set allows anything the old one did not, print the
   counterexample and fail unless the commit message carries `policy-widening:` with a reason.
   Narrowing passes silently.
5. **Mutation check.** Delete each `forbid` in turn and require at least one pytest to fail. This
   catches a test matrix that never exercises a rule.

*How it combines with the Lean proofs.* The two cover different gaps. `lean-proofs.md` lists as
"not proved" the claim that the policies read only `role`, `read_only`, the tool's groups and tags,
the PII flag and the account subset. That claim is what lets one unlisted role stand for every
string. SymCC checks the real policy text over unbounded entities, so steps 3 and 4 remove that
assumption for the safety properties. Lean keeps what SymCC cannot express: the hand-written
`intended` table (`least_privilege`, `permitted_iff`), separation-of-duties theorems across roles,
the token model and the link to `AmlRules`. The exporter gains three boolean dimensions (tainted,
open duty, duties checked). That gives 1,944 × 8 = 15,552 requests, still a finite table for
`decide`. Measure build time first, and split the theorems by role if it gets slow. New theorems:
`tainted_no_external`, `duty_blocks_low_priority` and `unchecked_blocks_low_priority`. One link
theorem in the shared Lake workspace states that whenever `AmlRules.obligations txs ≠ []`, the
context built from them has `open_duties > 0`, so `recommend_low_priority` is denied. The Python glue
that turns tool output into Cedar context stays tested, not proved, and the doc should say so.

*Templates.* Use them only where a slot is natural, such as `permit (principal == ?principal,
action == Action::"ws_write", resource in ?resource)` linked per agent scratch area. Keep every
safety rule as a static policy, because SymCC ignores templates.

**Effort.** 3–4 days (schema and policies 1, exporter and theorems 1–1.5, SymCC CI 1, tests 0.5).
cvc5 is a single binary (`brew install cvc5`).

**Skip.** Natural-language policy authoring, partial evaluation (no use case yet), OPA or a second
policy engine, and running SymCC at request time.

---

## 2. Verification

**Current state.** ELMI-style evidence ledger, a deterministic checker (fields, duplicates, a prose
heuristic for amounts and accounts near `[tx:ID]`), a blind LLM verifier that re-derives the
typology, one revision, and fail-safe escalation on any open issue.

**What is current.**

- **Decompose then verify** (FActScore, VeriScore) is the standard factuality recipe. But "Decomposition
  Dilemmas" (arXiv 2411.02400) finds that LLM-driven decomposition does not reliably improve
  checking, and that it drops or blurs content [V]. A 2026-02 paper needed an RL-trained 8B decomposer
  to make it work (arXiv 2602.21857) [V]. The lesson for a system that controls its own writer is to
  have the writer emit claims as structured data, so nothing has to be decomposed afterwards.
- **Small grounding checkers.** MiniCheck (EMNLP 2024) matches GPT-4 grounding accuracy with a 770M
  model. Bespoke-MiniCheck-7B is the stronger, larger version [V].
- **A verifier with a clean context, tuned with few-shot examples and hard thresholds, works.
  Self-critique and averaging do not** [B].

**Upgrade design: claims-first drafts.** The writer's schema gains `claims[]`. The narrative cites
claims (`[c:3]`), and claims cite records. Each claim kind has a code check.

| Claim kind | Fields | Deterministic check |
| - | - | - |
| `flow` | from, to, n_tx, total, currency, window, tx_ids | Recompute n, total and window from ledger records (CAD through the pinned rate table) |
| `pattern` | typology, tx_ids, signature (e.g. `fan_out: k=12 in 3d`) | Code shape check with `patterns.py` detectors: one source, at least k distinct receivers in the window, and so on |
| `duty` | status `obligation \| none \| needs_human`, rule ids, input hash | Set-equal to `reporting_obligations` output for the same input hash. A "no reporting duty" claim fails if the tool returned any obligation or `needs_human` item, or if it never ran |
| `entity` | accounts, relation | Must match a trusted entity-graph edge (memory v2) or `entity_owner` result |
| `triage` | percentile, top reasons | Equal to the `triage_score` result. Marked "model output", never evidence |
| `reference` | `ref:doc#section` | Resolves in the pinned reference store |
| `judgement` | short text, `supports: [claim ids]` | Not checkable. Capped at 3 and shown as analyst-style opinion |

Every sentence of the narrative must cite at least one claim, and the existing prose heuristic runs
on what remains. Each claim inherits the taint labels of its records, so the report can mark
"rests on memo-derived evidence" claim by claim. This is how v3 #5 becomes visible to a reader.

*The LLM verifier* gets the claims (fields only, as `verified_entries` today) and returns one
verdict per claim (`supported | unsupported | cannot_tell`, with a reason enum) plus its own
typology. It still never sees the narrative or reasoning. Its prompt carries 4–6 graded examples
and a rule that `cannot_tell` on any `pattern` claim is an open issue.

*Self-consistency, used as a flag.* Run the pattern specialist's typology call 3 times (Haiku,
about $0.004 list price each [B run costs]) only when its confidence is below a threshold or the
triage percentile is in the top decile. Any disagreement becomes an open issue,
`typology_unstable`. Majority voting would hide the instability the headroom test already measured
(14% flips).

*Verifier model.* Keep Haiku for per-claim verdicts, since they are short structured judgements.
Try Sonnet on the verifier only after the health check (v3 #7) shows misses. A different model
family would add diversity, but the subscription offers only Claude, so diversity comes from
different inputs (blind claims, re-queried records).

*Optional.* MiniCheck-FT5 (770M, CPU) on `judgement` sentences against their cited claims. Add it
only if the health check shows unsupported judgements getting through.

**What adds cost without helping.** LLM decomposition of a free narrative, debate between
verifiers, a second revision round, and a self-critique pass by the writer.

**Effort.** 3–4 days (schema and claim checks 2, verifier prompt and examples 0.5, self-consistency
flag 0.5, report and UI marks 0.5–1). The `duty` check lands with v3 #6.

---

## 3. ML triage

**Current state.** An XGBoost detector on our own DuckDB past-only features (test minority F1 59.83
against 63.23 published for GFP + XGBoost), and an XGBoost re-ranker (AUROC 0.946 on the 200-alert
sample). `triage_score` returns two raw scores and a percentile, with no reasons.

**What is current.**

- **TreeSHAP is built into XGBoost.** `predict(..., pred_contribs=True)` returns exact per-feature
  contributions that sum to the margin, and `pred_interactions=True` returns pairwise ones [V].
- **Graph features.** IBM's Graph Feature Preprocessor (GFP, arXiv 2402.08593) computes fan,
  degree, temporal cycle and scatter-gather features. `snapml` 1.17.2 (2026-04-22) ships CPython
  3.9–3.12 wheels for Linux and **macOS x86-64 only**, with no arm64 build [V]. An x86-64 Python under
  Rosetta should install it. Whether 1.17.2 still ships `GraphFeaturePreprocessor` is [U].
- **GNNs on HI-Small** (MEGA-GNN, arXiv 2412.00241, Table 2) [V]. Minority F1: GFP + XGBoost 63.23,
  Multi-PNA 68.16, MEGA-GIN 70.83, MEGA-PNA 74.01. Code is public (`hcagri/MEGA-GNN`). Throughput was
  measured on an RTX 4090. Newer 2026 work (SALT-GNN, arXiv 2607.10131) reports on other datasets [V].

**Upgrade design**, ordered by how much each one improves what the agents receive.

1. **Reasons as typed inputs** (1 day). `triage_score` adds `reasons`, the top 5 TreeSHAP
   contributions grouped by feature family (fan, cycle, amount, timing, currency mix). Each reason
   has `{feature, value, contribution, family, text}`, with `text` from a fixed dictionary, for
   example "sender paid 23 distinct accounts in 14 days". The lead uses the families to plan, so a
   cycle reason means "ask the analyst to trace the cycle". The analyst gets them as a checklist.
   Reasons are labelled `model_output`. The checker refuses them as evidence, and the verifier never
   sees them, which keeps it independent.
2. **Calibration** (0.5 day). Fit isotonic regression on validation alerts, giving `p_laundering`
   with reliability bins in the report. Fail-safe thresholds can then be stated as probabilities.
   Recheck the calibration on a later time window, since val and test differ in time.
3. **Drift monitoring** (1 day). Weekly DuckDB SQL. PSI on the score and the top 20 features, alert
   volume at the frozen threshold, and the calibration error on the newest labelled window. Results
   go to a dashboard panel. This needs no library. Evidently is optional [U version].
4. **"Similar past alerts"** (0.5 day). k-nearest neighbours on the standardised triage feature
   vector. This feeds memory v2's episode retrieval without an embedding model.
5. **Close the feature gap** (2–3 days). Try GFP under Rosetta as an offline job that writes
   parquet. If it fails, extend `features.py` with time-ordered 4–5 hop cycles (degree-capped),
   scatter-gather and gather-scatter counts, and **amount retention** along 2-hop paths (amount out
   divided by amount in within the window, a layering signal). The target is the published 63.23.
6. **Optional GNN on the RTX 2000 Ada** (3 days). MEGA-PNA as a third score, offline only. It ranks
   better but explains nothing, so its score goes in as one more reason (`gnn_score`), not as a
   replacement.

**Retraining without labels from people.** Do not retrain on the agents' recommendations. They are
partly driven by the triage score, so training on them reinforces the model's own ranking. Also,
alerts that are never investigated never get an outcome (the selective-labels problem). Instead:

- retrain on a schedule from labelled history windows. In this synthetic setting the labels exist.
  In a bank they would come from filed STRs and confirmed outcomes;
- champion/challenger on a frozen, time-held-out window, promoting a model only if it wins there;
- use agent outcomes for monitoring only (agent-vs-triage disagreement, open-issue rate);
- document an exploration slice (a small random sample of below-threshold alerts sent to
  investigation) as the way a real deployment would keep unbiased estimates.

**Skip.** Online learning, LLM-generated features, LIME (TreeSHAP is exact and free), and a GNN as
the main model.

---

## 4. Identity and machine-to-machine auth

**Current state.** Biscuit tokens, a root key and per-agent Ed25519 keys on disk (0600), signed
hops with signed roles, 1-hour expiry, no revocation list, and one audit digest key for every case.

**What is current.**

- **Transaction Tokens** are still `draft-ietf-oauth-transaction-tokens-11` (2026-07-30), in WG last
  call, with "submit to IESG" as a December 2026 milestone. They are not an RFC [V].
- **RFC 10092**, "OAuth Identity and Authorization Chaining Across Domains", was published 2026-12
  [V]. It applies at trust-domain boundaries, which here means only the A2A vendor demo (v3 #10).
- **Biscuit** gives one revocation id per block, and checking them against a list is left to the
  application [V]. The exact `biscuit-python` method names are [U]. The library is pre-1.0.
- **SPIFFE/WIMSE for agents** is a trend in multi-host platforms [B].

**A proportionate setup.**

| Change | Design | Days |
| - | - | - |
| **Ephemeral agent keys** | The orchestrator mints a fresh Ed25519 key pair per agent run, in memory. It registers the public key in `cases/<id>/keyring.json` and in a `key_registered` audit event, and discards the private key when the run ends. Long-lived agent keys go away, so agent-key rotation is automatic. | 0.5 |
| **Root key rotation** | `keys/keyring.json` with `{kid, public_key, not_before, not_after, status}`, the root `kid` in the authority block (Biscuit root key ids), and `aml keys rotate` with a verify-only grace period. Optionally keep the root key in the macOS Keychain. | 0.5 |
| **Revocation** | A per-case `revoked.jsonl` of block revocation ids, checked by the gateway on every call. The graph revokes a node's hops when the node ends, and revokes every token in the case when the session is tainted and the policy says "stop". Short expiry stays the main control. | 0.5 |
| **Per-case audit keys** | `HKDF(master, case_id)` digest keys, so digests cannot be linked across cases (closes the accepted part of finding 9). Deleting a case key at the end of retention (crypto-erasure) leaves the chain verifiable and the digests unrecoverable. | 0.5 |
| **Standards mapping** | Add Txn-Token-shaped facts to the authority block: `txn` (run id), `purp("aml_investigation")`, `rctx` (trigger `alert`, alert tx hash). Then the identity doc maps hop ≈ Txn-Token, chain ≈ nested RFC 8693 `act`, and Cedar ≈ the resource server's policy, field by field. Translate to OAuth (RFC 8693 exchange, RFC 10092 at the boundary) only for the A2A vendor. | 0.5 |

**Skip.** SPIFFE/SPIRE (every process is spawned locally by one trusted orchestrator, so there is
nothing to attest), DPoP, an OAuth server for internal hops, and HSMs.

---

## 5. Agents and context

**Current state.** Five roles as clean SDK runs (`tools=[]`, `setting_sources=[]`, an empty temp
cwd). One prompt file per role plus shared typology and memory sections, a JSON-schema output per
role, a lead using agents-as-tools with typed `lead_view`, and Haiku by default.

**What is current.**

- **Agent Skills** (SKILL.md with name and description first, body on use, files on demand) is a
  cross-vendor format under AAIF since 2026-10-22 [B]. In the Agent SDK, skills load **only** from
  the filesystem through `setting_sources` (`project`/`user`) and the cwd's `.claude/skills/`, or
  through the `plugins` option. There is no programmatic registration, and with `setting_sources=[]`
  nothing loads [V]. A skill's bundled files are reached through Read and Bash [V], which Mailo's
  agents do not have.
- **Strict structured outputs** are GA (constrained decoding) [B]. Evolving playbooks (ACE) beat
  rewriting prompts wholesale [B]. A single agent matches a team on tasks that fit one context, so
  splits should rest on privilege separation [B].

**Upgrade design.**

*Skills, in the standard format, served through the gateway.* Keep skills on disk as
`skills/<role>/<name>/SKILL.md` (agentskills.io layout, under 500 lines each, with references in the
same folder). Serve them through a small read-only **skills MCP server** behind each gateway:
`skill_index()` returns names and descriptions (level 1), and `skill_get(name, file?)` returns the
body or one reference file (levels 2 and 3). This was chosen over the native Skill tool for three
reasons:

- the native route needs `setting_sources=["project"]` and Read access, which weakens the clean-run
  guarantees;
- Cedar can decide per role (`ToolGroup::"skills"`, with the skill's `roles` attribute), and each
  fetch is audited and hash-pinned;
- memory playbooks can be served the same way.

The files stay portable to native skills.

Starting set:

| Role | Skills |
| - | - |
| transaction_analyst | `trace-fan-out`, `trace-cycle`, `structuring-check`, `currency-normalise` |
| pattern_specialist | one per IBM typology (fan-in, fan-out, gather-scatter, scatter-gather, cycle, bipartite, stack, random), each with a signature and counter-indicators |
| report_writer | `claims-schema`, `str-narrative-structure` (FINTRAC STR who/what/when/where/why/how, pinned in the reference store) |
| verifier | `claim-verification-rubric` with graded examples |
| case_lead | `plan-investigation`, `delegation-budget` |

*Playbooks from memory, routed by tag.* Promoted playbooks (memory v2, `kind=playbook`) carry
`role` and `typology` tags. With `review=none`, only curated or code-derived playbooks are served,
and LLM-written candidates never are. The lead sees playbook titles that match the triage reason
families and names playbook ids in the typed `delegate` task. The specialist fetches the body with
`skill_get`. Fetching a playbook is audited, so episodes record which playbook was used.

*Strict handoffs.* Make one Pydantic model per handoff the single source of truth, generating the
`output_format` schema, the graph state type and the `lead_view` projection. Each carries a
`schema_version`. Use enums wherever a value is closed, `maxLength` on every string, and mark
free-text fields `x-untrusted` so the projection drops them automatically instead of by a
hand-kept list. Make `delegate` a strict tool (v3 brief).

*Planning inside the graph.* Move from the agentic lead (v3 option a) to a **typed plan node**
once the health check exists to compare the two. The lead returns
`Plan{steps:[{role, task_kind, params, playbook_ids}], budget}`. The graph validates it (allowed
roles, at most 6 delegations, the transaction analyst runs at least once) and **adds the mandatory
steps itself**: `triage`, `reporting_obligations` and `verify` are nodes, not choices. One bounded
`replan` follows the analyst's result. Required compliance steps then never depend on the model,
and each specialist becomes its own checkpointed node.

*When to split or merge.* Split only when the roles need different privileges (untrusted text,
write authority, independence) or a context would pass about half its budget. Merge when two roles
hold the same privileges and the handoff loses information. On that rule the current five stay. The
pattern specialist is the only merge candidate, but it is trusted and the analyst is not, so the
split stays. Add a deterministic `signature` node (code pattern detectors) before the specialist,
so it picks among shapes already found in the data.

*Context hygiene and models.* Keep the system prompt byte-stable (role core plus skill index) for
caching, put case data only in the task message, use result handles for large outputs (v3 #2), and
render dates as "as of". Use Haiku for analyst, specialist and verifier, and test Sonnet only for the
writer and verifier (v3 #8).

**Effort.** 3–4 days (skills server and 15 skills 2, handoff models 1, plan node 1 once the
evaluation exists).

**Skip.** Agent teams (not available in SDK runs [B]), dynamic routers, GEPA until the evaluation
has a separate training split, and native Skill/Read tools.

---

## 6. Tools

**Current state.** Four past-only transaction tools, evidence list/get, `save_draft`,
`triage_score` and memory search/get/write. `reporting_obligations` and the workspace tools are
planned in v3.

**What is current.** Tools shaped like the workflow, concise/detailed `response_format`, pagination,
errors that say what to do next, one to five example calls, and deterministic `tools/list` order
[B]. The Claude API has an `input_examples` field on tool definitions [V]. MCP tool definitions have
no such field, so examples go in the description [U whether Claude Code forwards anything else].

**Tool contract** (1 day, applied to every tool and enforced by a test). Each tool has an
`outputSchema` with `structuredContent`, 1–3 examples in the description, `response_format`, and an
error enum (`invalid_argument`, `too_many_results` with a suggested filter, `not_found`). The
out-of-case reply stays byte-identical to `not_found`, which is an existing security property.

**New tools.** All are read-only, computed by code, case-scoped and added to the catalog, so Cedar
and the Lean export cover them.

| Tool | What it returns | Why |
| - | - | - |
| `entity_owner(accounts)` | Owner groups among in-case accounts, from the AMLworld account registry (accounts mapped to owning entities, about 518k accounts and 166k entities [V, arXiv 2609.37155]; the file name, likely `HI-Small_accounts.csv`, is [U]) | "Same owner" becomes a trusted, code-derived fact for the entity graph. A behavioural "likely same owner" score (shared counterparties, co-timed activity, self-transfers) can be checked against it. Splink suits name-based matching, which this data lacks [V] |
| `case_timeline(accounts, window, bucket)` | Ordered buckets, bursts and gaps | Replaces many `list_transactions` calls |
| `flow_summary(source, depth≤3, window)` | Time-respecting paths, amount retained per hop, cycle closures, top-k paths as handles | Layering and scatter-gather in one call |
| `counterparty_risk(account)` | For each counterparty, past-only detector score aggregates and prior sealed-case count (aggregates only outside the case; needs the `memory_graph_crosscase` permit from the memory brief) | Context without exposing other customers |
| `normalise_amounts(tx_ids, to="CAD")` | Amounts in CAD cents with rate table id and hash | One pinned table shared by tools, claim checks and Lean. Default is the data-implied table (the synthetic rates are self-consistent). The Bank of Canada Valet API (no key) [V] is an option for real rates, but it has no Bitcoin rate [U] |
| `structuring_scan(account, threshold, window)` | Near-threshold amounts and pairs that straddle a 24-hour window boundary | Feeds Lean's `needs_human` items (window-straddle theorem) |

Before building `entity_owner`, run one small leakage check. Confirm that entity ids are not ordered
by label, the way `edge_id` was.

**MCP 2026-07-28 impacts.** The core is stateless (`server/discover` replaces `initialize`, and
`Mcp-Session-Id` is gone) [B, V]. The Python SDK 2.x line implements it, and a v2 server answers
both revisions [V]. The exact stable version is [U].

- **Gateway.** It sits between the Claude Code client and the tool servers, so it must accept
  whichever revision the bundled Claude Code speaks. Claude's rollout was "soon" as of 2026-07-28
  [V]. Pin both ends and test both.
- **structuredContent.** The case filter currently re-serialises a dict into text. With
  `structuredContent`, it must filter **both** the structured and the text result and keep them
  equal. This is the one change with security weight.
- **Other changes.** Pass `traceparent` in `_meta` (SEP-414), keep `tools/list` order fixed, and add
  cache hints [B].
- **Tasks.** The Tasks extension was not in the Python SDK at release [V], so `delegate` keeps
  `MCP_TOOL_TIMEOUT` for now.

**Effort.** 4–5 days (contract pass 1, new tools 3, MCP upgrade 1). `normalise_amounts` and
`structuring_scan` land with v3 #6.

**Skip.** Code mode and programmatic tool calling [B], tool search (8 tools per role), and MCP Apps
UI.

---

## 7. Audit and observability

**Current state.** A hash-chained JSONL audit log with HMAC digests, its head anchored HMAC'd in
`audit_heads.jsonl`, OTel spans to JSONL, and a replay dashboard linking spans to audit records.

**What is current.**

- **Transparency logs.** Rekor v2 is GA on a tile-based log (C2SP tlog-tiles, Trillian-Tessera),
  but the public-good instance still defaults to v1 [V]. The C2SP signed-note checkpoint format
  (origin, tree size, root hash, Ed25519 signature) is [U] in detail.
- **GenAI conventions.** OTel GenAI conventions (`invoke_agent`, `execute_tool`) are still at
  Development status [B].
- **Local viewer.** Arize Phoenix self-hosts on SQLite and, since 15.10.0 (2026-05-15), converts
  incoming `gen_ai.*` spans to its own format [V].

**Upgrade design.**

1. **Signed checkpoints** (0.5 day). After every `graph_step` and at `finalize`, write a checkpoint
   `{origin: "mailo.local/case/<id>", seq, head_hash, ts}` signed with a dedicated audit Ed25519
   key, separate from the digest key, in a signed-note-like format. A holder of the digest key can
   then no longer forge heads, which fully closes finding 9.
2. **A log of case heads** (0.5 day). `audit_heads.jsonl` becomes its own hash chain with signed
   checkpoints. Once a day its head is anchored outside the laptop by committing it to the private
   GitHub repo and, optionally, stamping it with OpenTimestamps (free, Bitcoin-anchored; tool
   version [U]). Rekor is possible, but it publishes the hash on a public log, which is more than
   needed here.
3. **Optional Merkle tree per case** (1 day). It allows inclusion proofs for one record, such as
   showing a single denied call without handing over the whole log. Add it only if the dashboard
   needs it.
4. **GenAI span names** (0.5 day). Rename spans to `invoke_agent <role>` and `execute_tool <tool>`
   with `gen_ai.agent.name`, `gen_ai.tool.name` and `gen_ai.usage.*`, pin the semconv version, keep
   content capture off, and pass `traceparent` end to end [B].
5. **Per-case trace viewer in the product UI** (1 day). The finished case page gets a node timeline
   (graph steps and retries), agent runs, tool calls with Cedar `@id` reasons, claims with check
   results and taint marks, and the checkpoint and anchor status. Phoenix stays a developer tool
   that reads the OTLP file, not a product dependency.
6. **Cost and health panel** (0.5 day). A SQLite `runs` table filled from `report.json`. It shows,
   per case and role, tokens, cache-read share, list-price cost (an estimate, not a charge), wall
   time, turns, retries and usage-limit events. Health counters are chain verify on start, anchor
   age, the share of calls audited, denials by `@id`, taint rate, open-issue rate, verifier
   disagreement and triage drift (PSI).

**Effort.** About 3 days without the Merkle option.

**Skip.** Langfuse self-hosting (several services, heavy for 8 GB [U]), running Trillian or Tessera,
witness networks, and a SIEM.

---

## Prioritised table

Value is to the product: better agent inputs, a safety property that holds without review, or a
visible portfolio feature. Effort is in focused days.

| Rank | Upgrade | Component | Value | Effort |
| - | - | - | - | - |
| 1 | `triage_score` reasons (TreeSHAP) + calibration | ML | High: the lead plans from reasons, and thresholds become probabilities | 1.5 |
| 2 | Duty-, triage- and check-conditioned Cedar rules + exporter + link theorem | Cedar | High: with no review, "low priority" can't contradict Lean or triage | 1.5 |
| 3 | Claims-first drafts with `duty`/`flow`/`pattern` checks | Verification | High: content correctness beyond citations | 2.5 |
| 4 | Tool contract pass + structuredContent-safe filtering | Tools | High per hour | 1 |
| 5 | Taint rules in Cedar (`taint-no-external`, `taint-no-trusted-write`) | Cedar | High: Rule of Two enforced, not just labelled | 0.5 (with v3 #5) |
| 6 | SymCC CI (never-errors, always-denies, change impact) + mutation check | Cedar | Medium-high: removes a stated proof assumption | 1.5 |
| 7 | `normalise_amounts`, `structuring_scan` | Tools | Needed by Lean rules | 1 |
| 8 | Strict handoff models (Pydantic as single source) | Agents | Medium-high: fewer schema retries, automatic projection | 1 |
| 9 | Signed checkpoints + log of heads + daily anchor | Audit | Medium: closes finding 9 | 1 |
| 10 | Per-case trace viewer + cost/health panel | Audit | Medium-high for the demo | 1.5 |
| 11 | `entity_owner`, `case_timeline`, `flow_summary` | Tools | High for investigations | 2 |
| 12 | Skills server + 15 role skills + playbook routing | Agents | Medium-high | 2 |
| 13 | Ephemeral agent keys, revocation, per-case HKDF keys, Txn-Token facts | Identity | Medium: proportionate hygiene, closes linkability | 2.5 |
| 14 | Typology self-consistency flag + per-claim verifier verdicts | Verification | Medium | 1 |
| 15 | Typed plan node with mandatory steps | Agents | Medium: needs the evaluation first | 1 |
| 16 | Drift monitoring + similar-alert kNN | ML | Medium | 1.5 |
| 17 | `counterparty_risk` | Tools | Medium (privacy permit needed) | 1 |
| 18 | GFP under Rosetta or extended graph features | ML | Medium: closes 59.83 → ~63 | 2–3 |
| 19 | MCP 2026-07-28 gateway upgrade | Tools | Medium (currency), some risk | 1 |
| 20 | GenAI span names, Merkle option, Phoenix | Audit | Low-medium | 0.5–1.5 |
| 21 | MEGA-GNN on the RTX 2000 Ada | ML | Low for agents, nice ranking gain | 3 |

Core items (1–17) total about 25 days. Optional items (18–21) add about 7–9 days.

## Recommended merged order with v3

1. **Cleanup + tool contract pass (#4 above).** Every later piece calls these tools.
2. **v3 #1–#3, the product loop.** Build the strict handoff models (8) as the graph's state types,
   and add signed checkpoints per `graph_step` (9) while the audit events are being defined.
3. **Triage reasons and calibration (1).** The queue UI and the lead use them immediately.
4. **v3 #7 + #8, health check and model per role.** Add the cost/health panel (10) here, since the
   health check produces its numbers.
5. **v3 #6 Lean FINTRAC rules, together with** `normalise_amounts`/`structuring_scan` (7), the
   duty-conditioned Cedar rules and link theorem (2), claims-first drafts (3) and SymCC CI (6).
   This is the distinctive block: law, policy and draft checked against one another.
6. **v3 #5 taint at the source, with** the Cedar taint rules (5) and per-claim taint marks.
7. **New investigation tools (11, 17) + v3 #4 memory v2.** `entity_owner` feeds the entity graph.
   Then the skills server and playbook routing (12), the self-consistency flag (14) and the typed
   plan node (15), compared with the agentic lead on the health check.
8. **Identity hygiene (13) + v3 #9 standards + MCP upgrade (19).** The Txn-Token mapping and the
   anchoring fit naturally here.
9. **Drift and kNN (16), graph features (18), v3 #10 A2A**, and the GNN last if the GPU is free.

## Sources (accessed 2026-12-28)

- Cedar SymCC crate: https://docs.rs/cedar-policy-symcc ; CLI symcc subcommands (4.11.1 source): https://docs.rs/crate/cedar-policy-cli/4.11.1/source/src/command/symcc.rs ; CLI README 4.12.0: https://docs.rs/crate/cedar-policy-cli/4.12.0/source/README.md ; Cedar Analysis (AWS Open Source blog): https://aws.amazon.com/blogs/opensource/introducing-cedar-analysis-open-source-tools-for-verifying-authorization-policies ; SymCert (FMCAD 2026): https://cdn.amazon.science/9f/c9/5d18658a41c48628b686493aa327/scipub-approval152134-46496997-symcert-verifying-smtbased-policy-analyses.pdf
- cedarpy 4.12.3: https://pypi.org/project/cedarpy/
- AgentCore Policy GA (2026-03-03): https://aws.amazon.com/about-aws/whats-new/2026/03/policy-amazon-bedrock-agentcore-generally-available
- Decomposition Dilemmas: https://arxiv.org/abs/2411.02400 ; VeriScore: https://arxiv.org/abs/2406.19276 ; RL decomposer (2026-02): https://arxiv.org/abs/2602.21857 ; MiniCheck: https://arxiv.org/abs/2404.10774 ; Bespoke-MiniCheck-7B: https://huggingface.co/bespokelabs/Bespoke-MiniCheck-7B
- XGBoost prediction (contributions, interactions): https://xgboost.readthedocs.io/en/latest/prediction.html
- snapml 1.17.2 files: https://pypi.org/project/snapml/#files ; GFP paper: https://arxiv.org/abs/2402.08593 ; MEGA-GNN: https://arxiv.org/abs/2412.00241 (code https://github.com/hcagri/MEGA-GNN) ; SALT-GNN: https://arxiv.org/abs/2607.10131 ; AMLworld account registry statistics: https://arxiv.org/abs/2609.37155
- Transaction Tokens draft-11: https://datatracker.ietf.org/doc/draft-ietf-oauth-transaction-tokens/ ; RFC 10092: https://www.rfc-editor.org/rfc/rfc10092.html ; Biscuit revocation: https://www.biscuitsec.org/docs/guides/revocation
- Agent SDK skills: https://code.claude.com/docs/en/agent-sdk/skills ; Agent Skills spec: https://agentskills.io/specification
- MCP 2026-07-28: https://blog.modelcontextprotocol.io/posts/2026-07-28/ ; SDK betas: https://blog.modelcontextprotocol.io/posts/sdk-betas-2026-07-28/ ; Python SDK 2.0 note: https://realpython.com/python-news-august-2026/ ; Claude rollout: https://claude.com/blog/bringing-mcp-2026-07-28-to-claude ; tool `input_examples`: https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools
- Splink: https://pypi.org/project/splink ; Bank of Canada Valet API: https://www.bankofcanada.ca/valet-api-how-to/
- Rekor v2 GA: https://blog.sigstore.dev/rekor-v2-ga/ ; Rekor evolution: https://blog.sigstore.dev/rekor-evolution/ ; Phoenix GenAI conversion (2026-05-15): https://arize.com/docs/phoenix/release-notes/05-2026/05-15-2026-otel-semconv-conversion
- Everything tagged [B]: see the source lists in `agents-meta-2026.md`, `workflows-durable-workspaces.md` and `memory-and-lean-policies.md`.
