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
`docs/core-identity-audit.md`. Dependency added: `cedarpy>=4.12.2` (`uv add cedarpy`).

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
     `--case-accounts` when given. A token with `accounts=None` ("any account in the case") needs
     `--case-accounts`. With neither, the set is empty and no call that names an account passes.
   - `accounts`: the accounts the call names, from the tool catalog's `account_args`.
   - `args_contain_pii`: the detector fired on any argument key or value. It looks for
     `<bank>:<account>` ids, 9+ digit runs or digit groups like `4111 1111 1111 1111`, emails
     and IBANs. It errs on the side of firing, since a false positive only blocks an external
     tool.
3. **Policy.** `policy.evaluate(principal, action, resource, context)` returns
   `Decision(allow, reasons)`. The reasons are the `@id`s of the policies that decided it, or
   `default-deny` when no permit matched.
4. **Audit.** One event goes to `audit.AuditLog`:
   `{"type": "tool_call", case_id, agent_id, chain, tool, args_digest, decision, policy_reasons,
   result_digest}`. It is built with `audit.tool_call_event`, which uses HMAC-SHA256 when a
   digest key is set (`--digest-key-file` or `AML_AUDIT_DIGEST_KEY`) and plain SHA-256
   otherwise. `result_digest` is null for a denied call. For a token that fails verification,
   `agent_id` and `case_id` come from `Authority.inspect`, which checks the signature but not
   expiry or scope, so a forged token is logged with nulls.
5. **Forward or deny.** An allowed call goes to the upstream that offers the tool, and its result
   comes back unchanged. If the audit append fails, the result is withheld. A denied call returns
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
| `case-scope` | `case-scope.cedar` | Every account a call names must be in the case's account set (need-to-know). |
| `no-pii-to-external` | `no-pii-external.cedar` | A tool tagged `external` (web search, news fetch) may not be called with arguments that look like customer data. |
| `no-tipping-off` | `no-tipping-off.cedar` | No agent may use a tool that sends a message outside the bank (tags `external` + `communication`), with or without PII. Telling a customer about an investigation is an offence (UK POCA s.333A, EU AMLD art. 39, Canada PCMLTFA s.8). |
| `read-only-token` | `read-only.cedar` | An agent with a read-only token may only call `read` tools. |
| `role-transaction-analyst` | `roles.cedar` | Transaction analyst: may read the four transaction tools. |
| `role-pattern-specialist` | `roles.cedar` | Pattern specialist: may read the evidence ledger. |
| `role-writer` | `roles.cedar` | Report writer: may read the evidence ledger only. |
| `role-verifier` | `roles.cedar` | Verifier: may read evidence and transactions, to check citations field by field. |
| `role-case-lead-read` / `-draft` | `roles.cedar` | Case lead: may read triage scores and evidence, and save the case draft. It never reads raw transactions. |
| `role-screening-agent` | `roles.cedar` | Demo screening agent: sanctions lookups. |
| `role-news-agent` | `roles.cedar` | Demo news agent: outside research (`no-pii-to-external` still applies). |
| (default deny) | `default-deny.cedar` | No policy, just a comment: Cedar denies anything no permit matches. Reported as `default-deny`. |

**Roles.** `identity.Principal` has no `role` field, so the role is `principal.role` if a future
Principal adds one, and otherwise the `agent_id` up to the first `:`, `/`, `@` or `#`. For
example, `transaction_analyst:case-7` gives `transaction_analyst`. Name agents with that
convention, or they fall through to default deny.

**Tool catalog** (`policy.TOOL_CATALOG`). MCP schemas don't say what a tool does, so the catalog
maps each tool name to a Cedar action, its tool groups, its tags and the arguments that hold
account ids. It lists the four transaction tools that exist today, plus the tools later phases
plan (`list_evidence`, `get_evidence`, `triage_score`, `save_draft`, `close_alert`,
`file_report`, `send_email`, `notify_customer`, `web_search`, `news_fetch`,
`sanctions_screen`). A tool missing from the catalog has no group, so Cedar denies it. To add a
tool, add it to the catalog and, if a new role needs it, add a permit to `roles.cedar`.

## Running it

One gateway per agent. Everything after `--` is the upstream server command, and `--upstream
"<cmd>"` adds more upstreams:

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

Other flags: `--key-dir` (identity keys, default `data/keys/`), `--allow-unsigned-hops`,
`--policies` (another policy directory), `--digest-key-file`.

Tests: `nice -n 10 uv run pytest tests/test_policy.py tests/test_gateway.py`. The gateway tests
start the real tool server on the small fixture as a stdio subprocess. Two tests also start the
gateway itself as a stdio subprocess (client -> gateway process -> tool server process). One of
them checks that a signed hop passes and an unsigned one is rejected.

## Open items

- **Results are not filtered.** `get_transaction(tx_id)` names no account, so case scope can't
  be checked before the call, and its result (and `counterparties` results) can show accounts
  outside the case. Filtering results, or adding a `tx_id` -> accounts lookup, is a later step.
- **The PII detector is regex-based.** It doesn't catch names, addresses, or account ids written
  in other formats. That is enough for the demo's synthetic external tools. A real deployment
  would use a proper detector, or an allowlist of query shapes for external tools.
- **Audit digests use plain SHA-256 unless a key is set.** Account ids have low entropy, so set
  `AML_AUDIT_DIGEST_KEY` in any real run.
- **Roles come from the `agent_id` prefix**, because `Principal` has no role. A signed `role`
  fact in the token would be cleaner; that belongs to `core/identity.py`.
- **The tool catalog lives in Python.** Planned tools may get other names in Phase 2; update
  `TOOL_CATALOG` when they exist.
- **The gateway forwards only tools.** Upstream resources and prompts are not proxied; the tool
  server has none.
