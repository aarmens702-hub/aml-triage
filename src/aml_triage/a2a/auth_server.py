"""A mini OAuth 2.0 authorization server for Mailo's trust domain: RFC 8693 token exchange only.

``POST /token`` (``application/x-www-form-urlencoded``, client authenticated with HTTP Basic,
RFC 6749 section 2.3.1) takes:

- ``grant_type=urn:ietf:params:oauth:grant-type:token-exchange``
- ``subject_token=<a case-scoped Biscuit hop>``, ``subject_token_type=`` ``BISCUIT_TOKEN_TYPE``
- ``audience=<the vendor's audience id>`` (required: tokens are always audience-restricted)
- ``scope=screen`` (optional; ``screen`` is the only scope ever issued)
- ``requested_token_type=urn:ietf:params:oauth:token-type:jwt`` (optional)

and returns ``{"access_token", "issued_token_type", "token_type": "Bearer", "expires_in",
"scope"}`` (section 2.2.1) or a section 2.2.2 error: ``invalid_client`` (401),
``unsupported_grant_type``, ``invalid_request``, ``invalid_target`` (unknown audience),
``invalid_scope`` or ``invalid_grant`` (the Biscuit hop fails ``identity.verify`` for tool
``vendor_screen``, or the client may not act for the hop's role).

``GET /jwks.json`` publishes the signing key, and ``GET /.well-known/oauth-authorization-server``
the RFC 8414 metadata.

The AS checks the Biscuit with ``core.identity.Authority.verify`` (root signature, signed hops,
expiry, revocation, tool ``vendor_screen``), so a hop that does not grant ``vendor_screen``
cannot be exchanged. It never forwards the Biscuit: the vendor only ever sees the JWT.

Agent keys are ephemeral per run and live in the case's keyring, so the running AS uses a
``CaseKeyringVerifier``: it reads the token's case id, then verifies against that case's
``keyring.json`` and ``revoked.jsonl`` (the files the orchestrator writes). A missing keyring,
an ended run key or a revoked token is ``invalid_grant``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from aml_triage.a2a import tokens as T
from aml_triage.a2a.keys import SigningKey
from aml_triage.core.identity import Authority, AuthzError, Principal, peek_case_id

VENDOR_TOOL = "vendor_screen"
MAX_FORM_BYTES = 64 * 1024
REPO_ROOT = Path(__file__).resolve().parents[3]
# The orchestrator's defaults (assistant/orchestrator.py: DEFAULT_CASES_ROOT, KEYRING_FILE,
# REVOCATIONS_FILE); repeated here so the AS does not import the agent stack.
DEFAULT_CASES_ROOT = REPO_ROOT / "outputs" / "cases"
KEYRING_FILE = "keyring.json"
REVOCATIONS_FILE = "revoked.jsonl"


@dataclass
class CaseKeyringVerifier:
    """Verify-only: the root public key plus, per case, the agent keyring and revocation list
    under ``<cases_root>/<case_id>/``. The case id is read from the token unverified, only to
    pick the directory; ``verify(..., case_id=)`` then checks it against the signed root block.
    No on-disk agent key is ever used, so a case without a keyring fails closed."""

    root_public_key: str
    cases_root: Path = DEFAULT_CASES_ROOT
    require_signed_hops: bool = True
    _cases: dict[str, Authority] = field(default_factory=dict, repr=False)

    def authority_for(self, case_id: str) -> Authority:
        if not T.CASE_ID_RE.match(case_id or ""):
            raise AuthzError("bad_token", "token names no valid case id")
        case_dir = Path(self.cases_root) / case_id
        keyring = case_dir / KEYRING_FILE
        if not keyring.is_file():
            raise AuthzError("no_agent_keyring", f"case {case_id!r} has no agent keyring")
        auth = self._cases.get(case_id)
        if auth is None:
            auth = Authority.from_public_key(
                self.root_public_key,
                None,
                require_signed_hops=self.require_signed_hops,
                agent_keyring=keyring,
                revocations=case_dir / REVOCATIONS_FILE,
            )
            self._cases[case_id] = auth
        return auth

    def verify(self, token: str, *, tool: str, account: str | None, **kw) -> Principal:
        case_id = peek_case_id(token) or ""
        return self.authority_for(case_id).verify(
            token, tool=tool, account=account, case_id=case_id, **kw
        )


@dataclass(frozen=True)
class ClientRegistration:
    """A registered OAuth client. ``may_act_for`` lists the Biscuit roles it may act for."""

    client_id: str
    secret_sha256: str
    may_act_for: frozenset[str] = frozenset({"case_lead"})

    @classmethod
    def with_secret(cls, client_id: str, secret: str, **kw) -> ClientRegistration:
        return cls(client_id, hashlib.sha256(secret.encode()).hexdigest(), **kw)


@dataclass
class TokenExchangeServer:
    # verify-only is enough: an Authority with the agent public keys (tests, demo) or a
    # CaseKeyringVerifier (the running AS: per-case ephemeral run keys + revocations)
    authority: Authority | CaseKeyringVerifier
    signing_key: SigningKey
    clients: Mapping[str, ClientRegistration]
    audiences: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: {T.VENDOR_AUDIENCE: frozenset({T.SCREEN_SCOPE})}
    )
    ttl_s: int = T.DEFAULT_TTL_S
    issued: list[dict] = field(default_factory=list)  # issued claims, for the demo's own log

    # ---- the exchange itself (pure, so tests can call it without HTTP)

    def exchange(
        self, client: ClientRegistration, form: Mapping[str, str], *, now: float | None = None
    ) -> tuple[int, dict]:
        if form.get("grant_type") != T.TOKEN_EXCHANGE_GRANT:
            return _err(400, "unsupported_grant_type", "only RFC 8693 token exchange")
        subject = form.get("subject_token")
        if not subject:
            return _err(400, "invalid_request", "subject_token is required")
        if form.get("subject_token_type") != T.BISCUIT_TOKEN_TYPE:
            return _err(400, "invalid_request", "subject_token_type must be a Mailo Biscuit")
        if form.get("actor_token") or form.get("actor_token_type"):
            return _err(400, "invalid_request", "actor tokens are not accepted")
        req_type = form.get("requested_token_type")
        if req_type not in (None, "", T.JWT_TOKEN_TYPE, T.ACCESS_TOKEN_TYPE):
            return _err(400, "invalid_request", "only JWT access tokens are issued")
        audience = form.get("audience")
        if form.get("resource"):
            return _err(400, "invalid_target", "use audience, not resource")
        if not audience or audience not in self.audiences:
            return _err(400, "invalid_target", "unknown audience")
        scopes = set((form.get("scope") or T.SCREEN_SCOPE).split())
        if not scopes or not scopes <= self.audiences[audience]:
            return _err(400, "invalid_scope", f"allowed: {sorted(self.audiences[audience])}")

        t = time.time() if now is None else now
        try:
            p = self.authority.verify(
                subject,
                tool=VENDOR_TOOL,
                account=None,
                writes=False,
                now=_dt(t),
            )
        except AuthzError as e:
            return _err(400, "invalid_grant", f"subject token rejected ({e.reason})")
        except Exception:  # noqa: BLE001 - any parse failure is a bad grant, fail closed
            return _err(400, "invalid_grant", "subject token rejected")
        if p.role not in client.may_act_for:
            return _err(400, "invalid_grant", "client may not act for this subject's role")
        try:
            claims = T.issue_claims(
                client_id=client.client_id,
                audience=audience,
                chain=p.chain,
                case_id=p.case_id,
                role=p.role,
                txn=p.token_id,
                hop_expires_at=p.expires_at.timestamp(),
                ttl_s=self.ttl_s,
                now=t,
            )
        except ValueError as e:
            return _err(400, "invalid_grant", str(e))
        token = T.sign(claims, self.signing_key.private_key, self.signing_key.kid)
        self.issued.append(claims)
        return 200, {
            "access_token": token,
            "issued_token_type": T.JWT_TOKEN_TYPE,
            "token_type": "Bearer",
            "expires_in": claims["exp"] - claims["iat"],
            "scope": claims["scope"],
        }

    def authenticate(self, authorization: str | None) -> ClientRegistration | None:
        if not authorization or not authorization.lower().startswith("basic "):
            return None
        try:
            raw = base64.b64decode(authorization[6:].strip(), validate=True).decode()
            cid, secret = raw.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            return None
        reg = self.clients.get(unquote_plus(cid))
        given = hashlib.sha256(unquote_plus(secret).encode()).hexdigest()
        if reg is None or not hmac.compare_digest(reg.secret_sha256, given):
            return None
        return reg

    # ---- HTTP

    def app(self) -> Starlette:
        async def token(request: Request) -> JSONResponse:
            client = self.authenticate(request.headers.get("authorization"))
            if client is None:
                status, body = _err(401, "invalid_client", "client authentication failed")
                return JSONResponse(
                    body, status, headers={"WWW-Authenticate": 'Basic realm="mailo-as"'}
                )
            ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype != "application/x-www-form-urlencoded":
                return JSONResponse(*_swap(_err(400, "invalid_request", "form body expected")))
            body = await request.body()
            if len(body) > MAX_FORM_BYTES:
                return JSONResponse(*_swap(_err(400, "invalid_request", "body too large")))
            parsed = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
            if any(len(v) > 1 for v in parsed.values()):  # RFC 6749 3.2: no repeated params
                return JSONResponse(*_swap(_err(400, "invalid_request", "repeated parameter")))
            form = {k: v[0] for k, v in parsed.items()}
            status, out = self.exchange(client, form)
            return JSONResponse(out, status, headers={"Cache-Control": "no-store"})

        async def jwks(_: Request) -> JSONResponse:
            return JSONResponse({"keys": [self.signing_key.public_jwk]})

        async def metadata(request: Request) -> JSONResponse:
            base = str(request.base_url).rstrip("/")
            return JSONResponse(
                {
                    "issuer": T.ISSUER,
                    "token_endpoint": base + "/token",
                    "jwks_uri": base + "/jwks.json",
                    "grant_types_supported": [T.TOKEN_EXCHANGE_GRANT],
                    "token_endpoint_auth_methods_supported": ["client_secret_basic"],
                    "scopes_supported": [T.SCREEN_SCOPE],
                }
            )

        return Starlette(
            routes=[
                Route("/token", token, methods=["POST"]),
                Route("/jwks.json", jwks, methods=["GET"]),
                Route("/.well-known/oauth-authorization-server", metadata, methods=["GET"]),
            ]
        )


def _err(status: int, error: str, description: str) -> tuple[int, dict]:
    return status, {"error": error, "error_description": description}


def _swap(pair: tuple[int, dict]) -> tuple[dict, int]:
    return pair[1], pair[0]


def _dt(t: float) -> datetime:
    return datetime.fromtimestamp(t, UTC)
