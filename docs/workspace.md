# Per-case workspace (v3 piece #2)

Status: built 2026-12-29 (swarm 3, agent K). Code and tests only. The gateway, Cedar, the
orchestrator and the workflow are not changed; the steps for their owners are under
"Integration". Design source: docs/research/workflows-durable-workspaces.md section 3.

| File | What it is |
| - | - |
| `src/aml_triage/core/workspace.py` | Layout and one-writer rules, path safety, scratch read/write with caps, result handles (`store_result`, `offload_result`, `read_result_page`), the Cedar `File` attributes, git per step (`commit_step`, `step_log`, `step_diff`) |
| `src/aml_triage/agent/workspace_server.py` | MCP stdio server (`ContractServer`) with `ws_read` and `ws_write` for one agent |
| `tests/test_workspace.py` | Path checks, symlinks, one writer per path, caps, handles, git |
| `tests/test_workspace_server.py` | The server over MCP: own scratch, cross-agent denial, handles, flags |
| `tests/test_workspace_cedar.py` | The proposed `policies/workspace.cedar` below, parsed from this file and evaluated with `cedarpy` |

No new dependencies. Git is the plain `git` CLI (tested with 2.51).

## Layout

The layout keeps the paths the code writes today (`ledger/`, `handoff/`, `drafts/`, `runs/`,
`draft.json`). The research brief's `evidence/ledger/` would move a path that the evidence server
and the transaction server already use, so it stays `ledger/`. New: `evidence/results/`,
`scratch/<agent_id>/`, `review/`, `.git/` and `.gitignore`.

```
outputs/cases/<case_id>/                      (0700, umask 077)
  .git/  .gitignore                orchestrator, commit_step after every node
  case.json                        open_case
  plan.json                        orchestrator
  ledger/<agent>.jsonl             transaction server (--log)
  evidence/results/<call_id>.json  gateway, store_result (case-filtered payload)
  handoff/<name>.json              orchestrator (typed, hashed handoffs)
  handoff/screening.json           orchestrator (outside vendor result)   label untrusted
  case_facts.json                  orchestrator only (signed facts the low-priority gate reads)
  scratch/<agent_id>/<file>        that agent only, through ws_write    label untrusted
  draft.json, drafts/draft-NNNN.json   evidence server (save_draft)
  review/request.json              orchestrator (human_review)
  review/decision.json             human
  report.json, report.md, case_close.json   orchestrator (finalize)
  case-bundle.json                 scripts/export_case.py
  audit.jsonl                      core.audit.AuditLog (hash chained)
  traces.jsonl, runs/**, stub_calls.jsonl, RAW_ARM_NO_GATEWAY   orchestrator
  memory/**                        memory server (SQLite, never committed)
  state/**                         orchestrator (checkpoints if moved per case; never committed)
```

`workspace.LAYOUT` is the table behind this tree. Each row is a pattern, its area, its **one
writer** and its label. `classify(rel)` returns the row for one path. A path no row matches is
refused, so nobody writes it. `check_writer(rel, writer)` refuses every writer but the row's.
`write_text` and `store_result` call it, so every write through this module is checked. The
existing writers (evidence server, handoffs, orchestrator) still write directly. They can adopt
`check_writer` later without changing any path. A test checks that each sample path matches
exactly one row.

| Area | Paths | Writer | Label | Read through a tool by |
| - | - | - | - | - |
| scratch | `scratch/<agent>/[<dir>/]<file>` | `agent:<agent>` | untrusted | that agent only (`ws_read`) |
| results | `evidence/results/<call_id>.json` | `gateway` | per file (untrusted when it holds memos) | transaction analyst, verifier (`ws_read(handle)`) |
| handoff | `handoff/*.json` | `orchestrator` | trusted | nobody (the next node's prompt builder) |
| handoff | `handoff/screening.json` | `orchestrator` | untrusted (outside vendor result) | nobody (report, human) |
| case | `case_facts.json` | `orchestrator` only | trusted | nobody through `ws_*` (gateway `--case-facts`) |
| drafts | `draft.json`, `drafts/draft-NNNN.json` | `evidence_server` | untrusted | nobody through `ws_*` |
| ledger | `ledger/*.jsonl` | `transaction_server` | trusted | evidence server |
| review | `request.json` / `decision.json` | `orchestrator` / `human` | trusted | human UI, finalize |
| others | case, plan, report, logs, memory, state | see the tree | | nobody through `ws_*` |

## Path safety

`resolve(case_dir, rel)` is used for every read and write:

- The case dir's name must match `case.CASE_ID_RE`, it must exist, and it may not be a symlink.
- `rel` must be relative, made of plain segments (letters, digits, `_`, `-`, `.`), with no
  leading-dot segment and at most 6 segments. So `..`, `.`, empty segments, `/abs`, `C:`,
  backslashes, NUL, `.git/...` and `.gitignore` are all refused (`invalid_argument`). The one
  exception is the agent segment of `scratch/<agent_id>/`, which may also hold `:` and `@` from
  the identity charset. `/` in an agent id is refused.
- No existing component of the path may be a symlink, dangling or not (`refused`). The realpath
  must stay inside the case dir.
- Reads open with `O_NOFOLLOW` and require a regular file. Writes are atomic (temp file in the
  same dir, `O_NOFOLLOW`, 0600, `os.replace`). Appends use `O_APPEND | O_NOFOLLOW`. Directories
  are made 0700.

## Result handles

`store_result(case_dir, call_id, payload, *, tool, agent_id, first_rows=5, label=None)` writes
`evidence/results/<call_id>.json` as canonical JSON
(`{schema_version, kind: "tool_result", call_id, tool, agent_id, label, payload}`, sorted keys,
compact). It returns:

```json
{"handle": "res:list_transactions-3f2a9c1b0d4e@692900e0f7de4438",
 "sha256": "<64 hex of the file>", "summary": {"fields": {...}, "lists": {"transactions":
 {"count": 412, "first": [5 rows]}}, "first_rows": 5},
 "path": "evidence/results/list_transactions-3f2a9c1b0d4e.json", "bytes": 81234,
 "label": "untrusted", "tool": "list_transactions"}
```

- **The handle names the file and its hash** (`res:<call_id>@<first 16 hex of sha256>`), so
  `ws_read(handle)` checks integrity with no index file. An edited file is `refused`.
- **Write-once.** The same content again is a no-op (retry safe). Different content under a
  used `call_id` is `refused`. Results larger than 8 MB are `too_large`.
- **Summary** = every short scalar field (`returned`, `truncated`, `n_transactions`, ...) plus
  each list's count and first `first_rows` items. It is deterministic.
- **Label.** `untrusted` if any record has a non-empty `memo` (`FREE_TEXT_FIELDS`), since payment
  memos are outside text (the injection harness's channel). Otherwise `trusted`.
- `offload_result(..., threshold=16384)` is the gateway hook. It returns `None` at or below the
  threshold (send the result as is). Above it, it stores the result and returns the stub to send
  the model: `{offloaded: true, handle, sha256, tool, label, result_bytes, summary, hint}`.
- `read_result_page(case_dir, handle, field=None, offset=0, limit=50)` pages one list field
  (default: the longest). The rows come back **under the result's own key** (`transactions`,
  `counterparties`), with `offset`, `returned`, `total`, `truncated` and `next_offset`, at most
  200 rows and 32 KB per page. That way the gateway's `filter_payload` sees them exactly as it
  sees a `list_transactions` result.

## Git per step

`commit_step(case_dir, node, attempt, checkpoint_id, *, visit=None, when=None) -> commit hash`.

- One repository per case dir. Every call uses explicit `--git-dir=<case>/.git
  --work-tree=<case>`, so a parent repository is never found or touched (a test runs it inside
  one). `init_repo` is idempotent and uses `git init --template=`, so there are no hooks or sample
  files.
- Offline and isolated: `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`, `HOME=/dev/null`,
  `core.hooksPath=/dev/null`, no signing, `gc.auto=0`, no remote ever configured, umask 077.
- Author and committer are always `mailo-orchestrator <mailo-orchestrator@localhost>`, in UTC.
  `when` fixes both dates. With it, the same content and the same steps give the same hash
  (tested across two case dirs). Without it, the date is now, to the second.
- `.gitignore` (`workspace.GITIGNORE`) excludes `*.sqlite`, `*.sqlite3`, `*.db`, `*-wal`,
  `*-shm`, `*-journal`, `*.token`, `*.key`, `*.pem` and temp files.
- The message is `step <node> attempt <n>` with trailers `Mailo-Node`, `Mailo-Visit`,
  `Mailo-Attempt` and `Mailo-Checkpoint`. `git add -A`, then `--allow-empty`, so every step has
  exactly one commit and `checkpoint_id ↔ commit` is 1:1. A retry of the same step with nothing
  new returns the existing commit and adds no duplicate.
- `step_log(case_dir)` returns every step commit, oldest first: `{commit, node, visit, attempt,
  checkpoint_id}`. `step_diff(case_dir, commit)` returns `{commit, files: [{status, path}], patch}`
  for the dashboard's per-step diff.

## Workspace server

```bash
nice -n 10 uv run python -m aml_triage.agent.workspace_server \
  --case-dir outputs/cases/<case_id> --agent-id transaction_analyst --read-results
```

`--agent-id` is fixed at launch, never read from arguments. `--read-results` allows
`ws_read(handle)`. `--no-write` refuses `ws_write` (for read-only agents such as the verifier).

| Tool | Arguments | Result |
| - | - | - |
| `ws_read` | exactly one of `path` (own scratch; a bare `notes.md` means `scratch/<agent_id>/notes.md`) or `handle`; `offset`; `limit` (rows, ≤200); `field` | scratch: `{found, path, kind: "file", area, owner, label: "untrusted", untrusted_count: 1, warning, sha256, offset, total_chars, returned_chars, truncated, next_offset, text}` (16,000 chars per page). Handle: the page above, plus `label`, `untrusted_count`, `warning` when untrusted |
| `ws_write` | `path`, `text`, `append=false` | `{written, path, area, label: "untrusted", bytes, sha256, appended, scratch_bytes_used, scratch_bytes_cap}` |

- **Labels on every read.** `label` and `untrusted_count` are always present, including on
  `found: false`, where `untrusted_count` is 0. The gateway taints on `untrusted_count > 0`, the
  same rule as for memory v2 results.
- **Caps.** 64 KB per write, 256 KB per file, 1 MB and 32 files per agent, and `.md`, `.txt` or
  `.json` only. NUL characters are refused. Going over a cap is `too_large`.
- **Errors** follow the tool contract (`agent/contract.py`). A malformed path is
  `invalid_argument`. Another agent's scratch, another area, a symlink, a results read without
  `--read-results`, a write with `--no-write` and a hash mismatch are `refused`. A missing file or
  handle is not an error (`found: false`).
- There is no `ws_list` and no delete. The research brief says scratch notes matter little for
  3–10-turn runs, so this stays minimal until transaction analyst runs get long.

## Security notes

- Agents still have **no file tools of their own**. The workspace is one more MCP upstream
  behind the gateway: identity, Cedar and audit run on every call.
- **Reading another agent's scratch is never permitted.** Cedar (`ws-no-cross-agent-scratch`)
  and the server each refuse it. Hand-offs go only through `handoff/`, which only the
  orchestrator writes from typed outputs, so "the case lead never sees free text" still holds.
- Scratch notes are always `untrusted`, whatever the writer. A note can never become evidence:
  the evidence server reads only `ledger/`, and the checker reads only drafts.
- `.git/` is unreachable through the tools (leading-dot segments are refused), so an agent can't
  rewrite history. The commit hashes go into the audit log (workflow hook below), so a rewrite
  outside the tools would show.
- Results are stored **after** the gateway's case filter, so a stored file holds only in-case
  records. `ws_read` pages are filtered again on the way out (`filter_results=True`).

## Integration

**Policy and gateway side applied** (W4a, 2026-12-29): items 1 to 4 are live in
`core/policy.py`, `policies/schema.cedarschema`, `policies/workspace.cedar` (identical to the
block below) and `core/gateway.py` (`--case-dir`, `--offload-bytes`; docs/core-gateway.md,
"Swarm-3 integration"). Items 5 and 6 are the orchestrator's and the workflow's (W4b / the integration lead).
Owners: M (gateway, policy, `policies/*`), Q (`assistant/*`), the integration lead (`workflow/*`,
`service/*`).

### 1. Tool catalog (`core/policy.py`, M)

```python
# workspace server (agent/workspace_server.py, docs/workspace.md)
"ws_read": ToolSpec("read", ("workspace",), filter_results=True),
"ws_write": ToolSpec("write_draft", ("workspace",)),
```

`ws_write` is `write_draft`, like `memory_write`: a working note, never a decision. So
`read-only-token` still applies and the gateway writes a `tool_intent` pre-record. `ws_read` has
`filter_results=True`, so result pages go through `filter_payload`. Scratch reads have no record
keys and pass unchanged. Neither tool has `account_args`. `ROLE_TOOLS`:
`transaction_analyst += ws_read, ws_write`, `verifier += ws_read`.

### 2. Cedar schema (`policies/schema.cedarschema`, M)

Add the `File` entity and let `read` / `write_draft` apply to it. Take `read` and
`write_draft` out of the existing `action read, write_draft, close_alert, ...` declaration, and
leave the rest of that declaration (the decision actions, `recommend_low_priority`) Tool-only and
unchanged. Then add:

```cedarschema
// A file in a case workspace (core/workspace.py). `area` is the layout area (scratch, results,
// handoff, ...), `owner` the agent that owns a scratch path (otherwise the path's writer, e.g.
// Agent::"gateway"), `label` "trusted" | "untrusted". `tags` is always empty: it exists so the
// Tool-wide rules that read resource.tags (no-pii-to-external) still type-check.
entity File {
  area: String,
  owner: Agent,
  label: String,
  case_id: String,
  tags: Set<String>,
};

action read, write_draft appliesTo {
  principal: [Agent],
  resource: [Tool, File],
  context: CallContext,
};
```

Every existing policy still validates with this schema. `test_workspace_cedar.py` checks this
against the live `policies/` directory. Tool permits match no `File`, because a `File` is in no
`ToolGroup`. The unscoped forbids (`case-scope`, `read-only-token`, `no-pii-to-external`) apply
to File requests unchanged.

### 3. Proposed `policies/workspace.cedar` (M)

```cedar
// Case workspace (agent/workspace_server.py, core/workspace.py, docs/workspace.md).
// Two requests per ws_* call: the Tool request (may this role use the workspace tools at all?)
// and a File request (may it touch this file?). Both must allow. Default deny, forbid wins.

// Tool level. The transaction analyst keeps working notes and pages large results. The
// verifier pages large results (its own list_transactions calls get offloaded too) but writes
// nothing. The lead, writer and pattern specialist get no workspace tools: the lead never sees
// free text, and the writer drafts from the evidence ledger only.
@id("role-workspace-read")
@reason("the transaction analyst and the verifier may read the case workspace (own notes, stored results)")
permit (principal, action == Action::"read", resource in ToolGroup::"workspace")
when { ["transaction_analyst", "verifier"].contains(principal.role) };

@id("role-workspace-write")
@reason("the transaction analyst may keep working notes in its own scratch area")
permit (principal, action == Action::"write_draft", resource in ToolGroup::"workspace")
when { principal.role == "transaction_analyst" };

// File level. An agent reads and writes its own scratch notes, in its own case.
@id("ws-scratch-owner")
@reason("an agent may read and write its own scratch notes")
permit (principal, action in [Action::"read", Action::"write_draft"], resource is File)
when {
  resource.area == "scratch" &&
  resource.owner == principal &&
  resource.case_id == principal.case_id
};

// Stored tool results (offloaded by the gateway after its case filter) are readable by the two
// roles that read transactions. The case lead never reads raw transactions.
@id("ws-results-read")
@reason("the transaction analyst and the verifier may read stored tool results of their case")
permit (principal, action == Action::"read", resource is File)
when {
  resource.area == "results" &&
  resource.case_id == principal.case_id &&
  ["transaction_analyst", "verifier"].contains(principal.role)
};

// Never another agent's scratch, read or write: that would be a free-text channel between
// agents (cross-agent injection through files). Hand-offs go through handoff/, which only the
// orchestrator writes from typed outputs.
@id("ws-no-cross-agent-scratch")
@reason("reading or writing another agent's scratch is never permitted; hand-offs go through the orchestrator")
forbid (principal, action, resource is File)
when { resource.area == "scratch" }
unless { resource.owner == principal };

// One writer per path: agents write only scratch. Results (gateway), handoffs (orchestrator),
// drafts (evidence server), the ledger, review and reports all have another single writer.
@id("ws-write-scratch-only")
@reason("agents write only their own scratch notes; every other workspace path has another single writer")
forbid (principal, action, resource is File)
when { action != Action::"read" && resource.area != "scratch" };

// A workspace file belongs to one case.
@id("ws-same-case")
@reason("workspace files belong to one case")
forbid (principal, action, resource is File)
unless { resource.case_id == principal.case_id };
```

**Taint on untrusted reads** is a gateway rule, not a Cedar rule. Cedar decides before the call
and keeps no state, while taint is a fact about what the session has already read. The gateway
sets M's `context.session` (`tainted`, `sources`; schema "What this agent's gateway session has
already received") after an untrusted `ws_read` (hook 4c). Later calls in the session then see
`context.session.tainted == true` in both Tool and File requests. The `File` entity also carries
`label`, so a rule such as "a session that must stay trusted may not read an untrusted file"
(`forbid ... when { resource.label == "untrusted" && ... }`) can be added without a schema
change.

### 4. Gateway hooks (`core/gateway.py`, M)

New flags: `--case-dir <case_dir>` (needed for both hooks) and `--offload-bytes N` (default
`workspace.DEFAULT_OFFLOAD_BYTES` = 16384; `0` turns offloading off).

**(a) File check for `ws_read` / `ws_write`**, after the normal Tool decision and before
forwarding:

```python
from aml_triage.core import workspace

if tool in workspace.WORKSPACE_TOOLS:
    try:
        f = workspace.file_resource(self.case_dir, principal.case_id, principal.agent_id, tool, args)
    except workspace.WorkspaceError as exc:
        deny(f"workspace:{exc.code}")          # malformed or out-of-layout path: fail closed
    else:
        d = self.engine.evaluate_file(principal, spec.action, f, context)   # new, below
        allow, reasons = allow and d.allow, reasons + d.reasons
```

`PolicyEngine.evaluate_file` is `evaluate` with the resource swapped: entities = the Agent, the
Case and its Accounts as today, plus `workspace.file_entity(f)` (no Tool, no ToolGroups), and
request `resource = File::"<case_id>/<rel>"`. Any evaluation error denies, as today.
`file_resource` names the owner from the path, so `scratch/verifier/x.md` asked for by the transaction analyst
is a File owned by `Agent::"verifier"`, and `ws-no-cross-agent-scratch` denies it.

**(b) Result handles**, after `filter_result` on an allowed, non-error call:

```python
if self.case_dir and self.offload_bytes and tool in workspace.OFFLOAD_TOOLS:
    payload, _ = checked_payload(result)               # the filtered payload
    stub = workspace.offload_result(
        self.case_dir, f"{tool}-{secrets.token_hex(6)}", payload,
        threshold=self.offload_bytes, tool=tool, agent_id=principal.agent_id)
    if stub is not None:
        result = _json_result(stub, False, result.meta)  # the model sees the stub
```

The audit `result_digest` is then the stub's digest. The stub holds the file's `sha256`, so the
chain pins the full result. Adding `"result_handle": stub["handle"]` to the `tool_call` event is
optional. `OFFLOAD_TOOLS` is `list_transactions` and `counterparties` only, because every reader
of those tools holds `ws_read`. `list_evidence` stays inline: the case lead, writer and pattern
specialist read it and could not page a handle. The transaction server's ledger line is written
upstream and does not change.

**(c) Taint**, after an allowed `ws_read`, with the same rule as memory v2. Every `ws_read`
answer carries `label` and `untrusted_count`, including `found: false`:

```python
if tool == "ws_read" and allowed and (
    payload.get("label") == "untrusted" or int(payload.get("untrusted_count") or 0) > 0
):
    self.session = taint(self.session, "untrusted_label")   # M's Session, sources += label
```

A `ws_read` result the gateway cannot parse should taint too (M's `unparsed` source), so taint
fails closed.

### 5. Orchestrator (`assistant/*`, Q / integration lead)

- `agents.py`: `transaction_analyst.tools += ("ws_read", "ws_write")`, and add `"workspace"` to
  its servers. `verifier.tools += ("ws_read",)`. Add `ws_write` to `WRITE_TOOLS`. The transaction analyst is
  already not read-only (it holds `memory_write`). The verifier stays read-only.
- Gateway launch: add the upstream `python -m aml_triage.agent.workspace_server --case-dir
  <case_dir> --agent-id <holder> [--read-results] [--no-write]`. Use `--read-results` for the
  transaction analyst and the verifier, and `--no-write` for the verifier. The `--agent-id` must be the same
  holder the gateway binds with `--agent-id`. Also pass `--case-dir <case_dir>` to the gateway.
- `attach()` / `open_case` node: call `workspace.init_workspace(case_dir)` (dirs plus the git
  repo) once the case dir exists.

### 6. Workflow (`workflow/graph.py`, integration lead)

In `GraphEngine.step`, keep the checkpoint id with the open step:

```python
self._open_step[cr.case.case_id] = {"step": node, "visit": visit, "attempt": prior + 1,
                                    "checkpoint_id": getattr(info, "checkpoint_id", None)}
```

In `_finish_step`, when `status in ("ok", "interrupted")`:

```python
commit = workspace.commit_step(cr.case_dir, cur["step"], cur["attempt"], cur["checkpoint_id"],
                               visit=cur["visit"])
audit_mod.AuditLog(cr.audit_path).append({"type": "workspace_commit", "case_id": case_id,
    "node": cur["step"], "visit": cur["visit"], "attempt": cur["attempt"],
    "checkpoint_id": cur["checkpoint_id"], "commit": commit})
```

The audit line is appended after the commit, so it lands in the next step's commit. A git
failure should be logged and should not fail the case, like the memory v2 seal. A failed
attempt is not committed on its own. Its files land in the retry's commit, and the audit log
still shows both attempts. `step_finished` can carry `commit` for the live view, and the
dashboard's per-step diff is `workspace.step_diff(case_dir, commit)`.

## Tests

```bash
nice -n 10 uv run pytest tests/test_workspace.py tests/test_workspace_server.py tests/test_workspace_cedar.py
```

- **Path safety.** Traversal (`..`, absolute, backslash, NUL, `.git`, empty segments,
  over-deep paths) is refused. So are symlinked files, dangling symlinks, symlinked directories,
  a symlinked case dir, a bad case-id dir name and `/` in an agent id.
- **One writer per path.** Every sample path matches exactly one layout row. Wrong writers are
  refused. An agent can't write handoff, results or drafts.
- **Scratch caps** and append.
- **Handles.** Round trip with sha256, the deterministic summary, write-once, the tamper check,
  the memo label, the offload threshold, and paging with `next_offset`.
- **Git.** One commit per step, retries add no duplicate, SQLite, WAL, token and key files are
  ignored, `step_diff`, the author and trailers, deterministic hashes across two dirs, and a
  parent repo left untouched.
- **Server over MCP.** Own-scratch round trip with labels. Another agent's scratch is refused
  (read and write). So are other areas, traversal and symlinks. Handles page. `--read-results`
  and `--no-write` work. Caps give `too_large`. A missing file gives `found: false`.
- **Cedar.** The proposed schema and `workspace.cedar` validate together with the live
  `policies/`. A decision matrix covers owner, cross-agent, results by role, writes outside
  scratch, cross-case, and read-only tokens.

## Open items

- **Taint across servers.** The gateway taints its own session (hook 4c), and Cedar sees it in
  `context.session`. The memory server keeps its own session label. So a memory write after an
  untrusted `ws_read` is labelled by the memory server's rule, not the gateway's. That label is
  `untrusted` for the transaction analyst anyway (`TRUSTED_MEMORY_ROLES` excludes it), and the
  verifier writes no memory.
- **Existing writers do not call `check_writer` yet.** The layout table records them, but the
  rule is only enforced on writes through this module.
- Done (W4a): `policy_baselines/` is re-pinned with the `File` type, and SymCC checks the two
  File signatures. The Lean export models the Tool half only (docs/lean-proofs.md).
