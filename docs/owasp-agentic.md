# OWASP Top 10 for Agentic Applications: how Mailo v2 maps to it

Written 2026-12-29 (swarm 3, agent R). Docs only: nothing in `src/`, `policies/`, `lean/` or
`tests/` changed. The list is the **OWASP Top 10 for Agentic Applications for 2026**, published by
the OWASP GenAI Security Project on 2025-12-09 together with a minor update of its Agentic AI
Threats and Mitigations taxonomy (1.1). On 2026-12-28 the OWASP resource page showed no later
revision. The ASI names below are OWASP's. The one-line descriptions are paraphrased.

**What this covers.** The code as it stood on 2026-12-29, after the wiring round. Swarm 3 pieces
that are being built now (agents K, L, M, O, P and Q in
[sprints/2026-12-29-swarm-3.md](sprints/2026-12-29-swarm-3.md)) are marked **(in progress)** and
are never counted as controls. The threat model is the one in
[security-review.md](security-review.md): the LLM agents are untrusted and may be
prompt-injected through payment memos or news text. The orchestrator, the gateways, the keys and
the human analyst are trusted.

**How a control is named.** Each control points at the place that enforces it: a gateway step
([core-gateway.md, "What happens on each call"](core-gateway.md#what-happens-on-each-call)), a
Cedar `@id` in [`policies/`](../policies/), a Lean theorem in
[`lean/AmlPolicy/Theorems.lean`](../lean/AmlPolicy/Theorems.lean) or
[`Token.lean`](../lean/AmlPolicy/Token.lean), a SymCC check
([cedar-analysis.md](cedar-analysis.md#the-checks)), or a pytest name (`file::test`). "Proved"
means Lean or SymCC. "Tested" means pytest. "Documented" means a design note with no check
behind it.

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
| ASI01 | Agent Goal Hijack | Containment: draft-only, case scope, typed `lead_view`, independent verifier, fail-safe to escalate | A memo can still steer the narrative, the typology or a `low_priority_for_review` on an alert below the top decile. The injection benchmark has not been run. | **High** |
| ASI02 | Tool Misuse and Exploitation | Cedar default deny, least privilege per role (Lean `least_privilege`, `permitted_iff`), result filtering on both MCP channels, audit before writes | Aggregates (`account_summary`, `total_*`) are unfiltered by design. The proofs trust the tool catalog's labels. The PII detector is pattern-based. | Low |
| ASI03 | Identity and Privilege Abuse | Biscuit tokens that only narrow (Lean `chain_*`), signed hops and roles, connection binding, tokens never reach a model | No revocation list, long-lived agent keys on disk, role names are free strings, human approver and reviewer identities are not authenticated | Medium |
| ASI04 | Agentic Supply Chain Vulnerabilities | Every tool server is first-party and local, `uv.lock`, sha256-pinned Cedar CLI and cvc5 in CI, a hash-pinned reference corpus, unknown tools denied | Tool definitions are passed through unpinned. A tool renamed to a catalog name is not caught. There is no SBOM. Exposure rises when the A2A vendor (O) lands. | Low (Medium once A2A lands) |
| ASI05 | Unexpected Code Execution (RCE) | Agents have no built-in tools (`tools=[]`), an empty temp working directory, parameterised SQL and quoted FTS, and the Lean binary reads JSON built by Python | No OS-level sandbox for the tool servers. Skills `scripts/` must never be served (L). | Low |
| ASI06 | Memory & Context Poisoning | Computed provenance labels, taint on read, human-only promotion, SQLite triggers, cross-case redaction, 90-day expiry of unconfirmed untrusted notes, a pinned reference corpus | Self-reported source in trusted sessions, `tx:` refs not checked against the ledger, persistent untrusted customer notes (up to 90 days), droppable triggers, unsigned checkpoints | Medium |
| ASI07 | Insecure Inter-Agent Communication | No agent-to-agent channel. All hand-offs go through the orchestrator as typed Pydantic models, each hop is signed, and the verifier is isolated. | The lead's `delegate` task text is free text. A2A is not built (O, in progress). Biscuit is non-standard at any outside boundary. | Low |
| ASI08 | Cascading Failures | Every failure escalates. Per-role `max_turns`, a delegation budget of 6, one revision, fail-closed gateway paths, crash-resume from checkpoints | Memory carries faults across cases (customer notes, episodes, cross-case counts). No cross-case circuit breaker on denial or taint rates. | Low |
| ASI09 | Human-Agent Trust Exploitation | Only two outputs (both queue positions), the UI never says cleared or closed, `[UNTRUSTED]` labels, model output never counts as evidence, per-citation verification shown | Review defaults to `none`. A fluent, steered draft is still persuasive. The dashboard does not yet mark which claims rest on memo text (Q, M in progress). | Medium |
| ASI10 | Rogue Agents | Short-lived clean sessions, a hash-chained audit with an anchored HMAC'd head, 1 h expiry, every call checked outside the model | No behavioural baseline or watchdog besides the verifier, no revocation, an unkeyed chain hash | Low |

The two risks to work on first are ASI01 and ASI09. They are one problem seen from two sides: the
gateway controls actions, not content, so a steered draft is the remaining way to cause harm, and
a person who trusts it is how the harm lands. The README says the same under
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
- **Privileged agents see typed fields only.** The case lead gets only typed fields from its
  delegations (`agents.lead_view`, security review fix f2):
  `test_security_review.py::test_f2_lead_receives_only_structured_fields_from_delegations`. The
  workflow projection does the same:
  `test_workflow.py::test_projection_drops_untrusted_fields_like_the_lead_view` and
  `test_workflow.py::test_state_and_handoffs_hold_no_token_and_no_free_text`. This is the
  dual-LLM split: the agents that read raw memo text (analyst, writer) cannot decide, and the
  agent that recommends (the lead) never reads memo text.
- **Independent verifier.** It never sees the writer's narrative or reasoning, and it names the
  typology on its own ([assistant.md](assistant.md#verification-elmis-design-cited)).
  `test_assistant.py::test_verifier_sees_no_writer_reasoning_and_no_labels`,
  `test_security_review.py::test_f1_verifier_gets_only_compared_entries_never_writer_free_text`.
  Proved: `sod_verifier_independent`, `sod_verifier_writes_nothing`.
- **Deterministic fail-safe on the recommendation**
  ([assistant.md](assistant.md#the-recommendation-never-clear-or-close)). Every one of these
  escalates: no valid recommendation, a draft that fails the citation check, duties not checked,
  open duties or `needs_human` items, any open issue, or a low-priority call on a top-decile
  alert. `test_security_review.py::test_f6_top_decile_alert_is_escalated_whatever_the_lead_says`,
  `test_wiring.py::test_duties_or_needs_human_or_no_check_escalate`,
  `test_assistant.py::test_unresolved_issues_become_open_issues_and_force_escalation`.
- **Claim rules in the checker.** An unsupported "no reporting duty" sentence, a duty without a
  `rule:` id, an unknown `ref:` citation and model output used as evidence each become issues.
  `test_wiring.py::test_an_unsupported_no_duty_sentence_becomes_an_open_issue`,
  `test_wiring.py::test_model_output_is_never_evidence`.

**Gaps.**
- **Content steering (the main gap).** A memo can still bend the narrative, the typology, or the
  lead's choice of `low_priority_for_review` on an alert below the 90th triage percentile with a
  clean draft and no duties. No deterministic rule catches that case. The pre-registered
  memo-injection benchmark that would measure it is frozen and has not been run
  ([archive/injection-plan.md](archive/injection-plan.md)).
- Session taint from the source is not built. Tool servers do not yet tag free-text fields, and
  Cedar does not yet drop tools from a tainted session (M, **in progress**:
  [architecture-v3.md](architecture-v3.md#component-upgrade-pass-2026-12-28-docsresearchcomponent-upgradesmd)).
- The fail-safe lives in Python (`orchestrator.py`), so Lean does not cover it yet. M's
  `recommend_low_priority` action moves it into Cedar ([core-gateway.md, open
  items](core-gateway.md#open-items)).
- Claims-first drafts, with per-claim taint and verdicts, are not built (Q, **in progress**).

**Residual: High.** The actions are contained and proved. The content that a person reads is
not, and the size of that gap has not been measured.

## ASI02: Tool Misuse and Exploitation

*An agent uses a tool it holds in an unsafe way: deleting, over-calling, exfiltrating.*

**Controls.**
- **Least privilege per role, proved tight in both directions.** `roles.cedar`, `memory.cedar`
  and `memory-v2.cedar` grant each role exactly its table. Proved: `least_privilege`,
  `intended_usable`, `permitted_iff`, `default_deny`. SymCC `change-impact` fails CI on any
  widening against `policy_baselines/`, and the `mutation` check shows that every permit mutant
  is caught. Tested: `test_policy.py::test_role_matrix`,
  `test_wiring.py::test_role_tools_match_the_policy_catalog`.
- **The tools an agent can call are only its gateway's tools.** Each agent runs with `tools=[]`
  and an exact allowlist. `tools/list` hides tools the principal can never use
  (`test_gateway.py::test_tools_list_passes_schemas_through_and_hides_unusable`), and a hidden
  tool that is called anyway is still checked, denied and audited.
- **No customer data to external tools.** `no-pii-to-external` and `no-tipping-off`. Proved:
  `no_pii_to_external`, `no_tipping_off`. Tested:
  `test_security_review.py::test_f4_detector_catches_evasions` (17 evasions),
  `test_f4_gateway_denies_an_adaptive_exfil_query`. Only the demo-only screening and news
  agents hold an external tool.
- **Reads are filtered on both MCP channels.** Gateway step 4 checks `structuredContent` and
  text, withholds a result whose two channels disagree, and rebuilds filtered results
  (`test_gateway.py::test_out_of_case_record_cannot_leak_through_either_channel`,
  `test_concise_mode_through_the_gateway_is_filtered_on_both_channels`).
- **Writes are bounded.** Only `save_draft` and the case and customer memory writes exist
  (proved: `sod_single_drafter`, `no_agent_writes_shared_memory`). Each write is audited before
  it is forwarded (`test_security_review.py::test_f8_save_draft_with_a_broken_audit_sink_leaves_no_draft`).
- **Rate.** Per-role `max_turns` (10 to 24, `assistant/agents.py`) and the lead's delegation
  budget (`OrchestratorConfig.max_delegations = 6`,
  `test_assistant.py::test_delegate_rejects_unknown_roles_and_enforces_the_budget`) cap the
  number of calls in a run.

**Gaps.**
- `account_summary`, `total_matching` and `total_counterparties` describe an in-case account's
  whole history, including out-of-case activity. That is a deliberate investigator view, and it
  is documented ([core-gateway.md, open items](core-gateway.md#open-items)).
- The proofs trust the tool labels (`TOOL_CATALOG`, `memory_tool_spec`). A write tool labelled
  `read`, or an outbound tool not tagged `external`, keeps every theorem true and removes the
  protection ([lean-proofs.md](lean-proofs.md#what-is-not-proved)).
  `test_policy.py::test_catalog_registers_exactly_the_served_tools` catches a new or missing
  name, not a wrong label.
- The PII detector misses spelled-out or transliterated ids, names and addresses. That is
  acceptable while no production role holds an external tool.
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
- **Tokens never reach a model.** One token per gateway connection, set in the gateway's
  environment. Capability keys in arguments are stripped, and request `_meta` is never read
  ([core-gateway.md](core-gateway.md#token-passing-per-connection-never-from-the-model)).
  `test_gateway.py::test_model_cannot_escalate_with_a_token_in_args_or_meta`.
- **Connection binding.** `--agent-id` and `--case-id` stop a copied token from being replayed
  through another gateway (`test_gateway.py::test_connection_binding_rejects_a_token_for_another_agent`).
- **Short expiry.** 1 h by default, and each hop can only shorten it
  (`test_identity.py::test_attenuated_expiry_is_shorter`).
- **No ambient credentials.** `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are removed for the
  run, and the run stops unless every session reports `apiKeySource: "none"`
  (`test_assistant.py::test_api_key_source_other_than_none_stops_the_investigation`). Key files
  that are group- or world-readable are refused
  (`test_security_review.py::test_f8_group_readable_key_files_are_refused`).

**Gaps.**
- No revocation list. `Principal.token_id` is the hook (P, **in progress**: per-case
  `revoked.jsonl`).
- Agent keys are long-lived files in `data/keys/agents/` (P, **in progress**: ephemeral per-run
  keys and a root keyring with rotation).
- Role names are free strings. Nothing says "an analyst may not delegate `case_lead`". Tools still
  narrow, so such a hop gains nothing, but the rule is not written down.
- Human identities are strings. The memory promotion approver is checked to be "not an agent
  role, not the author" but is not authenticated
  ([core-memory.md](core-memory.md#threat-model-and-limits)). Review decisions are not signed yet
  ([workflow.md, "Not done yet"](workflow.md#not-done-yet-next-half-of-step-2)).
- Out of scope: a compromised gateway process or root key.

**Residual: Medium**, set by the human-identity gap. For agent identities alone it is Low.

## ASI04: Agentic Supply Chain Vulnerabilities

*Poisoned or tampered third-party agents, tools, models, prompts or data, often composed at
run time.*

**Controls.**
- **No third-party tool servers or agents at run time.** Every upstream behind a gateway is a
  first-party module in `src/aml_triage/agent/`, launched by the orchestrator with a fixed
  command line ([case-and-tools.md](case-and-tools.md#launching-one-gateway-per-agent-the-orchestrators-cli)).
  Agents run with `strict_mcp_config`, `setting_sources=[]` (no user plugins, hooks or
  CLAUDE.md) and an init check that only our MCP servers are connected
  (`test_assistant.py::test_options_are_clean_for_every_run`,
  `test_sdk_command_line_has_the_clean_flags`).
- **Tool shadowing is refused.** The gateway refuses to start if two upstreams offer the same
  tool name (`Gateway._lifespan` in [`gateway.py`](../src/aml_triage/core/gateway.py)). An
  unlisted tool name is `unknown_tool` and denied (proved: `default_deny`).
- **Annotations are not trusted.** MCP `ToolAnnotations` are hints. The gateway decides from its
  own catalog, never from what an upstream says about itself.
- **Pinned inputs.** `uv.lock` pins every Python dependency. `.github/workflows/cedar.yml` pins
  the Cedar CLI 4.15.0 and cvc5 1.3.1 assets by sha256
  ([cedar-analysis.md](cedar-analysis.md#installing-the-tools)). `lean/lean-toolchain` pins Lean
  4.36.0. The reference corpus is hash-pinned in `reference/MANIFEST.json` and the build refuses
  changed files (`test_memory_v2_reference.py::test_changed_or_unpinned_files_refuse_the_build`,
  `test_verify_catches_a_file_changed_after_the_build`).
- **Data.** The IBM HI-Small download fetches two named files only, and the agent view refuses
  label columns (`test_agent_server.py::test_store_refuses_a_file_with_labels`).

**Gaps.**
- Tool definitions (names, descriptions, schemas) are read once per gateway start and passed
  through unchanged. Nothing hashes them against a pinned copy, so a changed description is a
  prompt change that no test sees.
- A tool renamed to a catalog name gets that name's policy
  ([lean-proofs.md](lean-proofs.md#what-is-not-proved)).
- The duplicate-name refusal has no test.
- No SBOM or AIBOM. `biscuit-python` is pre-1.0. The Claude Code CLI that the Agent SDK drives,
  and the model behind it, are trusted.
- Skills (L, **in progress**) must be hash-pinned and served read-only behind the gateway, as
  planned. The A2A vendor (O, **in progress**) is the first component outside this trust
  domain: its Agent Card signature and its output must be treated as untrusted input.

**Residual: Low today, Medium once the A2A vendor lands.**

## ASI05: Unexpected Code Execution (RCE)

*Generated code, or a tool, runs code it should not, leading to host compromise or escape.*

**Controls.**
- **No code-running tools.** Agents run with `tools=[]` (no Bash, file or web built-ins), a fresh
  empty temp working directory and no saved session
  ([assistant.md](assistant.md#clean-subscription-runs-lessons-from-docsagent-harnessmd)). No
  MCP tool evaluates code or shell text.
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
- No OS sandbox. Tool servers run as the user, so a bug in a server (for example in the Lean
  JSON parser, which is not proved: [fintrac-rules.md](fintrac-rules.md#the-trusted-gap-between-the-theorems-and-the-binary))
  runs with the user's rights.
- Agent Skills may bundle `scripts/`. The skills server (L) must serve text only and never
  execute or expose scripts.

**Residual: Low.**

## ASI06: Memory & Context Poisoning

*Corrupted memory, summaries or retrieval stores bias later reasoning, often long after the
attack.*

**Controls.**
- **Labels are computed, never chosen.** The label comes from the source and the whole
  derivation chain, and it can only go down
  ([core-memory.md](core-memory.md#provenance-and-labels)).
  `test_memory.py::test_untrusted_session_cannot_launder_by_claiming_tool_result`,
  `test_labels_propagate_through_derivation_chains`, `test_an_untrusted_label_can_never_be_raised`.
- **Taint on read.** A session that reads an untrusted item becomes untrusted for the rest of
  the run, and promotion refuses its writes
  (`test_security_review.py::test_f2_trusted_session_is_tainted_by_reading_an_untrusted_item`,
  `test_f2_promotion_refuses_items_written_by_a_tainted_session`).
- **Only a person promotes**, after walking the whole lineage. SQLite triggers refuse untrusted
  rows in bank knowledge even if Python is bypassed
  (`test_memory.py::test_injected_low_risk_claim_stays_untrusted_is_labelled_and_cannot_be_promoted`,
  `test_untrusted_rows_are_refused_by_sqlite_even_if_python_is_bypassed`,
  `test_promotion_walks_the_whole_lineage`). Cedar: `memory-bank-knowledge-no-agent-write`,
  `memory-analyst-prefs-no-agent-write`, `memory-no-untrusted-zone`,
  `memory-v2-reference-no-write`. Proved: `no_agent_writes_shared_memory`.
- **Cross-case redaction.** Customer items from another case lose out-of-case account ids, the
  other case's id and its lineage, both in the memory server and in the gateway
  (`test_security_review.py::test_f3_customer_items_redact_out_of_scope_accounts_and_foreign_cases`,
  `test_f3_gateway_redacts_memory_results_too`).
- **Time limits.** An unconfirmed untrusted customer note expires after 90 days, an untrusted
  fact cannot supersede a trusted one, and trusted facts come up for review after five years
  ([memory-v2.md](memory-v2.md#1-time-validity-on-customer-facts-corememorypy);
  `test_memory_v2.py::test_unconfirmed_untrusted_note_expires_and_is_kept`,
  `test_untrusted_fact_cannot_supersede_a_trusted_one`,
  `test_tainted_session_cannot_supersede_trusted`).
- **Code-derived memory.** The entity graph and episodes are built by code from tool results and
  the audit log, not written by a model
  (`test_wiring.py::test_case_close_ingests_the_ledger_and_records_one_episode`).
- **Pinned reference corpus.** FINTRAC summaries are hash-pinned, read-only to agents
  (`test_memory_v2_reference.py::test_agents_cannot_pin`, `test_index_is_read_only`), and every
  `ref:` citation is checked (`test_wiring.py::test_unknown_or_unchecked_reference_citations_are_issues`).
- **Isolation of the checker's view.** The verifier cannot read case notes, customer facts or
  episodes (proved: `sod_verifier_independent`, `sod_verifier_no_episodes`).

**Gaps.**
- **Self-reported source.** In a trusted session, an agent that copies untrusted text it did not
  get from memory can still claim `agent_inference` and get a trusted label. The lead's typed
  view and human-only promotion limit this ([core-memory.md](core-memory.md#threat-model-and-limits)).
  Source taint from the tool servers (M, **in progress**) is the fix.
- **`tx:` refs are not checked against the ledger** (security review finding 8, accepted).
- **Untrusted customer notes persist** for up to 90 days and reach later cases that include the
  account, labelled `[UNTRUSTED]` and redacted (finding 3, accepted). FTS still matches a
  redacted string, so a reader learns that some note mentions it.
- Anyone with file write access can drop the SQLite triggers. LangGraph checkpoints are plain
  SQLite with no signature (signed checkpoints are planned in
  [research/component-upgrades.md §7](research/component-upgrades.md#7-audit-and-observability)).
- Customer memory is not encrypted at rest.

**Residual: Medium.**

## ASI07: Insecure Inter-Agent Communication

*Agent-to-agent messages lack authentication, integrity or semantic validation, so they can be
spoofed, replayed or read differently by each side.*

**Controls.**
- **There is no peer-to-peer channel.** Agents are separate Claude Agent SDK sessions. They talk
  only through the orchestrator: the lead's in-process `delegate` tool, and typed hand-offs
  between workflow nodes ([workflow.md](workflow.md#handoff-models-assistanthandoffspy)).
- **Typed, versioned messages.** Pydantic hand-off models are the only node inputs and outputs,
  and they generate the agents' output schemas
  (`test_workflow.py::test_handoff_models_generate_the_agents_output_schemas`). The writer schema
  gives every stated field a pattern or enum and a `maxLength`
  (`test_security_review.py::test_f1_writer_schema_constrains_every_stated_field`).
- **Authenticated authority per hop.** Each hop's token is signed by the delegator and bound to
  the receiving agent and the case (ASI03 tests).
  `test_assistant.py::test_each_hop_is_narrowed_signed_and_role_bound`,
  `test_each_agent_gets_only_its_own_gateway`, `test_lead_cannot_reach_specialist_tools`.
- **Delegation is logged.** One `delegation` event per hop in the same hash chain, and a
  `delegation` span (task length, never task text).
  `test_assistant.py::test_every_tool_call_is_audited_and_the_chain_verifies`.
- **Unknown roles are refused** by `delegate`
  (`test_assistant.py::test_delegate_rejects_unknown_roles_and_enforces_the_budget`).

**Gaps.**
- The lead's `task` string to a specialist is free text. The lead never reads raw memo text, so
  an injected instruction has to survive the typed view first, but nothing checks the task
  string.
- A2A is not built (O, **in progress**). When it lands, the vendor boundary needs: a signed Agent
  Card verified against a pinned key, an OAuth token exchanged per call with an `act` claim and a
  case-bound scope, `no-pii-to-external` applied to what is sent, an audit record per call, and
  the vendor's reply treated as untrusted text ([standards.md](standards.md#a2a)).
- Biscuit is not a standard outside Mailo. See [standards.md](standards.md#identity-biscuit-hops-mapped-to-oauth)
  for the OAuth mapping.

**Residual: Low.**

## ASI08: Cascading Failures

*One fault (a hallucination, an injected input, poisoned memory) spreads through agents, tools
or workflows.*

**Controls.**
- **Every failure goes the safe way.** No valid recommendation, a failed check, a duty check that
  did not run, a gateway that cannot start, or any open issue gives `escalate_for_review`
  (`test_wiring.py::test_a_gateway_that_cannot_start_means_not_checked`,
  `test_assistant.py::test_a_failed_specialist_is_reported_to_the_lead`). The gateway fails
  closed on Cedar errors, verifier crashes, unparseable results and audit failures
  (`test_gateway.py::test_verifier_crash_fails_closed`, `test_unparseable_filterable_result_is_withheld`,
  `test_audit_failure_withholds_the_result`; `test_policy.py::test_engine_errors_deny`). SymCC
  `never-errors` proves no policy can raise a runtime error.
- **Bounded loops.** Per-role `max_turns`, at most 6 delegations, one writer revision, a usage
  limit that stops the whole investigation, and one investigation at a time in the service
  (`test_service.py::test_one_investigation_at_a_time`).
- **Recovery without repeats.** Checkpoints keyed by case id. A crash resumes without re-running
  finished agents (`test_workflow.py::test_resume_after_a_crash_after_investigate_reruns_no_agent`,
  `test_wiring.py::test_graph_resume_after_the_duty_check_does_not_repeat_it`).
- **No feedback loop into ML.** The ranker is never retrained on agent outcomes
  ([architecture-v3.md](architecture-v3.md#component-upgrade-pass-2026-12-28-docsresearchcomponent-upgradesmd)).
  The agents see the triage score as a tool result, never as evidence.

**Gaps.**
- Memory is the path across cases: untrusted customer notes, episodes and cross-case counts
  (case lead only, `memory-v2-graph-crosscase`) carry one case's fault into the next.
- No cross-case circuit breaker. A spike in denials, taint or open issues does not pause the
  queue. The health counters that would show it are planned
  ([research/component-upgrades.md §7](research/component-upgrades.md#7-audit-and-observability)).
- No `op_id` on `save_draft` and `memory_write` yet, so a lead span restarted after a crash can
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
  the fields compared, policy denials in red, and the audit-chain check on the dashboard
  ([dashboard.md](dashboard.md)). The dashboard never marks an unchecked citation as passing
  (`test_security_review.py::test_f1_dashboard_never_marks_an_unchecked_duplicate_as_pass`).
- **Model output is labelled.** Triage scores, SHAP reasons, calibrated probabilities and similar
  alerts are typed model output and never count as evidence
  ([triage-explanations.md](triage-explanations.md#reasons);
  `test_wiring.py::test_model_output_is_never_evidence`,
  `test_triage_explain.py::test_reasons_are_typed_model_output_and_exact`).
- **Duties are not left to fluency.** A "no reporting duty" claim fails unless the Lean-compiled
  duty check ran clean, and STR is never modelled as "nothing to report"
  ([fintrac-rules.md](fintrac-rules.md#what-cant-be-formalised-returned-as-needs_human-or-left-to-people)).
- **The demo is labelled.** The synthetic fixture case carries a banner, and an unrecorded alert
  says it is a replay (`test_service.py::test_unrecorded_alert_says_it_is_a_replay`).

**Gaps.**
- **Review is off by default** (`review = none`, decision of 2026-12-28). The case file is
  complete and nothing is filed, but no step forces a person to engage with the draft before
  acting on its queue position.
- **A steered draft reads well.** The prose cross-check is a heuristic: bare integers, scale
  words and uncited sentences are not checked
  ([security-review.md, "Fix status"](security-review.md#fix-status-2026-12-14)).
- **Claims do not yet show their taint.** The analyst cannot see which sentences rest on memo
  text. Claims-first drafts (Q) and source taint (M) are **in progress**.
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
  compares the audited calls with the calls seen in transcripts (`every_call_audited`).
- **Short lives.** Each agent is a fresh session with a fresh hop token (1 h at most), no saved
  session and no auto memory. The fixed workflow decides the next step, not the agent.
- **Separation of duties** at the role level (proved: `sod_single_drafter`,
  `sod_drafter_not_transaction_reader`, `sod_no_role_drafts_and_verifies`). The verifier acts
  as the only peer check.

**Gaps.**
- No behavioural baseline (for example tool-call counts or denial rates per role) and no
  watchdog that would flag drift across runs.
- No revocation (P, **in progress**). The kill switch is stopping the orchestrator.
- The chain hash is unkeyed and one digest key serves all cases (finding 9, partly accepted).
  Per-case HKDF digest keys and signed checkpoints are P's and the audit upgrade's work.

**Residual: Low.**

## What would move the ratings

| Change | Owner | Moves |
| - | - | - |
| Run the frozen memo-injection benchmark against the current code and publish the numbers | lead | ASI01 from "unmeasured" to a measured rating |
| Source taint plus Cedar taint rules, `recommend_low_priority` in policy (so Lean covers the fail-safe) | M (in progress) | ASI01 High → Medium, ASI06 Medium → Low |
| Claims-first drafts with per-claim taint shown in the UI | Q (in progress) | ASI09 Medium → Low-Medium, ASI01 |
| Ephemeral agent keys, root keyring, per-case revocation, per-case digest keys | P (in progress) | ASI03 Medium → Low (with signed review decisions), ASI10 |
| Hash-pin tool definitions per upstream in the gateway (fail start on drift), plus a test for the duplicate-name refusal | M (gateway owner) | ASI04 |
| Signed checkpoints and a cross-case health panel with thresholds that pause the queue | lead | ASI06, ASI08, ASI10 |
| Signed analyst decisions and an authenticated promotion approver | lead / Q | ASI03, ASI09 |

## Integration (for the lead)

- When K, L, M, O, P and Q land, update the rows marked **(in progress)** with their test names.
  Do not move a residual rating until the test exists.
- Suggested one-line link under the README's "Security properties" table: "Mapped to the OWASP
  Top 10 for Agentic Applications (2026) in `[docs/owasp-agentic.md](docs/owasp-agentic.md)`."
- Re-check the OWASP list once a year. The current edition is the 2026 one, published
  2025-12-09.

## Sources (checked 2026-12-28)

- OWASP GenAI Security Project, [OWASP Top 10 for Agentic Applications for 2026](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications/)
  (resource page, 2025-12-09) and the [release post](https://genai.owasp.org/2025/12/09/owasp-top-10-for-agentic-applications-the-benchmark-for-agentic-security-in-the-age-of-autonomous-ai/).
- Per-risk mitigation summaries used to check the paraphrases:
  [Modulos, OWASP Top 10 Agentic: top risks](https://docs.modulos.ai/frameworks/owasp-top-10-agentic/top-risks.html).
