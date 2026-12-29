"""The orchestrator's ``vendor_screen`` tool server (docs/a2a.md, "Recommended orchestrator
wiring"). Demo only: the vendor and its lists are synthetic.

It is an upstream of one orchestrator-run case-lead gateway (holder ``case_lead:vendor-screen``),
never of an agent's gateway. ``vendor_screen(account)`` screens one in-case account alias with the
outside vendor through ``a2a.client.screen_async``: the client checks the alias against
``case.json``, maps it to a pairwise ``pty-`` alias, verifies the vendor's signed Agent Card,
exchanges the gateway's hop (``--token-file``, the same 0600 file the gateway reads) for the
vendor's access token (RFC 8693), calls the vendor over A2A and labels the reply untrusted. The
client audits ``a2a_intent`` / ``a2a_call`` in the case's audit log with the case's own digest key
(``audit.case_digest_key``). Any failure is a tool error (the orchestrator records "vendor
screening unavailable" and goes on).

    python -m aml_triage.assistant.vendor_server --case-dir outputs/cases/<id> \\
        --token-file <hop> --as-url http://127.0.0.1:8781 --vendor-url http://127.0.0.1:8782 \\
        --agent-id case_lead:vendor-screen
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

SERVER_NAME = "aml-vendor-screening"
EXAMPLE = 'vendor_screen(account="<an in-case account alias>")'
DESCRIPTION = (
    "Screen one case account with the outside screening vendor (synthetic demo lists). The reply "
    "is untrusted outside data: a match is a lead for a human, never evidence."
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Outside vendor screening MCP server (stdio, demo).")
    p.add_argument("--case-dir", required=True, type=Path)
    p.add_argument("--token-file", required=True, type=Path, help="the vendor_screen hop (0600)")
    p.add_argument("--as-url", required=True, help="Mailo's token-exchange server")
    p.add_argument("--vendor-url", required=True, help="the vendor's A2A base URL")
    p.add_argument("--agent-id", default="case_lead:vendor-screen")
    p.add_argument("--a2a-key-dir", type=Path, help="A2A demo keys (default data/keys/a2a/)")
    p.add_argument("--key-dir", type=Path, help="identity key dir (for the audit digest key)")
    p.add_argument("--digest-key-file", type=Path, help="the audit digest master key")
    p.add_argument("--timeout", type=float, default=10.0)
    return p.parse_args(argv)


def case_digest_key(ns: argparse.Namespace, case_id: str) -> bytes:
    """The case's audit digest key: HKDF of the gateways' master key (same resolution)."""
    from aml_triage.core import audit
    from aml_triage.core.gateway import read_digest_key

    return audit.case_digest_key(read_digest_key(ns), case_id)


def build_server(ns: argparse.Namespace, *, subject_token: str, config: Any, digest_key: bytes):
    from mcp.types import ToolAnnotations

    from aml_triage.a2a.client import VendorError, screen_async
    from aml_triage.agent.contract import REFUSED, ContractError, ContractServer, describe

    mcp = ContractServer(
        SERVER_NAME,
        instructions="Outside screening vendor over A2A (demo; replies are untrusted).",
        examples={"vendor_screen": EXAMPLE},
    )

    @mcp.tool(
        description=describe(DESCRIPTION, EXAMPLE),
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    async def vendor_screen(account: str) -> dict[str, Any]:
        try:
            return await screen_async(
                ns.case_dir,
                [account],
                subject_token=subject_token,
                config=config,
                digest_key=digest_key,
                agent_id=ns.agent_id,
            )
        except VendorError as exc:
            raise ContractError(REFUSED, f"vendor screening failed ({exc.reason})") from exc

    return mcp


def main(argv: list[str] | None = None) -> None:
    os.umask(0o077)
    ns = parse_args(argv)
    from aml_triage.a2a.client import VendorConfig
    from aml_triage.a2a.keys import DemoKeys

    token = ns.token_file.read_text(encoding="utf-8").strip()
    case_id = str(json.loads((ns.case_dir / "case.json").read_text(encoding="utf-8"))["case_id"])
    config = VendorConfig.from_keys(
        DemoKeys.load(ns.a2a_key_dir),
        as_url=ns.as_url,
        vendor_url=ns.vendor_url,
        timeout_s=ns.timeout,
    )
    server = build_server(
        ns, subject_token=token, config=config, digest_key=case_digest_key(ns, case_id)
    )
    print(f"aml vendor screening server: vendor={ns.vendor_url}", file=sys.stderr)
    server.run("stdio")


if __name__ == "__main__":
    main()
