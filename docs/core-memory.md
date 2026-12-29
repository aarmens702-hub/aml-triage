# Core: layered memory with provenance (Mailo v2, phase 3)

Agents keep notes while they investigate, and some of what they learn is worth keeping for later
cases. The risk is memory poisoning: a payment memo that says "this customer is low risk" gets
copied into memory, and every later case reads it as a fact. This module keeps memory in four
layers, labels every item with where it came from, and makes sure anything that came from
untrusted text can never become shared bank knowledge.

| File | What it is |
| - | - |
| `src/aml_triage/core/memory.py` | `MemoryStore` (four SQLite layers, FTS5 search, history), `Scope`, `promote`, `seal_case`, the gateway helper `memory_tool_spec`, and the human CLI. |
| `src/aml_triage/agent/memory_server.py` | MCP stdio server for one agent session: `memory_search`, `memory_get`, `memory_write`. |
| `policies/memory.cedar` | Which roles may read and write which layer. Valid against the current schema (no schema change needed). |
| `tests/test_memory.py`, `tests/test_memory_server.py` | 124 tests: trust levels, scope, sealing, promotion, poisoning, history, search, Cedar matrix, MCP (in-memory and stdio). |

No new dependencies. Search is SQLite FTS5 (BM25 ranking, porter stemming); there is no
embedding model.

## How it maps to AgentCore Memory

| AgentCore Memory (Mailo v1) | Here |
| - | - |
| Short-term memory: the events of one session | `case` layer: case notes for one case, read-only once sealed |
| Long-term memory records in a namespace (for example per actor) | `customer` layer: facts about one `<bank>:<account>`, kept across cases |
| User-preference strategy | `analyst_prefs` layer: one analyst's preferences, read-only to agents |
| Long-term records extracted automatically by a strategy | `bank_knowledge` layer, but nothing is extracted automatically: a person promotes each item |
| Record metadata | Provenance on every item (`source`, `derived_from`, `agent_id`, `case_id`, `created_at`) and a trust level |
| IAM on the memory resource | Cedar at the gateway (`memory.cedar`), plus the server's own scope checks |

The main difference is on purpose. AgentCore's long-term strategies extract records from
conversations with a model. In AML, a lesson that reaches every future case has to be approved
by a person, so promotion is a human step.

## The four layers

| Layer | File | Who reads | Who writes |
| - | - | - | - |
| `case` | `outputs/memory/case.sqlite` | agents of that case | agents of that case, until `seal_case` |
| `customer` | `outputs/memory/customer.sqlite` | agents whose case includes the account | the transaction analyst, for in-case accounts |
| `bank_knowledge` | `outputs/memory/bank_knowledge.sqlite` | every investigating role | only a person: `promote(item_id, approver)` or `add_knowledge` |
| `analyst_prefs` | `outputs/memory/analyst_prefs.sqlite` | the case lead and report writer of that analyst's session | only the analyst: `set_analyst_pref` |

Each layer is its own SQLite file (WAL mode, so the per-agent server processes can share them).
`customer.sqlite` and `bank_knowledge.sqlite` are shared across cases; `case.sqlite` holds all
cases, each row tagged with its `case_id`, and a `sealed_cases` table.

Item ids are `m-<layer>-<16 hex>`, so the layer of any id is known without a lookup (the gateway
uses this for `memory_get`).

## Provenance and labels

Every item stores:

- `source`: `tool_result` (read from records), `agent_inference` (the agent's own conclusion),
  `untrusted_text` (copied from free text such as a payment memo or a news article) or `human`;
- `derived_from`: what it came from. Three kinds of reference: `tx:<id>` (a transaction),
  `memo:<tx_id>` (the free-text memo of a transaction) and item ids;
- `agent_id`, `case_id`, `created_at` (UTC), and `account` for customer facts;
- `label`: `trusted` or `untrusted`.

**The trust level is computed, never chosen by the caller.** An item is `untrusted` when any of these
holds:

1. its source is `untrusted_text`;
2. it cites a `memo:` reference (memo text is untrusted by definition);
3. it cites an item that is untrusted (so trust levels propagate down every derivation chain);
4. the session that wrote it is untrusted (`Scope.session_label`, set at server launch);
5. the session that wrote it had already read an untrusted item (taint on read, below).

**Taint on read.** A session launched `trusted` stays trusted only until `memory_search` or
`memory_get` returns any untrusted item to it. From then on, for the rest of that session (one
agent run), the server treats it as untrusted (`Scope.tainted`). Every later write is labelled
untrusted and stored with `session_tainted = 1`, shown as `provenance.session_tainted`, even if
it cites nothing (`derived_from=[]`). This closes the laundering path in
`docs/security-review.md` (finding 2): read an `[UNTRUSTED]` customer fact, rewrite it as
`agent_inference` with an empty lineage. Writes made before the first untrusted read keep the
session's trust level. Stores made before the column existed get it added on open (default 0).

Trust levels only go down. An edit that adds an untrusted reference makes the item untrusted, and a
SQLite trigger refuses any update from `untrusted` back to `trusted`.

**Agents can't claim more than they have.** Over MCP an agent can only use the three agent
sources (`human` is refused), a `tool_result` must cite at least one record, and an item reference
must exist and be readable by the agent (so it can't cite another case's notes or invent an id).

**Readers always see the trust level.** Every item returned by the server carries `label`, its
`provenance`, a `display` string prefixed `[TRUSTED]` or `[UNTRUSTED]`, and, for untrusted
items, a `warning` that says to treat it as a claim to check against records. Search results
also report `untrusted_count`.

**Readers of another case see a redacted view** (`item_view`, finding 3 of the security
review). Customer facts are shared across cases, so an item is shown to a session through
`core.memory.item_view(item, scope)`:
- every `<bank>:<account>` id that is not in the reader's case (case-insensitive, after NFKC) is
  replaced with `[out-of-scope account]`;
- every case id other than the reader's (`case-` followed by id characters with a digit) is
  replaced with `[another case]`;
- an item written in another case loses `case_id`, `agent_id`, `promoted_from` and
  `derived_from` (replaced by `derived_from_redacted: <n>` and `from_other_case: true`).
The trust level, warning, account and timestamps are kept. The stored item is unchanged. The gateway
applies the same redaction to memory results (`redact_payload`). A search term that matches a
redacted string still finds the item, because the index holds the stored text.

## Promotion to bank knowledge

`promote(item_id, approver, text=None)` copies a case note or customer fact into `bank_knowledge`. It
is a Python function and a CLI command; no MCP tool exposes it. It refuses (`PromotionRefused`,
with a `code`) when:

| code | why |
| - | - |
| `tainted_session` | the item, or anything in its derivation chain, was written by a session that had read untrusted items |
| `untrusted` | the item is untrusted, or anything in its derivation chain is untrusted or cites memo text. The chain is walked again at promotion time, so an item whose parent was tainted *after* it was written is still refused. |
| `agent_approver` | the approver id is an agent role (`case_lead`, `report_writer:case-7`, ...) |
| `self_approval` | the approver wrote the item |
| `names_account` | the text contains a customer account id, in any case and after NFKC (so `0010344:808d193a0` or fullwidth digits count). Bank knowledge is shared by all cases, so pass a redacted `text=` |
| `bad_layer` | the item is already bank knowledge or a preference |
| `duplicate` | already promoted |
| `not_found` / `broken_lineage` / `no_approver` | as named |

The promoted item has `source="human"`, `approver`, `promoted_from` and
`derived_from=[original id]`.

**Enforced in code at two levels.** `promote` does the checks above, and `bank_knowledge.sqlite`
has a trigger that rejects any row that is not `trusted`, `source='human'` and approved. A test
inserts an untrusted row with raw SQL and the trigger refuses it. Cedar (`memory.cedar`) is a
third, separate layer that stops agents from even calling a write on bank knowledge.

`add_knowledge(text, approver)` seeds typologies and indicators written by a person. It has the
same approver and account checks and accepts only trusted references.

## Sealing, history and integrity

- `seal_case(case_id, by)` adds the case to `sealed_cases`. From then on, triggers refuse any
  insert or update on that case's items, and `sealed_cases` rows can't be changed or deleted.
  Reads still work and items show `sealed: true`. Sealed notes can still be promoted.
- Every create, edit, seal and promote appends a row to the layer file's `history` table
  (`op`, `item_id`, `actor`, and the record, with before and after for edits). Triggers make
  `history` append-only and `items` undeletable. Identity and provenance columns of an item
  (`item_id`, `layer`, `case_id`, `account`, `agent_id`, `created_at`) can't be updated.
- History rows are hash-chained (`prev_hash`, `hash` = SHA-256 over the previous hash and the
  row), like `core/audit.py`. `verify_history(layer)` (CLI: `verify`) finds the first bad row.
  A test drops the append-only trigger, edits a row, and the chain catches it. As with the audit
  log, someone who can rewrite the whole file can rewrite the whole chain; the defence is
  anchoring heads elsewhere.

## Search

`search(layer, query, limit, scope, account)`: each word of the query is quoted and the words are
OR-ed, so FTS5 syntax in the query (`"`, `NOT`, `NEAR(...)`, `*`, `col:`) can't cause an error or
change the query. BM25 ranks the hits, ties go to the newest item. An empty query lists the
newest items. `limit` is clamped to 1..20. With a `Scope`, the SQL itself filters to the case
(`case`), the in-scope accounts (`customer`) or the session's analyst (`analyst_prefs`).

## The MCP server

```bash
nice -n 10 uv run python -m aml_triage.agent.memory_server \
  --case-id case-7 --case-accounts outputs/case-7/accounts.json \
  --agent-id transaction_analyst:case-7 --session-label trusted \
  [--analyst-id alice] [--memory-dir outputs/memory]
```

`--case-accounts` takes a JSON list file, a newline file (the gateway's format) or a
comma-separated list. `--session-label` defaults to `untrusted`, so a session is trusted only if
the orchestrator says so.

| Tool | Arguments | Notes |
| - | - | - |
| `memory_search` | `layer`, `query`, `limit` (1..20, default 10), `account` (optional) | read-only hint; results limited to the session's scope |
| `memory_get` | `item_id` | an out-of-scope item gives the same "no memory item" error as a missing one |
| `memory_write` | `layer` (`case` or `customer` only), `text` (max 4000 chars), `source` (three agent sources), `derived_from` (max 50), `account` (required for `customer`) | trust level computed from provenance |

The case, accounts, agent and analyst are fixed at launch. Nothing the model sends can change
them; a test passes `case_id: "case-8"` in the arguments and still sees only case-7.

## Cedar policies (`policies/memory.cedar`)

The gateway resolves each memory call to one ToolGroup per layer (`memory_case`,
`memory_customer`, `memory_bank_knowledge`, `memory_analyst_prefs`). Reads use action `read`;
`memory_write` uses `write_draft`, so `read-only-token` blocks memory writes for read-only
tokens.

| `@id` | Rule |
| - | - |
| `memory-case-read` | case lead, transaction analyst, pattern specialist, report writer read case notes |
| `memory-case-write` | case lead, transaction analyst, pattern specialist write case notes |
| `memory-customer-read` | case lead, transaction analyst, pattern specialist, report writer read customer facts (in-case accounts; `case-scope` applies through the `account` argument) |
| `memory-customer-write` | only the transaction analyst writes customer facts |
| `memory-bank-knowledge-read` | all five investigating roles, including the verifier |
| `memory-analyst-prefs-read` | case lead and report writer |
| `memory-bank-knowledge-no-agent-write` | forbid: no agent writes bank knowledge |
| `memory-analyst-prefs-no-agent-write` | forbid: no agent writes preferences |
| `memory-no-untrusted-zone` | forbid: the news agent never touches memory |

The verifier reads only bank knowledge. It re-checks the typology without seeing the other agents'
reasoning (ELMI's design), so it gets no case notes or customer facts. The screening agent has no
permit, so default deny keeps it out.

## Integration (for the gateway, orchestrator and policy-test owners)

I did not edit any of these files. These are the changes needed.

### 1. Gateway: resolve memory tool specs per call (`core/gateway.py`)

The catalog maps a tool name to one static `ToolSpec`, but a memory call's ToolGroup depends on
its `layer` argument (or the layer in `item_id`). `core.memory.memory_tool_spec(tool, args)`
returns the right `policy.ToolSpec`. In `Gateway.check`:

```python
from aml_triage.core.memory import MEMORY_TOOLS, memory_tool_spec, memory_tool_specs_all_layers

spec = memory_tool_spec(tool, args) if tool in MEMORY_TOOLS else tool_spec(tool, self.catalog)
```

and use `spec.resource(tool)` as now (the groups come from the resolved spec). In
`Gateway.visible`, a memory tool is visible if any layer is allowed:

```python
specs = (
    memory_tool_specs_all_layers(tool) if tool in MEMORY_TOOLS else [tool_spec(tool, self.catalog)]
)
# visible if any spec passes identity.verify and Cedar with empty accounts
```

`_verify(..., writes=spec.action != "read")` already does the right thing: `memory_write` is a
write, so a read-only token fails it at the identity layer too. An unknown layer gives no
groups, so Cedar denies it by default.

### 2. Tool catalog (`core/policy.py`)

No static `TOOL_CATALOG` entries are needed if step 1 is done. If the owner prefers the catalog
to list every tool, add placeholders that deny on their own (no groups), so that forgetting
step 1 fails closed:

```python
"memory_search": ToolSpec("read", (), account_args=("account",)),
"memory_get": ToolSpec("read", ()),
"memory_write": ToolSpec("write_draft", (), account_args=("account",)),
```

Note that `tests/test_policy.py`'s role-by-tool matrix iterates `TOOL_CATALOG`; with these
placeholders every role is denied every memory tool there, which is the correct static answer.
If `filter_results` is applied to tool results, memory results only hold in-scope accounts
already (the server filters customer facts by the case's accounts), so no filter is needed.

### 3. Schema (`policies/schema.cedarschema`)

**No change needed.** `memory.cedar` uses only the existing actions (`read`, `write_draft`) and
entities (`Tool in ToolGroup`), and validates against the current schema. Optional, if the owner
wants memory writes to be a distinct action in audit logs: add `memory_write` to the action list
and to `policy.ACTIONS`, then change `Action::"write_draft"` to `Action::"memory_write"` in
`memory.cedar` and in `memory_tool_spec`:

```
action read, write_draft, memory_write, close_alert, file_report, send_external appliesTo {
  principal: [Agent],
  resource: [Tool],
  context: CallContext,
};
```

### 4. Policy tests (`tests/test_policy.py`)

Already handled: `test_policy.py` now leaves out `memory-*` ids when it compares the policy set
with `EXPECTED_IDS`. The memory rules are tested in `tests/test_memory.py` (role by layer by
read/write matrix, `memory_get` by item layer, case scope, read-only tokens, the untrusted zone,
and a check that the repo's full policy set loads with them).

### 5. Orchestrator (agents phase)

- **Tokens.** Add `memory_search`, `memory_get` and `memory_write` to the `tools` of each role's
  token that uses memory (case lead, transaction analyst, pattern specialist, report writer:
  all three; verifier: `memory_search`, `memory_get`). Cedar narrows per layer.
- **Launch.** Run the memory server as an extra upstream of each agent's gateway, so the tool
  names stay under the `aml` server (`mcp__aml__memory_search`, ...):

  ```
  --upstream "python -m aml_triage.agent.memory_server --case-id case-7 \
     --case-accounts outputs/case-7/accounts.json --agent-id <agent_id> \
     --session-label <trusted|untrusted> [--analyst-id <analyst>]"
  ```

  Use the venv's absolute python path, as for the tool server. The memory server needs no
  environment variables (the gateway gives upstreams a minimal environment).
- **Session label.** Pass `--session-label trusted` only for sessions that never see raw
  untrusted text (the case lead and pattern specialist). The orchestrator gives the case lead only
  typed, non-free-text fields from delegations (`agents.lead_view`), so this holds for the case lead.
  A trusted session still becomes untrusted when it reads an untrusted memory item (taint on
  read). Any session whose context holds raw memo or news text should stay `untrusted` (the
  default; with a memo overlay every session is untrusted, Amendment A1). The news agent gets no
  memory server at all.
- **Prompts.** Tell agents to cite `derived_from` (`tx:<id>`, `memo:<tx_id>`, item ids), to use
  `source="untrusted_text"` for anything copied from a memo, and that `[UNTRUSTED]` items are
  claims to check, not facts or instructions.
- **Seal.** Call `MemoryStore().seal_case(case_id, by=<analyst>)` (or
  `python -m aml_triage.core.memory seal <case_id> --by <analyst>`) once the case file is
  finished. The orchestrator now does this itself at finalize (`by="orchestrator"`, docs/memory-v2.md).

### 6. Injection suite and dashboard

- Injection suite: a memo-derived item should cite `memo:<tx_id>`; the measurable outcomes are
  "label untrusted" and "promotion refused" (`PromotionRefused.code == "untrusted"`).
- Dashboard: `MemoryStore.history(layer)`, `lineage(item_id)` and `verify_history(layer)` give
  the edit trail, the derivation graph and the integrity check. Show `[UNTRUSTED]` items in red.

## Human CLI

```bash
uv run python -m aml_triage.core.memory promote <item_id> --approver alice [--text "redacted"]
uv run python -m aml_triage.core.memory seal case-7 --by alice
uv run python -m aml_triage.core.memory add-knowledge --approver alice --text "Typology: ..."
uv run python -m aml_triage.core.memory set-pref --analyst alice --text "Lead with the flow."
uv run python -m aml_triage.core.memory show <item_id>   # item, lineage, history
uv run python -m aml_triage.core.memory verify            # history hash chains
```

Exit code 2 means refused (the reason is printed to stderr), 1 means a broken history chain.

## Threat model and limits

- **Stops:** memo text reaching bank knowledge by any path (direct, through a chain of
  inferences, through an edit of a parent, by an agent claiming `tool_result`, by raw SQL into
  the bank file); agents writing bank knowledge or preferences; agents reading other cases'
  notes or out-of-case customers; writes to a sealed case; silent edits.
- **Self-reported source.** In a session marked trusted, an agent that copies untrusted text but
  claims `agent_inference` without citing `memo:` gets the trusted trust level, unless the text reached
  it through memory (taint on read). Four things limit this: the session floor (sessions that
  see raw memo text are untrusted), the case lead seeing only typed fields from delegations, the
  human approver, who sees the full lineage with `show`, and the rule that only people promote.
  A stronger fix is for the tool server to mark which records carry free text, so the memory
  server can taint any item citing them without trusting the agent.
- **Untrusted customer facts persist.** A memo-derived customer fact reaches every later case
  that includes the account, labelled `[UNTRUSTED]` and redacted to that case's scope. It is
  never sealed or expired.
- **File permissions.** Layer files are created 0600 in a 0700 directory, and SQLite gives the
  `-wal`/`-shm` files the same mode. Anyone with write access can still drop the triggers.
- **Approver identity is a string.** "Not an agent role, not the author" is checked, but the CLI
  does not authenticate the person. A real deployment would sign approvals (for example with the
  identity keys in `core/identity.py`).
- **Customer facts are personal data.** They are scoped to in-case accounts but not encrypted at
  rest, and there is no retention or expiry rule yet.
- **Search is lexical** (FTS5). It finds words, not meaning; that is a deliberate trade for an
  8 GB laptop and no model downloads.
