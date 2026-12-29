"""The outside screening vendor: an A2A server (official ``a2a-sdk``) with a signed Agent Card.

Demo only. The vendor is fictional and its sanctions and PEP lists are **synthetic**: random
party aliases generated here (``generate_watchlist``), labelled ``SYNTHETIC`` everywhere. Nothing
in this module is a real list or a real screening service.

What it serves (one Starlette app):

- ``GET /.well-known/agent-card.json``: the Agent Card, JWS-signed (ES256) over its RFC 8785
  (JCS) canonical form with the SDK's ``create_agent_card_signer``. The protected header holds
  ``alg``, ``kid`` (RFC 7638 thumbprint), ``jku`` and ``typ: JOSE``.
- ``GET /.well-known/jwks.json``: the card's public key.
- ``POST /a2a``: A2A JSON-RPC (``SendMessage``). Every call needs ``Authorization: Bearer <JWT>``
  from Mailo's AS. ``BearerAuthMiddleware`` checks it with ``tokens.validate_access_token``
  (signature, issuer, audience, expiry, lifetime, scope ``screen``, ``act``/``may_act`` chain,
  case id, single use) before the SDK sees the request, and answers 401/403 with an RFC 6750
  ``WWW-Authenticate`` header otherwise.

One skill, ``screen_parties``: the request message has one data part
``{"party_aliases": ["pty-...", ...]}`` (at most 50, each ``pty-`` + 16 lowercase letters). The
vendor refuses anything else, so it cannot be handed raw account ids, names or case data even by
mistake. The reply is one data part: per alias, ``hit`` and the synthetic list entries matched.
"""

from __future__ import annotations

import json
import random
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from a2a.helpers.proto_helpers import get_data_parts, new_data_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    ClientCredentialsOAuthFlow,
    OAuth2SecurityScheme,
    OAuthFlows,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH, PROTOCOL_VERSION_1_0, TransportProtocol
from a2a.utils.errors import InvalidParamsError
from a2a.utils.signing import create_agent_card_signer
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from aml_triage.a2a import tokens as T
from aml_triage.a2a.keys import SigningKey

SKILL_ID = "screen_parties"
RPC_PATH = "/a2a"
JWKS_PATH = "/.well-known/jwks.json"
PARTY_ALIAS_RE = re.compile(r"^pty-[a-z]{16}$")
MAX_PARTIES = 50
LIST_VERSION = "SYNTHETIC-2026-12-v1"
SYNTHETIC_NOTICE = "Synthetic demo data. Not a real sanctions or PEP list."
SECURITY_SCHEME = "mailo_token_exchange"
PUBLIC_PATHS = frozenset({AGENT_CARD_WELL_KNOWN_PATH, JWKS_PATH})


# --------------------------------------------------------------------------- synthetic list


def _random_alias(rng: random.Random) -> str:
    return "pty-" + "".join(rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(16))


def generate_watchlist(n: int = 200, *, seed: int = 7, planted: Iterable[str] = ()) -> dict:
    """A clearly synthetic sanctions + PEP list over party aliases.

    ``n`` random entries (aliases no real party alias will collide with in practice), plus one
    entry per ``planted`` alias, alternating sanctions and PEP, so a demo has known hits."""
    rng = random.Random(seed)
    entries = []
    aliases = [_random_alias(rng) for _ in range(n)] + list(planted)
    for i, alias in enumerate(aliases, 1):
        if not PARTY_ALIAS_RE.match(alias):
            raise ValueError(f"not a party alias: {alias!r}")
        sanctions = i % 2 == 1 if i > n else rng.random() < 0.4
        cat = "sanctions" if sanctions else "pep"
        entries.append(
            {
                "party_alias": alias,
                "list": "SYNTH-SANCTIONS" if sanctions else "SYNTH-PEP",
                "category": cat,
                "entry_id": f"SYN-{cat[0].upper()}-{i:04d}",
                "display_name": f"Synthetic {'Entity' if sanctions else 'Person'} {i:04d}",
            }
        )
    return {
        "list_version": LIST_VERSION,
        "synthetic": True,
        "notice": SYNTHETIC_NOTICE,
        "entries": entries,
    }


def load_watchlist(path: Path | str) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("synthetic") is not True:
        raise ValueError("refusing a watchlist that is not marked synthetic")
    return data


# --------------------------------------------------------------------------- agent card


def build_agent_card(base_url: str, as_url: str) -> AgentCard:
    base_url = base_url.rstrip("/")
    return AgentCard(
        name="Synthetic Screening Vendor (demo)",
        description=(
            "Demo-only outside vendor. Screens opaque party aliases against a SYNTHETIC "
            "sanctions and PEP list. Not a real screening service."
        ),
        supported_interfaces=[
            AgentInterface(
                url=base_url + RPC_PATH,
                protocol_binding=TransportProtocol.JSONRPC.value,
                protocol_version=PROTOCOL_VERSION_1_0,
            )
        ],
        provider=AgentProvider(organization="Fictional Screening Co.", url=base_url),
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        security_schemes={
            SECURITY_SCHEME: SecurityScheme(
                oauth2_security_scheme=OAuth2SecurityScheme(
                    description=(
                        "Bearer JWT from the caller's authorization server, obtained by RFC 8693 "
                        "token exchange (client authenticated with its credentials). Audience "
                        f"{T.VENDOR_AUDIENCE}, scope 'screen', RFC 10092 act chain required."
                    ),
                    flows=OAuthFlows(
                        client_credentials=ClientCredentialsOAuthFlow(
                            token_url=as_url.rstrip("/") + "/token",
                            scopes={T.SCREEN_SCOPE: "Screen party aliases"},
                        )
                    ),
                    oauth2_metadata_url=as_url.rstrip("/")
                    + "/.well-known/oauth-authorization-server",
                )
            )
        },
        security_requirements=[
            SecurityRequirement(schemes={SECURITY_SCHEME: StringList(list=[T.SCREEN_SCOPE])})
        ],
        default_input_modes=["application/json"],
        default_output_modes=["application/json"],
        skills=[
            AgentSkill(
                id=SKILL_ID,
                name="Screen parties",
                description=(
                    "Check opaque party aliases (pty- + 16 letters) against the synthetic "
                    "sanctions and PEP list. Input: one data part {party_aliases: [...]}."
                ),
                tags=["sanctions", "pep", "synthetic", "demo"],
                input_modes=["application/json"],
                output_modes=["application/json"],
            )
        ],
    )


def sign_agent_card(card: AgentCard, key: SigningKey, jku: str) -> AgentCard:
    signed = AgentCard()
    signed.CopyFrom(card)
    signer = create_agent_card_signer(
        signing_key=key.private_key,
        protected_header={"kid": key.kid, "alg": "ES256", "jku": jku, "typ": "JOSE"},
    )
    return signer(signed)


# --------------------------------------------------------------------------- executor


@dataclass
class ScreeningExecutor(AgentExecutor):
    watchlist: dict
    calls: list[dict] = field(default_factory=list)  # the vendor's own log (what it received)

    def __post_init__(self) -> None:
        self._index: dict[str, list[dict]] = {}
        for e in self.watchlist["entries"]:
            self._index.setdefault(e["party_alias"], []).append(e)

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        claims = (context.call_context.state or {}).get("auth")
        if not isinstance(claims, Mapping) or "case_id" not in claims:
            raise InvalidParamsError(message="unauthenticated call")  # middleware should stop it
        parts = get_data_parts(context.message.parts) if context.message else []
        if len(parts) != 1 or not isinstance(parts[0], Mapping):
            raise InvalidParamsError(message="expected one data part {party_aliases: [...]}")
        payload = parts[0]
        if set(payload) != {"party_aliases"}:
            raise InvalidParamsError(message="only party_aliases may be sent")
        aliases = payload["party_aliases"]
        if (
            not isinstance(aliases, list)
            or not 1 <= len(aliases) <= MAX_PARTIES
            or not all(isinstance(a, str) and PARTY_ALIAS_RE.match(a) for a in aliases)
            or len(set(aliases)) != len(aliases)
        ):
            raise InvalidParamsError(message="party_aliases must be 1-50 distinct pty- aliases")
        results = []
        for a in aliases:
            hits = self._index.get(a, [])
            results.append(
                {
                    "party_alias": a,
                    "hit": bool(hits),
                    "matches": [
                        {k: h[k] for k in ("list", "category", "entry_id", "display_name")}
                        for h in hits
                    ],
                }
            )
        self.calls.append(
            {
                "case_id": claims["case_id"],
                "jti": claims["jti"],
                "sub": claims["sub"],
                "act": claims["act"],
                "message": json.loads(json.dumps(parts[0])),
                "ts": time.time(),
            }
        )
        await event_queue.enqueue_event(
            new_data_message(
                {
                    "skill": SKILL_ID,
                    "list_version": self.watchlist["list_version"],
                    "synthetic": True,
                    "notice": SYNTHETIC_NOTICE,
                    "results": results,
                },
                media_type="application/json",
                context_id=context.context_id,
            )
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise InvalidParamsError(message="screening calls cannot be cancelled")


# --------------------------------------------------------------------------- bearer auth


class BearerAuthMiddleware:
    """Pure ASGI middleware: every request except the card and its JWKS needs a valid access
    token (an allowlist of public paths, so a route the SDK adds later is not left open). The
    verified claims go in ``scope["auth"]``, which the SDK's default context builder copies into
    ``ServerCallContext.state["auth"]`` for the executor."""

    def __init__(self, app, *, validate) -> None:
        self.app = app
        self.validate = validate

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan" or (
            scope["type"] == "http" and scope["path"] in PUBLIC_PATHS
        ):
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        auth = headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return await self._deny(scope, receive, send, T.TokenRejected("missing", "no token"))
        try:
            claims = self.validate(auth[7:].strip())
        except T.TokenRejected as e:
            return await self._deny(scope, receive, send, e)
        scope = dict(scope)
        scope["auth"] = claims
        return await self.app(scope, receive, send)

    @staticmethod
    async def _deny(scope, receive, send, e: T.TokenRejected):
        err = "insufficient_scope" if e.status == 403 else "invalid_token"
        www = f'Bearer realm="screening-vendor", error="{err}", scope="{T.SCREEN_SCOPE}"'
        resp = JSONResponse(
            {"error": err, "reason": e.reason, "error_description": e.detail[:200]},
            e.status,
            headers={"WWW-Authenticate": www},
        )
        await resp(scope, receive, send)


# --------------------------------------------------------------------------- app


@dataclass
class VendorApp:
    app: Any
    card: AgentCard  # as served (signed)
    executor: ScreeningExecutor


def build_vendor_app(
    *,
    base_url: str,
    as_url: str,
    card_key: SigningKey,
    issuer_jwks: Mapping[str, Any],
    watchlist: dict,
    trusted_actors: Iterable[str] = (T.CLIENT_PREFIX + "mailo-orchestrator",),
    audience: str = T.VENDOR_AUDIENCE,
) -> VendorApp:
    """The vendor's ASGI app. ``issuer_jwks`` is Mailo's AS JWKS (``{"keys": [...]}``), which a
    real vendor would fetch from the AS's ``jwks_uri`` and cache."""
    base_url = base_url.rstrip("/")
    card = sign_agent_card(build_agent_card(base_url, as_url), card_key, base_url + JWKS_PATH)
    executor = ScreeningExecutor(watchlist)
    handler = DefaultRequestHandler(
        agent_executor=executor, task_store=InMemoryTaskStore(), agent_card=card
    )
    keys = {k["kid"]: k for k in issuer_jwks["keys"]}
    actors = frozenset(trusted_actors)
    replay = T.ReplayCache()

    def validate(token: str) -> dict:
        return T.validate_access_token(
            token, issuer_keys=keys, audience=audience, trusted_actors=actors, replay=replay
        )

    async def jwks(_: Request) -> JSONResponse:
        return JSONResponse({"keys": [card_key.public_jwk]})

    routes = [
        *create_agent_card_routes(card, card_url=AGENT_CARD_WELL_KNOWN_PATH),
        Route(JWKS_PATH, jwks, methods=["GET"]),
        *create_jsonrpc_routes(handler, rpc_url=RPC_PATH),
    ]
    app = BearerAuthMiddleware(Starlette(routes=routes), validate=validate)
    return VendorApp(app=app, card=card, executor=executor)
