# Core: MCP gateway and Cedar policy (Mailo v2, phase 1)

Every tool call an agent makes goes through one MCP gateway. The gateway checks the agent's
capability token, asks Cedar whether the call is allowed, writes an audit record, and only then
forwards the call to the real tool server. The model never sees a token and cannot change one.

| File | What it is |
| - | - |
| `src/aml_triage/core/gateway.py` | The gateway: an MCP stdio server that proxies one or more upstream MCP servers. Also the PII detector and the CLI. |
| `src/aml_triage/core/policy.py` | Wrapper over `cedarpy`: loads `policies/`, builds the Cedar entities, `evaluate(...) -> Decision`. Also the tool catalog. |
| `policies/schema.cedarschema` | Cedar schema: `Agent`, `Tool`, `ToolGroup`, `Case`, `Account`, five actions. |
| `policies/*.cedar` | The policies, one rule per file, each with `@id`, `@reason` and a comment explaining the AML rule. |
| `tests/test_policy.py`, `tests/test_gateway.py` | Allow/deny matrix per policy; gateway end to end over stdio. |

Uses `core/identity.py` (Biscuit tokens) and `core/audit.py` (hash-chained log); see
`docs/core-identity-audit.md`. Cases, the evidence and triage servers, and the exact launch line
for one gateway with several upstreams are in `docs/case-and-tools.md`. Dependency added: `cedarpy>=4.12.2` (`uv add cedarpy`).

## How it maps to AgentCore

| AgentCore (Mailo v1) | Here |
| - | - |
| **Gateway**: one MCP endpoint in front of many tool targets; checks the caller on the way in. | `Gateway` proxies any number of upstream MCP servers (`--upstream` or after `--`). It passes the upstream tool schemas through unchanged and checks every `tools/call`. |
| Gateway inbound auth (a JWT per caller) | A Biscuit capability token per agent, fixed per connection (see below). `identity.verify` checks signature, expiry, tool, account and read-only on every call. |
| **Policy**: Cedar policies evaluated at the gateway for each tool call, outside the agent's code. | `policy.py` runs Cedar (`cedarpy`, the Rust engine's bindings) on every call. Principal = the agent (from the verified token), action = what the tool does, resource = the tool, context = facts computed from the arguments. |
| Policy: default deny, forbid beats permit | Same, since it is Cedar. On top of that, any Cedar evaluation error denies, because Cedar skips a policy that errors and a skipped `forbid` would fail open. |
| Gateway / Policy logs | One `tool_call` event per call in the hash-chained audit log, allowed or denied, with digests and never raw values. |
| Natural-language policy authoring | Not rebuilt. Policies are written in Cedar, and `@reason` holds the plain-language text the model sees when it is denied. |

## Token passing: per connection, never from the model

The orchestrator launches **one gateway process per agent** and gives it that agent's token in
the environment (`AML_CAPABILITY_TOKEN`). `--token-file` and `--token` also work, but `--token`
shows up in `ps`. The token is fixed for the life of the connection.

- The gateway never reads a token from a request. A `capability` or `capability_token` key in
  tool arguments is stripped before the call is checked, audited or forwarded. Request `_meta`
  is never read.
- The upstream tool servers get the MCP SDK's minimal default environment, so the token does not
  reach them either.
- `--agent-id` (required) and `--case-id` (optional) bind the connection: `identity.verify` then
  rejects a token held by another agent or minted for another case, so a copied token can't be
  replayed through a different agent's gateway.
- **Signed hops are required by default.** The CLI's `Authority` uses `require_signed_hops=True`,
  so each delegation hop must be signed by the delegating agent's key (`attenuate(...,
  signer=authority.agent_key(...))`). The keys come from `--key-dir`/`agents/`.
  `--allow-unsigned-hops` turns this off.

**Why this design.** I could have put the token in a tool argument or in MCP request `_meta`
(`call_tool(..., meta=...)` exists in mcp 2.3). But in the agent harness the client is Claude
Code (`claude -p --mcp-config`), so the model writes the tool arguments, and the orchestrator
has no per-request hook to add `_meta`. A token in either place would be something the model can
see, copy or swap. A per-connection token lives in the `mcp.json` the orchestrator writes
(`"env": {"AML_CAPABILITY_TOKEN": ...}`), out of the model's reach. It costs one gateway process
per agent, which is cheap. `test_model_cannot_escalate_with_a_token_in_args_or_meta` checks that a
writer who passes an analyst token in `capability`, `capability_token` or `_meta` is still
treated as the writer.

## What happens on each call

1. **Identity.** `identity.verify(token, tool=..., account=..., writes=..., [agent_id, case_id])`,
   once per account the arguments name (`account`, `counterparty`), or once with `account=None`.
   Any exception denies the call (reason `identity:<code>`, e.g. `identity:expired`).
2. **Context.**
   - `case_accounts`: the case's account set. This is the token's `accounts`, intersected with
     `--case-accounts` when given (a `case.json` from `open_case`, a JSON list, or one id per
     line). A token with `accounts=None` ("any account in the case") needs
     `--case-accounts`. With neither, the set is empty and no call that names an account passes.
   - `accounts`: the accounts the call names, from the tool catalog's `account_args`.
   - `args_contain_pii`: the detector (`pii_markers(args, known_accounts=case_accounts)`)
     fired on any argument key or value, or on all string arguments joined. It errs on the side
     of firing, since a false positive only blocks an external tool.
     - It first normalises each string: NFKC (fullwidth digits and colon), colon look-alikes
       mapped to `:`, Unicode format characters removed (zero-width space and joiner, soft
       hyphen, BOM), and no whitespace around separators.
     - It looks for `<bank>:<account>` ids with any of `: / \ | _ -` as the separator and no
       word boundary needed before them (`acct0010344:...`), "bank X account Y" phrasings, 9+
       digit runs or digit groups like `4111 1111 1111 1111`, emails and IBANs.
     - The case's own accounts are matched as the full id or the bare account part. The match
       ignores case and punctuation, also runs on the reversed text, and catches an id split
       across arguments (`case_account`).
     - URL-encoded text and base64 or hex runs that decode to printable text are scanned again,
       two levels deep.
     - Spelled-out or transliterated ids are not caught (docs/security-review.md, finding 4).
   The tool's `ToolSpec` comes from the catalog. Memory tools are the exception: the v1 tools'
   spec is resolved per call from the `layer` argument (`core.memory.memory_tool_spec`), and
   each memory v2 tool (`memory_facts`, `graph_*`, `episode_*`, `reference_*`) has one fixed
   ToolGroup (`core.memory.memory_v2_tool_spec`, see docs/memory-v2.md).
3. **Policy.** `policy.evaluate(principal, action, resource, context)` returns
   `Decision(allow, reasons)`. The reasons are the `@id`s of the policies that decided it, or
   `default-deny` when no permit matched.
4. **Filter.** An allowed call's result is filtered to the case before the model sees it. This
   applies to tools whose `ToolSpec.filter_results` is set: `list_transactions`,
   `counterparties`, `get_transaction`, `list_evidence` and `get_evidence`.
   - A transaction record is kept only if both of its accounts are in the case.
   - A counterparty is kept only if its account is in the case. So is an entry in an `accounts`
     list.
   - Lists get `returned` updated and a `withheld_out_of_case` count. They also get
     `next_before_tx_id`, the smallest `tx_id` of the upstream page, so `before_tx_id` paging
     still works when a whole page was withheld.
   - An out-of-case `get_transaction` / `get_evidence` record becomes `found: false,
     transaction: null`, with nothing added. Its text and `_meta` are byte-identical to the
     answer for an unknown id, which a test checks. So the model cannot tell "outside the case"
     from "does not exist".
   - **Both channels.** Under MCP 2026-07-28 a result carries `structuredContent` and a text
     block, and a client may show the model either, so the filter covers both
     (`checked_payload`). The payload is read from `structuredContent` and from the one text
     block, and the two must be equal. A result is withheld (fail closed) if they disagree, if
     it has a non-text block (image, resource, audio) or more than one block, or if it is not a
     JSON object. When records are dropped, or the upstream sent `structuredContent` with no
     text, the result is rebuilt from the filtered payload the way `MCPServer` serialises a
     dict, so text and `structuredContent` are the same filtered object.
   - **Errors.** An upstream error result passes through only if its channels can't differ:
     text only, or `structuredContent` exactly `{"error", "message"}` with `message` equal to
     the text (`error_consistent`, the tool contract in `docs/case-and-tools.md`). Anything
     else is withheld, so an error can't carry records in its structured side.
   - The gateway's own replies (denied, withheld, audit unavailable, upstream error) are text
     only, with no `structuredContent`.
   - Concise mode (`response_format: "concise"`) keeps the ids and both account fields of every
     record, so it is filtered by the same rules.
   - `account_summary` returns aggregates, not records, and is not filtered. The counts
     `total_matching` and `total_counterparties` still count out-of-case rows.
   - Memory results (`memory_search`, `memory_get`, `memory_write` and every memory v2 tool,
     `gateway.is_memory_tool`) get every
     `<bank>:<account>` id outside the case and every other case's id redacted from every
     string. A `provenance` object from another case loses `case_id`, `agent_id`,
     `promoted_from` and `derived_from` (`core.memory.redact_payload`; the memory server does
     the same first). `filtered_out` counts the redactions. The same two-channel check applies.
   - `tests/test_gateway.py::test_out_of_case_record_cannot_leak_through_either_channel` sends
     an out-of-case record through a crafted upstream in the text only, the
     `structuredContent` only, both, a second block, and an error's structured side, and checks
     that the model never sees it in either channel.
5. **Audit.** For a write (any action other than `read`: `save_draft`, `memory_write`), a
   `{"type": "tool_intent", "phase": "pre", ...}` record with the same digests is appended
   *before* the call is forwarded. If that append fails, the write is not performed and the
   model gets an error. Then, for every call, one event goes to `audit.AuditLog`:
   `{"type": "tool_call", case_id, agent_id, role, chain, tool, args_digest, decision,
   policy_reasons, result_digest, filtered_out}`.
   - It is built with `audit.tool_call_event`, using HMAC-SHA256 with the gateway's digest key.
     The CLI always has a key: `--digest-key-file` (refused if group- or world-readable), else
     `AML_AUDIT_DIGEST_KEY`, else
     `<key-dir>/audit_digest.key`. That file is `data/keys/audit_digest.key` by default and is
     created on first use (32 random bytes as hex, mode 0600, refused if group- or
     world-readable). Back it up with the identity keys: without it, digests cannot be
     recomputed to match a known value.
   - `result_digest` is the digest of the result the model saw (after filtering), and null for
     a denied call.
   - `filtered_out` is the number of records dropped (0 when none), and null for a denied call. For a token that fails verification,
   `agent_id` and `case_id` come from `Authority.inspect`, which checks the signature but not
   expiry or scope, so a forged token is logged with nulls.
6. **Forward or deny.** An allowed call goes to the upstream that offers the tool, and its
   result comes back, filtered as above. If the audit append fails, the result is withheld. A denied call returns
   `isError: true` with text like this:

   > DENIED by the policy gateway: 'close_alert' was not run. Rule(s): draft-only. Why: agents only
   > draft: closing alerts, filing reports and external sends are for a human analyst. ...

**`tools/list`** passes the upstream tools through unchanged, except tools this principal can
never use: tools the token does not grant, and tools Cedar denies even with no accounts and no
PII. A hidden tool that gets called anyway is still checked, denied and audited.

## The policies, in plain words

| `@id` | File | Rule |
| - | - | - |
| `draft-only` | `draft-only.cedar` | No agent may close an alert, file a report, or send anything outside the bank (actions `close_alert`, `file_report`, `send_external`). A person makes those decisions. |
| `decision-groups` | `draft-only.cedar` | The same rule by tool group: a tool in `case_actions` or `communication` is denied whatever action it claims (so a decision tool mislabelled as `read` is still denied). |
| `case-scope` | `case-scope.cedar` | Every account a call names must be in the case's account set (need-to-know). |
| `no-pii-to-external` | `no-pii-external.cedar` | A tool tagged `external` (web search, news fetch) may not be called with arguments that look like customer data. |
| `no-tipping-off` | `no-tipping-off.cedar` | No agent may use a tool that sends a message outside the bank (tags `external` + `communication`), with or without PII. This is deliberately stricter than the law: as FINTRAC describes PCMLTFA s.8, it bars informing anyone, including the client, of a suspicious transaction report's contents "if the intent is to prejudice a criminal investigation" (similar rules: UK POCA s.333A, EU AMLD art. 39). The policy blocks the channel instead of judging intent. |
| `read-only-token` | `read-only.cedar` | An agent with a read-only token may only call `read` tools. |
| `role-transaction-analyst` | `roles.cedar` | Transaction analyst: may read the four transaction tools. |
| `role-pattern-specialist` | `roles.cedar` | Pattern specialist: may read the evidence ledger. |
| `role-report-writer` | `roles.cedar` | Report writer: may read the evidence ledger only. |
| `role-verifier` | `roles.cedar` | Verifier: may read evidence and transactions, to check citations field by field. |
| `role-case-lead-read` / `-draft` | `roles.cedar` | Case lead: may read triage scores and evidence, and save the case draft. It never reads raw transactions. |
| `role-screening-agent` | `roles.cedar` | Demo screening agent: sanctions lookups with `web_search`. |
| `role-news-agent` | `roles.cedar` | Demo news agent: `web_search`, `news_fetch` (`no-pii-to-external` still applies). |
| `role-obligations-read` | `roles.cedar` | Transaction analyst, case lead and verifier: may read the FINTRAC reporting duties (`reporting_obligations`). Nobody files (`draft-only`). |
| `role-analytics` | `roles.cedar` | Transaction analyst and verifier: may read the six code-derived analytics tools. |
| `role-pattern-specialist-analytics` | `roles.cedar` | Pattern specialist: may read the three shape tools (`case_timeline`, `flow_summary`, `structuring_scan`, group `analytics_patterns`). |
| `memory-*` | `memory.cedar` | Memory layer rules (Phase 3, `docs/core-memory.md`). |
| `memory-v2-*` | `memory-v2.cedar` | Memory v2 rules (entity graph, cross-case counts for the case lead only, episodes, reference corpus; `docs/memory-v2.md`, policy matrix there). |
| (default deny) | `default-deny.cedar` | No policy, just a comment: Cedar denies anything no permit matches. Reported as `default-deny`. |

**Roles.** The role is `principal.role`, the role signed into the agent's capability token (see
`docs/core-identity-audit.md`). The root role is set at mint time. At each hand-off the
delegator names the child's role and signs it, and an agent can never change its own role. The
agent id is never used to guess a role. A token with no trusted role gets role `""`, which no
permit matches, so every call is denied by default. The roles are `case_lead`,
`transaction_analyst`, `pattern_specialist`, `report_writer`, `verifier`, and the demo-only
`screening_agent` and `news_agent`.

**Tool catalog** (`policy.TOOL_CATALOG`). MCP schemas don't say what a tool does, so the catalog
maps each tool name to a Cedar action, its tool groups, its tags, the arguments that hold
account ids, and whether its results are filtered. It registers every non-memory tool:

| Tool | Action | Groups | Tags | Filtered |
| - | - | - | - | - |
| `account_summary` | read | transaction | | no (aggregates) |
| `list_transactions`, `counterparties`, `get_transaction` | read | transaction | | yes |
| `list_evidence`, `get_evidence` | read | evidence | | yes |
| `save_draft` | write_draft | drafts | | |
| `triage_score` | read | triage | | |
| `reporting_obligations` | read | obligations | | yes (defence in depth) |
| `case_timeline` (`account`) | read | analytics, analytics_patterns | | no (server-scoped) |
| `flow_summary` (`source`) | read | analytics, analytics_patterns | | no (server-scoped) |
| `structuring_scan` (`account`) | read | analytics, analytics_patterns | | yes |
| `counterparty_risk` (`account`) | read | analytics | | yes |
| `normalise_amounts` | read | analytics | | yes |
| `entity_owner` (`account`) | read | analytics | | no (server-scoped) |
| `web_search` (demo) | read | external_research, screening | external | |
| `news_fetch` (demo) | read | external_research | external | |

Role to tools: see `docs/case-and-tools.md` (also `policy.ROLE_TOOLS`, which a test checks
against Cedar).

`policy.GUARDED_TOOLS` is separate and offered by no server. It lists `close_alert`,
`file_report`, `send_email` and `notify_customer`, so that if an upstream ever offers one of
them, the named rule (`draft-only`, `no-tipping-off`) denies it with a clear reason. A tool in
neither list has no group, so Cedar denies it. Memory tools (`memory_search`, `memory_get`,
`memory_write`, and the v2 tools in `core.memory.MEMORY_V2_TOOLS`) are resolved by the gateway,
not the catalog (see "What happens on each call", step 2). `tools/list` shows a v1 memory tool
if any memory layer is allowed for the role, and a v2 tool if its one group is. To add a tool, add it to the catalog and, if a new role
needs it, add a permit to `roles.cedar`.

## Running it

One gateway per agent. Everything after `--` is the upstream server command, and `--upstream
"<cmd>"` adds more upstreams. The exact multi-upstream launch line the orchestrator should use is
in `docs/case-and-tools.md`. A single-upstream example:

```bash
cd aml-triage
export AML_CAPABILITY_TOKEN="$(cat outputs/case-7/transaction_analyst.token)"
nice -n 10 uv run python -m aml_triage.core.gateway \
  --audit outputs/case-7/audit.jsonl \
  --case-accounts outputs/case-7/accounts.json \
  --agent-id transaction_analyst --case-id case-7 \
  -- python -m aml_triage.agent.server --tx data/processed/agent_tx.parquet --cutoff "2022-09-12 14:03"
```

In an agent's `mcp.json`, point the `aml` server at the gateway and put the token in `env`:

```json
{"mcpServers": {"aml": {
  "command": "/abs/.venv/bin/python",
  "args": ["-m", "aml_triage.core.gateway", "--audit", "/abs/audit.jsonl",
           "--agent-id", "transaction_analyst", "--case-id", "case-7",
           "--", "/abs/.venv/bin/python", "-m", "aml_triage.agent.server",
           "--tx", "/abs/agent_tx.parquet", "--cutoff", "2022-09-12 14:03"],
  "env": {"AML_CAPABILITY_TOKEN": "<token>"}}}}
```

Tool names stay the same (`mcp__aml__account_summary`, ...), so the harness's `--allowedTools
"mcp__aml__*"` still works.

Other flags: `--key-dir` (identity keys and `audit_digest.key`, default `data/keys/`),
`--allow-unsigned-hops`, `--policies` (another policy directory), `--digest-key-file`.

Tests: `nice -n 10 uv run pytest tests/test_policy.py tests/test_gateway.py`. The gateway tests
start the real tool server on the small fixture as a stdio subprocess. Two tests also start the
gateway itself as a stdio subprocess (client -> gateway process -> tool server process). One of
them checks that a signed hop passes and an unsigned one is rejected.

## Open items

- **Case facts in the Cedar context are not plumbed yet.** The `reporting_obligations` result's
  `duties_checked`, `open_duties` and `needs_human` (decision 1 of the 2026-12-29 wiring round:
  only real open duties and judgement items count, `data_warnings` never do) are not read into
  `context.case`, and there is no `recommend_low_priority` action. So the
  `duty-blocks-low-priority` and `duties-must-be-checked` rules (docs/obligations-tool.md,
  Integration step 3) are not written. Adding them needs schema fields on `Case`, the gateway
  reading the obligations result (never an agent), and a new action.
- **Aggregates are not filtered.** `account_summary`, `total_matching` and
  `total_counterparties` describe an in-case account's whole history, including activity with
  out-of-case accounts. That is the investigator's view of a customer's profile. Only records
  that name an out-of-case account are withheld.
- **The PII detector is pattern-based.** It normalises and decodes the arguments and matches the
  case's own accounts part by part, but it doesn't catch names, addresses, or ids spelled out in
  words. That is enough for the demo's synthetic external tools. A real deployment would use a
  proper detector, or an allowlist of query shapes for external tools.
- **File permissions.** The CLI sets `umask 077`, so the audit log and anything its upstreams
  write are private to the owner.
- **Role names are free strings.** Identity signs whatever role the delegator names. A role
  cannot widen a hop's tools, because tools still only narrow, but there is no rule such as "an
  analyst may not delegate the `case_lead` role". Cedar decides by role, so such a hop gets
  only the tools both the role and the token allow.
- **Result `_meta` is passed through.** The filter reads `content` and `structuredContent`, not
  the upstream result's `_meta`. The tool servers set none, but a third-party upstream could put
  data there. Dropping or allowlisting `_meta` keys (keeping W3C `traceparent`, SEP-414) is the
  next step.
- **The gateway forwards only tools.** Upstream resources and prompts are not proxied; the tool
  servers have none.
