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
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, unquote

import biscuit_auth as ba

__all__ = [
    "DEFAULT_KEY_DIR",
    "DEFAULT_TTL",
    "MAX_HOPS",
    "AgentKey",
    "AttenuationError",
    "Authority",
    "AuthzError",
    "IdentityError",
    "Principal",
    "attenuate",
    "default_authority",
    "verify",
]

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_KEY_DIR = REPO_ROOT / "data" / "keys"
DEFAULT_TTL = timedelta(hours=1)
MAX_HOPS = 16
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
    role_changed, datalog_denied.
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


@dataclass(frozen=True)
class AgentKey:
    """An agent's own Ed25519 keypair, used to sign the hops it delegates."""

    agent_id: str
    keypair: ba.KeyPair

    @property
    def public_key(self) -> str:
        return str(self.keypair.public_key)


@dataclass(frozen=True)
class _BlockScope:
    holder: str
    tools: frozenset[str]
    accounts: frozenset[str] | None
    read_only: bool
    expires_at: datetime
    case_id: str | None = None
    role: str | None = None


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
    for line in src.splitlines():
        line = line.strip()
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
    return _BlockScope(
        holder=holders[0][1],
        tools=frozenset(tools),
        accounts=frozenset(accounts) if limited else None,
        read_only=read_only[0] == "true",
        expires_at=datetime.strptime(expires[0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC),
        case_id=cases[0] if index == 0 else None,
        role=roles[0][1] if roles else None,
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


# --------------------------------------------------------------------------- Authority


class Authority:
    """Holds the root keypair and the agents' public keys; mints, attenuates and verifies tokens.

    Keys live under `key_dir` (default `data/keys/`, which is gitignored):
    `root.key` (private, 0600), `root.pub`, and `agents/<agent_id>.key` for agent keys.
    """

    def __init__(
        self,
        key_dir: Path | str | None = None,
        *,
        require_signed_hops: bool = False,
        _keypair: ba.KeyPair | None = None,
        _public_key: ba.PublicKey | None = None,
        _agent_public_keys: Mapping[str, str] | None = None,
    ) -> None:
        self.require_signed_hops = require_signed_hops
        self.key_dir: Path | None = None
        self._agent_keys: dict[str, AgentKey] = {}
        self._agent_pubs: dict[str, str] = dict(_agent_public_keys or {})
        if _keypair is not None or _public_key is not None:
            self._keypair = _keypair
            self._public = _public_key or _keypair.public_key  # type: ignore[union-attr]
            return
        self.key_dir = Path(key_dir) if key_dir is not None else DEFAULT_KEY_DIR
        self._keypair = _load_or_create_keypair(self.key_dir / "root.key")
        self._public = self._keypair.public_key
        pub_path = self.key_dir / "root.pub"
        if not pub_path.exists():
            pub_path.write_text(str(self._public) + "\n")
        agents_dir = self.key_dir / "agents"
        if agents_dir.is_dir():
            for f in sorted(agents_dir.glob("*.key")):
                kp = _read_private_key(f)
                agent_id = unquote(f.stem)
                self._agent_keys[agent_id] = AgentKey(agent_id, kp)
                self._agent_pubs[agent_id] = str(kp.public_key)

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
    ) -> Authority:
        """A verify-only authority (cannot mint). `public_key` is `str(PublicKey)`,
        e.g. the contents of `data/keys/root.pub`."""
        return cls(
            require_signed_hops=require_signed_hops,
            _public_key=ba.PublicKey(public_key.strip()),
            _agent_public_keys=agent_public_keys,
        )

    @property
    def public_key(self) -> str:
        return str(self._public)

    # ---- agent identities

    def agent_key(self, agent_id: str) -> AgentKey:
        """Load or create an agent's own keypair and register its public key."""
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

    def register_agent_public_key(self, agent_id: str, public_key: str) -> None:
        _check_id(agent_id, "agent_id")
        ba.PublicKey(public_key)  # validates
        self._agent_pubs[agent_id] = public_key

    @property
    def agent_public_keys(self) -> dict[str, str]:
        return dict(self._agent_pubs)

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
    ) -> str:
        """Mint a root token for `agent_id` on `case_id`. `role` (e.g. "case_lead") is signed
        into the authority block; without one the policy layer denies every call."""
        if self._keypair is None:
            raise IdentityError("this Authority is verify-only and cannot mint")
        if ttl <= timedelta(0):
            raise ValueError("ttl must be positive")
        scope = _BlockScope(
            holder=_check_id(agent_id, "agent_id"),
            tools=_ids(tools, "tool"),
            accounts=None if accounts is None else _ids(accounts, "account"),
            read_only=bool(read_only),
            expires_at=_floor_s(_utc(now) + ttl),
            case_id=_check_id(case_id, "case_id"),
            role=None if role is None else _check_id(role, "role"),
        )
        builder = ba.BiscuitBuilder()
        builder.add_fact(ba.Fact("case({c})", {"c": scope.case_id}))
        builder.add_fact(ba.Fact("holder(0, {a})", {"a": scope.holder}))
        if scope.role is not None:
            builder.add_fact(ba.Fact("role(0, {r})", {"r": scope.role}))
        _scope_code(builder, "", scope)
        return builder.build(self._keypair.private_key).to_base64()

    def _load(self, token: str) -> ba.Biscuit:
        if not isinstance(token, str) or not token:
            raise AuthzError("bad_token", "empty or non-string token")
        try:
            return ba.Biscuit.from_base64(token, self._public)
        except ba.BiscuitValidationError as e:
            raise AuthzError("bad_signature", str(e)) from e
        except Exception as e:  # serialization errors and the like
            raise AuthzError("bad_token", f"{type(e).__name__}: {e}") from e

    def _principal(self, tok: ba.Biscuit) -> Principal:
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
                expected = self._agent_pubs.get(delegator)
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
        return Principal(
            agent_id=chain[-1],
            case_id=root.case_id or "",
            tools=tools,
            accounts=accounts,
            read_only=read_only,
            expires_at=expires,
            chain=chain,
            hop_signed=tuple(signed),
            token_id=tok.revocation_ids[-1],
            role=role,
        )

    def inspect(self, token: str) -> Principal:
        """Check the signatures and parse the effective scope, without checking expiry or a
        specific call. Use it to log who presented a token that `verify` then denies."""
        return self._principal(self._load(token))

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
        current holder.
        """
        _check_id(to_agent, "agent_id")
        tok = self._load(token)
        cur = self._principal(tok)
        now = _utc(now)
        if len(cur.chain) > MAX_HOPS:
            raise AttenuationError(f"chain already has {MAX_HOPS} hops")
        if _floor_s(now) > cur.expires_at:
            raise AttenuationError("token has expired")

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
    ) -> Principal:
        """Authorize one call. Returns the holder's Principal or raises AuthzError.

        `writes=True` marks a call that changes state (denied for read-only tokens).
        `case_id` / `agent_id`, if given, must match the token's case and current holder;
        pass `agent_id` when the gateway knows which agent the connection belongs to, so a
        stolen token cannot be replayed by a different agent.
        """
        tok = self._load(token)
        p = self._principal(tok)
        now_s = _floor_s(_utc(now))
        if now_s > p.expires_at:
            raise AuthzError("expired", f"expired at {p.expires_at.isoformat()}")
        if case_id is not None and case_id != p.case_id:
            raise AuthzError("case_mismatch", f"token is for case {p.case_id!r}")
        if agent_id is not None and agent_id != p.agent_id:
            raise AuthzError("agent_mismatch", f"token is held by {p.agent_id!r}")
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
    )
