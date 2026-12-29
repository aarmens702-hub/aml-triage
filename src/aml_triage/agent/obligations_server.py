"""Reporting-obligations tool server (MCP stdio): FINTRAC duties for one case, from the Lean
``AmlRules`` checker (docs/obligations-tool.md, docs/fintrac-rules.md).

Started for one case with ``--case-dir`` (its ``case.json`` gives the accounts, the cutoff and
the agent view). It offers one read-only tool, ``reporting_obligations()``, with no case or
account argument: scope is fixed by the server, so an agent can't ask about another case.

- **Past-only**: transactions come from :class:`aml_triage.agent.store.TxStore` at the case
  cutoff (``timestamp <= alert time``), the same view as the transaction tools.
- **Case-scoped**: a transaction is checked only when both accounts are in the case (the
  gateway's case-filter rule). Every cited transaction is returned in ``transactions`` with both
  accounts, so the gateway's filter can verify it.
- **The rules run in Lean**: Python maps fields, converts to CAD cents, calls the compiled
  checker over JSON stdin/stdout and re-checks its certificates. No rule is evaluated in Python.
  If the checker is missing or fails, the tool returns an error and the case counts as
  *duties not checked*, never as "no duty".

Run:  python -m aml_triage.agent.obligations_server --case-dir outputs/cases/<case_id> \\
          [--checker lean/.lake/build/bin/amlrules] [--log <case_dir>/ledger/obligations.jsonl]
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from aml_triage.agent.contract import (
    CONCISE,
    DETAILED,
    INTERNAL_ERROR,
    TOO_LARGE,
    ContractError,
    ContractServer,
    ResponseFormatArg,
    describe,
)
from aml_triage.agent.server import EvidenceLedger
from aml_triage.agent.store import TxStore
from aml_triage.case import Case, load_case_dir
from aml_triage.rules.checker import CheckerError, CheckerNotBuilt, default_checker_path
from aml_triage.rules.mapping import (
    DEFAULT_CALENDAR,
    DEFAULT_RATES,
    Calendar,
    RateTable,
    UnknownCurrency,
)
from aml_triage.rules.obligations import (
    CASE_SET,
    DEFAULT_MAX_CHECKER_TRANSACTIONS,
    CaseTooLarge,
    reporting_obligations,
)

SERVER_NAME = "aml-obligations"
TOOL_NAME = "reporting_obligations"
EXAMPLE = 'reporting_obligations(response_format="concise")'
DESCRIPTION = (
    "FINTRAC reporting duties for this case, computed by the Lean-verified AmlRules checker "
    "over the case's transactions up to the alert time: large cash (LCTR, Cash format) and "
    "large virtual currency (LVCTR, Bitcoin format), single or 24-hour aggregate, $10,000 or "
    "more in CAD. Each duty has its transaction ids, CAD total, 24-hour window, deadline, "
    "FINTRAC rule reference and a citation id ('rule:<id>'); cite it for any statement that "
    "something is reportable. Each duty and item has relevance 'alert_party' (it concerns the "
    "alert's sender or receiver: open_duties, needs_human_count) or 'case' (routine reporting "
    "for other case accounts, not this alert's decision: case_set_open_duties, "
    "case_set_needs_human, summarised in duty_summary). needs_human lists judgement groups a "
    "person must decide (possible structuring across a 24-hour window boundary, one group per "
    "party with its tx count, CAD total and example ids; an exemption relied on; a directive "
    "country); they are never verdicts and 'no_obligation_found' with needs_human items is "
    "not 'no duty'. data_warnings lists missing data (EFTR not evaluated because the "
    "data has no countries, cash or Bitcoin with an out-of-case counterparty): state them in "
    "the report; they do not block a low-priority recommendation. "
    "Takes no case argument: the case is fixed. response_format='concise' lists the "
    "alert-party duties in full and only summarises the others."
)
_RO = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
_CONCISE_DUTY = (
    "id",
    "cite",
    "duty",
    "relevance",
    "transaction_ids",
    "n_transactions",
    "total_cad",
    "window",
    "deadline",
)
_CONCISE_GROUP = (  # the reason text is given once per kind in needs_human_reasons
    "kind",
    "relevance",
    "party",
    "n_items",
    "n_transactions",
    "total_cad",
    "window",
    "transaction_ids",
    "truncated",
)
_CONCISE_WARNING = ("kind", "reason", "transaction_ids", "n_transactions")
_CONCISE_TX = ("tx_id", "timestamp", "from_account", "to_account", "cad")
CONCISE_MAX_GROUPS = 50
CONCISE_MAX_TX = 100  # cited records returned; the rest are counted (get_transaction has them)


def shape(out: dict[str, Any], response_format: str) -> dict[str, Any]:
    """Concise: every alert-party duty in full, the other in-case duties only as the
    ``duty_summary`` (count and CAD by duty type, top 5 by amount), judgement groups (alert party
    first, capped) and only the transactions those cite. Counts are always the true ones."""
    if response_format != CONCISE:
        return out
    alert = [d for d in out["duties"] if d.get("relevance") != CASE_SET]
    groups = out["needs_human"][:CONCISE_MAX_GROUPS]
    warnings = out.get("data_warnings", [])
    top = (out.get("duty_summary") or {}).get(CASE_SET, {}).get("top") or []
    cited: set[int] = set()
    for x in [*alert, *groups, *warnings, *top]:
        cited.update(x.get("transaction_ids") or [])
    alert_ids = {i for x in [*alert, *groups] if x.get("relevance") != CASE_SET
                 for i in x.get("transaction_ids") or []}  # fmt: skip
    alert_tx = out.get("alert_tx_id")
    by_id = {t["tx_id"]: t for t in out["transactions"]}
    keep = sorted(
        (i for i in cited if i in by_id),
        key=lambda i: (i != alert_tx, i not in alert_ids, -int(by_id[i]["cad_cents"]), i),
    )[:CONCISE_MAX_TX]
    keep_set = set(keep)
    return {
        **out,
        "response_format": CONCISE,
        "case_set_duty_ids": None,  # detailed format only (ids of every case-set duty)
        "duties": [{k: d[k] for k in _CONCISE_DUTY if k in d} for d in alert],
        "duties_listed": len(alert),
        "duties_omitted": int(out.get("total_open_duties", len(out["duties"]))) - len(alert),
        "needs_human": [{k: n[k] for k in _CONCISE_GROUP if k in n} for n in groups],
        "needs_human_reasons": {n["kind"]: n.get("reason") for n in out["needs_human"]},
        "needs_human_omitted": int(out.get("needs_human_omitted", 0))
        + len(out["needs_human"])
        - len(groups),
        "data_warnings": [{k: n[k] for k in _CONCISE_WARNING if k in n} for n in warnings],
        "transactions": [
            {k: t[k] for k in _CONCISE_TX} for t in out["transactions"] if t["tx_id"] in keep_set
        ],
        "transactions_omitted": len(cited) - len(keep),
        "provenance": {
            k: out["provenance"][k] for k in ("amlrules_version", "input_sha256", "checker_sha256")
        },
    }


def build_server(
    case: Case,
    store: TxStore,
    *,
    checker: Path | str | None = None,
    rates: RateTable | None = None,
    calendar: Calendar | None = None,
    window_start_minute: int = 0,
    ledger: EvidenceLedger | None = None,
    timeout: float = 60.0,
    max_transactions: int = DEFAULT_MAX_CHECKER_TRANSACTIONS,
) -> MCPServer:
    if store.cutoff is None:
        raise ValueError("reporting_obligations is past-only: the store needs the case cutoff")
    if store.cutoff != case.cutoff:
        raise ValueError(f"store cutoff {store.cutoff} != case cutoff {case.cutoff}")
    rates = rates or RateTable.load(DEFAULT_RATES)
    calendar = calendar or Calendar.load(DEFAULT_CALENDAR)
    ledger = ledger or EvidenceLedger(None)
    mcp = ContractServer(
        SERVER_NAME,
        instructions=(
            "FINTRAC reporting duties for this case from a Lean-verified checker (read-only). "
            "Demonstration on synthetic data with illustrative exchange rates; filing is a "
            "human action."
        ),
        examples={TOOL_NAME: EXAMPLE},
    )
    seq = {"n": 0}
    cache: dict[str, dict[str, Any]] = {}
    lock = threading.Lock()

    def compute() -> dict[str, Any]:
        with lock:  # idempotent: the case, cutoff, data and checker are fixed for the server
            if "out" not in cache:
                cache["out"] = reporting_obligations(
                    case,
                    store,
                    rates,
                    calendar,
                    checker=checker,
                    window_start_minute=window_start_minute,
                    timeout=timeout,
                    max_checker_transactions=max_transactions,
                )
            return cache["out"]

    @mcp.tool(name=TOOL_NAME, description=describe(DESCRIPTION, EXAMPLE), annotations=_RO)
    def reporting_obligations_tool(response_format: ResponseFormatArg = DETAILED) -> dict[str, Any]:
        seq["n"] += 1
        t0 = time.perf_counter()
        rec: dict[str, Any] = {
            "seq": seq["n"],
            "time": datetime.now().isoformat(timespec="seconds"),
            "tool": TOOL_NAME,
            "args": {} if response_format == DETAILED else {"response_format": response_format},
        }
        try:
            out = compute()
        except CheckerNotBuilt as exc:
            rec.update(error=str(exc), duties_checked=False)
            ledger.write(rec)
            raise ContractError(
                INTERNAL_ERROR,
                f"{exc}. Reporting duties are NOT checked for this case; do not state that "
                "there is no reporting duty.",
            ) from exc
        except CaseTooLarge as exc:
            rec.update(error=str(exc), duties_checked=False)
            ledger.write(rec)
            raise ContractError(
                TOO_LARGE,
                f"{exc}. Reporting duties are NOT checked for this case; report it as an open "
                "issue.",
            ) from exc
        except (CheckerError, UnknownCurrency) as exc:
            rec.update(error=str(exc), duties_checked=False)
            ledger.write(rec)
            raise ContractError(
                INTERNAL_ERROR,
                f"reporting obligations could not be computed: {exc}. Duties are NOT checked "
                "for this case; retrying will not help, report it as an open issue.",
            ) from exc
        res = shape(out, response_format)
        rec.update(
            ms=round((time.perf_counter() - t0) * 1000, 1),
            duties_checked=True,
            status=out["status"],
            open_duties=out["open_duties"],
            needs_human=out["needs_human_count"],
            case_set_open_duties=out["case_set_open_duties"],
            case_set_needs_human=out["case_set_needs_human"],
            needs_human_items=out["needs_human_items"],
            data_warnings=out["data_warnings_count"],
            duty_ids=[d["id"] for d in out["duties"] if d.get("relevance") != CASE_SET],
            needs_human_kinds=sorted({n["kind"] for n in out["needs_human"]}),
            data_warning_kinds=[n["kind"] for n in out["data_warnings"]],
            returned_tx_ids=[t["tx_id"] for t in res["transactions"]],
            input_sha256=out["provenance"]["input_sha256"],
            checker_sha256=out["provenance"]["checker_sha256"],
        )
        ledger.write(rec)
        return res

    return mcp


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="FINTRAC reporting-obligations MCP server (stdio).")
    p.add_argument("--case-dir", required=True, type=Path, help="case directory with case.json")
    p.add_argument("--tx", type=Path, help="agent_tx.parquet (default: case.json's tx_view)")
    p.add_argument(
        "--checker",
        type=Path,
        help="compiled AmlRules binary (default: $AML_RULES_CHECKER or "
        "lean/.lake/build/bin/amlrules)",
    )
    p.add_argument("--rates", type=Path, default=DEFAULT_RATES, help="pinned CAD rate table")
    p.add_argument("--calendar", type=Path, default=DEFAULT_CALENDAR, help="holiday calendar")
    p.add_argument(
        "--window-start-minute",
        type=int,
        default=0,
        help="entity policy: minute of day the fixed 24-hour window starts (0 = midnight)",
    )
    p.add_argument("--log", type=Path, help="JSONL ledger of calls (e.g. <case>/ledger/...)")
    p.add_argument("--timeout", type=float, default=60.0, help="checker timeout, seconds")
    p.add_argument(
        "--max-transactions",
        type=int,
        default=DEFAULT_MAX_CHECKER_TRANSACTIONS,
        help="refuse cases sending more rows than this to the (quadratic) checker",
    )
    p.add_argument("--memory", default="512MB", help="DuckDB memory limit")
    p.add_argument("--threads", type=int, default=2)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    os.umask(0o077)
    args = parse_args(argv)
    case = load_case_dir(args.case_dir)
    tx = args.tx or (Path(case.tx_view) if case.tx_view else None)
    if tx is None:
        raise SystemExit(f"{args.case_dir}/case.json has no tx_view; pass --tx")
    checker = args.checker or default_checker_path()
    if not checker.is_file():
        print(
            f"aml obligations server: WARNING checker not built at {checker}; the tool will "
            "return an error until it is",
            file=sys.stderr,
        )
    store = TxStore(tx, case.cutoff, memory_limit=args.memory, threads=args.threads)
    ledger = EvidenceLedger(args.log)
    ledger.write(
        {
            "seq": 0,
            "event": "start",
            "time": datetime.now().isoformat(timespec="seconds"),
            "case_id": case.case_id,
            "cutoff": case.cutoff.isoformat(sep=" "),
            "checker": str(checker),
            "rates": str(args.rates),
            "calendar": str(args.calendar),
            "window_start_minute": args.window_start_minute,
        }
    )
    print(
        f"aml obligations server: case={case.case_id} cutoff={case.cutoff} checker={checker}",
        file=sys.stderr,
    )
    build_server(
        case,
        store,
        checker=checker,
        rates=RateTable.load(args.rates),
        calendar=Calendar.load(args.calendar),
        window_start_minute=args.window_start_minute,
        ledger=ledger,
        timeout=args.timeout,
        max_transactions=args.max_transactions,
    ).run("stdio")


if __name__ == "__main__":
    main()
