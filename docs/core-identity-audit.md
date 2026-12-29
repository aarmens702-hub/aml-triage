# Core: identity, audit log, tracing (Mailo v2, phase 1)

Three modules under `src/aml_triage/core/` that the MCP gateway (`core/gateway.py`, Cedar in
`core/policy.py`) builds on. Plan (archived): `docs/archive/assistant-plan.md`.

| File | What it is | AgentCore piece it replaces |
| - | - | - |
| `core/identity.py` | Per-agent keys and per-hop attenuating capability tokens (Biscuit) | Identity |
| `core/audit.py` | Tamper-evident, hash-chained JSONL audit log | Observability (audit side) |
| `core/tracing.py` | OpenTelemetry SDK with a local JSONL span exporter | Observability (traces) |
| `tests/test_identity.py`, `test_audit.py`, `test_tracing.py` | 54 tests | |

Dependencies added (`uv add`): `biscuit-python>=0.4.0` (wheel for macOS arm64 + CPython 3.12) and
`opentelemetry-sdk>=1.46.1` (pulls `opentelemetry-semantic-conventions`).

## identity.py

**What it does.** A case token is a [Biscuit](https://www.biscuitsec.org) signed with the root
Ed25519 key in `data/keys/root.key` (gitignored, mode 0600; an existing `root.key` or agent key
that is group- or world-readable is refused with `KeyFileError`). The first block (the authority block)
holds the case id, the first holder, the allowed tools, the allowed accounts (or none, meaning any
account in the case), the expiry and a read-only flag, plus Datalog checks that enforce each one.

Each hand-off between agents appends one block that restates the narrower scope and adds checks for
it. In Biscuit, facts in a later block are invisible to earlier blocks and to the verifier's policy,
so an appended block can only add restrictions. `attenuate()` also raises `AttenuationError` on any
request that would widen (tools or accounts not a subset, read-only going True to False, a later
expiry), but that is a convenience. A test appends a hand-written block claiming extra tools,
accounts, a later expiry and write access, and the token still verifies only for the original,
narrower scope.

**Per-agent identity.** Each agent can have its own Ed25519 key (`Authority.agent_key(agent_id)`,
stored in `data/keys/agents/<url-encoded id>.key`). With `signer=`, a hop is written as a Biscuit
third-party block signed by the delegating agent's key, and `verify` checks that block *i* was
signed by the registered key of `chain[i-1]`. So the delegation chain is authenticated: the analyst
cannot forge a block that claims the case lead delegated to it. With
`Authority(require_signed_hops=True)`, unsigned hops are rejected.

**Signed roles.** Every token carries the holder's role, such as `case_lead`, `transaction_analyst`,
`pattern_specialist`, `report_writer` or `verifier`. The policy layer (Cedar `principal.role`) uses
this role and nothing else.

- **Root.** `mint_case_token(..., role="case_lead")` writes `role(0, "case_lead")` into the
  authority block, signed by the root key.
- **Hop to the same agent** (narrowing your own token). The role is inherited and cannot change.
  `attenuate(..., role="other")` raises `AttenuationError`. A hand-made block that restates a
  different role fails `verify` with `role_changed`, even if the holder signs it.
- **Hop to a different agent.** The delegator names the child's role at `attenuate(...,
  role="transaction_analyst", signer=<delegator's AgentKey>)`. The hop block holds
  `role(i, "...")` and is a third-party block signed with the delegator's key. `verify` accepts
  that role only if the block's signature matches the registered key of `chain[i-1]`, the same
  check as for any signed hop.
  - Asking for a role without `signer=` raises `AttenuationError`.
  - An unsigned hop to another agent, or a signed hop that names no role, gives the child *no*
    role (`Principal.role is None`). Cedar then denies every call by default.
  - A block signed by anyone but the delegator fails with `bad_hop_signature`.
- **Malformed blocks.** A block with two `role` facts, or a `role` for another block index, is
  `malformed`.

So the role cannot be forged by the model (it never sees the token), cannot be changed by the
holder, and at each hand-off it is what the delegator signed. Tools still only narrow at each
hop, so a delegated role never adds tools the delegator did not have.

**Verification** checks, in order: root signature on every block, block structure, expiry, case and
holder (if the caller passes them), tool, account, read-only. Then it runs the token's own Datalog
checks through the Biscuit authorizer as a backstop. A call passes only if both the Python checks
and the Datalog checks pass. Failures raise `AuthzError` with a short `reason` code.

**Mapping to AgentCore Identity.** AgentCore Identity gives each agent a workload identity and
manages the credentials it uses to reach tools. Here each agent has its own key, and the token
itself carries the scope. The point of this design is that authority narrows at every
agent-to-agent hand-off, offline (no token server to call), and a verifier needs only public keys.

Sizes and speed (M3 laptop): a root token is about 640 bytes of base64, and each signed hop adds
about 720. Verifying a 3-hop token takes about 0.4 ms.

## audit.py

**What it does.** `AuditLog(path).append(event)` writes one JSON line with `seq` (1, 2, ...), `ts`
(UTC), `prev_hash` and `hash = sha256(canonical JSON of the record without "hash")`. The first
record's `prev_hash` is 64 zeros. Canonical JSON means sorted keys, no spaces, UTF-8 and no NaN.
Each append takes an exclusive `flock` on the file, reads the current tail (so several processes can
share a log), writes the line and syncs it to disk (`F_FULLFSYNC` on macOS, where plain `fsync`
does not flush the drive cache). An append takes about 3 ms. If the last line is corrupt or fails
its hash, `append` raises `AuditError` instead of extending a broken chain.

`verify(path)` returns `VerifyResult(ok, n, first_bad_seq, reason)`. The tests cover:

- an edited line, including one whose own hash was recomputed (the next link breaks);
- a deleted line, reordered lines, an inserted line (also a forged line with a valid hash and
  `prev_hash`);
- a torn last line and a garbage line;
- cutting lines off the end. A shorter chain is still valid on its own, so `AuditLog.head()`
  returns `(seq, hash)` to store elsewhere, and `verify(path, expected_head=...)` catches the cut.

**Gateway event schema** (store digests, never raw arguments or results, which can hold PII):

```json
{"type": "tool_call", "case_id": "case-7", "agent_id": "transaction_analyst",
 "chain": ["case_lead", "transaction_analyst"], "tool": "account_summary",
 "args_digest": "sha256:...", "decision": "allow", "policy_reasons": ["..."],
 "result_digest": "sha256:..."}
```

`result_digest` is `null` when no result was produced (a deny). The gateway also adds `role` (the
signed role) and `filtered_out` (records withheld as out of case). `tool_call_event(...)` builds
this dict from raw `args` and `result` and digests them. `digest(obj, key=b"...")` gives an HMAC
(`hmac-sha256:...`), because a plain SHA-256 of a low-entropy value such as an account id can be
reversed by brute force.

**Keyed by default.** `load_or_create_digest_key(path=data/keys/audit_digest.key)` returns the HMAC
key, creating it on first use: 64 hex characters (32 random bytes), mode 0600, written with
`O_EXCL` so two processes cannot race. It refuses a file that is group- or world-readable or
empty. The key is the file's stripped bytes, the same as `--digest-key-file`. The gateway CLI
uses it whenever neither `--digest-key-file` nor `AML_AUDIT_DIGEST_KEY` is given, so audit
digests are always HMACs. `data/keys/` is gitignored. Keep the key with the identity keys: to
check a digest against a known value later, you need the same key.

**Mapping to AgentCore Observability.** AgentCore sends traces and logs to a managed service
(CloudWatch), outside the agent's own machine. Here the log is local, so the guarantee comes from
the hash chain instead. Any change shows up in `verify`, and storing the head elsewhere catches
truncation.

## tracing.py

`init_tracing(service_name, path)` creates an SDK `TracerProvider` with a `JsonlSpanExporter`
(spans are exported as they end, or batched with `batch=True`) and returns a `Tracer`.
`span(name, **attrs)` opens a child of the current span. Values that are not OTel attribute types
are stored as JSON strings, and exceptions mark the span as ERROR. Each line holds `name`,
`trace_id` (32 hex characters), `span_id` and `parent_span_id` (16 hex), `kind`, the start and end
times in ns, `status`, `attributes`, `events`, `links`, `resource` (including `service.name`) and
`scope`. The first `init_tracing` call also sets OTel's global provider (OTel allows this once per
process). Tests pass `set_global=False`.

**Mapping.** This replaces AgentCore's OTel-to-CloudWatch pipeline with the same OTel SDK and a
file exporter. The span format is close to OTLP JSON, so the phase 5 dashboard (or any OTLP tool)
can read it.

## Threat model (what this does and does not stop)

- **Prompt-injected agent asks for more.** A token can only shrink at each hop, and the gateway
  verifies it outside the model. An injected analyst cannot call `close_alert` or touch an account
  its token does not list, whatever it says.
- **Forged or edited token.** Every block is signed. Changing a byte, minting with another key, or
  appending a block that claims more scope all fail verification.
- **Agent impersonating another.** With signed hops, a forged delegation is rejected. A bearer
  token copied to another agent still works unless the gateway binds the connection to an agent and
  passes `verify(..., agent_id=...)`. The gateway should do that.
- **Long-lived stolen token.** Expiries are short (default 1 h; each hop can only shorten it).
  There is no revocation list yet. `Principal.token_id` (the Biscuit revocation id) is the hook if
  one is needed.
- **Editing the audit trail.** Edits, deletions, reordering and insertions are detected; truncation
  is detected against a stored head. Someone with write access can still rewrite the *whole* chain
  from the start. Anchoring the head elsewhere is the defence. The orchestrator appends each case's
  head to `<cases_root>/audit_heads.jsonl` (outside the case directory, 0600, each entry HMAC'd
  with the audit digest key) and checks the log against every anchored head at the end of the run
  (`orchestrator.verify_audit_anchor`, `report.json.audit.anchor`). The chain hash itself stays
  unkeyed, and one digest key serves every case (per-case keys are not done).
- **Unaudited writes.** The gateway appends a `tool_intent` record before it forwards any write
  (`save_draft`, `memory_write`), and does not perform the write if that append fails. Readers
  that count tool calls use `type == "tool_call"` only.
- **Forged or changed role.** The role is a signed fact: the root's is signed by the root key and
  each hop's by its delegator. A holder can neither change its own role nor give itself one.
  An unsigned or unattributed role is ignored, which means deny by default.
- **PII in logs.** Events hold HMAC digests (keyed by default), not values. Span attributes are whatever
  the caller passes, so do not put raw memos or names in spans.
- **Out of scope:** a compromised gateway process or root key (they are the trust base), side
  channels, and availability. A failure fails closed: a malformed token, a Datalog time-out or an
  audit write error all deny.

## API

```python
from aml_triage.core.identity import Authority, attenuate, verify, AuthzError, AttenuationError

auth = Authority()  # data/keys/ (created on first use); Authority.ephemeral() for tests
tok = auth.mint_case_token(
    "case-7", "case_lead", tools={...}, accounts=None, ttl=timedelta(hours=1), read_only=False,
    role="case_lead",
)
lead = auth.agent_key("case_lead")  # per-agent Ed25519 key
t1 = auth.attenuate(
    tok,
    "transaction_analyst",
    tools={"account_summary"},
    read_only=True,
    ttl=timedelta(minutes=20),
    signer=lead,
    role="transaction_analyst",  # the child's role, signed by the delegator
)  # module-level attenuate(...) also works
p = auth.verify(
    t1,
    tool="account_summary",
    account="B1:A1",
    writes=False,
    case_id="case-7",
    agent_id="transaction_analyst",
)  # -> Principal
# Principal(agent_id, case_id, tools, accounts|None, read_only, expires_at, chain, hop_signed,
#           token_id, role|None)
auth.inspect(t1)  # signatures + scope only, for logging who a denied caller was
Authority.from_public_key(auth.public_key, auth.agent_public_keys)  # verify-only (gateway process)
```

Module-level `verify(token, *, tool, account, now=None, authority=None, writes=False, case_id=None,
agent_id=None)` and `attenuate(...)` use `default_authority()` (`data/keys/`) unless `authority=` is
given. `AuthzError.reason` is one of: `bad_token`, `bad_signature`, `malformed`, `expired`,
`case_mismatch`, `agent_mismatch`, `tool_not_allowed`, `account_not_allowed`, `read_only`,
`unsigned_hop`, `bad_hop_signature`, `role_changed`, `datalog_denied`.

```python
from aml_triage.core.audit import AuditLog, verify, tool_call_event, digest
from aml_triage.core.audit import load_or_create_digest_key

key = load_or_create_digest_key()  # data/keys/audit_digest.key, 0600, created on first use

log = AuditLog("outputs/case-7.audit.jsonl")
h = log.append(
    tool_call_event(
        case_id=...,
        agent_id=...,
        chain=[...],
        tool=...,
        args=args,
        decision="allow",
        policy_reasons=[...],
        result=result,
    )
)
seq, head = log.head()  # keep `head` somewhere else
verify(
    "outputs/case-7.audit.jsonl", expected_head=head
)  # VerifyResult(ok, n, first_bad_seq, reason)
```

```python
from aml_triage.core.tracing import init_tracing, span, shutdown_tracing

init_tracing("aml-gateway", "outputs/traces.jsonl")
with span("tool_call", case_id="case-7", tool="account_summary", decision="allow"):
    ...
shutdown_tracing()
```

**Notes for the gateway.**

- `verify` takes one `account`. For a tool with several account arguments, call it once per account
  (or once with `None` for tools that name no account).
- `accounts is None` in a `Principal` means any account *in the case*. The token cannot know which
  accounts belong to a case, so the gateway (or Cedar) must check that.
- `read_only` is enforced only when the caller passes `writes=True`. The gateway knows which tools
  write (the `ToolSpec.action` in `policy.py`), so it should pass `writes=(action != "read")`, or
  let Cedar deny writes when `principal.read_only` is set.
- Identifiers (agent, case, tool and account ids) must match `[A-Za-z0-9_.:@/-]{1,128}`.
  `<bank>:<account>` strings and ids like `transaction_analyst:case-7` are fine.
