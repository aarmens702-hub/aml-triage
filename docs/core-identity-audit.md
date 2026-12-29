# Core: identity, audit log, tracing (Mailo v2, phase 1)

Three modules under `src/aml_triage/core/` that the MCP gateway (`core/gateway.py`, Cedar in
`core/policy.py`) builds on. Plan (archived): `docs/archive/assistant-plan.md`.

| File | What it is | AgentCore piece it replaces |
| - | - | - |
| `core/identity.py` | Per-agent keys and per-hop attenuating capability tokens (Biscuit) | Identity |
| `core/audit.py` | Tamper-evident, hash-chained JSONL audit log | Observability (audit side) |
| `core/tracing.py` | OpenTelemetry SDK with a local JSONL span exporter | Observability (traces) |
| `tests/test_identity.py`, `test_audit.py`, `test_tracing.py` | the phase 1 tests | |
| `tests/test_identity_upgrades.py`, `test_audit_case_keys.py` | 42 tests for the upgrades below | |

Dependencies added (`uv add`): `biscuit-python>=0.4.0` (wheel for macOS arm64 + CPython 3.12) and
`opentelemetry-sdk>=1.46.1` (pulls `opentelemetry-semantic-conventions`).

## identity.py

**What it does.** A capability token is a [Biscuit](https://www.biscuitsec.org) signed with the root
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
signed by the registered key of `chain[i-1]`. So the delegation chain is authenticated: the transaction analyst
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
  verifies it outside the model. An injected transaction analyst cannot call `close_alert` or touch an account
  its token does not list, whatever it says.
- **Forged or edited token.** Every block is signed. Changing a byte, minting with another key, or
  appending a block that claims more scope all fail verification.
- **Agent impersonating another.** With signed hops, a forged delegation is rejected. A bearer
  token copied to another agent still works unless the gateway binds the connection to an agent and
  passes `verify(..., agent_id=...)`. The gateway should do that.
- **Long-lived stolen token.** Expiries are short (default 1 h; each hop can only shorten it).
  A per-case `RevocationList` (below) can also revoke a token, an agent or the whole case, once
  the gateway is given the file (see "Integration").
- **Stolen agent key.** With per-run keys (`run_keys`) an agent key lives only in the
  orchestrator's memory for one investigation and stops verifying when the run ends. Long-lived
  keys in `data/keys/agents/` are still accepted by an Authority that is not given the case's
  agent keyring.
- **Stolen or old root key.** `rotate_root_key()` replaces it; the old key verifies only for the
  grace period, and `retire_root_key(kid)` ends that at once, also in running gateways.
- **Editing the audit log.** Edits, deletions, reordering and insertions are detected; truncation
  is detected against a stored head. Someone with write access can still rewrite the *whole* chain
  from the start. Anchoring the head elsewhere is the defence. The orchestrator appends each case's
  head to `<cases_root>/audit_heads.jsonl` (outside the case directory, 0600, each entry HMAC'd
  with the audit digest key) and checks the log against every anchored head at the end of the run
  (`orchestrator.verify_audit_anchor`, `report.json.audit.anchor`). The chain hash itself stays
  unkeyed. Per-case digest keys now exist (`case_digest_key`, below) but are used only once the
  gateway passes them (see "Integration").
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
`unsigned_hop`, `bad_hop_signature`, `role_changed`, `datalog_denied`, and with the upgrades
`unknown_key`, `key_retired`, `revoked`, `revocation_unavailable`, `txn_mismatch`.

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

## Identity upgrades (swarm 3, 2026-12-29)

From `docs/research/component-upgrades.md` section 4. Every upgrade is opt-in: with no new
arguments, `Authority`, `mint_case_token`, `attenuate`, `verify`, `inspect`, `AgentKey`,
`AuditLog`, `tool_call_event` and `digest` behave as before (the phase 1 tests pass unchanged).
SPIFFE/SPIRE is skipped: one trusted orchestrator spawns every process locally, so there is
nothing to attest.

### Root keyring and rotation

`auth.rotate_root_key(grace=timedelta(hours=24))` (CLI: `python -m aml_triage.core.identity keys
rotate --grace-hours 24`) does the following:

- It writes `data/keys/keyring.json` with one entry per key: `{kid, public_key, status,
  not_before, not_after}`. `status` is `active`, `verify_only` or `retired`.
- The first rotation turns the existing `root.key` into kid 0. Each new key is
  `root-<kid>.key` (0600), and `root.pub` follows the active key.
- New tokens carry the kid as Biscuit's root key id. A token without one is checked against
  kid 0, so tokens minted before the first rotation keep working.
- The old key becomes `verify_only` until `now + grace`. After that, its tokens fail with
  `key_retired`. Pick a grace at least as long as the longest TTL in use (`root_ttl`).
- `retire_root_key(kid)` (CLI: `keys retire <kid>`) stops a key at once. The active key cannot
  be retired.

`keyring.json` is re-read whenever it changes, so a running gateway sees a rotation or a
retirement on its next call. A keyring that group or others can write is refused
(`KeyFileError`). The kid hint sits outside the signature, but it only chooses which key to try:
a token signed by a different key fails with `bad_signature`, and an unknown kid fails with
`unknown_key`. `Authority.from_keyring(path)` is the verify-only form, and `auth.root_keys` lists
the entries. Until the first rotation nothing changes on disk.

### Ephemeral per-run agent keys

```python
ring = AgentKeyring(case_dir / "keyring.json")
with auth.run_keys(run_id, keyring=ring) as rk:
    lead = rk.agent_key("case_lead")  # fresh Ed25519 key, in memory only
    ...                               # auth.agent_key("case_lead") now also returns it
# on exit: private halves dropped, public halves unregistered, keyring entries get ended_at
```

- The per-case keyring holds `{agent_id, public_key, fingerprint, run_id, registered_at,
  ended_at}`. It is 0600 and is replaced atomically under a lock file. It never holds a private
  key.
- A verifier built with `Authority(..., agent_keyring=path)` re-reads the file when it changes.
  For an agent the file names, only that agent's latest entry counts. An ended entry means no
  key, and the agent's long-lived `data/keys/agents/<id>.key` is not accepted in its place.
  Agents the file does not name fall back to the old keys.
- `ephemeral_agent_key()` and `discard_agent_key()` are the lower-level calls. `AgentKey.run_id`
  is set for run keys. Python cannot wipe memory, so "discarded" means that no reference is
  kept.

### Per-case revocation list

`RevocationList(case_dir / "revoked.jsonl")` (CLI: `python -m aml_triage.core.identity revoke
{token,agent,case} --file ... --case-id ... [--id ...]`) is an append-only JSONL file. Each entry
is 0600 and fsynced under `flock`, and it applies only to tokens of its own `case_id`.

| Entry | What it revokes |
| - | - |
| `revoke_token(case, token_id)` | Any token with a block whose revocation id is `token_id`. Revoking a hop's `Principal.token_id` revokes that hop and everything attenuated from it. Revoking the root's id revokes the whole tree. |
| `revoke_agent(case, agent_id)` | Every token whose `chain` names the agent: its own tokens and everything it delegated. |
| `revoke_case(case)` | Every token of the case with `iat` at or before the entry. A token with no `iat` is revoked whatever the time. |

`verify` checks the list after the expiry and binding checks and before the scope checks. The list
comes from `Authority(..., revocations=path)` or a per-call `verify(..., revocations=path)`.
`attenuate` refuses a revoked token. The file is re-read when it changes. A missing file means no
revocations. A corrupt or unreadable file fails closed with `revocation_unavailable`.
`Principal.revocation_ids` lists every block's id. `inspect` does not check revocation, so the
gateway can still log who a revoked caller was.

### Transaction-Token-shaped facts

`mint_case_token(..., txn=, purpose= (alias scope=), requesting_workload=, audience=,
request_context=, transaction_context=)` writes these facts into the authority block, signed by the root key, along
with an `iat` fact on every token. They are read only from block 0, so a hop block that restates
`txn(..)` or `scope(..)` is ignored, and a duplicate in block 0 is `malformed`.
`verify(..., txn=)` binds a call to one transaction (`txn_mismatch`).
`Principal.txn_token_claims()` returns the facts as a claim set.

Mapping to `draft-ietf-oauth-transaction-tokens-11` (2026-07-30, not an RFC). An earlier draft
renamed the purpose claim `purp` to `scope` (see `docs/standards.md`), so the fact is `scope`,
not the `purp` of the upgrades note. The Python argument is still called `purpose` (with `scope=`
as an alias), and `Principal.purpose` and `Principal.scope` return the same value.

| Draft claim | Required? | Here | Example |
| - | - | - | - |
| `txn` | REQUIRED | `txn("<run id>")` | `run-20261229-0017` |
| `sub` | REQUIRED | `case("<case id>")` (an alert has no end user; the case is the principal) | `case-7` |
| `scope` | REQUIRED | `scope("<purpose>")` | `aml_investigation` |
| `req_wl` | REQUIRED | `req_wl("<workload>")` | `orchestrator` |
| `aud` | REQUIRED | `aud("<trust domain>")` | `aml-triage` |
| `iat` | REQUIRED | `iat(<time>)` (always written) | mint time |
| `exp` | REQUIRED | `expires(<time>)` (and each hop's `hop_expires`, which can only shorten it) | +1 h |
| `rctx` | RECOMMENDED | `rctx("<key>", "<value>")` pairs | `trigger=alert`, `alert_tx=<hash>` |
| `tctx` | RECOMMENDED | `tctx("<key>", "<value>")` pairs (values are stringified) | `alert_id=17` |
| JWT header `kid` | SHOULD | Biscuit root key id | `1` |

The token's other parts map to existing standards as follows:

- **Each hop.** A hop is a narrower Txn-Token for the next workload. The draft would have the
  Transaction Token Service re-issue one; here the delegator appends a signed block offline.
- **The chain.** The chain matches nested RFC 8693 `act` claims.
- **Cedar.** Cedar plays the resource server's policy.

A real Txn-Token (a JWT, with `typ: txntoken+jwt`) is needed only at a trust-domain boundary,
which here means the A2A vendor demo. There, RFC 8693 exchange and RFC 10092 apply.

### Per-case audit digest keys (finding 9)

- **The key.** `case_digest_key(master, case_id)` is HKDF-SHA256 (RFC 5869) with
  `salt = "aml-triage/audit-digest/v1"` and `info = "aml-triage audit digest; case:<case_id>"`,
  32 bytes.
- **Events.** `tool_call_event(..., digest_key=master, per_case_digest=True)` digests with it and
  adds `"digest_scheme": "hkdf-sha256-case-v1"`. A caller that has already derived the key can
  pass it as `digest_key=` with `digest_scheme=CASE_DIGEST_SCHEME`. The digest prefix stays
  `hmac-sha256:`.
- **Unlinkability.** The same account queried in two cases now gives unrelated digests, so the
  logs alone no longer link the cases. The master-key holder can still re-derive every case key.
- **Crypto-erasure.** HKDF from the master key alone cannot be erased. For erasure,
  `load_or_create_case_salt(case_id)` makes a random 32-byte salt at
  `data/keys/case_salts/<case>.salt` (0600, outside the case directory), and
  `per_case_digest=True, case_salt=salt` records `hkdf-sha256-case-salted-v1`.
  `erase_case_salt(case_id)` at the end of retention makes that case's digests impossible to
  recompute. The hash chain still verifies, because it covers the digest strings, not the key.
- **Events for the audit log.** `key_registered_event(...)` records a run key's public half and
  fingerprint. `revocation_event(entry)` mirrors a revocation entry.

**Migration note.** No log is rewritten.

- An event without `digest_scheme` was digested with the master key, as before.
- An event with `hkdf-sha256-case-v1` was digested with `case_digest_key(master, event.case_id)`.
- An event with `-salted-v1` was digested with the case salt as well. It cannot be checked once
  the salt is erased.
- A case whose log spans the switch has both kinds. Compare digests only within one scheme.
- The anchored heads in `audit_heads.jsonl` stay MAC'd with the master key. They are cross-case
  by design and hold no argument digests.
- To check a digest from a new log, derive the case key first. Then
  `digest(value, key=case_digest_key(master, case_id))`.

### Integration (for M, Q and the integration lead)

**Gateway (M, `core/gateway.py`): applied** (W4a, 2026-12-29). Items 1 to 3 are live:
`--agent-keyring`, `--revocations`, `--txn`, and per-case digests on by default with
`--case-id` (`--no-per-case-digest` turns them off; `gateway.gateway_digest_key`). Item 4 (txn
facts in the Cedar context) is not done: no policy reads them yet. Item 5 holds as is
(`identity:<reason>`, e.g. `identity:revoked`). The orchestrator and integration lead parts below are W4b's.

1. Add `--agent-keyring PATH` and `--revocations PATH`, and pass them on:
   `identity.Authority(key_dir, require_signed_hops=..., agent_keyring=ns.agent_keyring,
   revocations=ns.revocations)`.
2. Per-case digests:
   - When `--case-id` is set, derive the key once at startup with
     `digest_key = audit.case_digest_key(read_digest_key(ns), ns.case_id)`, and give that to
     `Gateway(digest_key=...)`.
   - Add `digest_scheme=audit.CASE_DIGEST_SCHEME` to the extras of every `tool_call_event`.
     `Gateway._result_digest` already uses `self.digest_key`, so it follows.
   - Put this behind a `--per-case-digest` flag (or make it the default) so the existing
     prefix tests still pass. They do, because the prefix stays `hmac-sha256:`.
3. Optional: pass `txn=` to the verifier when the orchestrator gives `--txn`.
4. Optional: expose `principal.txn`, `principal.scope` and `principal.requesting_workload` in
   the Cedar context.
5. Map the new deny reasons into audit `policy_reasons`, as the existing ones are. `_who()`
   already swallows `inspect` errors, so a token whose root key was retired is still logged.

**Orchestrator (Q, `assistant/orchestrator.py`).**

1. In `_mint_root`:
   - Open `self._run_keys = auth.run_keys(run_id,
     keyring=identity.AgentKeyring(self.case_dir / "keyring.json"))`.
   - Replace `self._lead_key = auth.agent_key(A.CASE_LEAD)` with
     `self._run_keys.agent_key(A.CASE_LEAD)`.
   - Append `audit_mod.key_registered_event(case_id=..., agent_id=A.CASE_LEAD, public_key=...,
     run_id=run_id, role=A.CASE_LEAD)` to the case audit log.
   - Mint with `txn=run_id, scope="aml_investigation", requesting_workload="orchestrator",
     audience="aml-triage", request_context={"trigger": "alert", "alert_id": str(alert_id)}`
     (plus `alert_tx` when the alert's transaction hash is at hand). Guard this with the existing
     `_supports(auth.mint_case_token, "txn")` pattern so test fakes keep working.
2. In `_gateway_server`, add `--agent-keyring <case_dir>/keyring.json` and
   `--revocations <case_dir>/revoked.jsonl` (once M has the flags).
3. When a node's agent run finishes, revoke its hop with
   `RevocationList(case_dir / "revoked.jsonl").revoke_token(case_id, hop.token_id,
   reason="node ended")`, and audit it with `revocation_event(entry)`.
4. When the session is tainted and policy says stop, use `revoke_case(case_id, reason=...)`.
5. In the run's `finally`, call `self._run_keys.close()` and then revoke the root token's id.
6. Keep `_digest_key()` (the master key) for anchor MACs.
7. Once this is wired, the long-lived `data/keys/agents/*.key` files can be deleted.

**Integration lead (`workflow/*`, `service/*`).** Do the same as the orchestrator wherever the graph mints or
attenuates. The graph's node-end hook is the natural place for the per-node `revoke_token`.

**Not done.** A `root_kid` fact inside the signed block (the kid hint is enough, see above),
OAuth translation for internal hops, and an HSM or the macOS Keychain for the root key.
