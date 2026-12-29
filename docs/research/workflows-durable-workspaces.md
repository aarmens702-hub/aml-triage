# Workflows, durable execution and workspaces: research brief (2026-12-28)

Scope: the execution and environment layer of agents (workflow graphs, durable execution, agent
workspaces and sandboxes), a broad scan for other things that matter in late 2026, and a target
architecture for Mailo v2. Agent architectures, protocols, evals, prompt optimisation, injection
defences, memory and Lean-verified policies are covered in separate briefs.

**How to read the evidence tags.** **[V]** = read today in the primary source (official docs or
engineering blog). **[P]** = primary source, but seen only through search results. **[S]** =
secondary or vendor-comparison source, or a detail I could not confirm. Version numbers change
fast, so check `pip index versions <pkg>` before you pin anything.

## TL;DR

- **Established practice (2025–26):** a deterministic workflow skeleton with agentic steps
  inside it, durable state outside the model, and typed handoffs between steps. "Fully agentic"
  orchestration is now the exception in regulated flows. The orchestrator already has this
  skeleton, but only implicitly.
- **For an 8 GB laptop, local, Python:** LangGraph `StateGraph` + `SqliteSaver` gives graph,
  checkpoints, human-approval interrupts and time travel in one library, with no server. DBOS
  (a library, SQLite by default) is the lighter alternative if you keep the plain-Python
  orchestrator. Temporal is the industry reference, but it is heavier than this project needs, and
  its Claude Agent SDK plugin is still pre-release.
- **Durability pays off at waits, not crashes.** An investigation takes about 2 minutes and costs
  about $0.03, so a crash can simply re-run it. Durability earns its place at the **human review
  wait** (hours to days), in a **queue of alerts**, and in **replay/time travel** for the
  dashboard and the injection analysis.
- **The workspace is the case directory you already have.** Formalise it: one writer per path,
  a typed handoff written by the orchestrator, large results offloaded as handles, and git
  commits at node boundaries. Agents still get **no built-in file tools**. Any file access goes
  through the gateway and Cedar.
- **Biggest outside change:** MCP spec **2026-07-28** made the core stateless and moved Tasks
  into an extension. The gateway is an MCP proxy, so this is the one external change you
  cannot ignore.

---

## 1. Workflow graphs

### What a graph buys you

A graph makes control flow and state into data. Nodes are steps, edges are transitions
(conditional edges route on state), and a typed state object moves between them. Because the
state is checkpointed at node boundaries, you get four things: **resume** (after a crash or a
human wait), **interrupts** (pause for approval), **time travel** (re-run from any past
checkpoint, optionally with edited state) and **inspectable traces** (each checkpoint is a
snapshot you can show in a UI).

Anthropic's "Building effective agents" (Dec 2024) split the field into *workflows*
(predefined code paths) and *agents* (the model directs its own process). That split is now
the norm. Use workflows wherever the steps are known, and agents only inside steps that need
open-ended exploration.

**When a graph beats free-form orchestration:** the steps are mandated (an AML investigation
has evidence gathering, drafting, independent verification and human review, and the verifier
must not be skippable); there are approval gates; you need an audit of *which step ran when and
why*; and you need to resume or replay. **When free-form wins:** exploration with an unknown
number of steps (the analyst following money through a hub). Keep that inside one node with a
turn and budget cap.

### The landscape (verified status, Dec 2026)

| Framework | Status | Graph / workflow model | Durability and HITL | Fit for you |
| - | - | - | - | - |
| **LangGraph** (Python) | 1.x. 1.0 shipped Oct 2025, 1.1.0 on 2026-03-10, 1.2.24 reported on 2026-11-20 [P/S] | `StateGraph` (typed state, conditional edges, subgraphs) and the Functional API (`@entrypoint` / `@task`) | Checkpointers (`InMemorySaver`, `SqliteSaver`, `PostgresSaver`) keyed by `thread_id`. `interrupt()` / `Command(resume=...)`. Time travel. Durability modes `"sync"`, `"async"` (reported default) and `"exit"` [V/P]. 1.2 adds per-call approvals and node timeouts [P] | **Best fit.** Usable standalone, with no LangChain model wrappers. Nodes can call your `sdk_runner` directly |
| **Pydantic AI + pydantic-graph** | v2 betas from 2026-05-20. `GraphBuilder` beta is the "next version" of graphs [P] | Typed graph builder | Delegates durability to Temporal, DBOS, Prefect or Restate (and more via "Harness") [P] | Good typed design, but in flux (v2 beta). Wait |
| **LlamaIndex Workflows** | Moved into `run-llama/llama-agents`. Ephemeral by default [P] | Event-driven steps | Durability via `llama-agents-dbos` [P] | Fine, but less common for this shape |
| **OpenAI Agents SDK** | Sandbox agents (`SandboxAgent`, `Manifest`) announced 2026-04-15 [P] | Agent loop + handoffs, no graph | Temporal integration GA on 2026-03-23 [P]. Restate and DBOS integrations exist | Wrong vendor for your Claude subscription runs |
| **Google ADK 2.0** | Graph workflows. Python GA reported May 2026, Java 2.0 on 2026-12-16 [P/S] | Nodes/edges, `request_input` for HITL, resume from session history [S] | Resume across processes [P] | Gemini-first. Worth knowing as the sign that graphs won |
| **Microsoft Agent Framework** | 1.0 GA on 2026-04-03 (merges AutoGen and Semantic Kernel) [P] | Graph workflows | Checkpoints, HITL, pause/resume [P] | Azure-leaning. Skip |
| **Mastra; Cloudflare Agents (Project Think, 2026-04-15 [P])** | TypeScript (Mastra not verified this round) | Workflows; Durable Objects | Suspend/resume; fibers, durable FS, HITL [P] | TS / hosted. Skip |

Practitioner consensus [S, several vendor comparisons]: LangGraph, Mastra and ADK express
*control flow*. Temporal, Restate, DBOS and Inngest provide *durable execution*. Teams often run
one of each. One reported study found LangGraph failing inside Temporal's workflow sandbox,
which is one more reason not to stack two engines on a laptop.

### LangGraph details that matter for you [V unless marked]

- **A resume re-runs the interrupted node from its start.** The interrupts doc says "the
  runtime restarts the entire node from the beginning", and "side effects called before
  interrupt should (ideally) be idempotent". Put `interrupt()` in its own node with nothing
  before it.
- With several interrupts in one node, resume values are matched **by index**. Use one
  interrupt per node.
- Checkpoints exist only at **super-step boundaries**. Time travel re-triggers interrupts [P].
- `InMemorySaver` loses state on restart, so use `SqliteSaver` (package
  `langgraph-checkpoint-sqlite`). Checkpoints accumulate, so prune them.
- **Subgraphs get their own checkpoint namespace.** Keep the investigation as one flat graph.
- Durability `"async"` can lose the newest checkpoint in a hard crash [S]. Use `"sync"`: at your
  step rate the overhead is irrelevant.

### An AML investigation as a graph

The current `orchestrator.py` is already this graph in imperative form. Making it explicit
looks like this:

```
open_case ─► triage ─► investigate ─► draft ─► check ─► verify ─┐
                         (lead + bounded     ▲                    │ issues and revisions < 1
                          delegations)       └────── revise ◄─────┤
                                                                  ▼
                                    failsafe ─► recommend ─► human_review ─► finalize
                                                             (interrupt)
```

| Node | Kind | Reads (state projection) | Writes to state | Retry |
| - | - | - | - | - |
| `open_case` | deterministic | alert id | `case_id`, accounts ref, cutoff | 3× |
| `triage` | deterministic tool call (via gateway) | case | `triage: {percentile, …}` | 3× |
| `investigate` | agentic: lead + `delegate` (cap 6) | `lead_view(state)` only | `analyst_out`, `specialist_out` (typed) | 1× (re-run whole) |
| `draft` / `revise` | agent (writer) | typed outputs + issue list | `draft_ref` (path + sha256) | 2× on schema failure |
| `check` | deterministic checker | `draft_ref`, evidence | `check: {ok, issues}` | none (pure) |
| `verify` | agent (verifier) | `verified_entries` only | `verifier: {typology, issues}` | 2× |
| `failsafe` | deterministic | everything typed | `recommendation`, `source` | none |
| `human_review` | **interrupt** | report ref | `review: {decision, approver, sig}` | n/a |
| `finalize` | deterministic | all | report.json, memory seal, audit head anchor | 3× |

**State schema rules.** Keep these to preserve the existing security properties:

1. **State holds only typed fields and references.** Narratives, memo text and issue prose live
   in files, and state holds `{path, sha256}`. Each node gets a **projection** function
   (today's `lead_view` and `verified_entries` become `node_input(state, role)`), so the
   "lead never sees free text" invariant moves from a convention into the graph's wiring.
2. **No tokens in state, ever.** Checkpoints are persisted, and Temporal's Claude docs warn that
   anything in `options.env` ends up in Event History [V]. Keep minting fresh hops per node
   attempt, and pass them by 0600 file as you do now.
3. `revisions: int` and `delegations_used: int` live in state, so the caps survive a resume.

**Two options for the lead.** (a) *Behaviour-preserving*: keep the agentic lead with
`delegate` inside one `investigate` node, and on a crash re-run the node (about 2 min). (b)
*Plan node*: the lead outputs a typed plan (a list of `{role, task}`), and the graph runs each
specialist as its own node. Option (b) gives finer durability and cleaner traces, but it changes
the system's behaviour. **Do (a) first.** The injection benchmark is pre-registered against the
current orchestrator, so tag that commit as the system under test before you refactor anything.

---

## 2. Durable execution

### Concepts

- **Journal and replay.** The engine records each step's result. On recovery it re-runs the
  workflow function and returns recorded results instead of re-executing completed steps.
  That is why workflow code must be deterministic and all I/O must sit in steps (activities).
- **Steps run at least once.** "Exactly-once side effects" really means *at-least-once
  execution + an idempotency key + dedupe at the sink*, or a transactional write in the same
  database as the journal (DBOS transactions commit exactly once [V]).
- **Long waits** (human approval) use durable signals or promises (`DBOS.recv` with
  `timeout_seconds` [V]; Restate durable promises [P]; LangGraph `interrupt`; Temporal signals).
  A timeout should resolve to a safe default. Microsoft's durable HITL auto-rejects on timeout
  [P], and your safe default is `escalate_for_review`.

### Options

| Engine | What you run | Python | Agent integrations | Laptop fit |
| - | - | - | - | - |
| **LangGraph checkpointer** | Nothing (SQLite file) | yes | native | **Yes**: node-level durability only |
| **DBOS Transact** | Nothing (library). SQLite is the default system DB, Postgres is advised for production [P] | yes | Pydantic AI, OpenAI Agents, LlamaIndex [P] | **Yes**: step-level, very light |
| **Restate** | One self-contained server binary [P] | yes (≥3.12 for the OpenAI quickstart) | Pydantic AI, OpenAI Agents (2026-01-15) [P] | Yes |
| **Temporal** | Server (`temporal server start-dev`, single binary) + worker | yes | OpenAI Agents (GA 2026-03-23), **Claude Agent SDK plugin, pre-release, docs updated 2026-12-08** [V] | Possible, heavier |
| **Inngest** | Self-hostable server. AgentKit is TS-only [P] | SDK only | TS | Meh |
| **Vercel Workflow** | Vercel. TS GA Apr 2026, Python beta as of 2026-10-26 [P] | beta | AI SDK `DurableAgent` (TS) | No (hosted) |
| **Cloudflare Agents** | Cloudflare (Durable Objects) | no | own SDK | No |
| **AWS** | Lambda durable functions (GA Dec 2025, Python 3.13/3.14, executions up to 24 h [P]), Step Functions, AgentCore Runtime (8 h microVM sessions; **compute, not a durable state store** per Temporal's docs [P]) | yes | Pydantic AI (2026-09-10) [P] | No (cloud), but this is v1's lineage |
| **Claude Managed Agents** | Anthropic-hosted (public beta, 2026-04-08) [P] | API | own | No (API key, hosted) |

**Temporal + Claude Agent SDK semantics [V].** Your hooks, custom tools and `can_use_tool`
callback run in the workflow (so they must be deterministic). Claude Code runs in activities
through a `TemporalTransport`. On a worker crash it **does not replay mid-turn**. It restarts
Claude Code, resumes the session after the last finished turn and **resends the interrupted
turn**, so tools and approvals may run twice. Session files and the workspace must be moved to
the new host by you. This is the most careful agent-durability design available, and it still
reduces to "make every tool idempotent".

### Durability already in the Claude Agent SDK [V]

- **Sessions persist the conversation, not the filesystem.** Options are `resume=<id>`,
  `continue_conversation=True` and `fork_session=True`. Transcripts live in
  `~/.claude/projects/<encoded-cwd>/*.jsonl`. A fork branches history, not files.
- **`SessionStore`** (`append`, `load`, plus optional `list_sessions`, `delete`,
  `list_subkeys`) mirrors transcripts to your own backend, with S3, Redis and Postgres
  reference adapters. Mirror writes are best-effort (3 attempts, then a `mirror_error` system
  message). It **cannot be combined with `enable_file_checkpointing`**. Resume from the store
  runs under a temp `CLAUDE_CONFIG_DIR`. **In Python it copies only credentials and
  `.claude.json`.** With a subscription login, check this works, or use a token from
  `claude setup-token` via `CLAUDE_CODE_OAUTH_TOKEN`, which your API-key stripping must allow.
- Your runs currently use `--no-session-persistence` and a deleted temp `cwd`, so there is
  **nothing to resume today**, and that is deliberate (clean runs). The docs' own advice fits
  you: "capture the results you need … as application state and pass them into a fresh
  session's prompt. This is often more robust than shipping transcript files around." Your
  typed outputs are exactly that.
- **Managed Agents' design (Anthropic Engineering, 2026-04-08) [V]** is the clearest reference
  architecture. The *session* is an append-only event log outside both the harness and the
  sandbox. The *harness* is stateless and restarts with `wake(sessionId)`. *Sandboxes* are
  disposable "hands" behind `execute(name, input) → string`. Credentials never enter the
  sandbox, and MCP calls go through a credential-holding proxy. Your gateway is that proxy, and
  your audit chain plus transcripts are most of that event log.

### Idempotency map for this project

| Side effect | Today | Needed for safe retries |
| - | - | - |
| Ledger lines (`ledger/<agent>.jsonl`) | append-only, evidence deduped by `tx_id` | Already safe: a re-run only re-adds ids. Write each attempt to `ledger/<agent>-a<attempt>.jsonl` so you can see it |
| `save_draft` | versioned, atomic | Add `op_id = <case>:<node>:<attempt>`. The same op_id returns the existing version |
| `memory_write` | inserts a row | Add a client-supplied `op_id` with a UNIQUE constraint in SQLite. A duplicate returns the existing item |
| Audit records | hash-chained append | **Don't dedupe.** Record retries truthfully and add `attempt` and `graph_node` fields |
| Tokens | 30 min hop expiry | Mint a fresh hop per node attempt. A human wait of days must never reuse a token |
| Memory seal / audit anchor | at end | Make them idempotent (a seal that is already sealed is a no-op; the anchor is keyed by `(case, seq)`) |

---

## 3. Agent workspaces and file structure

### Patterns in use (established unless marked)

- **Filesystem as context.** Manus (Jul 2025) treats files as unlimited, persistent context,
  compresses only in *restorable* ways (drop the page, keep the URL), and keeps a `todo.md`
  that the agent rewrites to "recite" its goals. A later report says Manus moved planning to a
  planner agent, because about a third of its actions went on updating the todo [S].
- **Progress file + git** (Anthropic, "Effective harnesses for long-running agents",
  Nov 2025 [P]). An initializer writes `init.sh`, a `claude-progress.txt` and a first commit.
  Each fresh context reads the progress file and the git log. Follow-ups use structured handoff
  artifacts between agents [P].
- **Offloading large tool results.** LangChain Deep Agents writes large results to
  `/large_tool_results/` in a pluggable virtual filesystem, with state, disk, store or sandbox
  backends. The docs warn that the local disk backend "provides no security" even with
  `root_dir` set [P].
- **Convention files.** `AGENTS.md` (an AAIF founding project, 2025-12-09) and `CLAUDE.md` for
  repository instructions. **Agent Skills** (`SKILL.md` folders with progressive disclosure:
  only name and description are loaded until a skill is needed) were donated to AAIF on
  2026-10-22. The adoption figures in that announcement are self-reported [P].
- **Declarative workspaces.** OpenAI's `Manifest` describes a fresh workspace's files, mounts
  and environment, with snapshot and restore [P]. Managed Agents *environments* do the same,
  with self-hosted options [P].
- **Copy-on-write and versioned workspaces.** Turso's **AgentFS**: a read-only base plus a
  SQLite delta layer, snapshot by copying one `.db` file, every file operation audited, and an
  `agentfs diff` command [P]. The simpler, established route is **git commits at step
  boundaries**.
- **Sandboxes.** Cloud microVMs (E2B, Daytona, Modal, Vercel Sandbox/Firecracker) exist for
  running *generated code*. On a Mac, Anthropic's **sandbox-runtime (`srt`)** uses Seatbelt
  profiles plus a localhost proxy for network filtering, with no containers. It is a beta
  research preview [P]. The Claude Agent SDK's `sandbox` option covers only Bash, and file and
  network limits come from permission rules [S].

### Security of workspaces

A filesystem is a tool, and a powerful one. An injected agent with write access can (1) plant
instructions for the *next* agent (cross-agent injection through files), (2) overwrite or
shadow evidence, (3) poison notes that later become memory, and (4) exfiltrate through any
network-capable tool. With shell access it can also read anything the process user can read,
including your `data/keys/`. The "lethal trifecta" framing (Willison, Jun 2025: private
data + untrusted content + an exfiltration channel) applies directly. Your design avoids all
four today **because agents have no file tools at all**. Keep it that way. Treat files as one
more channel between agents, give them **provenance labels and taint exactly like memory**,
and expose them only through the gateway.

### A per-case workspace for Mailo v2

This builds on `outputs/cases/<case_id>/` (already 0700/0600 under `umask 077`):

```
outputs/cases/<case_id>/
  .git/                         orchestrator commits after every node (msg: node, attempt, checkpoint_id)
  case.json                     open_case                     read: gateway, evidence server
  plan.json                     orchestrator (graph position, caps used, next node; human-readable)
  state/checkpoints.sqlite      LangGraph saver               orchestrator only (never behind a tool)
  evidence/
    ledger/<agent>-a<n>.jsonl   transaction server            evidence server
    results/<call_id>.json      gateway (offloaded, case-filtered tool results)   workspace server, by handle
  handoff/<seq>_<role>.json     orchestrator, after schema validation + projection   next node's prompt builder
  scratch/<agent_id>/notes.md   that agent only, via workspace tool (label: untrusted)   same agent; human
  drafts/draft-NNNN.json        evidence server save_draft    checker, verifier (fields only), human
  review/request.json           orchestrator at human_review  human UI
  review/decision.json          human (signed with approver key)   finalize
  report.json, report.md        finalize                      human, dashboard
  audit.jsonl, traces.jsonl, runs/<seq>_<role>/   gateways / orchestrator (unchanged)
```

**Access, mapped onto tokens and Cedar.** Add a small **workspace MCP server** behind each
gateway with `ws_read(path|handle)` and `ws_write(path, text)`. Add a Cedar resource type
`File` with attributes `area` (`evidence` | `handoff` | `scratch` | `drafts`), `owner`
(agent id) and `label` (trusted | untrusted). The rules are default deny, plus:

- `ws_write` is permitted only when `resource.area == "scratch" && resource.owner == principal.agent_id`,
  and only in tokens that hold `ws_write`. The writer and the verifier stay read-only.
- `ws_read` on `evidence/results/*` uses the same case-scope filtering as the tool results, and
  is allowed for the analyst and the verifier.
- `ws_read` on `scratch/*` is allowed only for the owner. **Reading another agent's scratch is
  never permitted.** Handoffs go through `handoff/`, which only the orchestrator writes from
  typed outputs. This preserves "the lead never sees free text".
- Reading any `untrusted` file taints a trusted memory session, as memory reads already do.
- No paths outside the case directory. The server resolves `realpath` and refuses symlinks
  and `..`, and the case id regex already constrains the root.

**Large results as handles.** This is the one workspace feature that clearly pays off now. When
`list_transactions` on a hub account returns hundreds of rows, the gateway writes the filtered
result to `evidence/results/<call_id>.json` and returns a summary plus the handle. That is
Manus-style restorable compression, and it matches MCP 2026-07-28's advice to keep state in
"explicit handles returned by tools". Scratch notes matter less for 3–10-turn runs. Add them
only if the analyst runs get long.

**Versioning.** A git commit per node gives the dashboard a per-step diff for free, and
`checkpoint_id ↔ commit` makes time travel reproducible on files as well as state. Store the
commit hash in the audit event for that node.

---

## 4. Broad scan: what else matters now

1. **MCP 2026-07-28 spec (released 2026-07-28) [V].** The `initialize` handshake and
   `Mcp-Session-Id` are retired, and each request carries version and capabilities in `_meta`.
   `Mcp-Method` and `Mcp-Name` headers let gateways route without parsing bodies. List results
   carry `ttlMs`/`cacheScope` hints. Multi-round-trip `input_required` results replace
   server-initiated elicitation and sampling. **Tasks** moved to the
   `io.modelcontextprotocol/tasks` extension (`tasks/get`, `tasks/update`, `tasks/cancel`).
   Roots, Sampling and Logging are deprecated, with a 12-month window. **Why it matters for
   you:** your gateway proxies MCP. Check which spec version your pinned Python SDK speaks, and
   consider returning a *task handle* from `delegate` instead of relying on
   `MCP_TOOL_TIMEOUT=1800000`.
2. **Code mode / programmatic tool calling.** Cloudflare's Code Mode (Sep 2025, with an MCP
   server for its whole API in Feb 2026) and Anthropic's "code execution with MCP" (Nov 2025)
   have the model write code that calls tools, which cuts tokens and round trips. On the Claude
   API, programmatic tool calling uses `allowed_callers` with `code_execution_20260120`, and
   Haiku 4.5 does not support it [P]. **For you: skip for now.** It adds a code-execution
   surface and lets results bypass the model-facing filters your `lead_view` relies on.
   Cloudflare's own docs say code execution "does not replace authorization".
3. **Structured outputs are GA** (Claude API, reported 2026-02-04 [P]): JSON outputs plus
   `strict: true` tool schemas with constrained decoding. You already use `output_format`.
   Make the `delegate` tool strict too.
4. **HITL UX patterns.** Approve, edit or reject *per tool call* (LangGraph 1.2 per-call
   interrupts [P]), require a reason, set a timeout with a safe default, and show a diff of what
   will change. For AML, add **four-eyes** review and an **authenticated approver**. Your
   README notes that approver identity is a string today. Sign `review/decision.json` with an
   approver Ed25519 key and record it in the audit chain.
5. **Agent-to-UI event protocols.** AG-UI is the runtime event stream from agent to frontend.
   A2UI 1.0 (Google, Nov 2026) is declarative generative UI. MCP Apps is the iframe UI
   extension [P]. Adoption figures come from vendors. **For you:** the replay dashboard is
   fine. If you add a live review page, stream your own audit/trace events over SSE in an
   AG-UI-shaped schema. Don't adopt generative UI.
6. **Background agents and queues.** Claude Code routines (research preview, Apr 2026 [S]),
   Codex cloud and Cursor cloud agents share one pattern: a queue, then an isolated per-task
   environment, then an async report. **For you:** a SQLite job table (or a DBOS queue) of
   alerts, worked through one at a time under `nice`, is the honest laptop version.
7. **Cost and latency engineering.** Keep system prompts and tool lists byte-stable so prompt
   caching hits (Claude Code caches automatically). Use the Message Batches API for large eval
   runs, but only on an API key, since your subscription runs cannot batch. Route models per
   role (Haiku by default, a larger model only for the writer). **Do not change models inside a
   pre-registered study.**
8. **Standards and governance.** The Agentic AI Foundation (Linux Foundation, Dec 2025) hosts
   MCP, AGENTS.md and now Agent Skills. The **OWASP Top 10 for Agentic Applications**
   (2025-12-09) puts goal hijack, tool misuse and identity/privilege abuse first. Map your
   security table onto ASI01–ASI03 in the README, because that reads well to reviewers. **NIST
   CAISI**'s AI Agent Standards Initiative was announced on 2026-02-17 [S]. A2A 1.0 and
   Google's Agent Registry (GA 2026-06-18) exist [P]. Registries are low priority for a
   single-team system.

---

## 5. Recommendations for Mailo v2

### Target architecture

```mermaid
flowchart LR
  Q["Alert queue<br/>(SQLite jobs)"] --> G
  subgraph G["Case graph (LangGraph StateGraph)<br/>thread_id = case_id, SqliteSaver, durability=sync"]
    OC[open_case] --> TR[triage] --> INV["investigate<br/>(lead + delegate)"] --> DR[draft] --> CK[check] --> VF[verify]
    VF -->|issues, rev<1| DR
    VF --> FS[failsafe] --> RC[recommend] --> HR["human_review<br/>interrupt()"] --> FIN[finalize]
  end
  G -->|"fresh signed hop<br/>per node attempt"| GW["Per-agent gateways<br/>Biscuit + Cedar + audit"]
  GW --> TS[tx / evidence / triage / memory servers]
  GW --> WS["workspace server<br/>(scratch, result handles)"]
  G --> WSP["Case workspace<br/>outputs/cases/&lt;id&gt;/ + git"]
  G -->|"graph_step + review events"| AUD["audit.jsonl<br/>(same hash chain)"]
  HR <--> UI["Review page<br/>(signed decision)"]
```

### How it maps onto what exists

| Existing piece | Change |
| - | - |
| `orchestrator.investigate()` | Becomes the graph. Each phase becomes a node function. `_CaseRun.delegate` stays inside `investigate` |
| `sdk_runner` (clean runs) | Unchanged. Nodes call it. Still no session persistence, and handoffs come from typed outputs |
| Tokens (`identity.py`) | Mint a fresh hop **per node attempt**. A resume after a human wait mints new ones. Tokens are never in state or checkpoints |
| Cedar | Add the `File` resource and the `ws_read`/`ws_write` rules. Optionally, a `needs_approval` decision for external-tagged tools that the graph turns into an interrupt and, on approval, a one-call attenuated token |
| Audit (`audit.py`) | New event kinds `graph_step` (node, attempt, checkpoint_id, git commit) and `review_decision` (signed). Retries are recorded, not hidden |
| Memory | `op_id` idempotency on `memory_write`. Seal moves to `finalize` (idempotent). Promotion stays human-only |
| Dashboard | Node timeline from checkpoints, per-node git diffs, and "resume from checkpoint N" for replay |
| `report.json` fail-safe | Unchanged, run as the `failsafe` node. A review timeout resolves to `escalate_for_review` |

### Phased plan and effort (one person, full working days)

| Phase | Work | Effort |
| - | - | - |
| 0 | Fix the known DuckDB "connection is busy" bug (cursor per call or a lock) before anything runs concurrently. Tag the current orchestrator as the injection benchmark's frozen system | 0.5 day |
| 1 | LangGraph graph with coarse nodes (behaviour-preserving), `SqliteSaver`, `durability="sync"`, `human_review` interrupt, CLI `investigate --resume <case_id>` and `review <case_id> --decision`. FakeSDK tests: crash before and after each node, resume, review timeout → escalate | 2–3 days |
| 2 | Idempotency: `op_id` for `save_draft`/`memory_write`, attempt-suffixed ledgers, fresh hops on resume, `graph_step` audit events, idempotent seal/anchor | 1.5–2 days |
| 3 | Workspace: layout above, git commit per node, result handles for large tool results, workspace server + Cedar `File` rules + tests (symlink, `..`, cross-agent scratch read, taint) | 2–3 days |
| 4 | Signed human review (approver key, four-eyes option), minimal review page, AG-UI-shaped SSE from the audit/trace stream | 2 days |
| 5 (optional) | Split `investigate` into `plan` + specialist nodes. Approval-gated external tool via a one-call token. SQLite alert queue | 2–3 days |

Phases 0–3 (about 6–8 days) give a portfolio story that can be stated in one line: **a
checkpointed, resumable, human-gated investigation graph whose every step, retry and approval
is in a tamper-evident audit chain, behind capability tokens and Cedar.**

### What to skip, and why

- **Temporal / Restate / Inngest.** A second engine next to LangGraph adds a server and
  determinism constraints for 2-minute runs. If you want one industry name, a short spike on the
  Temporal Claude Agent SDK plugin (pre-release) is a fine *later* write-up, not the base.
- **DBOS** *as well as* LangGraph. Pick one. Choose DBOS only if you decide against a graph
  library and keep the imperative orchestrator.
- **Cloud sandboxes** (E2B, Daytona, Modal, Vercel). Your agents execute no code. If you ever
  add shell or code tools, start with `srt` on the Mac.
- **Built-in file tools** for agents (Read/Write/Bash), Claude Agent SDK file checkpointing and
  `SessionStore`. All three weaken the clean-run guarantees for little gain at your run
  length.
- **Code mode / programmatic tool calling, generative UI, agent registries, A2A** (unless you
  build the trust-boundary demo already in `docs/archive/assistant-plan.md`).
- **Hosted runtimes** (Managed Agents, AgentCore, Vercel, Cloudflare). They need API keys or
  cloud spend, and local rebuilds are the point of v2. Cite Managed Agents' session/harness/
  sandbox split as the design reference instead.

## Sources (accessed 2026-12-28)

- Claude Agent SDK: [sessions](https://code.claude.com/docs/en/agent-sdk/sessions), [session storage](https://code.claude.com/docs/en/agent-sdk/session-storage), [file checkpointing](https://code.claude.com/docs/en/agent-sdk/file-checkpointing)
- Anthropic Engineering: [Scaling Managed Agents](https://www.anthropic.com/engineering/managed-agents) (2026-04-08), [Effective harnesses for long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents), [Code execution with MCP](https://www.anthropic.com/engineering/code-execution-with-mcp), [Advanced tool use](https://www.anthropic.com/engineering/advanced-tool-use), [Claude Code sandboxing](https://www.anthropic.com/engineering/claude-code-sandboxing)
- Claude Platform: [Managed Agents overview](https://platform.claude.com/docs/en/managed-agents/overview), [programmatic tool calling](https://platform.claude.com/docs/en/agents-and-tools/tool-use/programmatic-tool-calling), [structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs); [Agent Skills to AAIF](https://www.anthropic.com/news/donating-agent-skills-to-the-agentic-ai-foundation); [sandbox-runtime](https://github.com/anthropic-experimental/sandbox-runtime)
- LangGraph: [interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts), [durable execution](https://docs.langchain.com/oss/python/langgraph/durable-execution), [time travel](https://docs.langchain.com/oss/python/langgraph/time-travel), [Durability type](https://reference.langchain.com/python/langgraph/types/Durability), [changelog](https://docs.langchain.com/oss/python/releases/changelog); [Deep Agents backends](https://docs.langchain.com/oss/python/deepagents/backends)
- Temporal: [Claude Agent SDK integration](https://docs.temporal.io/develop/python/integrations/claude-agent-sdk), [OpenAI Agents SDK integration](https://docs.temporal.io/develop/python/integrations/openai-agents-sdk), [AgentCore serverless workers](https://docs.temporal.io/serverless-workers/agentcore)
- DBOS: [workflow tutorial](https://docs.dbos.dev/python/tutorials/workflow-tutorial), [configuration](https://docs.dbos.dev/python/reference/configuration); Restate: [AI quickstart](https://docs.restate.dev/ai-quickstart.md); [Pydantic AI durable execution](https://pydantic.dev/docs/ai/capabilities/durable_execution/overview/); [LlamaIndex durable workflows](https://developers.llamaindex.ai/python/workflows/durable_workflows/); [Inngest durable agents](https://www.inngest.com/docs/learn/durable-agents)
- [Microsoft Agent Framework 1.0](https://devblogs.microsoft.com/agent-framework/microsoft-agent-framework-version-1-0/); [Why we built ADK 2.0](https://developers.googleblog.com/why-we-built-adk-20/); [ADK Java 2.0](https://developers.googleblog.com/announcing-adk-for-java-20-graph-based-workflows-for-production-jvm-agents/); [OpenAI sandbox agents](https://developers.openai.com/api/docs/guides/agents/sandboxes); [Cloudflare Project Think](https://blog.cloudflare.com/project-think/); [Cloudflare Code Mode](https://blog.cloudflare.com/code-mode/); [Vercel Workflow Python](https://vercel.com/docs/workflows/python); [AWS Lambda durable functions](https://docs.aws.amazon.com/lambda/latest/dg/durable-functions.html)
- MCP: [2026-07-28 release post](https://blog.modelcontextprotocol.io/posts/2026-07-28/), [SEP-2663 tasks extension](https://modelcontextprotocol.io/seps/2663)
- Workspaces: [Manus context engineering](https://manus.im/en/blog/Context-Engineering-for-AI-Agents-Lessons-from-Building-Manus), [AgentFS](https://docs.turso.tech/agentfs/introduction)
- UI and standards: [A2UI 1.0](https://developers.googleblog.com/en/a2ui-1-0-generative-ui), [A2UI + MCP Apps](https://developers.googleblog.com/en/a2ui-and-mcp-apps/), [OWASP Agentic Top 10](https://genai.owasp.org/2025/12/09/owasp-top-10-for-agentic-applications-the-benchmark-for-agentic-security-in-the-age-of-autonomous-ai/), [AAIF announcement](https://openai.com/index/agentic-ai-foundation/), [Google Agent Registry notes](https://docs.cloud.google.com/agent-registry/release-notes)
