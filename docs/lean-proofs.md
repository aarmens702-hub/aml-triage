# Lean proofs of the access-control policy

The gateway's access rules live in `policies/*.cedar` (see `docs/core-gateway.md`). This folder
checks them with Lean 4, a proof assistant. Lean checks every theorem mechanically. A theorem that
does not hold for the current policies makes `lake build` fail.

| File | What it is |
| - | - |
| `scripts/export_policy_model.py` | Runs the real Cedar policies (`core.policy.PolicyEngine`, cedarpy) on every role, tool and context, and writes `lean/AmlPolicy/Generated.lean`. |
| `lean/AmlPolicy/Generated.lean` | Generated, never edited by hand. Types `Role`, `Tool`, `Action`, `Ctx`, the tool facts (`Tool.action`, `isExternal`, `isCommunication`, `isVendor`, `touchesAccount`) and `permitted : Role → Tool → Ctx → Bool`, which is Cedar's decision table. |
| `lean/AmlPolicy/Basic.lean` | `Enum`, a finite list of every value of a type. It lets `decide` check `∀ r : Role, ...` without Mathlib. |
| `lean/AmlPolicy/Theorems.lean` | The policy properties and the hand-written intended role table. |
| `lean/AmlPolicy/Token.lean` | An abstract model of token attenuation, combined with the Cedar table. |
| `tests/test_policy_model_export.py` | Fails if the checked-in `Generated.lean` differs from a fresh export. Runs `lake build` when Lean is installed, and skips that test otherwise. |

Toolchain: Lean 4.36.0 (`lean/lean-toolchain`), core Lean only, no Mathlib. A clean build takes
about 10 seconds on the M3.

## The finite space

The exporter asks Cedar about every combination of:

- **9 roles.** The 7 roles in `policy.ROLE_TOOLS`, the empty role `""` (`no_role`, a token with
  no trusted role), and `"unlisted_role"` (`other_role`, standing for any role string that no
  policy names).
- **43 tools.** The 17 in `TOOL_CATALOG` (including `reporting_obligations` and the six
  analytics tools) and the 4 in `GUARDED_TOOLS` (`close_alert`, `file_report`, `send_email`,
  `notify_customer`). Then `memory_search`, `memory_get` and `memory_write`, once per memory layer
  (12 tools, since the gateway resolves a memory call to one layer), and the 9 memory v2 tools
  (`core.memory.MEMORY_V2_TOOLS`, one fixed group each). Last, `unknown_tool`, a tool in no list.
- **256 contexts.** Three call facts (`CallCtx`): `argsContainPii`, `accountsInCase` (every
  account the call names is in the case's account set) and `readOnlyToken`. Five session and
  case facts (`EnvCtx`, swarm 3): `sessionTainted`, `dutiesChecked`, `hasOpenDuties`
  (`open_duties` 1 vs 0), `hasNeedsHuman` (`needs_human` 1 vs 0) and `triageTop`
  (`triage_percentile` 90 vs 89, each side of the `>= 90` threshold).
- **44 tools** after swarm 3: the 43 above plus `recommend_low_priority`
  (`policy.ORCHESTRATOR_TOOLS`).
- **54 tools** now (W4a integration, 2026-12-29): the 44 above plus the workspace tools
  `ws_read`, `ws_write` (`TOOL_CATALOG`), `vendor_screen` (`ORCHESTRATOR_TOOLS`, tag `vendor`),
  and the skill tools resolved once per skills group, as the gateway routes them: `skill_list`
  (`skills_index`), `skill_get_<role>` for the five investigating roles (`skills_<role>`) and
  `skill_get_playbooks`.

That is 124,416 Cedar requests (about 16 s to export). The exporter writes the table as
`permitted r t c = base r t c.call && gate r t c.env` and checks that product against every
evaluated request (`factor`; it refuses to write a table that does not factor). Each property
is proved as a lemma on `base` (8 contexts) or `gate` (32 contexts) by `decide +kernel`, then
lifted to `permitted` in a line or two. Deciding over all 256 contexts directly took over 10
minutes for one theorem; the factored build takes about 20 s. The accounts a call
names come from the tool's `account_args`, as in the gateway. A tool without account arguments
sends `accounts = []`, so `accountsInCase` has no effect on it.

## What is proved

Every theorem in `Theorems.lean` covers all 124,416 cases. The `base`/`gate` lemmas are closed
by `decide +kernel` (the kernel evaluates each case). No proof uses `sorry` or `native_decide`.
`#print axioms` shows only `propext` for the theorems checked (`permitted_iff`,
`least_privilege`, `tainted_no_external`, `low_priority_requires_clear_case`,
`Token.chain_tainted`, `permittedCount_eq`).

| Theorem | Statement |
| - | - |
| `draft_only` | No role is ever permitted `close_alert`, `file_report`, `send_email` or `notify_customer`, in any context. |
| `draft_only_actions` | Every permitted tool's action is `read`, `write_draft` or `recommend_low_priority` (which still sends the case to a person). |
| `no_pii_to_external` | For every role and every external tool, `argsContainPii = true` means not permitted. |
| `no_tipping_off` | No role is permitted a tool tagged both external and communication. |
| `no_communication` | Stronger: no communication tool at all is ever permitted. |
| `case_scope` | A tool with account arguments is never permitted when a named account is outside the case. |
| `read_only_token` | With a read-only token, only `read` actions are permitted. |
| `least_privilege` | For each role, the tools permitted in at least one context are exactly `intended r`. The table is written out explicitly in `Theorems.lean`. |
| `intended_usable` | In the ordinary context (no PII, accounts in case, writable token), each role is permitted exactly `intended r`. So the table is tight in both directions. |
| `default_deny` | `no_role` and `other_role` get nothing, and `unknown_tool` is denied to every role. |
| `permitted_iff` | Full characterization: `permitted r t c` equals `t ∈ intended r`, combined with no PII to external tools, case scope, read-only tokens, the three taint rules (external, vendor, trusted-memory writes), and clear case facts for `recommend_low_priority`. |
| `sod_single_drafter` | Only `case_lead` can `save_draft`. |
| `sod_drafter_not_transaction_reader` | A role that can `save_draft` can read none of the four transaction tools, in any context. |
| `sod_no_role_drafts_and_verifies` | No role can both save the draft and read raw transactions (the verifier's checking capability). |
| `sod_verifier_writes_nothing` | The verifier is permitted only `read` actions. |
| `sod_verifier_independent` | The verifier cannot search or get the case notes or customer facts. |
| `no_agent_writes_shared_memory` | No role writes bank knowledge or analyst preferences. |
| `news_agent_no_memory` | The news agent can use only `web_search` and `news_fetch`. |
| `obligations_readers_cannot_file` | Only the transaction analyst, case lead and verifier can read `reporting_obligations`, and none of them can `file_report`. |
| `pattern_specialist_shape_analytics_only` | Of the analytics tools, the pattern specialist can use only `case_timeline`, `flow_summary` and `structuring_scan`. |
| `crosscase_case_lead_only` | Only the case lead can read `graph_crosscase` (decision 2, 2026-12-29). |
| `sod_verifier_no_episodes` | The verifier cannot read or write episodes, read cross-case counts, or propose graph edges. |
| `tainted_no_external` | A tainted session is never permitted an external tool, for any role. |
| `tainted_no_vendor` | A tainted session is never permitted the outside screening vendor (`taint-no-vendor`), for any role. |
| `tainted_no_trusted_memory_write` | A tainted session never writes customer facts, graph edges, bank knowledge or analyst preferences. |
| `tainted_no_low_priority` | A tainted session is never permitted `recommend_low_priority` (`taint-no-low-priority`, OWASP ASI01). The orchestrator's gate starts tainted when any agent session during the case lead session was. |
| `taint_only_blocks_external_and_trusted_writes` | Taint changes no other decision (it also excludes vendor tools and the low-priority recommendation). Workspace notes and skills stay usable in a tainted session. |
| `vendor_case_lead_only` | Only the case lead is ever permitted a vendor tool (`vendor_screen`, run by an orchestrator node). |
| `skills_own_role_only` | Each `skill_get_<role>` is permitted only to that role: another role's skill reads like an unknown one. |
| `low_priority_requires_clear_case` | A permitted `recommend_low_priority` means role `case_lead`, duties checked, no open duty, nothing that needs a person, triage below 90, and an untainted session. |
| `unchecked_blocks_low_priority`, `duty_blocks_low_priority`, `triage_blocks_low_priority` | Each blocking fact on its own. |
| `low_priority_usable` | A writable case lead on a clear case is permitted (the rule is not vacuous). |
| `case_facts_only_gate_low_priority` | The case facts change no decision except `recommend_low_priority`. |
| `Token.chain_tainted`, `Token.chain_low_priority` | The taint and low-priority properties for any delegation chain and any role named. |
| `permittedCount_eq` | The generated count matches the table (sum of base count × gate count). |

The intended role table (`intended`, tools usable in some context):

| Role | Tools |
| - | - |
| `case_lead` | `triage_score`, `list_evidence`, `get_evidence`, `save_draft`, `reporting_obligations`, `recommend_low_priority`, `vendor_screen`; `skill_list`, own skills, playbooks; memory search and get on all 4 layers; `memory_write_case`; v2: `memory_facts`, graph reads, `graph_crosscase`, `episode_search`, `episode_reflect`, reference |
| `transaction_analyst` | the 4 transaction tools, the 6 analytics tools, `reporting_obligations`, `ws_read`, `ws_write`; `skill_list`, own skills, playbooks; memory search and get on case, customer, bank knowledge; `memory_write_case`, `memory_write_customer`; v2: `memory_facts`, graph reads, `graph_propose_edge`, reference |
| `pattern_specialist` | `list_evidence`, `get_evidence`, the 3 shape analytics tools; `skill_list`, own skills, playbooks; memory search and get on case, customer, bank knowledge; `memory_write_case`; v2: `memory_facts`, graph reads, `graph_propose_edge`, `episode_search`, reference |
| `report_writer` | `list_evidence`, `get_evidence`; `skill_list`, own skills; memory search and get on all 4 layers; v2: `memory_facts`, reference |
| `verifier` | `list_evidence`, `get_evidence`, the 4 transaction tools, the 6 analytics tools, `reporting_obligations`, `ws_read`; `skill_list`, own skills; memory search and get on bank knowledge; v2: graph reads, reference |
| `screening_agent` | `web_search` |
| `news_agent` | `web_search`, `news_fetch` |
| `no_role`, `other_role` | nothing |

"Graph reads" are `graph_neighbours` and `graph_paths`; "reference" is `reference_search` and
`reference_get`.

On the catalog tools (no memory), this matches `policy.ROLE_TOOLS`, which a pytest checks (as
does the skills part: `skill_list` and the role's own `skill_get_<role>` iff `ROLE_TOOLS` lists
the skill tools).

**Separation of duties.** The policies have no agent approver. Every decision (close, file,
send) is the human analyst's, and `draft_only` covers that. The separations the policies do give
are at the role level. One role drafts (`case_lead`), and it cannot read raw transactions. The
verifier checks cited records against raw transactions, writes nothing, and cannot read the other
agents' notes. Nothing stronger is claimed. In particular, `case_lead` both writes case notes and
saves the draft, and the policies do not treat that as a conflict.

**Token model (`Token.lean`).** A capability is a set of tools, a set of accounts and a read-only
flag. Tool and account types are arbitrary. A hop intersects both sets with a narrowing set and
can only turn read-only on. The proofs are by induction over the chain and hold for any number of
hops:

- `delegate_tools_subset`, `delegate_accounts_subset`: a chain never grants a tool or account
  the root lacks. `delegate_append` composes chains, so the same holds between any two points.
- `delegate_readOnly_sticky`, `delegate_readOnly_of_mem`: once any hop is read-only, every token
  below it is read-only.
- `effective` is the gateway's decision in the model. The token must grant the tool, and Cedar
  must permit it with the context the token fixes. The read-only flag comes from the token, and
  the case's accounts are the token's accounts intersected with the case accounts.
  - `effective_eq`: effective permission = token ∩ Cedar.
  - `effective_le_token`, `effective_le_role`: never more than the token's tools, and never more
    than the role's table.
- `chain_tools`, `chain_accounts`, `chain_read_only`, `chain_draft_only` hold for any root,
  chain and role the delegator names. They say the agent at the end can use only tools in the
  root and in its role's table. It can name only accounts in the root and in the case. It only
  reads once a hop is read-only. It never reaches a decision tool.

## What is NOT proved

The proofs cover the policy decision table and an abstract token model. They do not cover:

- **The Python gateway.** The proofs do not show that `gateway.py` calls Cedar on every call, or
  builds the context as modelled. Token stripping, result filtering, audit, and `tools/list`
  hiding are also outside the proofs. Those are tested in `tests/test_gateway.py`, not proved.
- **The taint scanner and the case-facts file.** `sessionTainted` and the four facts are taken
  as given. That the gateway taints on every memo, external, untrusted-memory or untrusted-file
  result, and that `case_facts.json` reflects the duty check and is refused when tampered, is
  tested (`tests/test_gateway_context.py`), not proved. The link theorem to `AmlRules`
  (obligations ≠ [] ⇒ `open_duties > 0`) from the component-upgrade plan is not written.
- **The File half of a workspace call.** The table has only the Tool request. Whose file a
  `ws_read` / `ws_write` touches (own scratch, stored results, another agent's scratch, another
  case) is decided by a second Cedar request (`PolicyEngine.evaluate_file`,
  `policies/workspace.cedar`). SymCC covers it over unbounded inputs (`Agent × read/write_draft ×
  File`, `docs/cedar-analysis.md`), and `tests/test_workspace_cedar.py` and
  `tests/test_gateway_integration.py` test the decision matrix and the gateway glue.
- **Skill routing.** Which group a `skill_get(name)` resolves to comes from the pinned skills
  manifest (`skills_server.skills_tool_spec`); the proofs take the resolution as given.
- **The PII detector.** `argsContainPii` is taken as given. The proofs say what happens when the
  detector fires, not that it fires on every customer identifier (it is regex-based, see
  `docs/core-gateway.md`).
- **Tool labelling.** The proofs trust `TOOL_CATALOG`, `GUARDED_TOOLS`, `memory_tool_spec` and
  `memory_v2_tool_spec`. If a tool that leaves the bank is not tagged `external`, or a write
  tool is labelled `read`, the theorems still hold and the protection is gone. An upstream tool with a new name is
  `unknown_tool` and denied. A tool renamed to a catalog name is not caught.
- **Identity and Biscuit.** `Token.lean` models what `identity.attenuate` is meant to do. It does
  not verify `identity.py`, Biscuit's Datalog, signatures, expiry, case binding, or how roles are
  signed at hops. `tests/test_identity.py` covers those.
- **Cedar itself.** The table is what cedarpy returned. The proofs trust the engine, the
  exporter's encoding of principals and contexts, and the claim that the policies read only
  `role`, `read_only`, the tool's groups and tags, `args_contain_pii`, and whether
  `context.accounts` is a subset of the case's accounts. That claim was checked by reading the
  policies, not by Lean. It is why one in-case or out-of-case account, and one unlisted role
  string, stand for all the others.
- **The model.** Nothing here is about the LLM. The proofs bound what any agent can do through
  the gateway, whatever it is prompted with.
- **Who gets which role.** The orchestrator and delegators choose roles. Role names are free
  strings (`docs/core-gateway.md`, open items). The chain theorems hold for any role named, but
  they do not say the right role was named.

## How to rebuild

```bash
cd aml-triage
# after any change to policies/*.cedar, policy.py's catalog or the memory layers:
uv run python scripts/export_policy_model.py          # rewrites lean/AmlPolicy/Generated.lean
uv run python scripts/export_policy_model.py --check  # exit 1 if it is stale
cd lean && nice -n 10 ~/.elan/bin/lake build          # checks every theorem
cd .. && nice -n 10 uv run pytest tests/test_policy_model_export.py
```

If `lake build` fails after a policy change, either the change broke a property (fix the policy),
or the change was intended (update `intended` or the theorem in `Theorems.lean`, and say why in
the commit).

Installing Lean (once): get elan with its official script
(`curl https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh -sSf | sh -s --
-y --no-modify-path`). It installs to `~/.elan`, and `lean/lean-toolchain` pins the version that
`lake` fetches. Build output goes to `lean/.lake/`, which is gitignored.
