"""Investigation analytics tool server (MCP stdio): six code-derived, read-only tools for one case.

No LLM, no labels, past-only, case-scoped (docs/analytics-tools.md). The server is started for
one case directory and reads its ``case.json`` (accounts, cutoff = the alert's timestamp,
``tx_view``). Every tool reads :class:`aml_triage.analytics.scope.CaseScope`, which wraps the
past-only ``TxStore`` view and returns records only for in-case transactions (both accounts in
the case). An account outside the case gets the same reply as an unknown account.

Tools: ``case_timeline``, ``flow_summary``, ``counterparty_risk``, ``normalise_amounts``,
``structuring_scan``, ``entity_owner``. Each follows the tool contract (agent/contract.py): one
example call in the description, text + ``structuredContent`` on every result,
``response_format`` concise/detailed, and errors that say what to do next.

Run:  python -m aml_triage.agent.analytics_server --case-dir outputs/cases/<case_id> \\
          [--tx data/processed/agent_tx.parquet] \\
          [--registry data/processed/agent_entities.parquet] \\
          [--rates src/aml_triage/rules/rates_cad.json] [--no-entity-owner]
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from aml_triage.agent.contract import (
    CONCISE,
    DETAILED,
    INVALID_ARGUMENT,
    REFUSED,
    TOO_LARGE,
    ContractError,
    ContractServer,
    describe,
)
from aml_triage.analytics import tools as T
from aml_triage.analytics.entities import (
    DEFAULT_REGISTRY,
    OwnerGroups,
    entity_owner,
    load_owner_groups,
)
from aml_triage.analytics.scope import CaseScope
from aml_triage.rules.mapping import DEFAULT_RATES, RateTable

SERVER_NAME = "aml-analytics"
TOOL_NAMES = (
    "case_timeline",
    "flow_summary",
    "counterparty_risk",
    "normalise_amounts",
    "structuring_scan",
    "entity_owner",
)
_RO = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)

AccountArg = Annotated[
    str, Field(description="Case account key '<bank>:<account>', e.g. '40912377:acct3f9a2b4c5d6e'.")
]
OptAccountArg = Annotated[
    str | None,
    Field(description="One case account '<bank>:<account>'; omit for the whole case."),
]
WindowArg = Annotated[
    float | None,
    Field(gt=0, description="Look back this many days from the alert time; omit = all history."),
]
FormatArg = Annotated[
    Literal["detailed", "concise"],
    Field(
        description=(
            "'detailed' (default) = every field; 'concise' = the summary fields only, to save "
            "context. Ids and account keys are kept in both modes."
        )
    ),
]

EXAMPLES = {
    "case_timeline": (
        'case_timeline(account="40912377:acct3f9a2b4c5d6e", bucket="hour", window_days=2)'
    ),
    "flow_summary": 'flow_summary(source="40912377:acct3f9a2b4c5d6e", direction="out", depth=3)',
    "counterparty_risk": 'counterparty_risk(account="40912377:acct3f9a2b4c5d6e", top=10)',
    "normalise_amounts": 'normalise_amounts(tx_ids=[4012, 4013], to="CAD")',
    "structuring_scan": (
        'structuring_scan(account="40912377:acct3f9a2b4c5d6e", direction="in", '
        'payment_format="Cash")'
    ),
    "entity_owner": 'entity_owner(account="40912377:acct3f9a2b4c5d6e")',
}
DESCRIPTIONS = {
    "case_timeline": (
        "In-case transactions (one account, or the whole case when account is omitted) in time "
        "buckets up to the alert time, oldest first: count, CAD total, payment formats, tx_ids "
        "(max 20 per bucket), plus bursts (busy buckets) and the longest quiet gaps. Replaces "
        "many list_transactions calls. too_large means too many buckets: use a bigger bucket "
        "or a smaller window_days."
    ),
    "flow_summary": (
        "Follows money from (direction='out') or into ('in') one case account for up to 3 hops "
        "over in-case transactions, keeping each path time-respecting. Returns the source's "
        "shape (fan-in, fan-out, hub, pass-through), net CAD flow, top paths with CAD carried "
        "and retained per hop, and cycles back to the source. source defaults to the alert's "
        "sender."
    ),
    "counterparty_risk": (
        "Each in-case counterparty of one account with simple documented flags from past "
        "activity (no labels, no model): new_relationship, high_velocity, "
        "many_new_counterparties, round_amounts, high_volume; n_flags = how many fired. Most "
        "flags first, at most 50. Not a model score."
    ),
    "normalise_amounts": (
        "Amounts of up to 50 in-case transactions in CAD cents, from the pinned illustrative "
        "rate table shared with reporting_obligations (id and sha256 returned). Ids that are "
        "unknown, after the alert time or outside the case come back in not_found."
    ),
    "structuring_scan": (
        "Amounts just under a reporting threshold (default CAD 10,000, within 10% below) "
        "received by (direction='in') or sent by one case account, clustered within "
        "window_hours (default 24). Flags clusters that reach the threshold but straddle a "
        "fixed 24-hour window (FINTRAC 24-hour rule). A lead for a human, not a finding."
    ),
    "entity_owner": (
        "Same-owner groups among the case's accounts from the bank's account registry (code, "
        "not a guess). With account: that account's group; without: every group with 2 or "
        "more case accounts. Group ids are opaque and per case."
    ),
}

_KEEP = {
    "case_timeline": ("start", "n_tx", "total_cad", "burst"),
    "flow_paths": ("accounts", "n_hops", "bottleneck_cad", "retained_end_to_end"),
    "counterparty_risk": ("account", "n_flags", "level", "flags"),
    "normalise_amounts": (
        "tx_id",
        "from_account",
        "to_account",
        "paid_cad_cents",
        "received_cad_cents",
    ),
    "clusters": ("n_tx", "total_cad", "first", "last", "straddles_fixed_window", "tx_ids"),
    "entity_owner": ("owner_group", "accounts"),
}


def _pick(recs: list[dict], keys: tuple[str, ...]) -> list[dict]:
    return [{k: r[k] for k in keys if k in r} for r in recs]


def shape(tool: str, out: dict, response_format: str) -> dict:
    """The result in the requested mode; ``detailed`` is returned unchanged."""
    if response_format != CONCISE or not out.get("found", True):
        return out
    out = {**out, "response_format": CONCISE}
    out.pop("rules", None)
    if tool == "case_timeline":
        out["buckets"] = _pick(out["buckets"], _KEEP["case_timeline"])
    elif tool == "flow_summary":
        out["paths"] = _pick(out["paths"], _KEEP["flow_paths"])
        out["cycles"] = _pick(out["cycles"], _KEEP["flow_paths"])
    elif tool == "counterparty_risk":
        out["counterparties"] = _pick(out["counterparties"], _KEEP["counterparty_risk"])
    elif tool == "normalise_amounts":
        out["transactions"] = _pick(out["transactions"], _KEEP["normalise_amounts"])
    elif tool == "structuring_scan":
        out["clusters"] = _pick(out["clusters"], _KEEP["clusters"])
        out.pop("transactions", None)
        out.pop("transactions_truncated", None)
    elif tool == "entity_owner":
        if out.get("groups") is not None:
            out["groups"] = _pick(out["groups"], _KEEP["entity_owner"])
        if out.get("group"):
            out["group"] = _pick([out["group"]], _KEEP["entity_owner"])[0]
    return out


def build_server(
    scope: CaseScope,
    registry: str | Path | None = DEFAULT_REGISTRY,
    entity_owner_enabled: bool = True,
) -> MCPServer:
    mcp = ContractServer(
        SERVER_NAME,
        instructions=(
            "Read-only analytics over this case's transactions up to the alert time, computed "
            "by code (no model, no labels). Only case accounts and in-case transactions appear. "
            "Accounts are '<bank>:<account>'. Cite tx_ids after fetching them with "
            "get_transaction so they enter the evidence ledger."
        ),
        examples=EXAMPLES,
    )
    groups: dict[str, OwnerGroups] = {}

    def run(name: str, fn: Callable[[], dict], response_format: str) -> dict[str, Any]:
        try:
            out = fn()
        except T.TooLarge as exc:
            raise ContractError(TOO_LARGE, str(exc)) from exc
        except (ValueError, TypeError) as exc:
            raise ContractError(INVALID_ARGUMENT, str(exc)) from exc
        return shape(name, out, response_format)

    def owner_groups() -> OwnerGroups:
        if not entity_owner_enabled:
            raise ContractError(
                REFUSED,
                "entity_owner is disabled on this server (started with --no-entity-owner); "
                "use counterparty_risk or flow_summary to relate accounts instead",
            )
        if "g" not in groups:
            try:
                groups["g"] = load_owner_groups(registry or DEFAULT_REGISTRY, scope.accounts)
            except (FileNotFoundError, ValueError) as exc:
                raise ContractError(REFUSED, str(exc)) from exc
        return groups["g"]

    def tool(name: str):
        return mcp.tool(
            name=name, description=describe(DESCRIPTIONS[name], EXAMPLES[name]), annotations=_RO
        )

    @tool("case_timeline")
    def case_timeline(
        account: OptAccountArg = None,
        bucket: Annotated[
            Literal["15min", "hour", "6h", "day"], Field(description="Bucket size.")
        ] = "day",
        window_days: WindowArg = None,
        response_format: FormatArg = DETAILED,
    ) -> dict[str, Any]:
        return run(
            "case_timeline",
            lambda: T.case_timeline(scope, account, bucket, window_days),
            response_format,
        )

    @tool("flow_summary")
    def flow_summary(
        source: OptAccountArg = None,
        direction: Annotated[
            Literal["out", "in"],
            Field(description="'out' = where the money went; 'in' = where it came from."),
        ] = "out",
        depth: Annotated[int, Field(ge=1, le=T.MAX_DEPTH, description="Hops, 1 to 3.")] = 2,
        window_days: WindowArg = None,
        top_k: Annotated[int, Field(ge=1, le=T.MAX_ITEMS, description="Paths to return.")] = 10,
        response_format: FormatArg = DETAILED,
    ) -> dict[str, Any]:
        return run(
            "flow_summary",
            lambda: T.flow_summary(scope, source, direction, depth, window_days, top_k),
            response_format,
        )

    @tool("counterparty_risk")
    def counterparty_risk(
        account: AccountArg,
        top: Annotated[int, Field(ge=1, le=T.MAX_ITEMS, description="Max counterparties.")] = 20,
        response_format: FormatArg = DETAILED,
    ) -> dict[str, Any]:
        return run(
            "counterparty_risk", lambda: T.counterparty_risk(scope, account, top), response_format
        )

    @tool("normalise_amounts")
    def normalise_amounts(
        tx_ids: Annotated[
            list[int], Field(min_length=1, max_length=T.MAX_ITEMS, description="1 to 50 tx_ids.")
        ],
        to: Annotated[Literal["CAD"], Field(description="Target currency (CAD only).")] = "CAD",
        response_format: FormatArg = DETAILED,
    ) -> dict[str, Any]:
        return run(
            "normalise_amounts", lambda: T.normalise_amounts(scope, tx_ids, to), response_format
        )

    @tool("structuring_scan")
    def structuring_scan(
        account: AccountArg,
        direction: Annotated[
            Literal["in", "out", "both"],
            Field(description="'in' = amounts the account received (deposits)."),
        ] = "in",
        threshold_cad: Annotated[
            float, Field(gt=0, description="Reporting threshold in CAD dollars.")
        ] = 10000.0,
        margin_pct: Annotated[
            float, Field(gt=0, lt=100, description="'Just under' = within this % below it.")
        ] = 10.0,
        window_hours: Annotated[
            float, Field(gt=0, le=720, description="Cluster window in hours.")
        ] = 24.0,
        min_count: Annotated[int, Field(ge=2, description="Min amounts per cluster.")] = 2,
        payment_format: Annotated[
            Literal["Cash", "Bitcoin", "Wire", "ACH", "Cheque", "Credit Card"] | None,
            Field(description="Only this payment format; omit for all."),
        ] = None,
        window_start_minute: Annotated[
            int,
            Field(ge=0, le=1439, description="Minute of day the fixed 24h window starts (0)."),
        ] = 0,
        response_format: FormatArg = DETAILED,
    ) -> dict[str, Any]:
        return run(
            "structuring_scan",
            lambda: T.structuring_scan(
                scope,
                account,
                direction,
                threshold_cad,
                margin_pct,
                window_hours,
                min_count,
                payment_format,
                window_start_minute,
            ),
            response_format,
        )

    @tool("entity_owner")
    def entity_owner_tool(
        account: OptAccountArg = None,
        response_format: FormatArg = DETAILED,
    ) -> dict[str, Any]:
        g = owner_groups()
        return run("entity_owner", lambda: entity_owner(g, scope.in_case, account), response_format)

    return mcp


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="AML investigation analytics MCP server (stdio).")
    p.add_argument("--case-dir", required=True, type=Path, help="case directory with case.json")
    p.add_argument("--tx", type=Path, help="agent_tx.parquet (default: the case's tx_view)")
    p.add_argument(
        "--registry",
        type=Path,
        default=DEFAULT_REGISTRY,
        help="aliased entity view agent_entities.parquet (raw HI-Small_accounts.csv only for "
        "raw-keyed test views)",
    )
    p.add_argument("--rates", type=Path, default=DEFAULT_RATES, help="pinned CAD rate table")
    p.add_argument("--no-entity-owner", action="store_true", help="entity_owner answers 'refused'")
    p.add_argument("--memory", default="512MB", help="DuckDB memory limit")
    p.add_argument("--threads", type=int, default=2)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    os.umask(0o077)
    from aml_triage.case import load_case_dir

    args = parse_args(argv)
    case = load_case_dir(args.case_dir)
    scope = CaseScope.from_case(
        case,
        args.tx,
        rates=RateTable.load(args.rates),
        memory_limit=args.memory,
        threads=args.threads,
    )
    print(
        f"aml analytics server: cutoff={case.cutoff} accounts={len(case.accounts)}",
        file=sys.stderr,
    )
    build_server(scope, args.registry, not args.no_entity_owner).run("stdio")


if __name__ == "__main__":
    main()
