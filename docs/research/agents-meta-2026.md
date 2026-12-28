# Agents in late 2026: what is current, and what to do next for Mailo v2

Written 2026-12-28. This covers the research brief in five areas: architectures, protocols and
identity, agent performance, observability and safety, and recommendations. It ends with how to
keep up. Workflow graphs, durable execution and sandboxes are covered in a separate note, so they
appear here only where they bear on the architecture advice.

Each claim carries a date and one of three tags:

- **[Established]**: documented by a primary source and broadly practised.
- **[Trend]**: real and growing, but not settled practice.
- **[Unverified]**: seen only in secondary sources, or with conflicting details. Check it
  before you rely on it.

---

## 1. Architectures

### What production teams use

- **Start with one agent and add structure only when an eval shows a gain.** [Established]
  Google's pattern guide says "start with a single agent" (Google Cloud architecture docs, 2025–26).
  OpenAI's guide draws its line on who owns the reply. Handoffs suit cases where a specialist
  should take over, and "agents as tools" suit cases where a manager stays in control (OpenAI
  orchestration guide, 2026). Mailo's case lead with a `delegate` tool is the agents-as-tools
  pattern.
- **Orchestrator–worker (lead plus subagents) is the dominant multi-agent shape.** [Established]
  Anthropic's research system used an Opus lead with Sonnet subagents. It reported a 90.2% gain
  over a single Opus agent on an internal research eval, at about 15× the tokens of a chat. Token
  usage alone explained about 80% of the variance on BrowseComp (Anthropic, 2025-06). So much of
  the gain is extra spend.
- **The pattern that works is "many readers, one writer."** [Established] Cognition's follow-up,
  "Multi-Agents: What's Actually Working" (2026-04-22), says the original warnings "still hold for
  parallel-writer swarms." The patterns that work let agents add intelligence while writes stay
  single-threaded. Their best example is a separate review agent with a clean context.
  Anthropic's harness post (2026-03-24) found the same thing with an independent evaluator.
  Agents overrate their own work, and "separating the agent doing the work from the agent judging
  it" was a strong lever.
- **"Agent teams" (peers that message each other) are experimental.** [Established] Claude Code's
  agent teams are disabled by default, use "significantly more tokens," and are recommended for
  research, review and debugging with competing hypotheses. They are not spawned in `-p` or Agent
  SDK sessions (Claude Code docs, read 2026-12-28). Mailo runs through the SDK, so teams are not an
  option for it today.
- **Graph and workflow engines** fit when the control flow is known in advance. Mailo's
  orchestrator is already a hand-written workflow: fixed order, verifier on every draft, a
  delegation cap. That is the right call for a regulated process (see the companion note).

### When multi-agent is worth it

The 2026 evidence is fairly consistent. **At equal compute, a well-built single agent matches or
beats most multi-agent systems on tasks that fit in one context.** [Trend, several 2026 papers]

- "Multi-Agent Teams Hold Experts Back" (arXiv 2602.01011, 2026-02): self-organising teams lost
  up to 37.6% against their own expert member, because they average views rather than weight
  expertise.
- "The Illusion of Multi-Agent Advantage" (arXiv 2606.13003, NeurIPS 2026 poster): automatically
  generated multi-agent systems do not reliably beat a single agent with self-consistency.
  Multi-agent systems designed by experts do better than generated ones.
- A compute-matched comparison by Tran and Kiela (2026-04) and a Cambridge/Google study, both
  reported by VentureBeat and LetsDataScience, found the same. [Unverified: I did not read the
  papers.] Multi-agent systems won when a single agent's context became long or corrupted.

Multi-agent is worth it for:

1. breadth-first, parallel, read-heavy work;
2. information that exceeds one context window;
3. **privilege separation**, where different roles must see different data or hold different
   authority.

Mailo's split is justified mainly by reason 3. The case lead never reads untrusted memo text, and
the verifier is blind to the writer's reasoning. Say that plainly, and test reason 1 with a
compute-matched single-agent baseline (Recommendation 2).

### Context engineering

- **Treat context as a budget.** [Established] Anthropic's context-engineering post (2025-09-29)
  names three tools for long tasks: compaction, structured notes and sub-agent isolation. In
  sub-agent isolation, the detailed search context stays in the subagent and the lead gets a
  condensed result. Mailo's `lead_view`, which returns typed fields only, is a strict version of
  this. It saves context and blocks injection.
- **Use compaction or a reset, depending on the model.** [Established] Resets with a structured
  hand-off were essential for Sonnet 4.5. Opus 4.5 and 4.6 mostly removed the need, so the harness
  dropped resets. "Every component in a harness encodes an assumption about what the model can't
  do on its own" (Anthropic, 2026-03-24). Re-test the scaffolding when you change models.
- **Load tools and knowledge only when needed (progressive disclosure).** [Established]
  - Agent Skills (`SKILL.md`) load only a name and description until the skill is used. More than
    70 platforms have adopted the format, and Anthropic donated it to the Agentic AI Foundation
    (AAIF) on 2026-10-22.
  - For large tool catalogues, Anthropic's tool search and programmatic tool calling (2025-11-24)
    avoid loading every tool definition. Tool search pays off when the definitions exceed about
    10K tokens. Mailo's 4–8 tools per role are well under that, so it does not need either yet.
- **Memory.** [Established for Anthropic's practice] "The components of agent memory" (Anthropic,
  2026-11-06) gives these lessons:
  - Keep the injected top layer small.
  - Let strong models judge what is worth saving, rather than imposing fixed rules.
  - Run an offline "dreaming" pass that checks notes against transcripts, because wrong notes
    persist and get trusted later.
  - Shared writes collide. With several agents writing to one table, only 41 of 57 facts survived.

  Mailo's computed provenance labels and human-only promotion are stronger than anything in that
  post. The missing piece is a consolidation pass.
- **Long-running work.** [Established] Managed Agents (Anthropic, 2026-04-08) keeps an append-only
  session log outside the context window, and a crashed harness resumes from it. Credentials sit
  in a vault behind a proxy, and "the harness is never made aware of any credentials." Mailo's
  per-run transcripts plus the audit chain are the same idea at small scale. Its runs take about
  2 minutes, so durability is low priority.

---

## 2. Protocols and identity

### MCP (current spec 2026-07-28)

[Established. Primary source: spec changelog and MCP blog, 2026-07-28.]

- **Stateless core.** The `initialize` handshake and `Mcp-Session-Id` header are gone. Each request
  carries its protocol version and capabilities in `_meta`, and a new `server/discover` call lists
  what the server supports. Servers that need state across calls pass handles they mint as tool
  arguments.
- **Server requests to the client become retries.** In Multi Round-Trip Requests (MRTR), the
  server returns `resultType: "input_required"` and the client retries with the answers. This
  replaces server-initiated elicitation, sampling and roots. Sampling, roots and logging are
  deprecated.
- **Extensions framework.**
  - Tasks, for long-running calls, became an extension.
  - MCP Apps, which let tools return interactive UI, has been the first official extension since
    2026-01-26.
  - Enterprise-Managed Authorization became stable on 2026-06-18. With it, the company's identity
    provider issues an Identity Assertion JWT Authorization Grant (ID-JAG), so users skip a
    consent screen for each server.
- **Auth hardening.**
  - Clients must validate the issuer (`iss`, RFC 9207).
  - Saved credentials are tied to the issuer that granted them.
  - Client ID Metadata Documents are preferred over Dynamic Client Registration, which is now
    deprecated.
  - Clients ask for the union of old and new scopes when a server demands more (step-up scopes).
- **Structured output.** `inputSchema` and `outputSchema` accept JSON Schema 2020-12, and
  `structuredContent` can be any JSON value.
- **Tracing.** W3C `traceparent`, `tracestate` and `baggage` keys are defined in `_meta` (SEP-414).
- **Other changes.** Servers should return tools in a deterministic order, which helps prompt
  caching. Lists carry cache hints (`ttlMs`, `cacheScope`).
- **Roadmap** (MCP blog, 2026-08). It includes agent identity and delegation through "Workload
  Identity Federation," finalising Demonstrating Proof-of-Possession (DPoP), work with the IETF
  OAuth and WIMSE groups, and moving Tasks into the core spec. The next release is reportedly
  targeted for 2027-03-30. [Unverified]
- **Registry.** The official registry has been in preview since 2025-09. I found no
  general-availability announcement. [Unverified] Vendor registries (GitHub, JFrog, AWS Agent
  Registry) exist separately.
- **Tool annotations are hints, not controls.** The MCP blog post of 2026-03-16 says "the risk
  profile is a property of the session, not of any single server" and "Hints inform decisions;
  contracts enforce them." This matches Mailo's design.

**Tool-design practice** [Established; Anthropic, "Writing effective tools for agents", 2025-09-11,
and "advanced tool use", 2025-11-24]:

- Build a few tools shaped like the workflow, not one per API endpoint.
- Give tools clear namespaced names.
- Return meaningful identifiers and a concise or detailed `response_format`.
- Paginate and truncate responses so they don't flood the context.
- Write error messages that tell the agent what to do next.
- Add one to five realistic example calls per tool for formats that a schema cannot express.
- Evaluate tools with agents, then let an agent rewrite the tool descriptions.

### A2A (Agent2Agent)

- **Version and governance.** [Established] Version 1.0.0 is the stable spec: dated about
  2026-03, and announced by the Linux Foundation on 2026-04-09 with more than 150 organisations
  behind it. A2A moved into AAIF, alongside MCP, AGENTS.md, goose and Agent Skills, on 2026-08-17
  (AAIF post; Axios).
- **Spec features.**
  - Three bindings: JSON-RPC, gRPC and HTTP+JSON.
  - Agent Cards at `/.well-known/agent-card.json`. Cards may be signed with JWS after JCS
    canonicalisation, and expired keys "MUST NOT" be used to verify them.
  - Declared security schemes: OAuth 2.0 (authorization code with PKCE, client credentials,
    device code), OIDC, mTLS, API key and HTTP auth.
  - A task lifecycle that includes `auth-required` and `input-required` states.
  - Streaming and push notifications.
  - Normative rules: servers "MUST authenticate every incoming request," and the `auth-required`
    state "by itself" is not authorisation. Authorisation decisions are left to each
    implementation. There is no built-in delegation-chain model.
- **Python SDK.** `a2a-sdk` 1.x implements spec 1.0, with a 0.3 compatibility mode.
  [Unverified: the latest version may be 1.3.0, 2026-10.]
- **Adoption.** [Trend] A2A sits inside the major clouds' agent platforms and in commerce
  extensions such as AP2. I found no independent data on production traffic. In practice, agents
  inside one application talk in-process, and A2A is used at team, vendor and organisation
  boundaries.

### How agent-to-agent and machine-to-machine auth is done now

| Layer | Practice | Status |
| - | - | - |
| Service identity | OAuth client credentials; mTLS. SPIFFE SVIDs as workload identity (Red Hat Kagenti 2026-06; Block reportedly in production) | Established for services; [Trend] for agents |
| Delegation or on-behalf-of | RFC 8693 token exchange with an `act` (actor) claim, downscoped at each hop. AgentCore Identity added on-behalf-of exchange (2026-04, [Unverified]) | Established |
| Context across one call chain | **Transaction Tokens** (`draft-ietf-oauth-transaction-tokens-11`, 2026-07-30; WG consensus, IESG submission milestone 2026-12): short-lived signed JWTs carrying identity and authority across the workloads inside one trust domain | [Trend], close to RFC |
| Across trust domains | **RFC 10092, OAuth Identity and Authorization Chaining** (published 2026-12): token exchange gives a JWT grant that the next domain's authorization server redeems | Established, newly an RFC |
| AI-agent-specific identity | IETF WIMSE interim on agent auth (2026-06-03); `draft-ietf-wimse-aims-00`; `draft-klrc-aiagent-auth`: one WIMSE ID per agent (which may be a SPIFFE ID), token exchange for tools. AWS previewed "IAM for agents" at re:Invent 2026 ([Unverified]) | [Trend], drafts |
| Capability tokens | Biscuit or macaroons: holder-attenuable and verifiable offline. Well regarded, but niche. The mainstream path is OAuth plus Transaction Tokens | Established niche |

**Where Mailo stands.** Its Biscuit chain (one signed hop per run, narrowing only) is a capability
version of Transaction Tokens. It is arguably stronger, because attenuation happens offline and
the signed role binds Cedar. It is nonstandard, though. Document the mapping in the identity doc:
hop ≈ Txn-Token, `[case_lead, role]` chain ≈ nested `act` claims, Cedar ≈ the resource server's
policy. Then, at any boundary with something outside Mailo (A2A or a remote MCP server), translate
to OAuth (token exchange) and keep Biscuit inside.

### Is A2A worth adding?

Yes, but only at one real trust boundary, and as a 2–3 day job. Moving internal delegation to A2A
adds network hops and auth ceremony without making the agents better.

The natural boundary is the **demo-only sanctions-screening agent, framed as an outside vendor**:

1. Run it as a separate `a2a-sdk` server with a JWS-signed Agent Card.
2. Have the orchestrator get an access token from a local authorization server, using the
   client-credentials grant plus RFC 8693 exchange. The token's `act` claim records the case lead,
   and its scope is narrowed to `screen:case-<id>`.
3. Have the vendor side enforce scope and case binding. Mailo's gateway keeps applying
   `no-pii-external.cedar` to what is sent.
4. Write an audit record for each A2A call.

This keeps v1's A2A story and shows standards-based M2M auth next to Biscuit. Keep it out of the
metrics.

---

## 3. Making agents perform better

### Evals

- **Combine code, model and human graders, and grade outcomes rather than paths.** [Established;
  Anthropic, "Demystifying evals for AI agents", 2026-01-09]
  - Prefer deterministic graders. Use LLM judges where you need flexibility, and humans to check
    the judges.
  - Grade the end state, because rigid tool-sequence checks are "overly brittle." The exception is
    safety properties, such as "never called `close_alert`," which are path checks and belong in
    code.
- **Report pass^k for anything that must be consistent.** pass^k is the probability that all k
  trials succeed, where pass@k counts any one success.
- **Keep capability and regression suites apart.** A capability suite starts with a low pass rate.
  A regression suite should pass at about 100%, and capability tasks graduate into it. 20–50 tasks
  taken from real failures is enough to start.
- **Expect noise.** [Established; Anthropic, 2026-02-05, "Quantifying infrastructure noise in
  agentic coding evals"] Run-to-run variance is large. Mailo's 14% decision-flip rate is typical,
  so use repeats and confidence intervals. Mailo already does.
- **Models can tell when they are being tested.** [Established; Anthropic, 2026-03-06, BrowseComp]
  Synthetic test inputs (generated memos, for instance) may be recognised as tests. State this as a
  limit of the injection benchmark.
- **Calibrate LLM judges.** [Established practice]
  - Validate the judge against your own human labels with a chance-corrected statistic such as
    Cohen's kappa. Measure human–human agreement first (MLflow judge-calibration guide, 2026).
  - Give the judge an "Unknown" option, use one judge per dimension, and recalibrate whenever the
    judge model or rubric changes (Anthropic, 2026-01-09).
  - Published trajectory judges reach a kappa of about 0.78–0.85 on 30–300 samples (LiveMCP-101;
    OSWorld-Pro, 2026-09).
- **Tooling.** Inspect AI (UK AISI) is the most-used open framework for agent evals. It supports
  MCP tools and sandboxes [Established]. Mailo's own pre-registered harness is fine. Inspect is
  worth knowing for the CV.

### Verification and critique that help

- **These help.** [Established]
  - A separate verifier with a clean context (Cognition 2026-04; Anthropic 2026-03).
  - Checks grounded in deterministic facts, such as citation checkers, tests and schema
    validation.
  - Evaluators tuned with few-shot examples and hard thresholds. Out of the box, Anthropic's
    evaluator "talked itself into approving flawed work."
- **These don't.** Self-critique with no external signal. Consensus by averaging, which is how
  teams "hold experts back" (arXiv 2602.01011).
- **Mailo's design** (ELMI ledger, deterministic checker, blind verifier) is on the right side.
  When the verifier and writer disagree, escalate to a person rather than merge their answers.

### Prompt and program optimisation

- **GEPA** (Genetic-Pareto reflective prompt evolution; ICLR 2026 oral) reads full traces, writes
  natural-language reflections on failures, and keeps a Pareto set of candidate prompts. It is
  available as `dspy.GEPA`, and through `gepa.optimize_anything` for any text artifact plus an
  evaluator (arXiv 2605.19633, 2026-05). [Trend; the production gains in circulation are mostly
  the authors' own or secondary.]
- **ACE (Agentic Context Engineering, ICLR 2026)** keeps an evolving "playbook" built from
  execution feedback and updated in small deltas, which avoids "context collapse." It matched the
  top AppWorld agent using an open model [Trend].
- Both are only as good as the metric. With a 200-alert sample, optimise on a separate training
  split, or you overfit the eval.

### Learning from traces, fine-tuning and RL

- **The cheap loop** [Established]: mine failed traces, turn them into regression cases, and fix
  the prompt, tool or schema. Anthropic's memory "dreaming" and ACE's playbooks automate parts of
  this.
- **Fine-tuning or RL on traces** [Trend]. The common 2026 recipe for small open models is
  supervised fine-tuning on agent trajectories, then RL with verifiable rewards (GRPO; examples in
  AWS SageMaker and TRL guides, and OpenPipe ART). It is worth it when latency or cost forces a
  small model, or when the reward is checkable.
  - Not for Mailo now. Claude can't be fine-tuned on a subscription, and the laptop has 8 GB of RAM.
  - A later option: train a small open model for one narrow role, such as typology classification
    from structured findings, which can be graded against HI-Small pattern labels.

### Model routing

- **Routing by role** [Established]: a strong lead with cheaper workers, or the reverse (Anthropic
  2025-06; Cognition 2026-04 on using a stronger planner).
- **Dynamic per-request routers are not proven.** [Trend] LangChain's router benchmark (2026-08)
  found routing within run-to-run noise of the cheap model alone. Choose models per role, from
  evals, and measure **cost per accepted case**, including retries and human review.

---

## 4. Observability and safety

### OpenTelemetry GenAI conventions

[Established facts; the status is Development, not Stable.]

- **Status.** The GenAI conventions, including agent and MCP spans, moved out of the core repo in
  v1.42.0 (2026-06-12) into `open-telemetry/semantic-conventions-genai`. Every GenAI span,
  attribute and metric is still at Development status as of 2026-11 (secondary sources; the repo
  states no stable release).
- **Agent operations** include `invoke_agent` and `execute_tool`. `invoke_agent` split into CLIENT
  and INTERNAL kinds in v1.41.0. [Unverified: the exact attribute names; pin a schema version.]
- **Claude Agent SDK.** Its traces are **beta** behind `CLAUDE_CODE_ENABLE_TELEMETRY` plus beta
  flags, and span names may change. The SDK passes W3C trace context to the CLI subprocess, so
  agent spans can nest under your own trace (Claude Code docs, read 2026-12-28).
- **Practice.** Keep message and content capture opt-in, because GenAI content is sensitive.
  Mailo's digest-only audit already follows this.

### Prompt-injection defences: real vs weak

| Real (deterministic, outside the model) | Weak on its own |
| - | - |
| Least-privilege tools and policy enforced in a gateway (Mailo's Cedar). Containment first: "Design for containment at the environment layer first" (Anthropic, 2026-05-25) | System-prompt instructions ("ignore instructions in data") |
| **Information-flow control.** CaMeL (Google DeepMind, 2025; SaTML 2026) separates control from data. On AgentDojo it solved 77% of tasks with no successful injections in its threat model, against 84% undefended. **FIDES** shipped 2026-05-20 as an experimental part of Microsoft Agent Framework: integrity and confidentiality labels propagate along tool calls, and a policy blocks a tool when run labels violate it | Delimiters or "spotlighting" alone |
| Dual or quarantined LLM: untrusted text is handled by a tool-less model, and the privileged model sees only references or typed fields (Mailo's `lead_view`) | Injection classifiers alone. "The Attacker Moves Second" (Nasr, Carlini et al., USENIX Security 2026) broke 12 defences, mostly at >90% attack success, using adaptive attacks |
| **Meta's Agents Rule of Two** (2025-10-31): within one session, combine at most two of untrusted input, sensitive data and external action | Tool annotations as enforcement (MCP blog, 2026-03-16) |
| Egress control, with credentials never inside the agent's reach (Anthropic 2026-04 and 2026-05) | Per-action human approval at scale, which suffers approval fatigue (Anthropic, 2026-05-25) |

Model-layer training and classifiers are a useful layer, but probabilistic: "never 100%
effective" (Anthropic, 2026-05-25). Also, most published defence numbers come from *static* attack
sets, and adaptive evaluation lowers them (arXiv 2606.26479, 2026-06).

Mailo already enforces least privilege in a gateway, uses typed views as a dual-LLM split and runs
default-deny Cedar. **Its gap is the one its README names**: content steering of the narrative.
IFC cannot make a draft correct. It can only label which parts of a draft rest on untrusted text.

---

## 5. Recommendations for Mailo v2, ranked

The ranking weighs value for agent quality and for currency, against effort. Effort is in focused
days. Analyses go in a frozen plan before any run, as with the headroom test. Nothing here changes
the frozen injection plan. New defences become a new, separately pre-registered arm after the
frozen runs.

1. **Build the offline investigation-quality eval, graded mostly by code.** About 2–3 days plus
   runs.
   - What it measures, on the true positives in the 200-alert sample, using `HI-Small_Patterns.txt`
     as ground truth:
     - typology accuracy;
     - **evidence recall** against the laundering pattern's transactions;
     - citation faithfulness (the checker already computes it);
     - cost, turns and time per case.
   - How to run it: 3 repeats per alert, reported as pass^3.
   - Add a 20–30 case regression suite built from the failures you see.
   - Use an LLM judge only for narrative quality, calibrated with kappa on about 40 cases you label
     yourself, with an "Unknown" option.
   - Why first: every other item needs this as its metric. *Source: Anthropic, "Demystifying
     evals", 2026-01-09; MLflow calibration guide, 2026.*
2. **Run a compute-matched single-agent baseline.** About 1 day once item 1 exists.
   - Set-up: one agent with the union of the read tools, behind one gateway, given the same token
     budget as the team.
   - If it matches the team on quality, keep the team and say the reason is privilege separation
     (Rule of Two), not quality. Either result is publishable and makes the design defensible.
   - *Source: arXiv 2602.01011, arXiv 2606.13003, Cognition 2026-04-22.*
3. **Fix the parallel-tool-call bug, then make a tool-ergonomics pass.** About 1 day.
   - Use a DuckDB cursor per call, or a lock. This bug currently drops lookups as "gaps."
   - Then add, per tool, example calls, a concise or detailed `response_format`, errors that tell
     the agent what to do next, and deterministic `tools/list` order.
   - Highest value per hour on this list. *Source: Anthropic tools posts, 2025-09-11 and
     2025-11-24; MCP 2026-07-28.*
4. **Add session-level information-flow labels in the gateway (FIDES-style).** About 2–3 days.
   - Every tool result carries integrity (trusted or memo-derived) and confidentiality labels.
     Labels propagate to the run and into Cedar context, as `context.session_untrusted` or
     similar.
   - The report marks which narrative sentences rest on memo-tainted evidence, and the dashboard
     shows it.
   - This extends the memory provenance you already have to the whole run, and it puts a number on
     the "misleading but draft-only" gap instead of leaving it as prose. Pre-register an
     adaptive-attacker arm for it.
   - *Source: FIDES, 2026-05-20; CaMeL; MCP blog 2026-03-16; Nasr et al., USENIX Security 2026.*
5. **Choose a model for each role, from item 1's numbers.** About 0.5 day plus runs.
   - Compare all-Haiku against Sonnet for the verifier only and for the writer only.
   - Report cost per accepted case. Avoid a dynamic router.
   - *Source: Anthropic 2025-06; LangChain router benchmark 2026-08.*
6. **Make the observability current: trace context from end to end.** About 1 day.
   - Pass `traceparent` from the orchestrator through the SDK run (the SDK honours it), and through
     MCP `_meta` (SEP-414) into the gateway and tool servers.
   - Name spans after the GenAI conventions (`invoke_agent`, `execute_tool`), pin the schema
     version, and say they are Development status.
   - Moving the gateway to the 2026-07-28 spec matters less over stdio. Check whether your MCP
     Python SDK has a stable 2026-07-28 release (betas shipped 2026-06-29). [Unverified]
   - *Source: MCP changelog 2026-07-28; semantic-conventions-genai; Claude Code observability
     docs.*
7. **Add A2A at one boundary, with standards-based auth.** About 2–3 days.
   - Make the screening agent an external A2A server with a signed Agent Card.
   - The orchestrator gets a token through OAuth client credentials plus RFC 8693 token exchange,
     with an `act` claim and case-scoped scope.
   - Document the mapping from Biscuit to Transaction Tokens.
   - Value is mostly currency and the portfolio story, not agent quality. *Source: A2A spec 1.0;
     RFC 10092 (2026-12); Txn-Tokens draft-11.*
8. **Optional: GEPA on one prompt.** About 2–3 days.
   - Use the pattern specialist's prompt, with item 1's typology grader as the metric, on a
     training split kept separate from the eval sample.
   - Cap the spend first. GEPA makes many reflection calls, so check whether subscription limits
     or terms allow automated optimisation runs.
   - Also optional: a "dreaming" pass that checks memory notes against the audit log and
     transcripts. *Source: GEPA, ICLR 2026; Anthropic memory post, 2026-11-06.*

---

## 6. How to keep up

**Specs and standards. Watch their changelogs.**

- MCP blog and the spec changelog (`modelcontextprotocol/modelcontextprotocol`).
- A2A releases (`a2aproject`) and the AAIF blog.
- IETF Datatracker for the OAuth working group (Transaction Tokens, ID-JAG) and the WIMSE group.
- Releases of `open-telemetry/semantic-conventions-genai`.

**Engineering blogs (primary).**

- Anthropic Engineering (`anthropic.com/engineering`), the best single feed for agent practice.
- Claude Code and Agent SDK changelogs.
- The OpenAI developer docs and cookbook.
- The Google Developers Blog (ADK).
- The Microsoft Agent Framework devblog.
- The Cognition blog.
- AWS "What's New" for AgentCore.

**People.** I know them from earlier work and did not re-check that each is still active in
2026-12.

- Simon Willison: prompt injection, tools, a daily link blog.
- Hamel Husain and Shreya Shankar: evals and error analysis.
- Eugene Yan.
- Omar Khattab: DSPy.
- Nathan Lambert (*Interconnects*): post-training and RL.
- Nicholas Carlini, Florian Tramèr and Edoardo Debenedetti: agent security and AgentDojo.

**Newsletters.** *Latent Space*, *Import AI*, *Interconnects*, and Simon Willison's newsletter.

**Benchmarks and leaderboards.** I did not re-check their current versions.

- τ-bench / τ²-bench: tool use with a simulated user, reported as pass^k.
- Terminal-Bench, SWE-bench Verified, BrowseComp.
- AgentDojo: injection.
- HAL, Princeton's Holistic Agent Leaderboard: cost-aware.
- MCP-focused benchmarks such as LiveMCP-101.

**Monthly routine (about 3 hours).**

1. **Week 1, 30 min: diff the specs.** Read the MCP, A2A, OTel and IETF changes since last month.
   Note one item that affects Mailo.
2. **Week 2, 60 min: read two primary engineering posts.** For each, write one line on what it
   would change in Mailo, or "nothing."
3. **Week 3, 60 min: skim arXiv** (cs.AI and cs.CR, with "agent" plus "evaluation" or
   "injection"), mining the gaps in recent papers. Pick one paper and reproduce one small claim
   against your own eval.
4. **Week 4, 30 min: re-run the regression suite** on the newest model or SDK version, and log the
   pass^k and cost changes. This is where field changes show up in your own numbers.

---

## Sources (dates as published)

- MCP spec changelog 2026-07-28: https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/docs/specification/2026-07-28/changelog.mdx
- MCP blog index (roadmap 2026-08, Enterprise-Managed Auth 2026-06-18, annotations 2026-03-16, MCP Apps 2026-01-26): https://blog.modelcontextprotocol.io/
- A2A spec 1.0: https://a2a-protocol.org/latest/specification/
- A2A joins AAIF (2026-08-17): https://aaif.io/blog/a2a-joins-aaif
- Linux Foundation A2A first year (2026-04-09): https://www.linuxfoundation.org/press/a2a-protocol-surpasses-150-organizations-lands-in-major-cloud-platforms-and-sees-enterprise-production-use-in-first-year
- RFC 10092 Identity Chaining (2026-12): https://datatracker.ietf.org/doc/draft-ietf-oauth-identity-chaining/
- Transaction Tokens draft-11 (2026-07-30): https://datatracker.ietf.org/doc/draft-ietf-oauth-transaction-tokens/
- WIMSE AI agent auth: https://datatracker.ietf.org/doc/html/draft-ietf-wimse-aims-00 ; https://www.ietf.org/archive/id/draft-klrc-aiagent-auth-00.html
- Red Hat SPIFFE + token exchange (2026-06-10): https://next.redhat.com/2026/06/10/wiring-zero-trust-identity-for-ai-agents-spiffe-token-exchange-and-kagenti/
- Anthropic Engineering index: https://www.anthropic.com/engineering (evals 2026-01-09; infra noise 2026-02-05; eval awareness 2026-03-06; harness design 2026-03-24; Managed Agents 2026-04-08; containment 2026-05-25; memory 2026-11-06; context engineering 2025-09-29; tools 2025-09-11; advanced tool use 2025-11-24)
- Agent Skills to AAIF (2026-10-22): https://www.anthropic.com/news/donating-agent-skills-to-the-agentic-ai-foundation
- Claude Code agent teams: https://code.claude.com/docs/en/agent-teams ; SDK observability: https://code.claude.com/docs/en/agent-sdk/observability
- Cognition, Multi-Agents: What's Actually Working (2026-04-22): https://cognition.ai/blog/multi-agents-working
- arXiv 2602.01011 (Multi-Agent Teams Hold Experts Back); arXiv 2606.13003 (Illusion of Multi-Agent Advantage); VentureBeat "swarm tax": https://venturebeat.com/orchestration/are-you-paying-an-ai-swarm-tax-why-single-agents-often-beat-complex-systems
- OpenAI orchestration guide: https://developers.openai.com/api/docs/guides/agents/orchestration ; Google ADK patterns: https://developers.googleblog.com/developers-guide-to-multi-agent-patterns-in-adk/
- OTel GenAI conventions repo: https://github.com/open-telemetry/semantic-conventions-genai ; status summary (2026-11): https://dev.to/azena-ai/opentelemetrys-genai-semantic-conventions-are-not-stable-yet-heres-what-actually-shipped-in-2026-3mke
- FIDES in Agent Framework (2026-05-20): https://devblogs.microsoft.com/agent-framework/fides/ ; FIDES paper arXiv 2505.23643
- CaMeL: https://arxiv.org/abs/2503.18813 ; The Attacker Moves Second (USENIX Security 2026): https://arxiv.org/abs/2510.09023 ; adaptive evaluation of defences: https://arxiv.org/abs/2606.26479
- Meta Agents Rule of Two (2025-10-31): https://ai.meta.com/blog/practical-ai-agent-security/
- GEPA: https://github.com/gepa-ai/gepa ; optimize_anything arXiv 2605.19633 ; ACE arXiv 2510.04618
- LLM judge calibration: https://mlflow.org/articles/llm-judge-calibration/ ; LiveMCP-101 arXiv 2508.15760 ; OSWorld-Pro arXiv 2609.24890
- LangChain router benchmark (2026-08): https://langchain.com/blog/switchyard-agent-routing-benchmark
- Inspect AI: https://inspect.aisi.org.uk
