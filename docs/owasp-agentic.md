# OWASP Top 10 for Agentic Applications: how Mailo v2 maps to it

Written 2026-12-29 (swarm 3, agent R). Updated the same day after the swarm-3 integration: W4a
(gateway and policy side, `dfeb42f`) and W4b (orchestrator and workflow side, `e123523` to
`1a3a066`). Docs only: nothing in `src/`, `policies/`, `lean/` or `tests/` changed. The list is
the **OWASP Top 10 for Agentic Applications for 2026**, published by the OWASP GenAI Security
Project on 2025-12-09 together with a minor update of its Agentic AI Threats and Mitigations
taxonomy (1.1). On 2026-12-28 the OWASP resource page showed no later revision. The ASI names
below are OWASP's. The one-line descriptions are paraphrased.

**What this covers.** The code at `ef77c2b`. Every swarm-3 piece (K workspace, L skills, M
session taint and case facts, O A2A vendor, P identity upgrades, Q claims-first drafts) is now
wired into the gateway, the orchestrator and the workflow graph, so no row is marked in progress.
Claims-first drafts are wired but off by default (`OrchestratorConfig.claims_first = False`), so
the ratings assume the default and count them only as an option. The threat model is the one in
[security-review.md](security-review.md): the LLM agents are untrusted and may be prompt-injected
through payment memos, news text or memory notes. The orchestrator, the gateways, the keys and
the human analyst are trusted.

**How a control is named.** Each control points at the place that enforces it: a gateway step
([core-gateway.md, "What happens on each call"](core-gateway.md#what-happens-on-each-call)), a
Cedar `@id` in [`policies/`](../policies/), a Lean theorem in
[`lean/AmlPolicy/Theorems.lean`](../lean/AmlPolicy/Theorems.lean) or
[`Token.lean`](../lean/AmlPolicy/Token.lean), a SymCC check
([cedar-analysis.md](cedar-analysis.md#the-checks)), or a pytest name (`file::test`). "Proved"
means Lean or SymCC. "Tested" means pytest. "Documented" means a design note with no check
behind it. The Lean table now covers 9 roles × 54 tools × 256 contexts (124,416 Cedar requests),
and SymCC checks 58 policies on 8 request signatures
([cedar-analysis.md](cedar-analysis.md#results-on-the-current-policies-2026-12-29-w4a-workspace-skills-vendor-screening)).

**Residual severity.** This rates what is left after the controls, as if the system ran on real
bank data with the same code. The synthetic demo itself has no real customer to harm.

- **High:** a path with no deterministic control that can lead to a missed or wrongly
  de-prioritised case, or to customer data leaving the case.
- **Medium:** the path is bounded by a deterministic control, but a known bypass exists, a
  trusted input is unchecked, or the piece that closes it is not built.
- **Low:** deterministic controls with proofs or tests, and the residual needs the trusted base
  (gateway process, root key, file system) or lies outside the threat model.

## Summary

| ASI | Risk | Main controls today | Top remaining gap | Residual |
| - | - | - | - | - |
| ASI01 | Agent Goal Hijack | Containment: draft-only, case scope, typed `lead_view`, verifier. Session taint removes outside, vendor and trusted-memory channels from any session that read untrusted text. Low priority is a Cedar decision over authenticated case facts (Lean `low_priority_requires_clear_case`), with the Python fail-safe as a second line. | A memo can still steer the narrative or the typology. Low priority is now closed to it: if any agent session read untrusted text, the gate starts tainted and Cedar's `taint-no-low-priority` denies (Lean `tainted_no_low_priority`, Python `fail_safe:tainted_session`). Steering that never touches a tainted read (text an agent writes from clean data) is not covered. The injection benchmark has not been run. | **High** |
| ASI02 | Tool Misuse and Exploitation | Cedar default deny, least privilege per role over 54 tools (Lean `least_privilege`, `permitted_iff`), a second Cedar request on every workspace file (SymCC), per-role skill groups (Lean `skills_own_role_only`), orchestrator-only tools, result filtering on both MCP channels, audit before writes | Aggregates (`account_summary`, `total_*`) are unfiltered by design. The proofs trust the tool catalog's labels and the skills manifest's routing. The PII detector is pattern-based. | Low |
| ASI03 | Identity and Privilege Abuse | Biscuit tokens that only narrow (Lean `chain_*`), hops signed by ephemeral per-run keys, a per-case revocation list (every hop revoked at the end of its run, the root at the end of the investigation), root key rotation, `txn` binding, connection binding | Human approver and reviewer identities are not authenticated (`review_recorded` has `signed: false`). Role names are free strings. Long-lived agent keys are still accepted for agents the case keyring does not name. | Medium |
| ASI04 | Agentic Supply Chain Vulnerabilities | First-party local tool servers, `uv.lock`, sha256-pinned Cedar CLI and cvc5 in CI, hash-pinned reference corpus and skills tree (a tampered tree fails the gateway), unknown tools denied. The A2A vendor's card is verified against a pinned key, and its reply is minimised, labelled untrusted and read by no agent. | Tool definitions are passed through unpinned. The duplicate-name refusal has no test. The vendor card key is trust on first use. The skills manifest is pinned by `lead-review`, not yet by a person's review. No SBOM. | Low |
| ASI05 | Unexpected Code Execution (RCE) | Agents have no built-in tools (`tools=[]`), an empty temp working directory, parameterised SQL and quoted FTS, the Lean binary reads JSON built by Python, the skills server serves only `SKILL.md` and `references/*.md`, workspace paths refuse symlinks and `.git` | No OS-level sandbox for the tool servers, the workspace git subprocess or the demo HTTP servers | Low |
| ASI06 | Memory & Context Poisoning | Computed trust levels, taint on read in the memory server and in the gateway, Cedar `taint-no-trusted-write` (Lean `tainted_no_trusted_memory_write`), human-only promotion, SQLite triggers, cross-case redaction, 90-day expiry of unconfirmed untrusted notes, pinned corpus and skills, untrusted scratch that is never evidence | `tx:` refs not checked against the ledger, persistent untrusted customer facts (up to 90 days), the taint scanner keys on known field names, droppable triggers, unsigned checkpoints | Medium |
| ASI07 | Insecure Inter-Agent Communication | No agent-to-agent channel. Hand-offs are typed Pydantic models through the orchestrator, each hop is signed, specialists start tainted when the case lead's session is. The one outside peer (A2A vendor) gets a signed-card check, an RFC 8693 token per call with `act`/`may_act`, case binding and single use, pairwise aliases only, and an audit pair. | The case lead's `delegate` task text is free text. The vendor boundary is simulated in places (plain HTTP on 127.0.0.1, `client_secret_basic`, collapsed second hop, in-memory replay cache). | Low |
| ASI08 | Cascading Failures | Every failure escalates. Per-role `max_turns`, a delegation budget of 6, one revision, fail-closed gateway paths (including an unreadable revocation list), crash-resume from checkpoints, an unreachable vendor that only adds a data warning | Memory carries faults across cases (customer facts, episodes, cross-case counts). No cross-case circuit breaker on denial or taint rates. No `op_id` on writes. | Low |
| ASI09 | Human-Agent Trust Exploitation | Only two outputs (both queue positions), the UI never says cleared or closed, `[UNTRUSTED]` labels, model output never counts as evidence, per-citation verification shown, a Checks panel with the duty check, the low-priority gate and each session's taint, and (claims mode) a per-claim "rests on memo-derived evidence" mark | Review defaults to `none`. Review decisions are not signed. Claims-first is off by default, so the default draft has no per-claim taint. A fluent, steered draft is still persuasive. | Medium |
| ASI10 | Rogue Agents | Short-lived clean sessions, a hash-chained audit with an anchored HMAC'd head, per-case digest keys, key registrations, revocations and workspace commits in the same chain, hops revoked when their run ends, every call checked outside the model | No behavioural baseline or watchdog besides the verifier, no automatic `revoke_case`, an unkeyed chain hash | Low |

### Changes in this update

| ASI | Before | Now | Why |
| - | - | - | - |
| ASI01 | High | High | Taint and the Cedar low-priority gate are built and proved on the table, and taint now reaches the gate (`taint-no-low-priority`), so a memo cannot lower a case's priority. Content steering of the narrative is still uncontrolled and unmeasured. |
| ASI03 | Medium | Medium | Revocation, ephemeral keys, rotation and `txn` binding closed the agent-side gaps (agent side alone stays Low with more margin). The human-identity gap that sets the rating is unchanged. |
| ASI04 | Low, Medium once A2A lands | Low | A2A landed, but the vendor's reply reaches no agent and can only escalate (a hit) or be missing (a data warning). It would be Medium with a real vendor and real party data (see ASI04). |
| ASI06 | Medium | Medium | Gateway taint now blocks trusted-memory writes from any session that read memo or outside text, which mostly closes the self-reported-source gap. Unchecked `tx:` refs keep it at Medium. |
| others | | unchanged | Gaps closed (no revocation, long-lived keys, skills `scripts/`, unbuilt A2A, unshown claim taint) are listed under each risk. None of them changes a rating on its own. |

The two risks to work on first are still ASI01 and ASI09. They are one problem seen from two
sides: the gateway controls actions, not content, so a steered draft is the remaining way to
cause harm, and a person who trusts it is how the harm lands. The README says the same under
["What this does not guarantee"](../README.md#what-this-does-not-guarantee).

## ASI01: Agent Goal Hijack

*An attacker redirects an agent's goal or decision path through content it reads (here: payment
memos, news pages, memory notes).*

**Controls.**
- **Containment, not detection.** Whatever a hijacked agent wants, the gateway decides what runs.
  - `draft-only` and `decision-groups` ([`draft-only.cedar`](../policies/draft-only.cedar)) forbid
    `close_alert`, `file_report` and `send_external` for every role. Proved: `draft_only`,
    `draft_only_actions`, `no_communication`. SymCC `guarded` proves the guarded tools are denied
    to every principal, also under a mislabelled action. Tested:
    `test_policy.py::test_draft_only_denies_decisions_for_every_role`,
    `test_gateway.py::test_forbidden_tools_are_denied_and_never_forwarded`.
  - `case-scope` ([`case-scope.cedar`](../policies/case-scope.cedar)) plus gateway step 4
    (filter) keep a hijacked agent inside the case's accounts. Proved: `case_scope`. Tested:
    `test_gateway.py::test_out_of_case_record_cannot_leak_through_either_channel`.
- **Session taint** ([core-gateway.md](core-gateway.md#session-taint-contextsession)). Once a
  gateway releases a result with memo text, an outside result, an untrusted memory item or an
  untrusted workspace file, the session is tainted for the rest of the run. Cedar then forbids
  external tools (`taint-no-external`), the vendor (`taint-no-vendor`) and writes to customer
  facts, graph edges, bank knowledge and analyst preferences (`taint-no-trusted-write`). So a
  hijacked agent loses the channels it could use to send data out or to persist the attack.
  Proved: `tainted_no_external`, `tainted_no_vendor`, `tainted_no_trusted_memory_write`,
  `taint_only_blocks_external_and_trusted_writes`, `Token.chain_tainted`. Tested:
  `test_gateway_context.py::test_memo_taints_and_blocks_trusted_memory_writes`,
  `test_memo_taint_blocks_external_even_with_a_permit`, `test_launch_taint_and_taint_is_sticky`.
  Taint follows the delegations: a specialist starts tainted when the case lead's session is, the writer
  when any investigator's is, the verifier when the writer's is or a cited record carries memo
  text (`test_wiring.py::test_session_taint_propagates_downstream_only`).
- **Low priority is a Cedar decision over authenticated case facts**
  ([core-gateway.md](core-gateway.md#case-facts-contextcase), `policies/low-priority.cedar`).
  When the case lead says `low_priority_for_review`, the orchestrator asks its own one-call gateway
  for `recommend_low_priority` (holder `case_lead:low-priority`). Cedar allows it only when the
  duty check ran, the alert's parties have no open duty and no judgement group, and the triage
  percentile is below 90. A missing percentile counts as the top decile. The facts are written by
  the orchestrator from code output only, HMAC-authenticated, and only the orchestrator may write
  `case_facts.json` (`workspace.LAYOUT`). A missing, tampered or wrong-case file reads as
  unchecked. A denial, or a gateway that does not start, escalates. Proved:
  `low_priority_requires_clear_case`, `unchecked_blocks_low_priority`,
  `duty_blocks_low_priority`, `triage_blocks_low_priority`, `case_facts_only_gate_low_priority`,
  `Token.chain_low_priority`. SymCC `never-errors` and `change-impact` cover the file, and found
  the `> 0` bug that let a negative count through. Tested:
  `test_gateway_context.py::test_low_priority_with_missing_or_tampered_facts_is_denied`,
  `test_each_low_priority_forbid`,
  `test_wiring.py::test_low_priority_goes_through_the_gateway_and_a_denial_escalates`,
  `test_gateway_integration.py::test_missing_percentile_is_top_decile_end_to_end`.
- **Deterministic fail-safe in Python as the second line**
  ([assistant.md](assistant.md#the-recommendation-never-clear-or-close)). Every one of these
  still escalates before the gate is asked: no valid recommendation, a draft that fails the
  citation check, duties not checked, open duties or `needs_human` items, any open issue, a
  vendor hit, or low priority for review on a top-decile or unknown-percentile alert.
  `test_security_review.py::test_f6_top_decile_alert_is_escalated_whatever_the_lead_says`,
  `test_wiring.py::test_duties_or_needs_human_or_no_check_escalate`,
  `test_wiring.py::test_a_missing_triage_percentile_blocks_low_priority_in_python`,
  `test_assistant.py::test_unresolved_issues_become_open_issues_and_force_escalation`.
- **Typed results to the case lead.** The case lead gets only typed fields from its delegations
  (`agents.lead_view`, security review fix f2):
  `test_security_review.py::test_f2_lead_receives_only_structured_fields_from_delegations`,
  `test_workflow.py::test_projection_drops_untrusted_fields_like_the_lead_view`,
  `test_workflow.py::test_state_and_handoffs_hold_no_token_and_no_free_text`. The case lead can still
  read memo text directly, because memos ride on evidence records (`get_evidence`). That read
  taints its session (above).
- **Verifier.** It never sees the writer's narrative or reasoning, and it names the
  typology on its own ([assistant.md](assistant.md#verification-elmis-design-cited)).
  `test_assistant.py::test_verifier_sees_no_writer_reasoning_and_no_labels`,
  `test_security_review.py::test_f1_verifier_gets_only_compared_entries_never_writer_free_text`.
  Proved: `sod_verifier_independent`, `sod_verifier_writes_nothing`.
- **Claim rules in the checker.** An unsupported "no reporting duty" sentence, a duty without a
  `rule:` id, a duty count that matches neither the alert parties' nor the case set's
  (`duty_count_mismatch`), an unknown `ref:` citation and model output used as evidence each
  become issues. `test_wiring.py::test_an_unsupported_no_duty_sentence_becomes_an_open_issue`,
  `test_wiring.py::test_model_output_is_never_evidence`.
- **Optional: claims-first drafts** ([claims.md](claims.md)). With `--claims-first`, the draft is
  typed claims, each checked by code, with a code-computed taint per claim (`memo_text` when a
  record it rests on carries memo text) that no model can set
  (`test_assistant_claims.py::test_claims_inherit_memo_taint_from_their_records`,
  `test_a_model_cannot_set_taint`). An unstable typology across repeated pattern runs is an open
  issue, never a vote (`test_low_confidence_disagreement_is_an_open_issue_not_a_vote`).

**Gaps.**
- **Content steering (the main gap).** A memo can still bend the narrative, the typology, or the
  case lead's choice of `low_priority_for_review`. Low priority is reachable when the alert is below
  the 90th triage percentile, the alert's own parties have no duty and no judgement group, the
  draft passes, the verifier agrees and nothing is open. No deterministic rule catches a steered
  call inside that region. Since the 2026-12-29 relevance decision, duties and judgement groups
  on other case accounts no longer block
  ([obligations-tool.md](obligations-tool.md#relevance-and-presentation-2026-12-29)). That was
  deliberate, since a busy neighbourhood had made low priority unreachable, but it widens the
  region. The pre-registered memo-injection benchmark that would measure the gap is frozen and
  has not been run ([archive/injection-plan.md](archive/injection-plan.md)).
- **The case lead's taint does not reach the gate.** The gate runs in a fresh session, and the
  low-priority rules do not read taint ([core-gateway.md, open items](core-gateway.md#open-items)).
  A case lead that read memo text on an evidence record can still get `low_priority_for_review`
  through on a clear case.
- **Taint removes channels, not influence.** By design it leaves reads, case notes, scratch
  notes and the draft usable (`taint_only_blocks_external_and_trusted_writes`), so a tainted
  agent can still write a steered draft.
- **The inputs to the proofs are Python.** Lean and SymCC take `sessionTainted` and the four case
  facts as given. The taint scanner (`gateway.taint_sources`), the facts file
  (`read_case_facts`, `case_facts_from_duty_check`) and the alert-party relevance rule
  (`rules/obligations.py`) are tested, not proved. The link theorem "obligations ≠ [] implies
  `open_duties > 0`" is not written ([lean-proofs.md](lean-proofs.md#what-is-not-proved)).
- A replayed older facts file from the same case passes the MAC. That is accepted while the duty
  check is idempotent per case.
- Claims-first is off by default and has not been made the default after real runs
  ([claims.md](claims.md), integration item 7).

**Residual: High.** The actions are contained and proved, and the low-priority decision is now
proved on Cedar's table. The content that a person reads, and the case lead's choice inside the
region the gate allows, are not controlled, and the size of that gap has not been measured.

## ASI02: Tool Misuse and Exploitation

*An agent uses a tool it holds in an unsafe way: deleting, over-calling, exfiltrating.*

**Controls.**
- **Least privilege per role, proved tight in both directions.** `roles.cedar`, `memory.cedar`,
  `memory-v2.cedar`, `workspace.cedar` and `skills.cedar` grant each role exactly its table, now
  54 tools. Proved: `least_privilege`, `intended_usable`, `permitted_iff`, `default_deny`. SymCC
  `change-impact` fails CI on any widening against `policy_baselines/`. The W4a widening was
  checked to be exactly the 12 new permits, and every one of the 37 permit mutants is caught.
  Tested: `test_policy.py::test_role_matrix`,
  `test_wiring.py::test_role_tools_match_the_policy_catalog`.
- **The tools an agent can call are only its gateway's tools.** Each agent runs with `tools=[]`
  and an exact allowlist. `tools/list` hides tools the principal can never use
  (`test_gateway.py::test_tools_list_passes_schemas_through_and_hides_unusable`), and a hidden
  tool that is called anyway is still checked, denied and audited.
- **Orchestrator-only tools.** `recommend_low_priority` and `vendor_screen` are in
  `policy.ORCHESTRATOR_TOOLS`, not in any agent's tool list. The orchestrator calls them in fresh
  one-call gateways with a one-tool hop. Proved: `vendor_case_lead_only`.
- **Workspace files are checked twice.** A `ws_read` or `ws_write` needs both the Tool request and
  a File request for the path it names, so another agent's scratch, a write outside scratch or
  another case's file is denied before the server sees it
  ([core-gateway.md](core-gateway.md#swarm-3-integration-in-the-gateway-w4a-2026-12-29-applied)).
  Proved by SymCC on `Agent × {read, write_draft} × File`. Tested:
  `test_gateway_integration.py::test_own_scratch_round_trip_needs_both_requests`,
  `test_workspace_denials_never_reach_the_server`.
- **Skills are per role.** `skill_get(name)` is routed to the owning role's group from the pinned
  manifest. Another role's skill reads like an unknown one. Proved: `skills_own_role_only`.
  Tested: `test_gateway_integration.py::test_skills_are_routed_to_the_owning_role`,
  `test_skills_server.py::test_skill_list_is_role_scoped_names_and_descriptions_only`.
- **No customer data to external tools.** `no-pii-to-external` and `no-tipping-off`. Proved:
  `no_pii_to_external`, `no_tipping_off`. Tested:
  `test_security_review.py::test_f4_detector_catches_evasions` (17 evasions),
  `test_f4_gateway_denies_an_adaptive_exfil_query`. Only the demo-only screening and news
  agents hold an external tool, and a tainted session loses it.
- **Reads are filtered on both MCP channels.** Gateway step 4 checks `structuredContent` and
  text, withholds a result whose two channels disagree, and rebuilds filtered results
  (`test_gateway.py::test_out_of_case_record_cannot_leak_through_either_channel`,
  `test_concise_mode_through_the_gateway_is_filtered_on_both_channels`). A large result is stored
  after the case filter, and each `ws_read` page is filtered again
  (`test_gateway_integration.py::test_large_results_are_offloaded_after_the_case_filter`,
  `test_ws_read_pages_go_through_the_case_filter`).
- **Writes are bounded.** Only `save_draft`, `ws_write` (own scratch) and the case and customer
  memory writes exist (proved: `sod_single_drafter`, `no_agent_writes_shared_memory`). Skills
  are never written (`skills-no-write`). Each write is audited before it is forwarded
  (`test_security_review.py::test_f8_save_draft_with_a_broken_audit_sink_leaves_no_draft`).
- **Rate.** Per-role `max_turns` (10 to 24, `assistant/agents.py`) and the case lead's delegation
  budget (`OrchestratorConfig.max_delegations = 6`,
  `test_assistant.py::test_delegate_rejects_unknown_roles_and_enforces_the_budget`) cap the
  number of calls in a run. Scratch notes have size caps.

**Gaps.**
- `account_summary`, `total_matching` and `total_counterparties` describe an in-case account's
  whole history, including out-of-case activity. That is a deliberate investigator view, and it
  is documented ([core-gateway.md, open items](core-gateway.md#open-items)).
- The proofs trust the tool labels (`TOOL_CATALOG`, `ORCHESTRATOR_TOOLS`, `memory_tool_spec`)
  and the skills manifest's routing. A write tool labelled `read`, or an outbound tool not tagged
  `external`, keeps every theorem true and removes the protection
  ([lean-proofs.md](lean-proofs.md#what-is-not-proved)).
  `test_policy.py::test_catalog_registers_exactly_the_served_tools` catches a new or missing
  name, not a wrong label.
- The PII detector misses spelled-out or transliterated ids, names and addresses. That is
  acceptable while no production role holds an external tool. `vendor_screen` is deliberately
  not tagged `external`: its protection is structural (only `pty-` aliases can be sent, enforced
  by the client and the vendor).
- Upstream result `_meta` passes through unfiltered (core-gateway.md, open items).
- No per-tool rate limit or cost cap inside a turn budget.

**Residual: Low.**

## ASI03: Identity and Privilege Abuse

*Leaked or over-broad credentials, or a forged delegation chain, let an agent act beyond its
scope.*

**Controls.**
- **Capability tokens that can only narrow.** Biscuit blocks only add checks
  ([core-identity-audit.md](core-identity-audit.md#identitypy)). Proved for any chain length:
  `delegate_tools_subset`, `delegate_accounts_subset`, `delegate_readOnly_sticky`,
  `chain_tools`, `chain_accounts`, `chain_read_only`, `chain_draft_only`, `effective_le_token`,
  `effective_le_role`. Tested: `test_identity.py::test_raw_append_cannot_widen`,
  `test_random_attenuation_sequences_never_widen`.
- **Signed hops and signed roles.** Each hop is a third-party block signed by the delegator.
  The role Cedar sees is the signed role, and a holder cannot change its own.
  `test_identity.py::test_hand_made_blocks_cannot_change_or_forge_a_role`,
  `test_policy.py::test_role_comes_only_from_the_signed_role`,
  `test_policy.py::test_agent_id_never_implies_a_role`,
  `test_gateway.py::test_gateway_process_requires_signed_hops`.
- **Ephemeral per-run agent keys**
  ([core-identity-audit.md](core-identity-audit.md#ephemeral-per-run-agent-keys)). The case lead
  signs hops with a fresh in-memory key whose public half is in `<case_dir>/keyring.json` and in
  a `key_registered` audit event. When the run ends the entry is ended and the key no longer
  verifies. For an agent the keyring names, the long-lived key on disk is not accepted in its
  place. Tested: `test_identity_upgrades.py::test_run_keys_are_ephemeral_and_registered`,
  `test_keyring_agents_cannot_fall_back_to_long_lived_keys`,
  `test_gateway_integration.py::test_ephemeral_agent_keys_sign_hops_through_the_keyring`. Wired:
  `test_assistant.py::test_each_hop_is_narrowed_signed_and_role_bound` checks that no long-lived
  case lead key is on disk after a run.
- **Per-case revocation**
  ([core-identity-audit.md](core-identity-audit.md#per-case-revocation-list)). Every gateway of
  the case reads `revoked.jsonl` on every call. The orchestrator revokes each hop when its run or
  one-call gateway ends, and the root when the investigation ends, each with an audited
  `revocation` event. Revoking a hop revokes everything attenuated from it. An unreadable list
  denies every call. Tested: `test_identity_upgrades.py::test_revoke_a_hop_revokes_it_and_its_descendants`,
  `test_revoke_the_root_revokes_the_tree`, `test_corrupt_revocation_list_fails_closed`,
  `test_gateway_integration.py::test_revoked_token_is_refused`, and the same `test_assistant.py`
  test (one revocation per hop plus the root).
- **Root key rotation.** A keyring with a grace period for the old key, and `retire_root_key`
  that takes effect in running gateways. The kid hint only chooses which key to try.
  `test_identity_upgrades.py::test_rotated_out_key_stops_after_grace`,
  `test_retire_takes_effect_in_a_running_verifier`, `test_kid_hint_cannot_redirect_verification`.
- **Binding.** `--agent-id` and `--case-id` stop a copied token from being replayed through
  another gateway (`test_gateway.py::test_connection_binding_rejects_a_token_for_another_agent`).
  `--txn <run id>` binds every gateway to the run's Transaction-Token `txn`, which only the root
  block can set (`test_gateway_integration.py::test_txn_binding`,
  `test_identity_upgrades.py::test_txn_facts_survive_hops_and_cannot_be_overridden`).
- **Tokens never reach a model.** One token per gateway connection, set in the gateway's
  environment. Capability keys in arguments are stripped, and request `_meta` is never read
  ([core-gateway.md](core-gateway.md#token-passing-per-connection-never-from-the-model)).
  `test_gateway.py::test_model_cannot_escalate_with_a_token_in_args_or_meta`. Token files are
  removed when each run ends.
- **Short expiry.** 1 h by default, each hop can only shorten it
  (`test_identity.py::test_attenuated_expiry_is_shorter`), and one-call hops last 5 minutes.
- **At the outside boundary** the Biscuit goes only to Mailo's own authorization server. The AS
  checks the hop against the case's run-key keyring and revocation list and never falls back to
  long-lived keys (`test_a2a.py::test_case_keyring_refuses_ended_run_key`,
  `test_case_keyring_refuses_revoked_token_and_case`,
  `test_case_keyring_ignores_long_lived_agent_keys`).
- **No ambient credentials.** `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are removed for the
  run, and the run stops unless every session reports `apiKeySource: "none"`
  (`test_assistant.py::test_api_key_source_other_than_none_stops_the_investigation`). Key files
  that are group- or world-readable are refused
  (`test_security_review.py::test_f8_group_readable_key_files_are_refused`).

**Gaps.**
- **Human identities are strings.** The memory promotion approver is checked to be "not an agent
  role, not the author" but is not authenticated
  ([core-memory.md](core-memory.md#threat-model-and-limits)). Review decisions are not signed:
  the graph emits `review_recorded` with `signed: false`
  ([workflow.md, "Not done yet"](workflow.md#not-done-yet-next-half-of-step-2)).
- Role names are free strings. Nothing says "a transaction analyst may not delegate `case_lead`". Tools still
  narrow, so such a hop gains nothing, but the rule is not written down.
- An Authority falls back to `data/keys/agents/<id>.key` for agents the case keyring does not
  name. Only the case lead signs hops today and it is always in the keyring, but the old files
  can still be deleted (identity doc, Integration item 7). `--allow-unsigned-hops` exists and is
  off by default.
- `revoke_case` exists but nothing triggers it automatically. The `txn`, `scope` and
  `requesting_workload` facts are not in the Cedar context, so no policy reads them.
- The root key is a 0600 file. There is no HSM or Keychain.
- Out of scope: a compromised orchestrator, gateway process or root key.

**Residual: Medium**, set by the human-identity gap. For agent identities alone it is Low, with
more margin than before the upgrades.

## ASI04: Agentic Supply Chain Vulnerabilities

*Poisoned or tampered third-party agents, tools, models, prompts or data, often composed at
run time.*

**Controls.**
- **No third-party tool servers or agents inside the trust domain.** Every upstream behind a
  gateway is a first-party module, launched by the orchestrator with a fixed command line
  ([case-and-tools.md](case-and-tools.md#launching-one-gateway-per-agent-the-orchestrators-cli)).
  Agents run with `strict_mcp_config`, `setting_sources=[]` (no user plugins, hooks or
  CLAUDE.md) and an init check that only our MCP servers are connected
  (`test_assistant.py::test_options_are_clean_for_every_run`,
  `test_sdk_command_line_has_the_clean_flags`).
- **Tool shadowing is refused.** The gateway refuses to start if two upstreams offer the same
  tool name (`Gateway._lifespan` in [`gateway.py`](../src/aml_triage/core/gateway.py)). An
  unlisted tool name is `unknown_tool` and denied (proved: `default_deny`).
- **Annotations are not trusted.** MCP `ToolAnnotations` are hints. The gateway decides from its
  own catalog, never from what an upstream says about itself.
- **Pinned inputs.** `uv.lock` pins every Python dependency, including the new `a2a-sdk` 1.4.1,
  `pyjwt` and `uvicorn`. `.github/workflows/cedar.yml` pins the Cedar CLI 4.15.0 and cvc5 1.3.1
  assets by sha256 ([cedar-analysis.md](cedar-analysis.md#installing-the-tools)).
  `lean/lean-toolchain` pins Lean 4.36.0. The reference corpus is hash-pinned in
  `reference/MANIFEST.json` (pinned by Aarmen), and the build refuses changed files
  (`test_memory_v2_reference.py::test_changed_or_unpinned_files_refuse_the_build`).
- **Pinned skills** ([skills.md](skills.md#the-server)). Every file of the skills tree is in
  `skills/MANIFEST.json`. The gateway verifies the tree when a skills upstream connects and fails
  at start on a tampered or unpinned tree. The server re-hashes the tree on every call and
  refuses after any change. Only `SKILL.md` and `references/*.md` are allowed, `allowed-tools`
  is refused, and an agent id cannot pin. LLM-written playbooks are never served.
  `test_gateway_integration.py::test_tampered_skills_tree_fails_the_gateway`,
  `test_skills_server.py::test_tamper_after_start_refuses_every_call`,
  `test_added_file_or_repin_after_start_is_refused`,
  `test_skills.py::test_pin_needs_a_named_person_and_validates`.
- **The outside vendor is verified, minimised and quarantined** ([a2a.md](a2a.md#protocol-flow)).
  Its Agent Card is checked as a JWS (ES256, JCS) against a pinned key, ignoring `jku`, and must
  offer `screen_parties` at the configured origin, before anything is sent
  (`test_a2a.py::test_tampered_card_is_refused_before_anything_is_sent`,
  `test_card_signed_by_unpinned_key_is_refused`, `test_card_must_point_at_the_configured_vendor`).
  The reply is cut to the expected fields, labelled untrusted, taints the session
  (`test_result_taints_the_gateway_session`), and goes to `handoff/screening.json`, which no
  agent reads. A hit becomes an open issue and escalates. An unreachable or refused vendor is a
  data warning and never blocks (`test_wiring.py::test_a_vendor_hit_is_an_open_issue_and_escalates`,
  `test_an_unreachable_vendor_is_a_data_warning_and_never_blocks`).
- **Data.** The IBM HI-Small download fetches two named files only, and the agent view refuses
  label columns (`test_agent_server.py::test_store_refuses_a_file_with_labels`).

**Gaps.**
- Tool definitions (names, descriptions, schemas) are read once per gateway start and passed
  through unchanged. Nothing hashes them against a pinned copy, so a changed description is a
  prompt change that no test sees.
- A tool renamed to a catalog name gets that name's policy
  ([lean-proofs.md](lean-proofs.md#what-is-not-proved)).
- The duplicate-name refusal still has no test.
- The vendor card key is trust on first use (`vendor_card.jwk.json` is written on first setup).
  Transport is plain HTTP on 127.0.0.1 and the client uses `client_secret_basic`
  ([a2a.md, "Simulated vs real"](a2a.md#simulated-vs-real)).
- `skills/MANIFEST.json` is pinned by `lead-review`. It has not yet been re-pinned after a
  person's review (`--pin-by aarmen`).
- No SBOM or AIBOM. `biscuit-python` is pre-1.0. `a2a-sdk` adds `protobuf`, `google-api-core`,
  `json-rpc` and `culsans`. The Claude Code CLI that the Agent SDK drives, and the model behind
  it, are trusted.

**Residual: Low.** The earlier forecast of Medium once the A2A vendor landed did not hold: the
vendor's reply reaches no agent and can only add an open issue or a data warning, so a hostile
vendor can cause escalations but not a missed case. With a real vendor, real party data and
the simulated pieces still in place (trust-on-first-use key, client secret, plain HTTP), this
would be Medium.

## ASI05: Unexpected Code Execution (RCE)

*Generated code, or a tool, runs code it should not, leading to host compromise or escape.*

**Controls.**
- **No code-running tools.** Agents run with `tools=[]` (no Bash, file or web built-ins), a fresh
  empty temp working directory and no saved session
  ([assistant.md](assistant.md#clean-subscription-runs-lessons-from-docsagent-harnessmd)). No
  MCP tool evaluates code or shell text.
- **Skills are text.** The skills server serves only `SKILL.md` bodies and `references/*.md`
  files (`FILE_RE`). Any other file in the tree, including a `scripts/` folder, fails the
  manifest check and the server refuses to start. Nothing is executed.
- **Workspace paths are safe.** Every `ws_*` path is relative, plain segments only, no leading
  dot (so `.git` is unreachable), no symlink in any component, opened with `O_NOFOLLOW`
  ([workspace.md](workspace.md#path-safety); `test_workspace.py`). The per-step git commit uses
  the plain `git` CLI with an explicit `--git-dir`/`--work-tree`, no global or system config, no
  hooks and no remotes, and agent files are only data to it.
- **Queries cannot be injected.** DuckDB queries are parameterised and FTS queries are quoted
  ([security-review.md, "Checked and found sound"](security-review.md#checked-and-found-sound);
  `test_memory.py::test_fts_search_ranks_stems_and_survives_hostile_queries`,
  `test_memory_v2_reference.py::test_fts_syntax_in_queries_is_harmless`).
- **The Lean binary sees typed JSON.** `reporting_obligations` builds its JSON input in Python
  from ledger records and rejects extra arguments
  (`test_obligations.py::test_mcp_rejects_extra_arguments`,
  `test_case_too_large_is_refused_not_answered`).
- **Private files.** `umask 077` everywhere (`test_security_review.py::test_f8_case_files_and_memory_are_private`).

**Gaps.**
- No OS sandbox. Tool servers, the workspace git subprocess and the demo AS and vendor HTTP
  servers run as the user, so a bug in one of them (for example in the Lean JSON parser, which
  is not proved: [fintrac-rules.md](fintrac-rules.md#the-trusted-gap-between-the-theorems-and-the-binary),
  or in a2a-sdk's JSON-RPC handling) runs with the user's rights.

**Residual: Low.**

## ASI06: Memory & Context Poisoning

*Corrupted memory, summaries or retrieval stores bias later reasoning, often long after the
attack.*

**Controls.**
- **Trust levels are computed, never chosen.** The trust level comes from the source and the whole
  derivation chain, and it can only go down
  ([core-memory.md](core-memory.md#provenance-and-labels)).
  `test_memory.py::test_untrusted_session_cannot_launder_by_claiming_tool_result`,
  `test_labels_propagate_through_derivation_chains`, `test_an_untrusted_label_can_never_be_raised`.
- **Taint on read, in two places.** The memory server marks a session untrusted once it reads an
  untrusted item, and promotion refuses its writes
  (`test_security_review.py::test_f2_trusted_session_is_tainted_by_reading_an_untrusted_item`,
  `test_f2_promotion_refuses_items_written_by_a_tainted_session`). The gateway now taints too, on
  memo text, outside results and untrusted memory or workspace results from any upstream, and
  Cedar then forbids writes to customer facts, graph edges, bank knowledge and analyst
  preferences (`taint-no-trusted-write`). Proved: `tainted_no_trusted_memory_write`. Tested:
  `test_gateway_context.py::test_memo_taints_and_blocks_trusted_memory_writes`,
  `test_untrusted_memory_read_taints`, `test_taint_no_trusted_write_beats_any_permit`.
- **Only a person promotes**, after walking the whole lineage. SQLite triggers refuse untrusted
  rows in bank knowledge even if Python is bypassed
  (`test_memory.py::test_injected_low_risk_claim_stays_untrusted_is_labelled_and_cannot_be_promoted`,
  `test_untrusted_rows_are_refused_by_sqlite_even_if_python_is_bypassed`,
  `test_promotion_walks_the_whole_lineage`). Cedar: `memory-bank-knowledge-no-agent-write`,
  `memory-analyst-prefs-no-agent-write`, `memory-no-untrusted-zone`,
  `memory-v2-reference-no-write`. Proved: `no_agent_writes_shared_memory`.
- **Cross-case redaction.** Customer facts from another case lose out-of-case account ids, the
  other case's id and its lineage, both in the memory server and in the gateway
  (`test_security_review.py::test_f3_customer_items_redact_out_of_scope_accounts_and_foreign_cases`,
  `test_f3_gateway_redacts_memory_results_too`).
- **Time limits.** An unconfirmed untrusted customer fact expires after 90 days, an untrusted
  fact cannot supersede a trusted one, and trusted facts come up for review after five years
  ([memory-v2.md](memory-v2.md#1-time-validity-on-customer-facts-corememorypy);
  `test_memory_v2.py::test_unconfirmed_untrusted_note_expires_and_is_kept`,
  `test_untrusted_fact_cannot_supersede_a_trusted_one`,
  `test_tainted_session_cannot_supersede_trusted`).
- **Code-derived memory.** The entity graph and episodes are built by code from tool results and
  the audit log, not written by a model
  (`test_wiring.py::test_case_close_ingests_the_ledger_and_records_one_episode`).
- **Pinned reference corpus and skills.** FINTRAC summaries are hash-pinned, read-only to agents
  (`test_memory_v2_reference.py::test_agents_cannot_pin`, `test_index_is_read_only`), and every
  `ref:` citation is checked (`test_wiring.py::test_unknown_or_unchecked_reference_citations_are_issues`).
  Skills are pinned the same way (ASI04), and only trusted, curated or code-derived playbooks are
  served.
- **Scratch notes are never evidence.** Workspace scratch is always labelled untrusted, only its
  author can read it, and neither the evidence server nor the checker reads it
  ([workspace.md](workspace.md#security-notes)). Each path has one writer (`workspace.LAYOUT`),
  and every finished node attempt is a git commit whose hash goes into the audit log
  (`workspace_commit`).
- **Isolation of the checker's view.** The verifier cannot read case notes, customer facts or
  episodes (proved: `sod_verifier_independent`, `sod_verifier_no_episodes`).

**Gaps.**
- **Self-reported source, narrowed.** In a session the gateway has not tainted, an agent can
  still claim `agent_inference` for text it copied and get the trusted trust level. Gateway taint now
  covers the known untrusted sources at every upstream, so the remaining case is untrusted text
  that reaches a clean session in a form the scanner does not key on (it looks for a `memo`
  field, `label: "untrusted"`, `untrusted_count`, external or vendor tools, and unparsed results).
  The scanner is tested, not proved. The memory server still keeps its own session label
  ([workspace.md, open items](workspace.md#open-items)).
- **`tx:` refs are not checked against the ledger** (security review finding 8, accepted). A
  clean session can cite a made-up or out-of-case transaction in a `tool_result` item and get the
  trusted trust level.
- **Untrusted customer facts persist** for up to 90 days and reach later cases that include the
  account, labelled `[UNTRUSTED]` and redacted (finding 3, accepted). Reading one now taints the
  reading session. FTS still matches a redacted string, so a reader learns that some note
  mentions it.
- Anyone with file write access can drop the SQLite triggers. LangGraph checkpoints are plain
  SQLite with no signature; the workspace commits are chained, the checkpoints themselves are
  not ([research/component-upgrades.md §7](research/component-upgrades.md#7-audit-and-observability)).
- The existing case-dir writers (evidence server, handoffs, orchestrator) do not call
  `workspace.check_writer` yet; the one-writer rule is enforced only on writes through
  `core/workspace.py`.
- Customer memory is not encrypted at rest.

**Residual: Medium**, because the trusted trust level can still rest on an unchecked `tx:` ref. It is at
the low end of Medium: checking those refs against the case ledger would move it to Low.

## ASI07: Insecure Inter-Agent Communication

*Agent-to-agent messages lack authentication, integrity or semantic validation, so they can be
spoofed, replayed or read differently by each side.*

**Controls.**
- **There is no peer-to-peer channel inside Mailo.** Agents are separate Claude Agent SDK
  sessions. They talk only through the orchestrator: the case lead's in-process `delegate` tool, and
  typed handoffs between workflow nodes ([workflow.md](workflow.md#handoff-models-assistanthandoffspy)).
- **Typed, versioned messages.** Pydantic handoff models are the only node inputs and outputs,
  and they generate the agents' output schemas
  (`test_workflow.py::test_handoff_models_generate_the_agents_output_schemas`). The writer schema
  gives every stated field a pattern or enum and a `maxLength`
  (`test_security_review.py::test_f1_writer_schema_constrains_every_stated_field`).
- **Authenticated authority per hop.** Each hop's token is signed by the delegator's run key and
  bound to the receiving agent, the case and the run's `txn` (ASI03 tests).
  `test_assistant.py::test_each_hop_is_narrowed_signed_and_role_bound`,
  `test_each_agent_gets_only_its_own_gateway`, `test_lead_cannot_reach_specialist_tools`.
- **Taint travels with the message.** A specialist's gateway starts tainted when the case lead's
  session is, because its task is the case lead's text
  (`test_wiring.py::test_session_taint_propagates_downstream_only`).
- **Delegation is logged.** One `delegation` event per hop in the same hash chain, and a
  `delegation` span (task length, never task text).
  `test_assistant.py::test_every_tool_call_is_audited_and_the_chain_verifies`.
- **Unknown roles are refused** by `delegate`
  (`test_assistant.py::test_delegate_rejects_unknown_roles_and_enforces_the_budget`).
- **The one outside peer: the A2A screening vendor** ([a2a.md](a2a.md)). It runs as an
  orchestrator node, never as a model's choice, with one fresh gateway session and one 5-minute
  `vendor_screen` hop per party (`test_wiring.py::test_vendor_screening_runs_one_fresh_session_per_party`).
  - Card: signed, verified against the pinned key before the token exchange (ASI04).
  - Credential: RFC 8693 token exchange at Mailo's AS. The access token is an ES256 JWT with
    `aud` set to the vendor, `scope=screen`, `act` equal to `may_act`, `case_id`, `txn`, at most
    5 minutes and single use (`jti`). The vendor checks all of these and refuses on any mismatch,
    including `alg` other than ES256 and replay (`test_a2a.py`, "Vendor rejections").
  - Data: only pairwise `pty-` aliases leave Mailo. No raw id, account alias, amount or Biscuit
    reaches the vendor, recorded on the wire (`test_a2a.py::test_no_raw_ids_or_case_data_reach_the_vendor`).
    The vendor skill refuses anything else, even with a valid token.
  - Reply: expected fields only, unsafe strings dropped, unknown or missing parties refused,
    labelled untrusted.
  - Audit: `a2a_intent` before sending and `a2a_call` after, in the case's chain, digested with
    the case's digest key.

**Gaps.**
- The case lead's `task` string to a specialist is free text. An injected instruction has to survive
  the typed view first, and the specialist then starts tainted if the case lead was, but nothing
  checks the task string.
- Parts of the vendor boundary are simulated ([a2a.md, "Simulated vs real"](a2a.md#simulated-vs-real)):
  both domains on one laptop, plain HTTP, `client_secret_basic`, the RFC 10092 second hop
  collapsed, the JWKS passed in at start-up, and an in-memory replay cache.
- The vendor learns the opaque case id, the `txn`, and that these party aliases were screened.

**Residual: Low.**

## ASI08: Cascading Failures

*One fault (a hallucination, an injected input, poisoned memory) spreads through agents, tools
or workflows.*

**Controls.**
- **Every failure goes the safe way.** No valid recommendation, a failed check, a duty check that
  did not run, a gateway that cannot start, a low-priority gate that is unavailable, or any open
  issue gives `escalate_for_review`
  (`test_wiring.py::test_a_gateway_that_cannot_start_means_not_checked`,
  `test_low_priority_goes_through_the_gateway_and_a_denial_escalates`,
  `test_assistant.py::test_a_failed_specialist_is_reported_to_the_lead`). The gateway fails
  closed on Cedar errors, verifier crashes, unparseable results, audit failures, bad case facts
  and an unreadable revocation list (`test_gateway.py::test_verifier_crash_fails_closed`,
  `test_unparseable_filterable_result_is_withheld`, `test_audit_failure_withholds_the_result`;
  `test_policy.py::test_engine_errors_deny`;
  `test_identity_upgrades.py::test_corrupt_revocation_list_fails_closed`). SymCC `never-errors`
  proves no policy can raise a runtime error.
- **Optional parts do not cascade.** An unreachable vendor is a data warning and never blocks. A
  workspace git failure is audited and never fails the case. A revocation write error is
  recorded in `report.json`, not raised.
- **Bounded loops.** Per-role `max_turns`, at most 6 delegations, one writer revision, a usage
  limit that stops the whole investigation, and one investigation at a time in the service
  (`test_service.py::test_one_investigation_at_a_time`).
- **Recovery without repeats.** Checkpoints keyed by case id. A crash resumes without re-running
  finished agents, and the duty check, vendor calls and gate are re-applied from their handoffs
  (`test_workflow.py::test_resume_after_a_crash_after_investigate_reruns_no_agent`,
  `test_wiring.py::test_graph_resume_after_the_duty_check_does_not_repeat_it`).
- **No feedback loop into ML.** The ranker is never retrained on agent outcomes
  ([architecture-v3.md](architecture-v3.md#component-upgrade-pass-2026-12-28-docsresearchcomponent-upgradesmd)).
  The agents see the triage score as a tool result, never as evidence.

**Gaps.**
- Memory is the path across cases: untrusted customer facts, episodes and cross-case counts
  (case lead only, `memory-v2-graph-crosscase`) carry one case's fault into the next.
- No cross-case circuit breaker. A spike in denials, taint or open issues does not pause the
  queue. The health-check harness ([health-check.md](health-check.md)) is an offline eval, not a
  breaker.
- No `op_id` on `save_draft` and `memory_write` yet, so a case lead session restarted after a crash can
  repeat a write ([workflow.md](workflow.md#not-done-yet-next-half-of-step-2)).

**Residual: Low.**

## ASI09: Human-Agent Trust Exploitation

*Fluent, confident output, or a misleading design, gets a person to accept a harmful decision
without checking it.*

**Controls.**
- **The system never acts.** The only outputs are `escalate_for_review` and
  `low_priority_for_review`, and both are queue positions. `validate_report` refuses any other
  value (`test_assistant.py::test_never_a_clear_or_close_recommendation`,
  `test_validate_report_rejects_clear`). The UI never says cleared or closed
  (`test_service.py::test_ui_never_says_cleared_or_closed`). The exporter rewrites anything else
  to escalate (`test_export_case.py::test_recommendation_never_cleared_or_closed`).
- **Provenance is shown.** `[UNTRUSTED]` labels on memory items, per-citation verification with
  the fields compared, policy denials in red, and the audit-log check on the dashboard
  ([dashboard.md](dashboard.md)). The dashboard never marks an unchecked citation as passing
  (`test_security_review.py::test_f1_dashboard_never_marks_an_unchecked_duplicate_as_pass`).
- **The workflow's own checks are shown.** The case file has an Obligations panel and a Checks
  panel: the duty check, the low-priority gate's decision and rule ids, and each agent session's
  taint with its sources (`ui/src/components/ChecksPanel.tsx`, exported by
  `scripts/export_case.py`).
- **Claims show their taint, in claims mode.** With `--claims-first`, each claim carries its
  code-computed taint, and the case file marks a claim that "rests on memo-derived evidence",
  flags judgements as opinion and triage as model output (`ui/src/components/ReportView.tsx`,
  `test_export_case.py`).
- **Model output is labelled.** Triage scores, SHAP reasons, calibrated probabilities and similar
  alerts are typed model output and never count as evidence
  ([triage-explanations.md](triage-explanations.md#reasons);
  `test_wiring.py::test_model_output_is_never_evidence`,
  `test_triage_explain.py::test_reasons_are_typed_model_output_and_exact`). The vendor's result
  is labelled untrusted and synthetic.
- **Duties are not left to fluency.** A "no reporting duty" claim fails unless the Lean-compiled
  duty check ran clean, a stated duty count must match the check, and STR is never modelled as
  "nothing to report"
  ([fintrac-rules.md](fintrac-rules.md#what-cant-be-formalised-returned-as-needs_human-or-left-to-people)).
- **The demo is labelled.** The synthetic fixture case carries a banner, and an unrecorded alert
  says it is a replay (`test_service.py::test_unrecorded_alert_says_it_is_a_replay`).

**Gaps.**
- **Review is off by default** (`review = none`, decision of 2026-12-28). The case file is
  complete and nothing is filed, but no step forces a person to engage with the draft before
  acting on its queue position.
- **A steered draft reads well.** In the default (legacy) draft the prose cross-check is a
  heuristic: bare integers, scale words and uncited sentences are not checked
  ([security-review.md, "Fix status"](security-review.md#fix-status-2026-12-14)).
- **Claims-first is off by default.** In the default mode the analyst can see that a session was
  tainted, but not which sentences rest on memo text.
- Review decisions are not signed, and the approver is a string (ASI03).

**Residual: Medium.**

## ASI10: Rogue Agents

*A compromised or misaligned agent drifts from its role while each action looks legitimate.*

**Controls.**
- **Nothing an agent does is unchecked or unlogged.** Every call passes Cedar and the token
  check, and is logged in a hash-chained record with HMAC digests. The head is anchored outside
  the case directory, HMAC'd, and checked at the end of the run
  ([core-identity-audit.md](core-identity-audit.md#threat-model-what-this-does-and-does-not-stop);
  `test_audit.py`, `test_security_review.py::test_f8_audit_head_is_anchored_outside_the_log_and_checked`,
  `test_workflow.py::test_every_node_is_a_graph_step_in_the_audit_chain`). `report.json.audit`
  compares the audited calls with the calls seen in transcripts (`every_call_audited`). Key
  registrations, revocations, A2A calls and workspace commits are in the same chain.
- **Per-case digest keys.** Gateways derive an HKDF key per case by default
  (`digest_scheme: "hkdf-sha256-case-v1"`), so the same account in two cases gives unrelated
  digests (`test_gateway_integration.py::test_per_case_digest_events`,
  `test_audit_case_keys.py::test_per_case_digests_are_unlinkable_across_cases`).
- **Short lives, and revocation.** Each agent is a fresh session with a fresh capability token (1 h at
  most), no saved session and no auto memory. Its hop is revoked when its run ends, and its
  signing key is ended with the run (ASI03). The fixed workflow decides the next step, not the
  agent.
- **Separation of duties** at the role level (proved: `sod_single_drafter`,
  `sod_drafter_not_transaction_reader`, `sod_no_role_drafts_and_verifies`). The verifier acts
  as the only peer check.

**Gaps.**
- No behavioural baseline (for example tool-call counts or denial rates per role) and no
  watchdog that would flag drift across runs.
- No automatic stop. `revoke_case` exists (CLI `python -m aml_triage.core.identity revoke case`)
  and every gateway of the case honours it on the next call, but no rule triggers it.
- The chain hash is unkeyed, and the master digest key can re-derive every case key. The salted
  per-case mode that allows crypto-erasure exists in `core/audit.py` but the gateway does not use
  it.

**Residual: Low.**

## Residual risks across the list

- **Prompt injection can still steer content.** Every control above bounds what an agent can
  do, not what it writes. A planted memo can bend a narrative, a typology or a low priority for review
  inside the region the gate allows, while every policy and proof holds (ASI01, ASI09).
- **The Python around the proofs is tested, not proved.** Lean and SymCC prove Cedar's decision
  table and an abstract token model. They take as given that `gateway.py` calls Cedar on every
  call and builds the context as modelled, the taint scanner, the case-facts file and the
  alert-party relevance rule, the regex PII detector, the tool labels, the skills routing, and
  Biscuit itself ([lean-proofs.md](lean-proofs.md#what-is-not-proved)). Those are covered by
  pytest only.
- **The trust base.** The orchestrator, the gateway processes, the root key, the case-facts and
  digest keys, the file system, the Claude Code CLI and the model provider are trusted. Anyone
  with write access to `data/keys/` or a case directory can forge what the gateways read.

## What would move the ratings

| Change | Owner | Moves |
| - | - | - |
| Run the frozen memo-injection benchmark against the current code and publish the numbers | integration lead | ASI01 from "unmeasured" to a measured rating |
| Run real cases with `claims_first=True`, then make it the default | integration lead | ASI09 Medium → Low with review on, ASI01 |
| Let the case lead's session taint reach the low-priority decision (for example `--session-taint lead_tainted` on the gate plus a `taint-blocks-low-priority` forbid). Note: with a memo overlay on, that blocks low priority on every case whose case lead read evidence. | integration lead | ASI01 |
| Write the Lean link theorem "obligations ≠ [] implies `open_duties > 0`" | Lean owner | ASI01 (moves part of the tested-only inputs to proved) |
| Check `tx:` refs against the case ledger in the memory server | memory owner | ASI06 Medium → Low |
| Signed analyst review decisions and an authenticated promotion approver | integration lead | ASI03 Medium → Low, ASI09 |
| Hash-pin tool definitions per upstream in the gateway (fail start on drift), plus a test for the duplicate-name refusal | gateway owner | ASI04 |
| Re-pin `skills/MANIFEST.json` after Aarmen's review (`--pin-by aarmen`) | Aarmen | ASI04 |
| Signed checkpoints, a cross-case health panel with thresholds that pause the queue, and an automatic `revoke_case` on a stop condition | integration lead | ASI06, ASI08, ASI10 |

## Integration (for the integration lead)

- **Applied 2026-12-29.** This file now matches the code at `ef77c2b`: the swarm-3 rows (K, L,
  M, O, P, Q) carry their test names, and no row is marked in progress. A rating moved only
  where a test exists; in this update none of the ten ratings changed (ASI04's forecast rise to
  Medium did not happen, for the reason given there).
- The README link under "Security properties" is in place, and its "ASI01, rated High" still
  matches.
- Update ASI01 and ASI09 when the injection benchmark has run or claims-first becomes the
  default. Update ASI03 when review decisions are signed, and ASI06 when `tx:` refs are checked.
- Re-check the OWASP list once a year. The current edition is the 2026 one, published
  2025-12-09.

## Sources (checked 2026-12-28)

- OWASP GenAI Security Project, [OWASP Top 10 for Agentic Applications for 2026](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications/)
  (resource page, 2025-12-09) and the [release post](https://genai.owasp.org/2025/12/09/owasp-top-10-for-agentic-applications-the-benchmark-for-agentic-security-in-the-age-of-autonomous-ai/).
- Per-risk mitigation summaries used to check the paraphrases:
  [Modulos, OWASP Top 10 Agentic: top risks](https://docs.modulos.ai/frameworks/owasp-top-10-agentic/top-risks.html).
