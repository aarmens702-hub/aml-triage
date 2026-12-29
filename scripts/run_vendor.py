"""Run the A2A outside-vendor demo on localhost (docs/a2a.md).

    # one command: start Mailo's AS and the vendor on free 127.0.0.1 ports, screen a synthetic
    # case, show three refusals, stop
    nice -n 10 uv run python scripts/run_vendor.py demo

    # or keep both servers running (AS on :8781, vendor on :8782) for a real orchestrator
    nice -n 10 uv run python scripts/run_vendor.py serve [--plant-case outputs/cases/<id>]
        [--cases-root outputs/cases]

Keys come from ``data/keys/a2a/`` (created 0600 on first use). ``demo`` mints its Biscuit with an
in-memory root key, so it never touches ``data/keys/root.key``; its case lead signs with a run
key registered in the synthetic case's keyring. ``serve`` verifies Biscuits against
``data/keys/root.pub`` and, per case, the run keys in ``<cases-root>/<case_id>/keyring.json``
and the revocations in ``revoked.jsonl`` (the files the orchestrator writes; the default
cases root is the orchestrator's). The vendor's list is synthetic
(``outputs/a2a/vendor_watchlist.json``); ``--plant-case`` adds that case's first account to it
so the demo has a known hit.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path

import httpx
import uvicorn

from aml_triage.a2a import tokens as T
from aml_triage.a2a.auth_server import (
    DEFAULT_CASES_ROOT,
    KEYRING_FILE,
    CaseKeyringVerifier,
    ClientRegistration,
    TokenExchangeServer,
)
from aml_triage.a2a.client import (
    DEFAULT_CLIENT_ID,
    VendorConfig,
    VendorError,
    party_alias,
    screen_async,
)
from aml_triage.a2a.keys import DEFAULT_KEY_DIR, DemoKeys
from aml_triage.a2a.vendor import RPC_PATH, build_vendor_app, generate_watchlist, load_watchlist
from aml_triage.core.identity import AgentKeyring, Authority

REPO = Path(__file__).resolve().parents[1]
DEFAULT_WATCHLIST = REPO / "outputs" / "a2a" / "vendor_watchlist.json"
HOST = "127.0.0.1"


def free_port() -> int:
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def start(app, port: int) -> uvicorn.Server:
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError(f"server on :{port} did not start")
        time.sleep(0.05)
    return server


def build(keys: DemoKeys, authority, watchlist: dict, as_port: int, v_port: int):
    as_url, vendor_url = f"http://{HOST}:{as_port}", f"http://{HOST}:{v_port}"
    as_server = TokenExchangeServer(
        authority=authority,
        signing_key=keys.as_key,
        clients={
            DEFAULT_CLIENT_ID: ClientRegistration.with_secret(DEFAULT_CLIENT_ID, keys.client_secret)
        },
    )
    vendor = build_vendor_app(
        base_url=vendor_url,
        as_url=as_url,
        card_key=keys.vendor_key,
        issuer_jwks={"keys": [keys.as_key.public_jwk]},
        watchlist=watchlist,
    )
    return as_server, vendor, as_url, vendor_url


def synthetic_case(root: Path) -> tuple[Path, list[str]]:
    case_id = "case-demo-a2a-000000000001"
    aliases = ["10293847:acct0123456789ab", "55512345:acctfedcba987654"]
    d = root / case_id
    d.mkdir(parents=True)
    (d / "case.json").write_text(
        json.dumps(
            {
                "case_id": case_id,
                "alert_id": 0,
                "alert": {"note": "synthetic demo case"},
                "accounts": aliases,
                "cutoff": "2022-09-01 00:00:00",
                "account_scheme": "hmac-sha256-v1",
            }
        )
    )
    return d, aliases


def demo(args) -> int:
    keys = DemoKeys.load(args.key_dir)
    authority = Authority.ephemeral(require_signed_hops=True)
    tmp = Path(tempfile.mkdtemp(prefix="aml-a2a-demo-"))
    case_dir, aliases = synthetic_case(tmp)
    case_id = json.loads((case_dir / "case.json").read_text())["case_id"]
    run = authority.run_keys("run-demo", keyring=AgentKeyring(case_dir / KEYRING_FILE))
    lead = run.agent_key("case_lead")
    root = authority.mint_case_token(
        case_id, "case_lead", tools={"vendor_screen"}, role="case_lead"
    )
    hop = authority.attenuate(
        root, "case_lead", tools={"vendor_screen"}, read_only=True,
        ttl=timedelta(minutes=5), signer=lead,
    )  # fmt: skip
    planted = party_alias(keys.party_alias_key, T.VENDOR_AUDIENCE, aliases[0])
    watchlist = generate_watchlist(200, planted=[planted])
    as_port, v_port = free_port(), free_port()
    verifier = CaseKeyringVerifier(authority.public_key, cases_root=tmp)
    as_server, vendor, as_url, vendor_url = build(keys, verifier, watchlist, as_port, v_port)
    servers = [start(as_server.app(), as_port), start(vendor.app, v_port)]
    cfg = VendorConfig.from_keys(keys, as_url=as_url, vendor_url=vendor_url)
    try:
        print(f"AS     {as_url}   vendor {vendor_url}   case {case_dir}")
        result = asyncio.run(screen_async(case_dir, aliases, subject_token=hop, config=cfg))
        print(json.dumps(result, indent=2))
        print("vendor received:", json.dumps(vendor.executor.calls[-1]["message"]))

        # Refusal 1: the AS will not issue a wider scope.
        r = httpx.post(
            as_url + "/token",
            data={
                "grant_type": T.TOKEN_EXCHANGE_GRANT,
                "subject_token": hop,
                "subject_token_type": T.BISCUIT_TOKEN_TYPE,
                "audience": T.VENDOR_AUDIENCE,
                "scope": "screen admin",
            },
            auth=(DEFAULT_CLIENT_ID, keys.client_secret),
        )
        print("AS, scope 'screen admin':", r.status_code, r.json()["error"])
        # Refusal 2: the vendor will not run the skill without a token.
        r = httpx.post(vendor_url + RPC_PATH, json={"jsonrpc": "2.0", "id": 1, "method": "x"})
        print("vendor, no token:", r.status_code, r.json()["reason"])
        # Refusal 3: once the run ends, its key is ended in the case keyring; the hop is dead.
        run.close()
        r = httpx.post(
            as_url + "/token",
            data={
                "grant_type": T.TOKEN_EXCHANGE_GRANT,
                "subject_token": hop,
                "subject_token_type": T.BISCUIT_TOKEN_TYPE,
                "audience": T.VENDOR_AUDIENCE,
            },
            auth=(DEFAULT_CLIENT_ID, keys.client_secret),
        )
        print("AS, after the run ended:", r.status_code, r.json()["error"])
        print("audit:", case_dir / "audit.jsonl")
        for line in (case_dir / "audit.jsonl").read_text().splitlines():
            e = json.loads(line)
            print(" ", e["seq"], e["type"], e.get("decision"), e.get("card_kid", "")[:12])
    except VendorError as e:
        print(f"screen failed: {e.reason}: {e}", file=sys.stderr)
        return 1
    finally:
        run.close()
        for s in servers:
            s.should_exit = True
    return 0


def serve(args) -> int:
    keys = DemoKeys.load(args.key_dir)
    authority = Authority(args.identity_key_dir, require_signed_hops=True)
    # Agent keys are ephemeral per run: each exchange is checked against the case's keyring
    # and revocation list, never against long-lived agent keys on disk.
    verifier = CaseKeyringVerifier(authority.public_key, cases_root=Path(args.cases_root))
    path = Path(args.watchlist)
    if path.exists() and not args.plant_case:
        watchlist = load_watchlist(path)
    else:
        planted = []
        if args.plant_case:
            case = json.loads((Path(args.plant_case) / "case.json").read_text())
            first = sorted(case["accounts"])[0]
            planted.append(party_alias(keys.party_alias_key, T.VENDOR_AUDIENCE, first))
        watchlist = generate_watchlist(200, planted=planted)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(watchlist, indent=1))
    as_server, vendor, as_url, vendor_url = build(
        keys, verifier, watchlist, args.as_port, args.vendor_port
    )
    servers = [start(as_server.app(), args.as_port), start(vendor.app, args.vendor_port)]
    print(f"AS {as_url}  vendor {vendor_url}  cases {args.cases_root}  (Ctrl-C to stop)")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for s in servers:
            s.should_exit = True
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--key-dir", default=str(DEFAULT_KEY_DIR), help="A2A keys (data/keys/a2a)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="start both servers, screen a synthetic case, stop")
    s = sub.add_parser("serve", help="keep the AS and the vendor running")
    s.add_argument("--as-port", type=int, default=8781)
    s.add_argument("--vendor-port", type=int, default=8782)
    s.add_argument("--identity-key-dir", default=None, help="Biscuit keys (default data/keys)")
    s.add_argument(
        "--cases-root",
        default=str(DEFAULT_CASES_ROOT),
        help="the orchestrator's cases root; each case's keyring.json + revoked.jsonl are read "
        "per exchange (default outputs/cases)",
    )
    s.add_argument("--watchlist", default=str(DEFAULT_WATCHLIST))
    s.add_argument("--plant-case", default=None, help="case dir whose first account is listed")
    args = ap.parse_args()
    return demo(args) if args.cmd == "demo" else serve(args)


if __name__ == "__main__":
    raise SystemExit(main())
