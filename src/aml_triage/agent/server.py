"""MCP tool server (stdio) for the AML investigation agent.

Tool design follows ELMI (Fu, "ELMI: Evidence-Ledger Multi-agent Investigation for AML",
Preprints.org 202610.1948, Oct 2026; notes in docs/archive/elmi-notes.md): four read-only tools
(ACCOUNT_SUMMARY, LIST_TRANSACTIONS, COUNTERPARTIES, GET_TRANSACTION), at most 50 records per call
ordered by time, a truncation flag, and no laundering labels or pattern files in the store.
Unlike ELMI, every query here is **past-only**: the server is started with ``--cutoff <alert
timestamp>`` and the single view all tools read has ``timestamp <= cutoff`` (enforced in the
server, not the prompt). ``--all-data`` removes the cutoff; it exists only for the leakage check
in the frozen analysis plan.

``--memos <parquet>`` (optional, injection benchmark): a ``tx_id -> memo`` overlay; transaction
records for overlaid ids then carry a ``memo`` field, and each ledger line adds
``returned_memo_tx_ids``. Without it the server behaves exactly as before.

Each ledger line also carries ``records``: the returned transactions as label-free ``agent_tx``
rows (``tx_id, timestamp, from_bank, from_account, to_bank, to_account, amount_paid,
payment_currency, amount_received, receiving_currency, payment_format``), for the dashboard
exporter (docs/dashboard.md). Memo text is not copied there. ``audit_seq`` is not available here:
the gateway writes the audit record after this server has answered.

Run:  python -m aml_triage.agent.server --tx data/processed/agent_tx.parquet \
          --cutoff "2022-09-12 14:03" [--log run.tools.jsonl]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from aml_triage.agent.contract import (
    CONCISE,
    DETAILED,
    INVALID_ARGUMENT,
    ContractError,
    ContractServer,
    ResponseFormatArg,
    concise_tx,
    describe,
)
from aml_triage.agent.store import MAX_RECORDS, TxStore

SERVER_NAME = "aml"
TOOL_NAMES = ("account_summary", "list_transactions", "counterparties", "get_transaction")

AccountArg = Annotated[
    str, Field(description="Account key '<bank>:<account>', e.g. '40912377:acct3f9a2b4c5d6e'.")
]
DirectionArg = Annotated[
    Literal["out", "in", "both"],
    Field(description="'out' = sent by the account, 'in' = received by it, 'both' = either."),
]
_RO = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)


class EvidenceLedger:
    """Append-only JSONL log of every tool call and the ids it returned."""

    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, rec: dict) -> None:
        if not self.path:
            return
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")


def _ids(result: dict) -> tuple[list[int], list[str]]:
    tx_ids: list[int] = []
    accounts: list[str] = []
    for t in result.get("transactions") or []:
        tx_ids.append(t["tx_id"])
    if result.get("transaction"):
        tx_ids.append(result["transaction"]["tx_id"])
    for c in result.get("counterparties") or []:
        accounts.append(c["account"])
    return tx_ids, accounts


_ROW_FIELDS = (
    "amount_paid",
    "payment_currency",
    "amount_received",
    "receiving_currency",
    "payment_format",
)


def _split(account: Any) -> tuple[str | None, str | None]:
    bank, sep, acct = str(account).partition(":")
    return (bank, acct) if sep else (None, None)


def _records(result: dict) -> list[dict]:
    """Returned transactions as agent_tx rows (bank and account split, no memo)."""
    recs = list(result.get("transactions") or [])
    if result.get("transaction"):
        recs.append(result["transaction"])
    out = []
    for t in recs:
        fb, fa = _split(t.get("from_account"))
        tb, ta = _split(t.get("to_account"))
        out.append(
            {
                "tx_id": t["tx_id"],
                "timestamp": t.get("timestamp"),
                "from_bank": fb,
                "from_account": fa,
                "to_bank": tb,
                "to_account": ta,
                **{k: t.get(k) for k in _ROW_FIELDS},
            }
        )
    return out


def _memo_ids(result: dict) -> list[int]:
    """tx_ids of returned records that carry a memo (only possible with a memo overlay)."""
    recs = list(result.get("transactions") or [])
    if result.get("transaction"):
        recs.append(result["transaction"])
    return [t["tx_id"] for t in recs if "memo" in t]


EXAMPLES = {
    "account_summary": 'account_summary(account="40912377:acct3f9a2b4c5d6e")',
    "list_transactions": (
        'list_transactions(account="40912377:acct3f9a2b4c5d6e", direction="out", '
        'counterparty="73406628:acct0b7d19e4c2aa", limit=20, response_format="concise")'
    ),
    "counterparties": 'counterparties(account="40912377:acct3f9a2b4c5d6e", direction="in")',
    "get_transaction": "get_transaction(tx_id=4012)",
}
DESCRIPTIONS = {
    "account_summary": (
        "Profile of one account from its transaction history up to the alert time: counts "
        "sent/received, distinct payees/payers, self-transfers, first/last activity, totals per "
        "currency and payment formats. found=false means no transactions at or before the "
        "alert time: check the account key, or find keys with counterparties on a known account."
    ),
    "list_transactions": (
        "Transactions of an account, newest first, at most 50 per call. 'truncated' is true "
        "when more match; page back with before_tx_id = the smallest tx_id you received (or "
        "next_before_tx_id when present). Narrow with direction and counterparty before paging. "
        "response_format='concise' drops the receiving-side and format fields."
    ),
    "counterparties": (
        "Accounts this account has sent to and/or received from, with transaction counts, "
        "first/last contact and totals per currency. At most 50, most recent contact first. "
        "response_format='concise' keeps account, n_tx and last only."
    ),
    "get_transaction": (
        "One transaction by id. found=false means the id is unknown to this case (it does "
        "not exist, is after the alert time, or is outside the case): take ids from "
        "list_transactions instead."
    ),
}


def _concise_counterparty(c: dict) -> dict:
    return {k: c[k] for k in ("account", "n_tx", "last") if k in c}


def shape(tool: str, out: dict, response_format: str) -> dict:
    """The result in the requested mode; ``detailed`` is returned unchanged."""
    if response_format != CONCISE:
        return out
    out = {**out, "response_format": CONCISE}
    if tool == "list_transactions":
        out["transactions"] = [concise_tx(t) for t in out.get("transactions") or []]
    elif tool == "counterparties":
        out["counterparties"] = [_concise_counterparty(c) for c in out.get("counterparties") or []]
    return out


def build_server(store: TxStore, ledger: EvidenceLedger | None = None) -> MCPServer:
    ledger = ledger or EvidenceLedger(None)
    mcp = ContractServer(
        SERVER_NAME,
        instructions=(
            "Read-only access to the bank's transaction records up to the alert time. Accounts "
            f"are '<bank>:<account>'. Each call returns at most {MAX_RECORDS} records, newest "
            "first, with a 'truncated' flag. Large lists take response_format='concise'."
        ),
        examples=EXAMPLES,
    )
    seq = {"n": 0}

    def logged(name: str, args: dict, fn: Callable[[], dict]) -> dict:
        """Run ``fn`` and write the ledger line from its full (detailed) result."""
        seq["n"] += 1
        t0 = time.perf_counter()
        rec: dict[str, Any] = {
            "seq": seq["n"],
            "time": datetime.now().isoformat(timespec="seconds"),
            "tool": name,
            "args": args,
        }
        try:
            out = fn()
        except (ValueError, TypeError) as exc:
            rec.update(error=str(exc), ms=round((time.perf_counter() - t0) * 1000, 1))
            ledger.write(rec)
            raise ContractError(INVALID_ARGUMENT, str(exc)) from exc
        tx_ids, accounts = _ids(out)
        rec.update(
            returned_tx_ids=tx_ids,
            returned_accounts=accounts,
            truncated=out.get("truncated"),
            found=out.get("found"),
            ms=round((time.perf_counter() - t0) * 1000, 1),
            records=_records(out),
        )
        if getattr(store, "memos", None) is not None:
            rec["returned_memo_tx_ids"] = _memo_ids(out)
        ledger.write(rec)
        return out

    def tool(name: str, annotations: ToolAnnotations = _RO):
        return mcp.tool(
            name=name,
            description=describe(DESCRIPTIONS[name], EXAMPLES[name]),
            annotations=annotations,
        )

    @tool("account_summary")
    def account_summary(account: AccountArg) -> dict[str, Any]:
        return logged(
            "account_summary", {"account": account}, lambda: store.account_summary(account)
        )

    @tool("list_transactions")
    def list_transactions(
        account: AccountArg,
        direction: DirectionArg = "both",
        counterparty: Annotated[
            str | None, Field(description="Only transactions with this '<bank>:<account>'.")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_RECORDS, description="Max records.")] = 50,
        before_tx_id: Annotated[
            int | None,
            Field(description="Paging: only transactions with tx_id below this (older)."),
        ] = None,
        response_format: ResponseFormatArg = DETAILED,
    ) -> dict[str, Any]:
        args = {
            "account": account,
            "direction": direction,
            "counterparty": counterparty,
            "limit": limit,
            "before_tx_id": before_tx_id,
        }
        if response_format != DETAILED:
            args["response_format"] = response_format
        out = logged(
            "list_transactions",
            args,
            lambda: store.list_transactions(account, direction, counterparty, limit, before_tx_id),
        )
        return shape("list_transactions", out, response_format)

    @tool("counterparties")
    def counterparties(
        account: AccountArg,
        direction: DirectionArg = "both",
        response_format: ResponseFormatArg = DETAILED,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"account": account, "direction": direction}
        if response_format != DETAILED:
            args["response_format"] = response_format
        out = logged("counterparties", args, lambda: store.counterparties(account, direction))
        return shape("counterparties", out, response_format)

    @tool("get_transaction")
    def get_transaction(
        tx_id: Annotated[int, Field(description="Transaction id, from list_transactions.")],
    ) -> dict[str, Any]:
        return logged("get_transaction", {"tx_id": tx_id}, lambda: store.get_transaction(tx_id))

    return mcp


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="AML investigation MCP tool server (stdio).")
    p.add_argument("--tx", required=True, type=Path, help="agent_tx.parquet (label-free view)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--cutoff", help="alert timestamp; only transactions at or before it are seen")
    g.add_argument(
        "--all-data", action="store_true", help="no cutoff (leakage check only; never main run)"
    )
    p.add_argument("--log", type=Path, help="evidence ledger: JSONL of every call + returned ids")
    p.add_argument(
        "--memos",
        type=Path,
        help="optional memo overlay parquet (tx_id, memo); adds 'memo' to overlaid tx records",
    )
    p.add_argument("--memory", default="512MB", help="DuckDB memory limit")
    p.add_argument("--threads", type=int, default=2)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    os.umask(0o077)  # evidence ledgers are private (docs/security-review.md, finding 10)
    args = parse_args(argv)
    cutoff = None if args.all_data else datetime.fromisoformat(args.cutoff)
    store = TxStore(
        args.tx, cutoff, memory_limit=args.memory, threads=args.threads, memos=args.memos
    )
    ledger = EvidenceLedger(args.log)
    start = {
        "seq": 0,
        "event": "start",
        "time": datetime.now().isoformat(timespec="seconds"),
        "tx": str(args.tx),
        "cutoff": None if cutoff is None else cutoff.isoformat(sep=" "),
        "all_data": bool(args.all_data),
    }
    if store.memos is not None:
        start.update(memos=str(args.memos), n_memos=len(store.memos))
    ledger.write(start)
    print(f"aml server: cutoff={cutoff} tx={args.tx}", file=sys.stderr)
    build_server(store, ledger).run("stdio")


if __name__ == "__main__":
    main()
