"""Per-agent identities and per-hop attenuating capability tokens (Biscuit).

A case token is a Biscuit (https://www.biscuitsec.org) minted by the `Authority` with the root
Ed25519 key. Its authority block names the case, the first holder, the allowed tools and accounts,
the expiry and whether it is read-only, and carries Datalog checks that enforce those limits.

Every hand-off appends one block. A Biscuit block can only add checks: facts in a later block are
not visible to earlier blocks or to the authorizer, so no block can widen what an earlier block
allows. `attenuate` also refuses (with `AttenuationError`) any request that is not a subset, so
callers learn about mistakes early, but the guarantee comes from the token format itself.

A hop block may be a Biscuit third-party block signed by the delegating agent's own key
(`signer=`). The verifier then checks that block i was signed by the registered key of chain[i-1],
so the chain of delegators is authenticated, not just asserted. With
`Authority(require_signed_hops=True)` unsigned hops are rejected.

**Roles.** Each block may carry `role(i, "<role>")`, the role of that block's holder. The root
role is set at mint time and signed by the root key. A hop to the *same* agent may not change the
role. A hop to a *different* agent takes the role the delegator names at `attenuate(..., role=)`,
and that role counts only if the hop is signed by the delegator's registered key (`signer=`): an
unsigned hop to another agent carries no role, so the policy layer denies it by default.

`verify` runs both the Biscuit authorizer (cryptographic and Datalog checks) and a Python check
against the parsed `Principal`. A call is allowed only if both allow it.

**Upgrades (all opt-in; the defaults behave as before).**

- *Root keyring.* `Authority.rotate_root_key()` moves `data/keys/` to `keyring.json` with key ids
  (`kid`). New tokens carry the kid as Biscuit's root key id; the previous key stays verify-only
  for a grace period, and `retire_root_key(kid)` ends it. A token with no kid is checked against
  kid 0, the original `root.key`.
- *Ephemeral agent keys.* `Authority.run_keys(run_id, keyring=AgentKeyring(...))` hands out a fresh
  in-memory Ed25519 key per agent per run, registers the public halves in a per-case keyring file
  that gateways read, and drops the private halves when the run ends.
- *Revocation.* A per-case `RevocationList` (JSONL) revokes a token id (any block's revocation id,
  so everything derived from it), an agent (every token whose chain names it) or the whole case.
  `verify` checks it on every call when one is configured.
- *Transaction-Token facts.* `mint_case_token(..., txn=, purpose=, requesting_workload=, ...)`
  writes facts shaped like the claims of draft-ietf-oauth-transaction-tokens-11 into the authority
  block (see `docs/core-identity-audit.md` for the mapping).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import biscuit_auth as ba

__all__ = [
    "DEFAULT_KEY_DIR",
    "DEFAULT_ROTATION_GRACE",
    "DEFAULT_TTL",
    "MAX_HOPS",
    "AgentKey",
    "AgentKeyring",
    "AttenuationError",
    "Authority",
    "AuthzError",
    "IdentityError",
    "KeyFileError",
    "Principal",
    "RevocationList",
    "RootKeyInfo",
    "RunKeys",
    "attenuate",
    "default_authority",
    "peek_case_id",
    "verify",
]

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_KEY_DIR = REPO_ROOT / "data" / "keys"
DEFAULT_TTL = timedelta(hours=1)
# How long a rotated-out root key still verifies. It must cover the longest token TTL in use.
DEFAULT_ROTATION_GRACE = timedelta(hours=24)
MAX_HOPS = 16
ROOT_KEYRING = "keyring.json"
_ROOT_STATUSES = ("active", "verify_only", "retired")
# Biscuit's default authorizer time limit is 1 ms, which a loaded laptop can exceed. A time-out
# fails closed (deny), but we raise the limit so it does not deny spuriously.
_AUTHORIZER_MAX_TIME = timedelta(milliseconds=200)

# Identifiers (agent ids, case ids, tools, accounts) are limited to a safe character set. Biscuit's
# block_source() prints strings without escaping, and we parse it, so no quotes or newlines.
_ID_CHARS = r"[A-Za-z0-9_.:@/\-]{1,128}"
_ID_RE = re.compile(rf"^{_ID_CHARS}$")
_STR = rf'"({_ID_CHARS})"'
_DATE = r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)"


class IdentityError(Exception):
    """Base class for identity errors."""


class AttenuationError(IdentityError):
    """An attenuation tried to widen authority (or was otherwise invalid)."""


class AuthzError(IdentityError):
    """A token does not authorize the requested call.

    `reason` is a short machine-readable code; `detail` is a human-readable explanation.
    Codes: bad_token, bad_signature, malformed, expired, case_mismatch, agent_mismatch,
    tool_not_allowed, account_not_allowed, read_only, unsigned_hop, bad_hop_signature,
    role_changed, datalog_denied; and, with the opt-in upgrades, unknown_key, key_retired,
    revoked, revocation_unavailable, txn_mismatch.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Principal:
    """The effective authority of a token's current holder.

    `accounts is None` means "any account in the case": the gateway must still check that the
    account belongs to `case_id`. `chain` lists agent ids from the root holder to the current
    holder. `hop_signed[i]` says whether hop i+1 was signed by the delegator (chain[i]).
    `token_id` is the revocation id of the last block (unique per token, safe to log).
    `role` is the holder's signed role (None = no trusted role; policy denies by default).

    The remaining fields come from the authority block only (signed by the root key) and are
    None / empty for tokens minted without them. `revocation_ids` lists every block's revocation
    id (root first); `root_kid` is the root key id the token was checked against (None for a
    legacy single-key Authority). `txn`, `purpose`, `requesting_workload`, `audience`,
    `issued_at`, `request_context` and `transaction_context` are the Transaction-Token-shaped
    facts (`txn_token_claims()` returns them as a draft-11 claim set).
    """

    agent_id: str
    case_id: str
    tools: frozenset[str]
    accounts: frozenset[str] | None
    read_only: bool
    expires_at: datetime
    chain: tuple[str, ...]
    hop_signed: tuple[bool, ...] = ()
    token_id: str = ""
    role: str | None = None
    revocation_ids: tuple[str, ...] = ()
    root_kid: int | None = None
    txn: str | None = None
    purpose: str | None = None
    requesting_workload: str | None = None
    audience: str | None = None
    issued_at: datetime | None = None
    request_context: tuple[tuple[str, str], ...] = ()
    transaction_context: tuple[tuple[str, str], ...] = ()

    @property
    def scope(self) -> str | None:
        """The Txn-Token `scope` claim (the transaction's purpose); same as `purpose`."""
        return self.purpose

    def txn_token_claims(self) -> dict[str, Any]:
        """The token's facts as a draft-ietf-oauth-transaction-tokens-11 claim set (a JSON-able
        dict; absent claims are omitted). `sub` is the case: there is no end user behind an
        alert-triggered investigation, the case is the transaction's principal."""
        claims: dict[str, Any] = {
            "txn": self.txn,
            "sub": self.case_id,
            "scope": self.purpose,
            "req_wl": self.requesting_workload,
            "aud": self.audience,
            "iat": None if self.issued_at is None else int(self.issued_at.timestamp()),
            "exp": int(self.expires_at.timestamp()),
            "rctx": dict(self.request_context) or None,
            "tctx": dict(self.transaction_context) or None,
        }
        return {k: v for k, v in claims.items() if v is not None}


@dataclass(frozen=True)
class AgentKey:
    """An agent's own Ed25519 keypair, used to sign the hops it delegates.

    `run_id` is set for an ephemeral (per-run, in-memory) key and None for a long-lived key."""

    agent_id: str
    keypair: ba.KeyPair
    run_id: str | None = None

    @property
    def public_key(self) -> str:
        return str(self.keypair.public_key)


@dataclass(frozen=True)
class RootKeyInfo:
    """One entry of the root keyring (public information only). `not_before` is informational
    (when the key became active); `not_after` ends a verify-only key's grace period."""

    kid: int
    public_key: str
    status: str  # active | verify_only | retired
    not_before: datetime | None = None
    not_after: datetime | None = None

    def usable(self, now: datetime) -> bool:
        if self.status == "retired":
            return False
        return not (self.status == "verify_only" and self.not_after and now > self.not_after)


@dataclass(frozen=True)
class _BlockScope:
    holder: str
    tools: frozenset[str]
    accounts: frozenset[str] | None
    read_only: bool
    expires_at: datetime
    case_id: str | None = None
    role: str | None = None
    # authority block only: Transaction-Token-shaped facts
    txn: dict[str, Any] = field(default_factory=dict)


# Transaction-Token facts in the authority block: (fact name, Principal field).
_TXN_SINGLE = (
    ("txn", "txn"),
    ("scope", "purpose"),  # the draft's `scope` (formerly `purp`): the transaction's purpose
    ("req_wl", "requesting_workload"),
    ("aud", "audience"),
)
_TXN_PAIRS = (("rctx", "request_context"), ("tctx", "transaction_context"))


# --------------------------------------------------------------------------- helpers


def _check_id(value: str, what: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ValueError(f"invalid {what} {value!r}: must match {_ID_RE.pattern}")
    return value


def _ids(values: Iterable[str], what: str) -> frozenset[str]:
    if isinstance(values, str):
        raise TypeError(f"{what} must be a collection of strings, not a string")
    return frozenset(_check_id(v, what) for v in values)


def _utc(now: datetime | None) -> datetime:
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("datetimes must be timezone-aware")
    return now.astimezone(UTC)


def _floor_s(dt: datetime) -> datetime:
    """Biscuit dates have second resolution. Flooring never extends an expiry."""
    return dt.astimezone(UTC).replace(microsecond=0)


def _write_secret(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text + "\n")
        f.flush()
        os.fsync(f.fileno())


class KeyFileError(Exception):
    """A private key file is readable by group or others (docs/security-review.md, finding 11)."""


def _read_private_key(path: Path) -> ba.KeyPair:
    """Load a private key file, refusing one that group or others can read."""
    if path.stat().st_mode & 0o077:
        raise KeyFileError(f"{path} must be private (chmod 600)")
    return ba.KeyPair.from_private_key(ba.PrivateKey(path.read_text().strip()))


def _load_or_create_keypair(path: Path) -> ba.KeyPair:
    if path.exists():
        return _read_private_key(path)
    kp = ba.KeyPair()
    try:
        _write_secret(path, str(kp.private_key))
    except FileExistsError:  # another process created it first
        return _read_private_key(path)
    return kp


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _utc(dt).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_iso(s: str | None) -> datetime | None:
    if s is None:
        return None
    return _utc(datetime.fromisoformat(s.replace("Z", "+00:00")))


@contextlib.contextmanager
def _locked(path: Path, mode: int = fcntl.LOCK_EX) -> Iterator[None]:
    """An advisory lock on `<path>.lock` (the data file itself is replaced atomically)."""
    lock = path.with_name(path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _write_json_atomic(path: Path, obj: Any) -> None:
    """Write JSON to a 0600 temp file, fsync it, and rename it over `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read_json_trusted(path: Path) -> Any:
    """Read a JSON file that decides what verifies; refuse one that group or others can write."""
    if path.stat().st_mode & 0o022:
        raise KeyFileError(f"{path} must not be writable by group or others")
    return json.loads(path.read_text())


def _file_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _fingerprint(public_key: str) -> str:
    return hashlib.sha256(public_key.encode("ascii")).hexdigest()[:16]


def _root_key_file(key_dir: Path, kid: int) -> Path:
    return key_dir / ("root.key" if kid == 0 else f"root-{kid}.key")


def _parse_root_keyring(obj: Any) -> dict[int, RootKeyInfo]:
    try:
        keys = obj["keys"]
        out: dict[int, RootKeyInfo] = {}
        for e in keys:
            kid = int(e["kid"])
            status = str(e["status"])
            if status not in _ROOT_STATUSES or kid in out or kid < 0:
                raise ValueError(f"bad keyring entry {e!r}")
            ba.PublicKey(str(e["public_key"]))  # validates
            out[kid] = RootKeyInfo(
                kid=kid,
                public_key=str(e["public_key"]),
                status=status,
                not_before=_parse_iso(e.get("not_before")),
                not_after=_parse_iso(e.get("not_after")),
            )
    except (KeyError, TypeError, ValueError) as e:
        raise IdentityError(f"root keyring is malformed: {e}") from e
    if sum(1 for k in out.values() if k.status == "active") > 1:
        raise IdentityError("root keyring has more than one active key")
    return out


def _dump_root_keyring(keys: Mapping[int, RootKeyInfo]) -> dict[str, Any]:
    return {
        "version": 1,
        "keys": [
            {
                "kid": k.kid,
                "public_key": k.public_key,
                "status": k.status,
                "not_before": _iso(k.not_before),
                "not_after": _iso(k.not_after),
            }
            for k in sorted(keys.values(), key=lambda k: k.kid)
        ],
    }


def _parse_block(src: str, index: int) -> _BlockScope:
    """Parse one of our blocks. Unknown lines are ignored; missing or duplicate required facts
    raise AuthzError("malformed"). Ignoring lines can only make the parsed scope narrower."""
    p = "" if index == 0 else "hop_"
    holders: list[tuple[int, str]] = []
    roles: list[tuple[int, str]] = []
    cases: list[str] = []
    expires: list[str] = []
    read_only: list[str] = []
    tools: set[str] = set()
    accounts: set[str] = set()
    limited = False
    singles: dict[str, list[str]] = {name: [] for name, _ in _TXN_SINGLE}
    pairs: dict[str, list[tuple[str, str]]] = {name: [] for name, _ in _TXN_PAIRS}
    iats: list[str] = []
    for line in src.splitlines():
        line = line.strip()
        if index == 0 and (m := re.fullmatch(r"([a-z_]+)\(" + _STR + r"\);", line)):
            if m[1] in singles:
                singles[m[1]].append(m[2])
                continue
        if index == 0 and (m := re.fullmatch(rf"([a-z_]+)\({_STR}, {_STR}\);", line)):
            if m[1] in pairs:
                pairs[m[1]].append((m[2], m[3]))
                continue
        if index == 0 and (m := re.fullmatch(rf"iat\({_DATE}\);", line)):
            iats.append(m[1])
            continue
        if m := re.fullmatch(rf"holder\((\d+), {_STR}\);", line):
            holders.append((int(m[1]), m[2]))
        elif m := re.fullmatch(rf"role\((\d+), {_STR}\);", line):
            roles.append((int(m[1]), m[2]))
        elif m := re.fullmatch(rf"{p}tool\({_STR}\);", line):
            tools.add(m[1])
        elif m := re.fullmatch(rf"{p}account\({_STR}\);", line):
            accounts.add(m[1])
            limited = True
        elif re.fullmatch(rf"{p}account_limited\(true\);", line):
            limited = True
        elif m := re.fullmatch(rf"{p}expires\({_DATE}\);", line):
            expires.append(m[1])
        elif m := re.fullmatch(rf"{p}read_only\((true|false)\);", line):
            read_only.append(m[1])
        elif index == 0 and (m := re.fullmatch(rf"case\({_STR}\);", line)):
            cases.append(m[1])
    if len(holders) != 1 or holders[0][0] != index:
        raise AuthzError("malformed", f"block {index}: expected exactly one holder({index}, ..)")
    if len(roles) > 1 or (roles and roles[0][0] != index):
        raise AuthzError("malformed", f"block {index}: expected at most one role({index}, ..)")
    if len(expires) != 1 or len(read_only) != 1:
        raise AuthzError("malformed", f"block {index}: missing or duplicate expiry/read_only")
    if index == 0 and len(cases) != 1:
        raise AuthzError("malformed", "authority block: expected exactly one case(..)")
    txn: dict[str, Any] = {}
    for name, attr in _TXN_SINGLE:
        if len(singles[name]) > 1:
            raise AuthzError("malformed", f"authority block: duplicate {name}(..)")
        if singles[name]:
            txn[attr] = singles[name][0]
    for name, attr in _TXN_PAIRS:
        keys = [k for k, _ in pairs[name]]
        if len(keys) != len(set(keys)):
            raise AuthzError("malformed", f"authority block: duplicate {name} key")
        if pairs[name]:
            txn[attr] = tuple(sorted(pairs[name]))
    if len(iats) > 1:
        raise AuthzError("malformed", "authority block: duplicate iat(..)")
    if iats:
        txn["issued_at"] = datetime.strptime(iats[0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return _BlockScope(
        holder=holders[0][1],
        tools=frozenset(tools),
        accounts=frozenset(accounts) if limited else None,
        read_only=read_only[0] == "true",
        expires_at=datetime.strptime(expires[0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC),
        case_id=cases[0] if index == 0 else None,
        role=roles[0][1] if roles else None,
        txn=txn,
    )


def _scope_code(builder: ba.BiscuitBuilder | ba.BlockBuilder, prefix: str, scope: _BlockScope):
    """Add facts and checks describing `scope` to a builder. Values go in as parameters."""
    p = prefix
    for t in sorted(scope.tools):
        builder.add_fact(ba.Fact(f"{p}tool({{t}})", {"t": t}))
    if scope.accounts is not None:
        builder.add_fact(ba.Fact(f"{p}account_limited(true)"))
        for a in sorted(scope.accounts):
            builder.add_fact(ba.Fact(f"{p}account({{a}})", {"a": a}))
    builder.add_fact(ba.Fact(f"{p}expires({{e}})", {"e": scope.expires_at}))
    builder.add_fact(ba.Fact(f"{p}read_only({{r}})", {"r": scope.read_only}))
    builder.add_check(ba.Check("check if time($t), $t <= {e}", {"e": scope.expires_at}))
    builder.add_check(ba.Check(f"check if operation($op), {p}tool($op)"))
    if scope.accounts is not None:
        builder.add_check(ba.Check(f"check if no_account(true) or account_req($a), {p}account($a)"))
    if scope.read_only:
        builder.add_check(ba.Check("check if write(false)"))


# --------------------------------------------------------------------------- per-case files


class AgentKeyring:
    """Public halves of the ephemeral agent keys of a case (`cases/<id>/keyring.json`).

    The orchestrator writes it (`register`, `end_run`); each gateway reads it to learn which key
    signs for which agent. For an agent the file names, only the *latest* entry counts, and an
    ended entry means "no key": hops it signed no longer verify, and a long-lived on-disk key
    for the same agent id is not accepted in its place. Agents the file does not name fall back
    to the Authority's other registered keys.

    Format: `{"version": 1, "keys": [{"agent_id", "public_key", "fingerprint", "run_id",
    "registered_at", "ended_at"}]}`, mode 0600, replaced atomically under a lock file.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._sig: tuple[int, int, int] | None = None
        self._entries: list[dict[str, Any]] = []

    def entries(self) -> list[dict[str, Any]]:
        sig = _file_sig(self.path)
        if sig is None:
            self._sig, self._entries = None, []
        elif sig != self._sig:
            try:
                obj = _read_json_trusted(self.path)
                entries = list(obj["keys"])
                for e in entries:
                    _check_id(e["agent_id"], "agent_id")
                    ba.PublicKey(e["public_key"])
            except KeyFileError:
                raise
            except Exception as e:
                raise IdentityError(f"agent keyring {self.path} is malformed: {e}") from e
            self._sig, self._entries = sig, entries
        return [dict(e) for e in self._entries]

    def snapshot(self) -> tuple[dict[str, str], frozenset[str]]:
        """(agent_id -> current public key, every agent id the file names)."""
        latest: dict[str, dict[str, Any]] = {}
        for e in self.entries():
            latest[e["agent_id"]] = e
        pubs = {a: e["public_key"] for a, e in latest.items() if not e.get("ended_at")}
        return pubs, frozenset(latest)

    def _update(self, fn) -> None:
        with _locked(self.path):
            self._sig = None
            entries = self.entries()
            fn(entries)
            _write_json_atomic(self.path, {"version": 1, "keys": entries})
            self._sig = None

    def register(
        self, agent_id: str, public_key: str, *, run_id: str, now: datetime | None = None
    ) -> dict[str, Any]:
        _check_id(agent_id, "agent_id")
        _check_id(run_id, "run_id")
        ba.PublicKey(public_key)
        entry = {
            "agent_id": agent_id,
            "public_key": public_key,
            "fingerprint": _fingerprint(public_key),
            "run_id": run_id,
            "registered_at": _iso(_utc(now)),
            "ended_at": None,
        }
        self._update(lambda es: es.append(entry))
        return dict(entry)

    def end_run(self, run_id: str, *, now: datetime | None = None) -> int:
        """Mark every open entry of `run_id` ended. Returns how many were ended."""
        stamp = _iso(_utc(now))
        n = 0

        def fn(es: list[dict[str, Any]]) -> None:
            nonlocal n
            for e in es:
                if e.get("run_id") == run_id and not e.get("ended_at"):
                    e["ended_at"] = stamp
                    n += 1

        self._update(fn)
        return n


class RevocationList:
    """A per-case revocation list (`cases/<id>/revoked.jsonl`), checked by `verify`.

    Each line is one entry: `{"kind": "token" | "agent" | "case", "case_id", "token_id"? ,
    "agent_id"?, "at", "reason"}`. An entry applies only to tokens of its `case_id`.

    - `token`: revokes any token one of whose blocks has this revocation id, so revoking a hop's
      `token_id` revokes that hop and everything attenuated from it, and revoking the root
      token's id revokes the whole tree.
    - `agent`: revokes every token whose delegation chain names the agent (its own tokens and
      everything it delegated).
    - `case`: revokes every token of the case issued at or before `at` (tokens without an `iat`
      fact are revoked whatever `at` is).

    The file is re-read when it changes. A missing file means no revocations; an unreadable or
    corrupt one fails closed (`revocation_unavailable`). Short expiry stays the main control.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._sig: tuple[int, int, int] | None = None
        self._entries: list[dict[str, Any]] = []

    def entries(self) -> list[dict[str, Any]]:
        sig = _file_sig(self.path)
        if sig is None:
            self._sig, self._entries = None, []
            return []
        if sig != self._sig:
            entries = []
            try:
                with open(self.path, "rb") as f:
                    fcntl.flock(f.fileno(), fcntl.LOCK_SH)
                    try:
                        data = f.read()
                    finally:
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                for raw in data.splitlines():
                    if not raw.strip():
                        continue
                    e = json.loads(raw)
                    if not isinstance(e, dict) or e.get("kind") not in ("token", "agent", "case"):
                        raise ValueError(f"bad entry {e!r}")
                    if not isinstance(e.get("case_id"), str):
                        raise ValueError(f"entry without case_id {e!r}")
                    e["_at"] = _parse_iso(e.get("at"))
                    entries.append(e)
            except (OSError, ValueError) as e:
                raise AuthzError("revocation_unavailable", f"{self.path}: {e}") from e
            self._sig, self._entries = sig, entries
        return self._entries

    def _append(self, entry: dict[str, Any]) -> dict[str, Any]:
        _check_id(entry["case_id"], "case_id")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                f.write(json.dumps(entry, sort_keys=True).encode("utf-8") + b"\n")
                f.flush()
                os.fsync(f.fileno())
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        self._sig = None
        return entry

    def revoke_token(
        self, case_id: str, token_id: str, *, reason: str = "", now: datetime | None = None
    ) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-f]{16,256}", token_id or ""):
            raise ValueError(f"invalid token_id {token_id!r}")
        return self._append(
            {"kind": "token", "case_id": case_id, "token_id": token_id,
             "at": _iso(_utc(now)), "reason": reason}
        )  # fmt: skip

    def revoke_agent(
        self, case_id: str, agent_id: str, *, reason: str = "", now: datetime | None = None
    ) -> dict[str, Any]:
        _check_id(agent_id, "agent_id")
        return self._append(
            {"kind": "agent", "case_id": case_id, "agent_id": agent_id,
             "at": _iso(_utc(now)), "reason": reason}
        )  # fmt: skip

    def revoke_case(
        self, case_id: str, *, reason: str = "", now: datetime | None = None
    ) -> dict[str, Any]:
        return self._append(
            {"kind": "case", "case_id": case_id, "at": _iso(_utc(now)), "reason": reason}
        )

    def check(self, p: Principal) -> None:
        """Raise AuthzError("revoked") if an entry covers `p`."""
        ids = set(p.revocation_ids or ((p.token_id,) if p.token_id else ()))
        for e in self.entries():
            if e["case_id"] != p.case_id:
                continue
            kind = e["kind"]
            if kind == "token" and e.get("token_id") in ids:
                hit = f"token {str(e['token_id'])[:16]}.. revoked"
            elif kind == "agent" and e.get("agent_id") in p.chain:
                hit = f"agent {e['agent_id']!r} revoked"
            elif kind == "case" and (
                p.issued_at is None or e["_at"] is None or p.issued_at <= e["_at"]
            ):
                hit = "every token of the case revoked"
            else:
                continue
            reason = e.get("reason") or ""
            raise AuthzError("revoked", hit + (f" ({reason})" if reason else ""))


def _as_revocations(r: RevocationList | Path | str | None) -> RevocationList | None:
    if r is None or isinstance(r, RevocationList):
        return r
    return RevocationList(r)


def _as_agent_keyring(k: AgentKeyring | Path | str | None) -> AgentKeyring | None:
    if k is None or isinstance(k, AgentKeyring):
        return k
    return AgentKeyring(k)


class RunKeys:
    """The ephemeral agent keys of one run (one investigation). Use as a context manager:

        with auth.run_keys("run-1", keyring=AgentKeyring(case_dir / "keyring.json")) as rk:
            lead = rk.agent_key("case_lead")   # fresh, in memory, public half registered

    On exit (or `close()`) the private halves are dropped from the Authority, their public
    halves are unregistered from it, and the keyring entries are marked ended. Python cannot
    wipe memory, so "discarded" means no reference is kept; nothing is ever written to disk.
    """

    def __init__(self, authority: Authority, run_id: str, keyring: AgentKeyring | None) -> None:
        self.authority = authority
        self.run_id = _check_id(run_id, "run_id")
        self.keyring = keyring
        self._keys: dict[str, AgentKey] = {}
        self.closed = False

    def agent_key(self, agent_id: str, *, now: datetime | None = None) -> AgentKey:
        if self.closed:
            raise IdentityError(f"run {self.run_id!r} has ended")
        if agent_id not in self._keys:
            self._keys[agent_id] = self.authority.ephemeral_agent_key(
                agent_id, run_id=self.run_id, keyring=self.keyring, now=now
            )
        return self._keys[agent_id]

    @property
    def public_keys(self) -> dict[str, str]:
        return {a: k.public_key for a, k in self._keys.items()}

    def close(self, *, now: datetime | None = None) -> None:
        if self.closed:
            return
        self.closed = True
        for agent_id, key in self._keys.items():
            self.authority.discard_agent_key(agent_id, key)
        if self.keyring is not None:
            self.keyring.end_run(self.run_id, now=now)
        self._keys.clear()

    def __enter__(self) -> RunKeys:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# --------------------------------------------------------------------------- Authority


class Authority:
    """Holds the root keypair(s) and the agents' public keys; mints, attenuates and verifies.

    Keys live under `key_dir` (default `data/keys/`, which is gitignored):
    `root.key` (private, 0600), `root.pub`, and `agents/<agent_id>.key` for agent keys.
    After the first `rotate_root_key()` there is also `keyring.json` (kid, public key, status,
    not_before, not_after for every root key) and `root-<kid>.key` for each rotated-in key;
    `root.key` stays as kid 0.

    Optional: `agent_keyring=` (a per-case `AgentKeyring` of ephemeral agent keys, re-read when
    it changes) and `revocations=` (a per-case `RevocationList`, checked on every `verify`).
    """

    def __init__(
        self,
        key_dir: Path | str | None = None,
        *,
        require_signed_hops: bool = False,
        agent_keyring: AgentKeyring | Path | str | None = None,
        revocations: RevocationList | Path | str | None = None,
        _keypair: ba.KeyPair | None = None,
        _public_key: ba.PublicKey | None = None,
        _agent_public_keys: Mapping[str, str] | None = None,
        _root_keyring_path: Path | None = None,
    ) -> None:
        self.require_signed_hops = require_signed_hops
        self.key_dir: Path | None = None
        self.agent_keyring = _as_agent_keyring(agent_keyring)
        self.revocations = _as_revocations(revocations)
        self._agent_keys: dict[str, AgentKey] = {}
        self._agent_pubs: dict[str, str] = dict(_agent_public_keys or {})
        # Root keys. Legacy mode (no keyring.json): one key, kid 0, tokens carry no kid.
        self._roots: dict[int, RootKeyInfo] = {}
        self._root_pairs: dict[int, ba.KeyPair] = {}
        self._keyring_mode = False
        self._keyring_path: Path | None = _root_keyring_path
        self._keyring_sig: tuple[int, int, int] | None = None
        self._active_kid: int | None = None
        if _root_keyring_path is not None:  # verify-only, from a keyring file
            self._reload_roots(force=True)
            return
        if _keypair is not None or _public_key is not None:
            pub = _public_key or _keypair.public_key  # type: ignore[union-attr]
            self._set_legacy_root(pub, _keypair)
            return
        self.key_dir = Path(key_dir) if key_dir is not None else DEFAULT_KEY_DIR
        keyring = self.key_dir / ROOT_KEYRING
        if keyring.exists():
            self._keyring_path = keyring
            self._reload_roots(force=True)
        else:
            kp = _load_or_create_keypair(self.key_dir / "root.key")
            self._set_legacy_root(kp.public_key, kp)
            pub_path = self.key_dir / "root.pub"
            if not pub_path.exists():
                pub_path.write_text(str(kp.public_key) + "\n")
        agents_dir = self.key_dir / "agents"
        if agents_dir.is_dir():
            for f in sorted(agents_dir.glob("*.key")):
                kp = _read_private_key(f)
                agent_id = unquote(f.stem)
                self._agent_keys[agent_id] = AgentKey(agent_id, kp)
                self._agent_pubs[agent_id] = str(kp.public_key)

    # ---- root keys

    def _set_legacy_root(self, pub: ba.PublicKey, kp: ba.KeyPair | None) -> None:
        self._roots = {0: RootKeyInfo(0, str(pub), "active")}
        self._root_pairs = {0: kp} if kp is not None else {}
        self._active_kid = 0
        self._keyring_mode = False

    def _reload_roots(self, *, force: bool = False) -> None:
        """(Re)read keyring.json if it changed, so a rotation or retirement made by another
        process takes effect here too."""
        path = self._keyring_path
        if path is None:
            return
        sig = _file_sig(path)
        if not force and sig == self._keyring_sig:
            return
        if sig is None:
            raise IdentityError(f"root keyring {path} has disappeared")
        roots = _parse_root_keyring(_read_json_trusted(path))
        active = [k.kid for k in roots.values() if k.status == "active"]
        pairs: dict[int, ba.KeyPair] = {}
        if self.key_dir is not None and active:
            kid = active[0]
            kp = self._root_pairs.get(kid)
            if kp is None:
                with contextlib.suppress(FileNotFoundError):  # absent: this copy is verify-only
                    kp = _read_private_key(_root_key_file(self.key_dir, kid))
            if kp is not None:
                if str(kp.public_key) != roots[kid].public_key:
                    raise IdentityError(f"root key file for kid {kid} does not match keyring")
                pairs[kid] = kp
        self._roots, self._root_pairs, self._keyring_sig = roots, pairs, sig
        self._active_kid = active[0] if active else None
        self._keyring_mode = True

    def _save_roots(self) -> None:
        if self.key_dir is None:
            return  # in-memory authority
        path = self.key_dir / ROOT_KEYRING
        _write_json_atomic(path, _dump_root_keyring(self._roots))
        self._keyring_path = path
        self._keyring_sig = _file_sig(path)
        if self._active_kid is not None:  # root.pub follows the key new tokens are signed with
            tmp = self.key_dir / ".root.pub.tmp"
            tmp.write_text(self._roots[self._active_kid].public_key + "\n")
            os.replace(tmp, self.key_dir / "root.pub")

    def _keyring_lock(self):
        if self.key_dir is None:
            return contextlib.nullcontext()
        return _locked(self.key_dir / ROOT_KEYRING)

    @property
    def root_keys(self) -> list[RootKeyInfo]:
        """Every root key (public information), oldest first."""
        self._reload_roots()
        return [self._roots[k] for k in sorted(self._roots)]

    @property
    def active_kid(self) -> int | None:
        self._reload_roots()
        return self._active_kid

    def rotate_root_key(
        self, *, grace: timedelta = DEFAULT_ROTATION_GRACE, now: datetime | None = None
    ) -> int:
        """Make a new active root key and return its kid. The previous active key becomes
        verify-only until `now + grace` (pick a grace at least as long as the longest token TTL
        in use), then stops verifying. The first rotation turns a legacy `root.key` into kid 0
        of `keyring.json`. Later tokens carry the new kid."""
        if not self._root_pairs:
            raise IdentityError("this Authority is verify-only and cannot rotate keys")
        if grace < timedelta(0):
            raise ValueError("grace must not be negative")
        now = _utc(now)
        with self._keyring_lock():
            self._reload_roots()
            new_kid = max(self._roots) + 1
            kp = ba.KeyPair()
            if self.key_dir is not None:
                _write_secret(_root_key_file(self.key_dir, new_kid), str(kp.private_key))
            roots = dict(self._roots)
            if self._active_kid is not None:
                old = roots[self._active_kid]
                roots[old.kid] = RootKeyInfo(
                    old.kid, old.public_key, "verify_only", old.not_before, now + grace
                )
            roots[new_kid] = RootKeyInfo(new_kid, str(kp.public_key), "active", now, None)
            self._roots = roots
            self._root_pairs = {new_kid: kp}
            self._active_kid = new_kid
            self._keyring_mode = True
            self._save_roots()
        return new_kid

    def retire_root_key(self, kid: int) -> None:
        """Stop accepting tokens signed by root key `kid` (before its grace period ends). The
        active key cannot be retired; rotate first."""
        with self._keyring_lock():
            self._reload_roots()
            if kid not in self._roots:
                raise IdentityError(f"no root key with kid {kid}")
            if kid == self._active_kid:
                raise IdentityError("cannot retire the active root key; rotate first")
            k = self._roots[kid]
            self._roots = {**self._roots, kid: RootKeyInfo(
                kid, k.public_key, "retired", k.not_before, k.not_after
            )}  # fmt: skip
            self._keyring_mode = True
            self._save_roots()

    # ---- constructors

    @classmethod
    def ephemeral(cls, *, require_signed_hops: bool = False) -> Authority:
        """An in-memory authority (nothing written to disk). For tests and demos."""
        return cls(require_signed_hops=require_signed_hops, _keypair=ba.KeyPair())

    @classmethod
    def from_public_key(
        cls,
        public_key: str,
        agent_public_keys: Mapping[str, str] | None = None,
        *,
        require_signed_hops: bool = False,
        agent_keyring: AgentKeyring | Path | str | None = None,
        revocations: RevocationList | Path | str | None = None,
    ) -> Authority:
        """A verify-only authority (cannot mint). `public_key` is `str(PublicKey)`,
        e.g. the contents of `data/keys/root.pub`."""
        return cls(
            require_signed_hops=require_signed_hops,
            agent_keyring=agent_keyring,
            revocations=revocations,
            _public_key=ba.PublicKey(public_key.strip()),
            _agent_public_keys=agent_public_keys,
        )

    @classmethod
    def from_keyring(
        cls,
        keyring_path: Path | str,
        agent_public_keys: Mapping[str, str] | None = None,
        *,
        require_signed_hops: bool = False,
        agent_keyring: AgentKeyring | Path | str | None = None,
        revocations: RevocationList | Path | str | None = None,
    ) -> Authority:
        """A verify-only authority over every usable key in a root `keyring.json` (re-read
        when it changes, so rotations and retirements reach a running verifier)."""
        return cls(
            require_signed_hops=require_signed_hops,
            agent_keyring=agent_keyring,
            revocations=revocations,
            _agent_public_keys=agent_public_keys,
            _root_keyring_path=Path(keyring_path),
        )

    @property
    def public_key(self) -> str:
        """The active root public key (the one new tokens are signed with)."""
        self._reload_roots()
        if self._active_kid is None:
            raise IdentityError("the root keyring has no active key")
        return self._roots[self._active_kid].public_key

    # ---- agent identities

    def agent_key(self, agent_id: str) -> AgentKey:
        """Load or create an agent's own keypair and register its public key. Returns the
        current ephemeral key instead if one is registered for this agent."""
        _check_id(agent_id, "agent_id")
        if agent_id in self._agent_keys:
            return self._agent_keys[agent_id]
        if self.key_dir is not None:
            fname = quote(agent_id, safe="") + ".key"  # ':' and '/' are percent-encoded
            kp = _load_or_create_keypair(self.key_dir / "agents" / fname)
        else:
            kp = ba.KeyPair()
        key = AgentKey(agent_id, kp)
        self._agent_keys[agent_id] = key
        self._agent_pubs[agent_id] = key.public_key
        return key

    def ephemeral_agent_key(
        self,
        agent_id: str,
        *,
        run_id: str | None = None,
        keyring: AgentKeyring | Path | str | None = None,
        now: datetime | None = None,
    ) -> AgentKey:
        """A fresh in-memory Ed25519 key for `agent_id`, never written to disk. Its public half
        is registered here (replacing any other key for the agent in this Authority) and, if a
        keyring is given, appended to it so gateway processes can check the hops it signs.
        Prefer `run_keys()`, which also discards the keys when the run ends."""
        _check_id(agent_id, "agent_id")
        run_id = _check_id(run_id, "run_id") if run_id is not None else None
        key = AgentKey(agent_id, ba.KeyPair(), run_id=run_id)
        ring = _as_agent_keyring(keyring)
        if ring is not None:
            ring.register(agent_id, key.public_key, run_id=run_id or "adhoc", now=now)
        self._agent_keys[agent_id] = key
        self._agent_pubs[agent_id] = key.public_key
        return key

    def discard_agent_key(self, agent_id: str, key: AgentKey | None = None) -> None:
        """Drop an agent's private key from this Authority and unregister its public key, so
        hops it signed no longer verify here. With `key`, only if that is the current key."""
        cur = self._agent_keys.get(agent_id)
        if key is not None and cur is not None and cur.public_key != key.public_key:
            return
        self._agent_keys.pop(agent_id, None)
        if key is None or self._agent_pubs.get(agent_id) == key.public_key:
            self._agent_pubs.pop(agent_id, None)

    def run_keys(self, run_id: str, *, keyring: AgentKeyring | Path | str | None = None) -> RunKeys:
        """Ephemeral agent keys for one run; see `RunKeys`."""
        return RunKeys(self, run_id, _as_agent_keyring(keyring))

    def register_agent_public_key(self, agent_id: str, public_key: str) -> None:
        _check_id(agent_id, "agent_id")
        ba.PublicKey(public_key)  # validates
        self._agent_pubs[agent_id] = public_key

    def _agent_pub(self, agent_id: str) -> str | None:
        if self.agent_keyring is not None:
            pubs, listed = self.agent_keyring.snapshot()
            if agent_id in listed:
                return pubs.get(agent_id)
        return self._agent_pubs.get(agent_id)

    @property
    def agent_public_keys(self) -> dict[str, str]:
        out = dict(self._agent_pubs)
        if self.agent_keyring is not None:
            pubs, listed = self.agent_keyring.snapshot()
            for a in listed:
                out.pop(a, None)
            out.update(pubs)
        return out

    # ---- tokens

    def mint_case_token(
        self,
        case_id: str,
        agent_id: str,
        tools: Iterable[str],
        accounts: Iterable[str] | None = None,
        ttl: timedelta = DEFAULT_TTL,
        *,
        read_only: bool = False,
        role: str | None = None,
        now: datetime | None = None,
        txn: str | None = None,
        purpose: str | None = None,
        requesting_workload: str | None = None,
        audience: str | None = None,
        request_context: Mapping[str, Any] | None = None,
        transaction_context: Mapping[str, Any] | None = None,
        scope: str | None = None,
    ) -> str:
        """Mint a root token for `agent_id` on `case_id`. `role` (e.g. "case_lead") is signed
        into the authority block; without one the policy layer denies every call.

        Transaction-Token-shaped facts (all optional, all signed by the root key, only read from
        the authority block): `txn` (transaction id, e.g. the run id), `purpose` or its alias
        `scope` (written as the draft's `scope` fact, formerly `purp`; e.g.
        "aml_investigation"), `requesting_workload` (`req_wl`, e.g.
        "orchestrator"), `audience` (`aud`, the trust domain), `request_context` (`rctx`, e.g.
        {"trigger": "alert", "alert_tx": "<hash>"}) and `transaction_context` (`tctx`). Every
        token also gets `iat`, the mint time."""
        if scope is not None and purpose is not None and scope != purpose:
            raise ValueError("pass purpose= or scope= (the same claim), not two different values")
        purpose = purpose if purpose is not None else scope
        self._reload_roots()
        kp = self._root_pairs.get(self._active_kid) if self._active_kid is not None else None
        if kp is None:
            raise IdentityError("this Authority is verify-only and cannot mint")
        if ttl <= timedelta(0):
            raise ValueError("ttl must be positive")
        now = _utc(now)
        scope = _BlockScope(
            holder=_check_id(agent_id, "agent_id"),
            tools=_ids(tools, "tool"),
            accounts=None if accounts is None else _ids(accounts, "account"),
            read_only=bool(read_only),
            expires_at=_floor_s(now + ttl),
            case_id=_check_id(case_id, "case_id"),
            role=None if role is None else _check_id(role, "role"),
        )
        singles = {"txn": txn, "scope": purpose, "req_wl": requesting_workload, "aud": audience}
        pairs = {"rctx": request_context, "tctx": transaction_context}
        builder = ba.BiscuitBuilder()
        builder.add_fact(ba.Fact("case({c})", {"c": scope.case_id}))
        builder.add_fact(ba.Fact("holder(0, {a})", {"a": scope.holder}))
        if scope.role is not None:
            builder.add_fact(ba.Fact("role(0, {r})", {"r": scope.role}))
        builder.add_fact(ba.Fact("iat({t})", {"t": _floor_s(now)}))
        for name, value in singles.items():
            if value is not None:
                builder.add_fact(ba.Fact(f"{name}({{v}})", {"v": _check_id(value, name)}))
        for name, mapping in pairs.items():
            for k, v in sorted((mapping or {}).items()):
                builder.add_fact(
                    ba.Fact(
                        f"{name}({{k}}, {{v}})",
                        {"k": _check_id(k, f"{name} key"), "v": _check_id(str(v), f"{name} value")},
                    )
                )
        _scope_code(builder, "", scope)
        if self._keyring_mode:
            builder.set_root_key_id(self._active_kid)
        return builder.build(kp.private_key).to_base64()

    def _load(self, token: str, now: datetime | None = None) -> tuple[ba.Biscuit, int | None]:
        if not isinstance(token, str) or not token:
            raise AuthzError("bad_token", "empty or non-string token")
        self._reload_roots()
        kid: int | None = None
        if self._keyring_mode:
            try:
                hinted = ba.UnverifiedBiscuit.from_base64(token).root_key_id()
            except Exception as e:
                raise AuthzError("bad_token", f"{type(e).__name__}: {e}") from e
            kid = 0 if hinted is None else int(hinted)  # tokens from before the keyring
            info = self._roots.get(kid)
            if info is None:
                raise AuthzError("unknown_key", f"no root key with kid {kid}")
            if not info.usable(_utc(now)):
                raise AuthzError("key_retired", f"root key {kid} is {info.status} / past grace")
            public = ba.PublicKey(info.public_key)
        else:
            public = ba.PublicKey(self._roots[0].public_key)
        try:
            return ba.Biscuit.from_base64(token, public), kid
        except ba.BiscuitValidationError as e:
            raise AuthzError("bad_signature", str(e)) from e
        except Exception as e:  # serialization errors and the like
            raise AuthzError("bad_token", f"{type(e).__name__}: {e}") from e

    def _principal(self, tok: ba.Biscuit, kid: int | None = None) -> Principal:
        n = tok.block_count()
        if n > MAX_HOPS + 1:
            raise AuthzError("malformed", f"too many hops ({n - 1} > {MAX_HOPS})")
        scopes = [_parse_block(tok.block_source(i), i) for i in range(n)]
        root = scopes[0]
        tools = root.tools
        accounts = root.accounts
        read_only = root.read_only
        expires = root.expires_at
        role = root.role
        signed: list[bool] = []
        for i, s in enumerate(scopes[1:], start=1):
            tools = tools & s.tools
            if s.accounts is not None:
                accounts = s.accounts if accounts is None else accounts & s.accounts
            read_only = read_only or s.read_only
            expires = min(expires, s.expires_at)
            ext = tok.block_external_key(i)
            if ext is None:
                if self.require_signed_hops:
                    raise AuthzError("unsigned_hop", f"hop {i} is not signed by its delegator")
                signed.append(False)
            else:
                delegator = scopes[i - 1].holder
                expected = self._agent_pub(delegator)
                if expected is None or str(ext) != str(ba.PublicKey(expected)):
                    raise AuthzError(
                        "bad_hop_signature",
                        f"hop {i} is not signed by the registered key of {delegator!r}",
                    )
                signed.append(True)
            if s.holder == scopes[i - 1].holder:
                # Narrowing one's own token never changes the role.
                if s.role is not None and s.role != role:
                    raise AuthzError("role_changed", f"hop {i} changes the role of {s.holder!r}")
            else:
                # A new holder's role is the one its delegator signed; unsigned -> no role.
                role = s.role if signed[-1] else None
        chain = tuple(s.holder for s in scopes)
        rids = tuple(tok.revocation_ids)
        return Principal(
            agent_id=chain[-1],
            case_id=root.case_id or "",
            tools=tools,
            accounts=accounts,
            read_only=read_only,
            expires_at=expires,
            chain=chain,
            hop_signed=tuple(signed),
            token_id=rids[-1],
            role=role,
            revocation_ids=rids,
            root_kid=kid,
            **root.txn,
        )

    def inspect(self, token: str) -> Principal:
        """Check the signatures and parse the effective scope, without checking expiry,
        revocation or a specific call. Use it to log who presented a token that `verify` then
        denies."""
        return self._principal(*self._load(token))

    def attenuate(
        self,
        token: str,
        to_agent: str,
        *,
        tools: Iterable[str] | None = None,
        accounts: Iterable[str] | None = None,
        read_only: bool | None = None,
        ttl: timedelta | None = None,
        signer: AgentKey | None = None,
        role: str | None = None,
        now: datetime | None = None,
    ) -> str:
        """Append a narrower hop for `to_agent`. `None` arguments inherit the current value.

        `role`: for a hop to a different agent, the child's role, set by the delegator and
        signed with `signer` (required when a role is given). For a hop to the same agent the
        role is inherited and may not change.

        Raises AttenuationError if any argument would widen the token (tools or accounts not a
        subset, read_only True -> False, expiry later than the current one), if the token has
        expired, or if the chain is already MAX_HOPS long. If `signer` is given, the hop is a
        third-party block signed with the delegating agent's key; the signer must be the
        current holder. A revoked token (with `revocations` configured) raises AuthzError.
        """
        _check_id(to_agent, "agent_id")
        tok, kid = self._load(token, now)
        cur = self._principal(tok, kid)
        now = _utc(now)
        if len(cur.chain) > MAX_HOPS:
            raise AttenuationError(f"chain already has {MAX_HOPS} hops")
        if _floor_s(now) > cur.expires_at:
            raise AttenuationError("token has expired")
        if self.revocations is not None:
            self.revocations.check(cur)

        new_tools = cur.tools if tools is None else _ids(tools, "tool")
        if not new_tools <= cur.tools:
            raise AttenuationError(f"tools would widen: {sorted(new_tools - cur.tools)}")

        if accounts is None:
            new_accounts = cur.accounts
        else:
            new_accounts = _ids(accounts, "account")
            if cur.accounts is not None and not new_accounts <= cur.accounts:
                raise AttenuationError(
                    f"accounts would widen: {sorted(new_accounts - cur.accounts)}"
                )

        if read_only is None:
            new_ro = cur.read_only
        else:
            new_ro = bool(read_only)
            if cur.read_only and not new_ro:
                raise AttenuationError("read_only cannot go from True to False")

        if ttl is None:
            new_exp = cur.expires_at
        else:
            if ttl <= timedelta(0):
                raise AttenuationError("ttl must be positive")
            new_exp = _floor_s(now + ttl)
            if new_exp > cur.expires_at:
                raise AttenuationError(
                    f"expiry would extend: {new_exp.isoformat()} > {cur.expires_at.isoformat()}"
                )

        if to_agent == cur.agent_id:
            if role is not None and role != cur.role:
                raise AttenuationError(f"attenuation cannot change the role ({cur.role!r})")
            new_role = cur.role
        else:
            new_role = None if role is None else _check_id(role, "role")
            if new_role is not None and signer is None:
                raise AttenuationError(
                    "a role for another agent must be signed by the delegator (pass signer=)"
                )

        idx = len(cur.chain)
        scope = _BlockScope(to_agent, new_tools, new_accounts, new_ro, new_exp, role=new_role)
        block = ba.BlockBuilder(None)
        block.add_fact(ba.Fact("holder({i}, {a})", {"i": idx, "a": to_agent}))
        if new_role is not None:
            block.add_fact(ba.Fact("role({i}, {r})", {"i": idx, "r": new_role}))
        _scope_code(block, "hop_", scope)

        if signer is None:
            return tok.append(block).to_base64()
        if signer.agent_id != cur.agent_id:
            raise AttenuationError(
                f"signer {signer.agent_id!r} is not the current holder {cur.agent_id!r}"
            )
        third = tok.third_party_request().create_block(signer.keypair.private_key, block)
        return tok.append_third_party(signer.keypair.public_key, third).to_base64()

    def verify(
        self,
        token: str,
        *,
        tool: str,
        account: str | None,
        now: datetime | None = None,
        writes: bool = False,
        case_id: str | None = None,
        agent_id: str | None = None,
        txn: str | None = None,
        revocations: RevocationList | Path | str | None = None,
    ) -> Principal:
        """Authorize one call. Returns the holder's Principal or raises AuthzError.

        `writes=True` marks a call that changes state (denied for read-only tokens).
        `case_id` / `agent_id`, if given, must match the token's case and current holder;
        pass `agent_id` when the gateway knows which agent the connection belongs to, so a
        stolen token cannot be replayed by a different agent. `txn`, if given, must match the
        token's transaction id (`txn_mismatch`). `revocations` (default: the Authority's own)
        is checked after expiry and binding (`revoked`).
        """
        tok, kid = self._load(token, now)
        p = self._principal(tok, kid)
        now_s = _floor_s(_utc(now))
        if now_s > p.expires_at:
            raise AuthzError("expired", f"expired at {p.expires_at.isoformat()}")
        if case_id is not None and case_id != p.case_id:
            raise AuthzError("case_mismatch", f"token is for case {p.case_id!r}")
        if agent_id is not None and agent_id != p.agent_id:
            raise AuthzError("agent_mismatch", f"token is held by {p.agent_id!r}")
        if txn is not None and txn != p.txn:
            raise AuthzError("txn_mismatch", f"token is for transaction {p.txn!r}")
        rl = _as_revocations(revocations) or self.revocations
        if rl is not None:
            rl.check(p)
        if tool not in p.tools:
            raise AuthzError("tool_not_allowed", f"{tool!r} not in {sorted(p.tools)}")
        if account is not None and p.accounts is not None and account not in p.accounts:
            raise AuthzError("account_not_allowed", f"{account!r} not allowed")
        if writes and p.read_only:
            raise AuthzError("read_only", f"{tool!r} writes but the token is read-only")

        # Cryptographic backstop: the token's own Datalog checks must also pass.
        try:
            ab = ba.AuthorizerBuilder()
            limits = ab.limits()
            limits.max_time = _AUTHORIZER_MAX_TIME
            ab.set_limits(limits)
            ab.add_fact(ba.Fact("time({t})", {"t": now_s}))
            ab.add_fact(ba.Fact("operation({o})", {"o": tool}))
            ab.add_fact(ba.Fact("write({w})", {"w": bool(writes)}))
            if account is None:
                ab.add_fact(ba.Fact("no_account(true)"))
            else:
                ab.add_fact(ba.Fact("account_req({a})", {"a": account}))
            ab.add_policy(ba.Policy("allow if true"))
            ab.build(tok).authorize()
        except ba.AuthorizationError as e:
            raise AuthzError("datalog_denied", str(e)) from e
        except ba.DataLogError as e:
            raise AuthzError("bad_token", str(e)) from e
        return p


# --------------------------------------------------------------------------- module-level API


def peek_case_id(token: str) -> str | None:
    """The case id a token's root block names, read WITHOUT checking any signature (None if
    the token cannot be parsed). Use it only to pick which per-case files (agent keyring,
    revocation list) to verify against, then pass it to `verify(..., case_id=)`, which checks
    it against the signed root block."""
    try:
        return _parse_block(ba.UnverifiedBiscuit.from_base64(token).block_source(0), 0).case_id
    except Exception:  # noqa: BLE001 - an unparseable token simply has no case id
        return None


@lru_cache(maxsize=1)
def default_authority() -> Authority:
    """The Authority backed by `data/keys/` (created on first use)."""
    return Authority(DEFAULT_KEY_DIR)


def attenuate(
    token: str,
    to_agent: str,
    *,
    tools: Iterable[str] | None = None,
    accounts: Iterable[str] | None = None,
    read_only: bool | None = None,
    ttl: timedelta | None = None,
    signer: AgentKey | None = None,
    role: str | None = None,
    now: datetime | None = None,
    authority: Authority | None = None,
) -> str:
    """Module-level `Authority.attenuate`. Only the root *public* key is needed (to check the
    token before extending it), so `authority` may be a verify-only `Authority`."""
    auth = authority or default_authority()
    return auth.attenuate(
        token,
        to_agent,
        tools=tools,
        accounts=accounts,
        read_only=read_only,
        ttl=ttl,
        signer=signer,
        role=role,
        now=now,
    )


def verify(
    token: str,
    *,
    tool: str,
    account: str | None,
    now: datetime | None = None,
    authority: Authority | None = None,
    writes: bool = False,
    case_id: str | None = None,
    agent_id: str | None = None,
    txn: str | None = None,
    revocations: RevocationList | Path | str | None = None,
) -> Principal:
    """Module-level `Authority.verify` against `authority` (default: `data/keys/`)."""
    auth = authority or default_authority()
    return auth.verify(
        token,
        tool=tool,
        account=account,
        now=now,
        writes=writes,
        case_id=case_id,
        agent_id=agent_id,
        txn=txn,
        revocations=revocations,
    )


# --------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    """`python -m aml_triage.core.identity keys {list,rotate,retire}` and
    `... revoke {token,agent,case}` (the `aml keys rotate` of docs/core-identity-audit.md)."""
    import argparse

    ap = argparse.ArgumentParser(prog="python -m aml_triage.core.identity")
    ap.add_argument("--key-dir", type=Path, default=DEFAULT_KEY_DIR)
    sub = ap.add_subparsers(dest="group", required=True)
    keys = sub.add_parser("keys").add_subparsers(dest="cmd", required=True)
    keys.add_parser("list")
    rot = keys.add_parser("rotate")
    grace_h = DEFAULT_ROTATION_GRACE.total_seconds() / 3600
    rot.add_argument("--grace-hours", type=float, default=grace_h)
    ret = keys.add_parser("retire")
    ret.add_argument("kid", type=int)
    rev = sub.add_parser("revoke")
    rev.add_argument("kind", choices=["token", "agent", "case"])
    rev.add_argument("--file", type=Path, required=True, help="the case's revoked.jsonl")
    rev.add_argument("--case-id", required=True)
    rev.add_argument("--id", help="token id (kind=token) or agent id (kind=agent)")
    rev.add_argument("--reason", default="")
    ns = ap.parse_args(argv)
    if ns.group == "revoke":
        rl = RevocationList(ns.file)
        if ns.kind == "case":
            e = rl.revoke_case(ns.case_id, reason=ns.reason)
        elif not ns.id:
            ap.error("--id is required")
        elif ns.kind == "token":
            e = rl.revoke_token(ns.case_id, ns.id, reason=ns.reason)
        else:
            e = rl.revoke_agent(ns.case_id, ns.id, reason=ns.reason)
        print(json.dumps(e, sort_keys=True))
        return 0
    auth = Authority(ns.key_dir)
    if ns.cmd == "rotate":
        print(f"active kid {auth.rotate_root_key(grace=timedelta(hours=ns.grace_hours))}")
    elif ns.cmd == "retire":
        auth.retire_root_key(ns.kid)
        print(f"retired kid {ns.kid}")
    for k in auth.root_keys:
        print(f"{k.kid}\t{k.status}\t{_iso(k.not_after) or '-'}\t{_fingerprint(k.public_key)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
