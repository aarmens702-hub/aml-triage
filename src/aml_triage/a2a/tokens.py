"""The access token Mailo issues for the vendor, and the vendor's checks on it.

The token is a JWT (RFC 7519) signed ES256 by Mailo's authorization server. It is the identity
chaining assertion of RFC 10092 ("OAuth Identity and Authorization Chaining Across Domains"):
Mailo's AS turns a Mailo-internal credential (a case-scoped Biscuit hop) into a JWT for the other
trust domain, carrying who the request is on behalf of (``sub``), who is acting (``act``, RFC
8693 section 4.1, nested: the outermost actor is the current one), who was allowed to act
(``may_act``, section 4.4), the case (``case_id``), and the one permitted scope (``screen``).

Claims (``issue_claims``):

| Claim | Value | Source |
| - | - | - |
| ``iss`` / ``aud`` | Mailo AS id / the vendor's audience id | RFC 7519 |
| ``sub`` | ``mailo:agent:<root holder>`` | the Biscuit chain's first holder |
| ``act`` | ``{"sub": "mailo:client:<client_id>", "act": {...prior holders}}`` | RFC 8693 4.1 |
| ``may_act`` | ``{"sub": "mailo:client:<client_id>"}`` | RFC 8693 4.4, from the AS's policy |
| ``client_id`` | the OAuth client that asked | RFC 8693 4.3 |
| ``scope`` | ``"screen"`` | RFC 8693 4.2 |
| ``case_id``, ``role`` | the hop's case and signed role | Biscuit authority / hop block |
| ``txn``, ``purp`` | the hop's revocation id, ``"aml_screening"`` | Transaction Tokens draft-11 |
| ``iat``/``nbf``/``exp``/``jti`` | at most 5 minutes, never past the hop's expiry | RFC 7519 |

``validate_access_token`` is what the vendor runs on every call. It raises ``TokenRejected``
with a short ``reason`` (``signature``, ``issuer``, ``audience``, ``expired``, ``lifetime``,
``scope``, ``chain``, ``claims``, ``replay``) and a status (401, or 403 for ``scope``).
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import jwt

ISSUER = "https://as.mailo.localhost"
VENDOR_AUDIENCE = "https://screening-vendor.example/a2a"
SCREEN_SCOPE = "screen"
PURPOSE = "aml_screening"
CLIENT_PREFIX = "mailo:client:"
AGENT_PREFIX = "mailo:agent:"
DEFAULT_TTL_S = 300
MAX_TTL_S = 600  # the vendor refuses anything that lives longer, whoever signed it
LEEWAY_S = 5
MAX_ACT_DEPTH = 8
ALG = "ES256"

# RFC 8693 token type identifiers. Biscuit has no registered URI; RFC 8693 section 3 allows any
# absolute URI, so the subject token type is a Mailo-specific URN.
TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
BISCUIT_TOKEN_TYPE = "urn:mailo:params:oauth:token-type:biscuit"
JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"

CASE_ID_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$")
_SUB_RE = re.compile(r"^mailo:(agent|client):[A-Za-z0-9_.:@/\-]{1,128}$")
REQUIRED_CLAIMS = (
    "iss",
    "aud",
    "sub",
    "iat",
    "nbf",
    "exp",
    "jti",
    "scope",
    "case_id",
    "client_id",
    "txn",
)


class TokenRejected(Exception):
    """The vendor refuses an access token. ``reason`` is a short code, ``status`` the HTTP code."""

    def __init__(self, reason: str, detail: str = "", status: int = 401) -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail
        self.status = status


def act_claim(client_id: str, chain: Iterable[str]) -> dict[str, Any]:
    """Nested RFC 8693 ``act``: the OAuth client is the current (outermost) actor, then each
    later Biscuit holder, most recent first. The root holder is ``sub``, not an actor."""
    holders: list[str] = []
    for h in chain:  # a same-agent narrowing hop repeats the holder; it is not a new actor
        if not holders or holders[-1] != h:
            holders.append(h)
    act: dict[str, Any] | None = None
    for prior in holders[1:]:  # oldest prior actor is the innermost
        act = {"sub": AGENT_PREFIX + prior, **({"act": act} if act else {})}
    return {"sub": CLIENT_PREFIX + client_id, **({"act": act} if act else {})}


def issue_claims(
    *,
    client_id: str,
    audience: str,
    chain: Iterable[str],
    case_id: str,
    role: str | None,
    txn: str,
    hop_expires_at: float,
    ttl_s: int = DEFAULT_TTL_S,
    now: float | None = None,
) -> dict[str, Any]:
    chain = list(chain)
    if not chain:
        raise ValueError("empty delegation chain")
    t = int(now if now is not None else time.time())
    exp = min(t + int(ttl_s), int(hop_expires_at))
    if exp <= t:
        raise ValueError("the subject token expires before an access token could be used")
    return {
        "iss": ISSUER,
        "aud": audience,
        "sub": AGENT_PREFIX + chain[0],
        "iat": t,
        "nbf": t,
        "exp": exp,
        "jti": uuid.uuid4().hex,
        "client_id": client_id,
        "scope": SCREEN_SCOPE,
        "case_id": case_id,
        "role": role,
        "act": act_claim(client_id, chain),
        "may_act": {"sub": CLIENT_PREFIX + client_id},
        "txn": txn,
        "purp": PURPOSE,
    }


def _check_act(act: Any, depth: int = 1) -> None:
    if not isinstance(act, Mapping) or not isinstance(act.get("sub"), str):
        raise TokenRejected("chain", "act must be an object with a string sub")
    if depth > MAX_ACT_DEPTH:
        raise TokenRejected("chain", "act nests too deeply")
    if not _SUB_RE.match(act["sub"]):
        raise TokenRejected("chain", "malformed actor")
    if "act" in act:
        _check_act(act["act"], depth + 1)


@dataclass
class ReplayCache:
    """Seen ``jti`` values until their expiry: each access token is good for one call."""

    seen: dict[str, float] = field(default_factory=dict)

    def check_and_add(self, jti: str, exp: float, now: float) -> None:
        for k in [k for k, e in self.seen.items() if e + LEEWAY_S < now]:
            del self.seen[k]
        if jti in self.seen:
            raise TokenRejected("replay", "token already used")
        self.seen[jti] = exp


def validate_access_token(
    token: str,
    *,
    issuer_keys: Mapping[str, Mapping[str, str]],
    audience: str,
    trusted_actors: Iterable[str],
    issuer: str = ISSUER,
    replay: ReplayCache | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """The vendor's checks, in order: header and key id, ES256 signature, issuer, audience,
    expiry and not-before, required claims, lifetime, scope, chain (``act`` well formed, current
    actor trusted and equal to ``may_act``), case id, replay. Returns the claims."""
    t = float(now if now is not None else time.time())
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as e:
        raise TokenRejected("signature", f"unreadable token: {e}") from e
    if header.get("alg") != ALG:
        raise TokenRejected("signature", f"alg {header.get('alg')!r} not allowed")
    jwk = issuer_keys.get(str(header.get("kid")))
    if jwk is None:
        raise TokenRejected("signature", "unknown kid")
    try:
        key = jwt.PyJWK(dict(jwk), algorithm=ALG)
        claims = _decode_at(token, key, audience, issuer, t)
    except jwt.ExpiredSignatureError as e:
        raise TokenRejected("expired", str(e)) from e
    except jwt.ImmatureSignatureError as e:
        raise TokenRejected("expired", f"not yet valid: {e}") from e
    except jwt.InvalidAudienceError as e:
        raise TokenRejected("audience", str(e)) from e
    except jwt.InvalidIssuerError as e:
        raise TokenRejected("issuer", str(e)) from e
    except jwt.MissingRequiredClaimError as e:
        reason = "chain" if e.claim in ("client_id", "txn") else "claims"
        raise TokenRejected(reason, str(e)) from e
    except jwt.PyJWTError as e:
        raise TokenRejected("signature", str(e)) from e

    if int(claims["exp"]) - int(claims["iat"]) > MAX_TTL_S:
        raise TokenRejected("lifetime", "token lives longer than the vendor allows")
    if int(claims["iat"]) > t + LEEWAY_S:
        raise TokenRejected("expired", "issued in the future")
    scopes = str(claims.get("scope", "")).split()
    if SCREEN_SCOPE not in scopes:
        raise TokenRejected("scope", f"scope {claims.get('scope')!r} lacks 'screen'", status=403)

    # Identity chain (RFC 10092 / RFC 8693): who acts, and was it allowed to.
    if "act" not in claims:
        raise TokenRejected("chain", "no act claim: the delegation chain is missing")
    _check_act(claims["act"])
    may_act = claims.get("may_act")
    if not isinstance(may_act, Mapping) or may_act.get("sub") != claims["act"]["sub"]:
        raise TokenRejected("chain", "current actor is not the one may_act names")
    if claims["act"]["sub"] != CLIENT_PREFIX + str(claims["client_id"]):
        raise TokenRejected("chain", "current actor is not the OAuth client")
    if claims["act"]["sub"] not in set(trusted_actors):
        raise TokenRejected("chain", "actor not trusted by this vendor")
    if not isinstance(claims["sub"], str) or not _SUB_RE.match(claims["sub"]):
        raise TokenRejected("chain", "malformed subject")
    if not isinstance(claims["case_id"], str) or not CASE_ID_RE.match(claims["case_id"]):
        raise TokenRejected("claims", "malformed case_id")

    if replay is not None:
        replay.check_and_add(str(claims["jti"]), float(claims["exp"]), t)
    return claims


def _decode_at(token: str, key: jwt.PyJWK, audience: str, issuer: str, t: float) -> dict:
    """``jwt.decode`` at time ``t``: PyJWT checks the signature, ``iss``, ``aud`` and the
    required claims; the time checks are done here so a caller's ``now`` is honoured."""
    claims = jwt.decode(
        token,
        key,
        algorithms=[ALG],
        audience=audience,
        issuer=issuer,
        options={
            "require": list(REQUIRED_CLAIMS),
            "verify_exp": False,
            "verify_nbf": False,
            "verify_iat": False,
        },
    )
    if t > float(claims["exp"]) + LEEWAY_S:
        raise jwt.ExpiredSignatureError("Signature has expired")
    if t + LEEWAY_S < float(claims["nbf"]):
        raise jwt.ImmatureSignatureError("The token is not yet valid (nbf)")
    return claims


def sign(claims: Mapping[str, Any], private_key: Any, kid: str) -> str:
    headers = {"kid": kid, "typ": "at+jwt"}  # RFC 9068 media type for JWT access tokens
    return jwt.encode(dict(claims), private_key, algorithm=ALG, headers=headers)
