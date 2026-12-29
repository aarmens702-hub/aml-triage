# Standards Mailo v2 follows or maps to

Written 2026-12-29 (swarm 3, agent R), architecture v3 piece #9. Docs only. Every status below was
checked on 2026-12-28 against the primary source linked in "Sources", unless it is marked
**[unverified]**. Versions in use come from `uv.lock`.

## Status table

| Standard | Status on 2026-12-28 | How Mailo uses it |
| - | - | - |
| **Model Context Protocol** | Current revision **2026-07-28** (previous 2025-11-25). Tasks is an official extension (`io.modelcontextprotocol/tasks`). | Every tool call. `mcp` 2.3.0 supports 2026-07-28 plus the older handshake versions. stdio transport only. [MCP](#mcp) |
| **OAuth 2.0 Token Exchange** (RFC 8693) | Proposed Standard (2020) | Not used inside Mailo. Planned at the A2A boundary (O). [Identity](#identity-biscuit-hops-mapped-to-oauth) |
| **RFC 10092**, OAuth Identity and Authorization Chaining Across Domains | **Proposed Standard, published December 2026.** RFC 8693 exchange for a JWT grant, then the RFC 7523 JWT bearer grant at the next domain's authorization server. | Only if the A2A vendor runs its own authorization server. |
| **OAuth Transaction Tokens** (`draft-ietf-oauth-transaction-tokens`) | **Internet-Draft -11 (2026-07-30).** WG state "WG Consensus: Waiting for Write-Up", IESG state "I-D Exists". Not an RFC. | Shape only: the Biscuit authority block will carry Txn-Token-shaped facts (P). |
| **OpenTelemetry GenAI semantic conventions** | Moved to `open-telemetry/semantic-conventions-genai` (semconv v1.42.0, 2026-06-12). First standalone release **v0.1.0, 2026-11-21**. Every GenAI, MCP and A2A span, attribute and metric is at **Development** status. | Spans to JSONL with our own names today. [Rename plan](#opentelemetry) |
| **W3C Trace Context** + MCP SEP-414 | W3C Recommendation. SEP-414 defines `traceparent`, `tracestate` and `baggage` keys in MCP `_meta` (in 2026-07-28). | The Agent SDK passes trace context to the CLI. The gateway exports no spans and does not read `_meta` itself, so the trace stops at the gateway. |
| **A2A** (Agent2Agent) | Spec **1.0.0** (2026-03-12) is the "Latest Released Version" on a2a-protocol.org. GitHub tag **v1.0.1** (2026-05-26) is a bug-fix release. Governed by the Agentic AI Foundation since August 2026. A v1.1 release candidate is reported by secondary sources but was not in the repo's releases list **[unverified]**. | Not built. O is building one "outside vendor" boundary on `a2a-sdk` 1.4.1. [A2A](#a2a) |
| **Agent Skills** (`SKILL.md`) | Open spec at agentskills.io. Donated by Anthropic to the Agentic AI Foundation on 2026-10-22. No versioned spec release yet (on the roadmap). | L serves role skills in this format from a read-only skills MCP server behind the gateway. [Agent Skills](#agent-skills) |
| **OWASP Top 10 for Agentic Applications** | 2026 edition, published 2025-12-09. No later revision. | Mapped in [owasp-agentic.md](owasp-agentic.md). |
| **Cedar** | `cedarpy` ≥ 4.12.2 in the gateway. Cedar CLI 4.15.0 (experimental build with `symcc`) plus cvc5 1.3.1 in CI. | Every decision. [cedar-analysis.md](cedar-analysis.md) |
| **Biscuit** | `biscuit-python` 0.4.0 (pre-1.0) | Capability tokens. [core-identity-audit.md](core-identity-audit.md) |
| **FINTRAC guidance** | Guidance pages read 2026-12-28, summarised in `reference/` and hash-pinned (manifest version 1, pinned 2026-12-29 by aarmen) | Lean `AmlRules` and the reference corpus. [FINTRAC sources](#fintrac-guidance-sources) |
| **ISO 20022** remittance info | `RmtInf/Ustrd`, at most 140 characters | Memo format in the injection set (archived). |

## MCP

### What is used

| Feature | Used? | Where |
| - | - | - |
| `tools/list`, `tools/call` | Yes | Every tool server, proxied by one gateway process per agent ([core-gateway.md](core-gateway.md)) |
| `structuredContent` with a text block | Yes | Every tool. The gateway checks both channels and withholds a result whose channels disagree (`checked_payload`) |
| Tool annotations | Set by the servers (for example `readOnlyHint`), **not trusted** | The gateway decides from `policy.TOOL_CATALOG` |
| `outputSchema` | No | Tool contract pass: the schemas are in the docs, not declared |
| Resources, prompts | No | The gateway forwards only tools |
| Sampling, roots, logging, elicitation | No | Roots, Sampling and Logging are deprecated in 2026-07-28 anyway |
| Tasks extension | No | Candidate for `delegate` (upgrade note 4) |
| Streamable HTTP, OAuth | No | All stdio, launched by the orchestrator. The token is per process, not per MCP session |
| `_meta` | Never read on requests. Passed through on results. | Request side: deliberate (core-gateway.md). Result side: an open item |

### What the 2026-07-28 revision changes for us

- **Stateless core (SEP-2575).** No `initialize` handshake, and protocol version and capabilities
  travel in each request's `_meta`. Nothing in Mailo depends on an MCP session. The capability
  token is fixed per gateway process and set in its environment, so removing sessions does not
  touch authorization. The SDK handles the wire format.
- **List endpoints no longer vary per connection (SEP-2567).** The gateway hides tools a
  principal can never use. That stays compliant because each gateway process serves exactly one
  principal, so its `tools/list` is constant for that server. A shared gateway serving several
  agents would break this rule. See upgrade note 2.
- **Server-minted handles as tool arguments (SEP-2567).** This is the pattern for K's workspace
  result handles. The gateway must check that a handle belongs to the case, in the same way it
  checks accounts.
- **Deterministic tool order.** The gateway lists tools in upstream order, then each upstream's
  own order, so it is deterministic as long as the servers are. Nothing tests it.
- **`ttlMs` and `cacheScope` on list results (SEP-2549).** The gateway builds its own
  `ListToolsResult` and sets neither. The list depends on the principal, so `cacheScope` should
  be `"private"`.
- **Routing headers `Mcp-Method` and `Mcp-Name` (SEP-2243).** These apply to Streamable HTTP
  only, so not today.
- **Tasks moved to an extension (SEP-2663).** It uses `tasks/get` polling and `tasks/update`
  input, and has no `tasks/list`.
- **MRTR (`resultType: "input_required"`, SEP-2322)** replaces server-to-client requests. It is
  not used.
- **Auth hardening.** `iss` validation per RFC 9207, credentials keyed by issuer, Client ID
  Metadata Documents over Dynamic Client Registration, and step-up scope union. These do not
  apply today and become relevant only for a remote MCP server.
- **JSON Schema 2020-12** for `inputSchema` and `outputSchema`, and any JSON value in
  `structuredContent`. For filtered tools the gateway requires one JSON object and withholds
  anything else, which is stricter than the spec and fails closed.

## Identity: Biscuit hops mapped to OAuth

Mailo keeps Biscuit inside its own trust domain, because attenuation happens offline, a verifier
needs only public keys, and the signed role binds Cedar. It translates to OAuth only at a
boundary with something outside Mailo. The table maps one Biscuit token to Transaction Tokens
(draft -11, section 9.2 claims) and to RFC 8693.

| Biscuit in Mailo (`core/identity.py`) | Transaction Token (draft -11) | RFC 8693 / RFC 10092 |
| - | - | - |
| Authority block signed by the root key (`data/keys/root.key`) | Txn-Token JWT (`typ: txntoken+jwt`) signed by the Transaction Token Service (TTS), `kid` recommended | Access token from the authorization server |
| The trust domain (one machine, one orchestrator) | `aud`: the trust domain, REQUIRED. The token MUST NOT be accepted outside it. | `audience` / `resource` of the exchange |
| Case id fact, checked by `--case-id` | `tctx` (immutable transaction authorization details) | Part of `scope`, for example `screen:case-<id>` |
| Run id (none today) | `txn`, REQUIRED, unique per transaction | none |
| What started the run: the alert (none today) | `sub` (the transaction's principal) and `rctx` (request context) | `subject_token` |
| The orchestrator that minted the root | `req_wl` (requesting workload), REQUIRED | `client_id` |
| Allowed tools plus the read-only flag | `scope`, REQUIRED (the transaction's purpose) plus `tctx` | `scope` |
| Allowed accounts | `tctx` | none (custom claim) |
| Expiry, which can only shorten per hop | `exp`, REQUIRED. Also `iat`, REQUIRED (Biscuit has no issued-at fact today). | `exp` |
| A hop block, signed third-party by the delegator, narrower only | A **replacement** Txn-Token from the TTS. It MAY narrow scope, MUST NOT widen it, MUST NOT change `txn`, `sub` or `aud`, and MUST keep the call chain. | A new exchange whose `scope` is a subset |
| `chain = [case_lead, transaction_analyst]` | A "call chain", whose mechanism is out of scope in draft -11. Txn-Tokens define no `act` claim. | Nested `act` claims: `{"sub": "transaction_analyst", "act": {"sub": "case_lead"}}` |
| Signed role per hop (Cedar's `principal.role`) | No equivalent. It would be a `tctx` field. | No equivalent. `act` names the actor, not a role. |
| Per-connection binding (`--agent-id`) | No equivalent in the draft (sender-constraining is separate) | DPoP or mTLS if needed |
| Revocation id per block, no list yet (P adds `revoked.jsonl`) | No revocation claim. Short lifetimes are the control. | Token introspection or revocation endpoints |
| Cedar at the gateway | The resource server's authorization policy | The same |

**Differences that matter.** A Txn-Token is replaced online by a TTS. A Biscuit is attenuated
offline by its holder, and the signature on each hop shows who narrowed it. Txn-Tokens leave the
call-chain format open, and Biscuit's `chain` plus signed hops fill that gap. Neither standard has
a signed role.

**Correction to the identity plan.** [research/component-upgrades.md §4](research/component-upgrades.md#4-identity-and-machine-to-machine-auth)
proposes a `purp("aml_investigation")` fact. Draft -05 renamed `purp` to `scope`, so P should use
`scope`. The other proposed facts (`txn`, `rctx`) match draft -11. Adding `aud`, `iat` and
`req_wl` would make the authority block cover every REQUIRED claim.

**At the A2A boundary (O).**
1. The orchestrator gets an access token from a local authorization server with an RFC 8693
   exchange. `subject_token` is the orchestrator's client credential, `actor_token` identifies
   the case lead, the requested `scope` is `screen:case-<id>`, and the audience is the vendor.
   The issued token carries `act: {sub: "case_lead"}`.
2. If the vendor runs its own authorization server, use RFC 10092 instead. Mailo's authorization
   server issues a JWT authorization grant through token exchange, and the vendor's authorization
   server redeems it with the RFC 7523 JWT bearer grant. The vendor's server can be found through
   `authorization_servers` in its RFC 9728 protected resource metadata, or by static mapping.
3. The Biscuit never leaves Mailo. The gateway still applies `no-pii-to-external` to what is sent.

## OpenTelemetry

**Today.** `core/tracing.py` writes OTel SDK spans to `traces.jsonl` with these names:
`investigate`, `agent_run`, `delegation` and `tool_call` (orchestrator), plus `investigate` from
the workflow graph. Attributes use our own keys (`aml.kind`, `agent.id`, `token.*`, `tool.name`,
`decision`, `policy.reasons`, `audit.seq`), which the dashboard reads
([dashboard.md](dashboard.md)). The gateway process does not set up tracing. The MCP SDK 2.3.0
server already wraps each request in a `SERVER` span named `{method} {target}` (for example
`tools/call account_summary`) with `gen_ai.operation.name = execute_tool` and `gen_ai.tool.name`.
It takes its parent from request `_meta`, but with no tracer provider in the gateway those spans
go nowhere.

**Span names to adopt** (semantic-conventions-genai v0.1.0, all Development, so pin that
version):

| Now | Adopt | Kind | Key attributes |
| - | - | - | - |
| `investigate` | `invoke_agent mailo_investigation` (`gen_ai.invoke_agent.internal`) | INTERNAL | `gen_ai.operation.name=invoke_agent`, `gen_ai.agent.name=mailo_investigation`, `gen_ai.agent.invocation.root=true`, `gen_ai.conversation.id=<case_id>` (the LangGraph thread id) |
| `agent_run` | `invoke_agent <role>` | INTERNAL | `gen_ai.agent.name=<role>` (low cardinality, so the role and not the agent id), `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_write.input_tokens` (renamed from `cache_creation` in v0.1.0), `gen_ai.response.finish_reasons` |
| `delegation` | `execute_tool delegate` | INTERNAL | `gen_ai.tool.name=delegate`, `gen_ai.tool.type=function`. The spec's "transfer tool" refinement may fit better **[unverified]** |
| `tool_call` (built from transcripts) | `execute_tool <tool>` | INTERNAL | `gen_ai.tool.name`, `gen_ai.tool.call.id` (from the transcript's tool-use id), `error.type` on a deny or error |
| none (gateway) | `tools/call <tool>` (MCP server span, emitted by the SDK) | SERVER | `mcp.method.name`, `mcp.protocol.version`, `gen_ai.tool.name`, `error.type`. Add `aml.decision`, `aml.policy.reasons`, `aml.audit.seq` |
| graph nodes (`graph_step` audit events) | Keep custom names. Only a sub-graph run as a node becomes `invoke_agent`. | INTERNAL | |
| A plan node (later) | operation `plan` (`gen_ai.plan.internal`) | INTERNAL | |
| A2A vendor call (O) | `a2a.client` / `a2a.server` | CLIENT / SERVER | |

Rules:
- Keep every Opt-In content attribute off: `gen_ai.input.messages`, `gen_ai.output.messages`,
  `gen_ai.system_instructions`, `gen_ai.tool.call.arguments` and `gen_ai.tool.call.result`. The
  audit log keeps HMAC digests only, and spans must not undo that.
- v0.1.0 removed `gen_ai.agent.id` from internal agent spans. Move our own ids under the `aml.`
  prefix (`aml.agent.id`, `aml.token.*`) so they cannot collide with future `gen_ai.*` or
  `agent.*` keys. That is a dashboard contract change, so the exporter and the UI change with it.
- The Claude Agent SDK's own telemetry is beta and its span names may change. Do not build on it.

## A2A

- **Spec:** 1.0 (1.0.0 released 2026-03-12, 1.0.1 bug fixes on 2026-05-26). `a2a-sdk` 1.4.1 is in
  `uv.lock` with the `http-server` and `signing` extras.
- **What the boundary needs** (O, from [research/agents-meta-2026.md](research/agents-meta-2026.md#is-a2a-worth-adding)):
  an Agent Card at `/.well-known/agent-card.json`, signed (the spec's section 8.4, "Agent Card
  Signing"), and verified against a pinned key. A declared OAuth 2.0 security scheme (client
  credentials). The token from the exchange above. One audit record per call. The vendor's reply
  treated as untrusted text, so it taints the session once M's rules exist.
- **What A2A does not give us:** authorization and delegation chains. The spec requires servers to
  authenticate every request and leaves authorization to each implementation. Cedar and the
  token exchange cover that.
- Internal delegation stays in-process. Moving it to A2A would add network hops without making
  the agents better.

## Agent Skills

The spec (agentskills.io) defines a folder with a `SKILL.md`: YAML frontmatter with **`name`**
(required: 1 to 64 characters of lower-case letters, digits and hyphens, no leading, trailing or
double hyphens, and equal to the folder name) and **`description`** (required, at most 1,024
characters), plus optional `license`, `compatibility` (at most 500 characters), `metadata`
(string to string) and the experimental `allowed-tools`. Optional folders are `scripts/`,
`references/` and `assets/`. Loading is progressive: the name and description first, then the
body, then files.

For L's skills server:
- Validate every skill with the spec's rules (or `skills-ref validate`) in a test.
- Serve `SKILL.md` and `references/` as text only. Never serve or run `scripts/` (OWASP ASI05).
- Ignore `allowed-tools`. Cedar decides which tools a role has, and a skill cannot widen that.
- Pin each skill by sha256, as the reference corpus is, so a changed skill is a reviewed change
  (OWASP ASI04).

## FINTRAC guidance sources

All read 2026-12-28. The `reference/` summaries carry the URL and the access date in their
frontmatter, and `reference/MANIFEST.json` pins each file by sha256 (version 1, pinned
2026-12-29). The summaries are not legal advice, and the PCMLTFA s.8 wording was not checked
against the statute (Justice Laws).

| Topic | Source | Used by |
| - | - | - |
| Large cash transaction report (LCTR) | [lctr-doie](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lctr-doie/lctr-doie-eng) | `AmlRules` cash duty, `reference/fintrac-lctr.md` |
| Large virtual currency transaction report (LVCTR) | [lvctr](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lvctr/lvctr-eng) | `AmlRules` VC duty, `reference/fintrac-lvctr.md` |
| Electronic funds transfer report (EFTR) | [eft-dt](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/eft-dt/eft-dt-eng) | `AmlRules` EFT duty, `reference/fintrac-eftr.md` |
| 24-hour rule | [24hour](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/24hour/1-eng) | fixed-window aggregation, `reference/fintrac-24-hour-rule.md` |
| Ministerial directives (Iran, DPRK, Russia) | [directives](https://fintrac-canafe.canada.ca/obligations/directives-eng), [2026-07-15 advisory](https://fintrac-canafe.canada.ca/notices-avis/avs/2026-07-15-eng) | `IRAN_DIRECTIVE`, `directive_high_risk` |
| Suspicious transaction reports (STR), tipping off | [str-dod](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/str-dod/str-dod-eng) | not modelled (judgement). `no-tipping-off.cedar` is stricter than s.8. |
| Travel rule | [travel-acheminement](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/travel-acheminement/1-eng) | reference only, not modelled |

What is modelled, simplified and left to people is in [fintrac-rules.md](fintrac-rules.md).
When FINTRAC changes a page: update the summary, re-run `lake build` if a rule changed, and
re-pin the manifest in the same commit.

## Upgrade notes

1. **MCP version on record.** Log the negotiated `mcp.protocol.version` per gateway connection
   (in the gateway span, or in the first audit record). Add a stdio test where the client uses
   `server/discover` and skips `initialize`.
2. **Keep tool lists per process.** If the service ever runs one shared HTTP gateway, give each
   principal its own endpoint (for example a path per agent) instead of filtering `tools/list`
   per connection, which SEP-2567 no longer allows. Set `cacheScope: "private"` on the gateway's
   list results now.
3. **Routing headers, if HTTP comes.** Check that `Mcp-Method` and `Mcp-Name` equal the body and
   answer `HeaderMismatchError` otherwise. Never map an account argument to `x-mcp-header`,
   because headers end up in proxy logs.
4. **Tasks extension for long delegations.** `delegate` runs a whole agent under
   `MCP_TOOL_TIMEOUT=1800000` (30 min). If it becomes an MCP tool, or for the A2A screening
   call, use `io.modelcontextprotocol/tasks` (`tasks/get` polling, `tasks/update`). Keep the capability
   token's expiry longer than the task, or re-mint it per poll.
5. **Server-minted handles.** K's workspace handles follow SEP-2567. Bind each handle to the
   case and the role, and have the gateway check it like an account.
6. **Trace context end to end.** Let the gateway read only `traceparent` and `tracestate` from
   request `_meta` (never `baggage`, which can carry data), pass them upstream, and drop every
   other result `_meta` key (core-gateway.md, open items).
7. **Gateway spans.** Call `init_tracing` in the gateway so the SDK's built-in
   `tools/call <tool>` spans are exported, then rename our spans as in the table above.
8. **`outputSchema`.** Declare one per tool in the contract pass, so clients can validate
   `structuredContent`.
9. **Deprecated features.** Do not add Roots, Sampling or Logging. Use MRTR
   (`input_required`) if analyst input ever moves into an MCP call.
10. **Txn-Token facts in Biscuit** (P): `txn`, `aud`, `iat`, `scope` (not `purp`), `tctx`,
    `rctx` and `req_wl`. The authority block then maps field by field to draft -11.
11. **RFC 8693 / RFC 10092 only at the A2A boundary** (O). Pin A2A 1.0 and `a2a-sdk` 1.4.1, and
    re-check v1.1 when it is tagged.
12. **Skills format** (L): validate against agentskills.io, text only, hash-pinned.

## Corrections to earlier research notes

- `purp` → `scope` in Transaction Tokens (above).
- Transaction Tokens: the datatracker shows "WG Consensus: Waiting for Write-Up", not working
  group last call ([research/component-upgrades.md §4](research/component-upgrades.md#4-identity-and-machine-to-machine-auth)).
- Agent Skills joined the Agentic AI Foundation with Anthropic's donation on 2026-10-22, not by
  2026-08-17 ([research/agents-meta-2026.md](research/agents-meta-2026.md#a2a-agent2agent)).
- OTel GenAI: the first standalone release is v0.1.0 (2026-11-21). In-process agent spans are
  `gen_ai.invoke_agent.internal`, remote ones are client spans, and `gen_ai.workflow.name` was
  replaced by `gen_ai.agent.name`.

## Sources (checked 2026-12-28)

- MCP: [2026-07-28 changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog.md),
  [MCP blog, 2026-07-28](https://blog.modelcontextprotocol.io/posts/2026-07-28/).
- RFC 10092: [rfc-editor.org/info/rfc10092](https://rfc-editor.org/info/rfc10092).
- Transaction Tokens: [datatracker](https://datatracker.ietf.org/doc/draft-ietf-oauth-transaction-tokens/),
  [draft -11](https://datatracker.ietf.org/doc/html/draft-ietf-oauth-transaction-tokens-11).
- OpenTelemetry: [semantic-conventions-genai](https://github.com/open-telemetry/semantic-conventions-genai)
  (`docs/gen-ai/execute-tool.md`, `invoke-agent.md`, `plan.md`, `docs/mcp/`, `docs/a2a/`,
  [releases](https://github.com/open-telemetry/semantic-conventions-genai/releases)).
- A2A: [a2a-protocol.org specification](https://a2a-protocol.org/latest/specification/),
  [a2aproject/A2A releases](https://github.com/a2aproject/A2A/releases).
- Agent Skills: [agentskills.io specification](https://agentskills.io/specification),
  [Anthropic, "Donating Agent Skills to the Agentic AI Foundation"](https://www.anthropic.com/news/donating-agent-skills-to-the-agentic-ai-foundation) (2026-10-22).
- OWASP: see [owasp-agentic.md](owasp-agentic.md#sources-checked-2026-12-28).
- FINTRAC: the pages in the table above.
