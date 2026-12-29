"""Evidence server (MCP stdio): the case's evidence ledger, and the case draft.

Started for one case with ``--case-dir outputs/cases/<case_id>`` (made by
``aml_triage.case.open_case``). The *evidence* is what the transaction tools have already
returned in this case: the tool server writes one ledger line per call (``agent.server --log
<case-dir>/ledger/<agent>.jsonl``), and this server reads every ``<case-dir>/ledger/*.jsonl`` on
each call. Writers and pattern specialists may cite only this evidence.

Tools:

- ``list_evidence()``: every transaction retrieved so far (deduplicated by ``tx_id``), with its
  fields and which tools retrieved it, plus the in-case accounts seen in counterparty results.
  The alert's own transaction is always included (``retrieved_by: ["alert"]``).
- ``get_evidence(tx_id)``: one transaction, only if it is in the evidence; otherwise
  ``found: false`` with ``error: "not in evidence"``.
- ``save_draft(draft)``: writes ``<case-dir>/draft.json`` (``case_id``, ``version``,
  ``saved_at``, ``draft``) and keeps every version in ``<case-dir>/drafts/``. The only write.

Fields come from the same past-only, label-free ``TxStore`` view as the transaction tools (cutoff
= the case's alert time). A ledger id is evidence only if both of its accounts are in the case's
account set, the same rule the gateway applies to tool results, so ids that the gateway withheld
from the model never become evidence.

Run:  python -m aml_triage.agent.evidence_server --case-dir outputs/cases/<case_id>
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from aml_triage.agent.contract import (
    CONCISE,
    DETAILED,
    INVALID_ARGUMENT,
    TOO_LARGE,
    ContractError,
    ContractServer,
    ResponseFormatArg,
    concise_tx,
    describe,
)
from aml_triage.agent.store import TxStore
from aml_triage.case import DEFAULT_VIEW, LEDGER_DIR, Case, load_case_dir

SERVER_NAME = "aml-evidence"
TOOL_NAMES = ("list_evidence", "get_evidence", "save_draft")
MAX_EVIDENCE = 500
MAX_DRAFT_BYTES = 256 * 1024
NOT_IN_EVIDENCE = "not in evidence"
NOT_IN_EVIDENCE_HINT = (
    "only transactions a transaction tool already returned in this case are evidence: call "
    "list_evidence to see their ids, or ask for the record to be retrieved first"
)
_RO = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
_WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)


def read_ledgers(ledger_dir: Path) -> tuple[dict[int, set[str]], set[str]]:
    """{tx_id: tools that returned it}, and accounts returned by counterparty calls, from every
    ``*.jsonl`` in ``ledger_dir``. Start lines, failed calls and torn lines are skipped."""
    tx: dict[int, set[str]] = {}
    accounts: set[str] = set()
    if not ledger_dir.is_dir():
        return tx, accounts
    for f in sorted(ledger_dir.glob("*.jsonl")):
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("error") or not rec.get("tool"):
                    continue
                for t in rec.get("returned_tx_ids") or []:
                    if isinstance(t, int):
                        tx.setdefault(t, set()).add(str(rec["tool"]))
                for a in rec.get("returned_accounts") or []:
                    if isinstance(a, str):
                        accounts.add(a)
    return tx, accounts


class Evidence:
    """The case's evidence, recomputed from the ledgers on every call."""

    def __init__(self, case: Case, store: TxStore):
        self.case = case
        self.store = store
        self.alert_tx_id = int(case.alert["tx_id"])

    def _records(self, ids: list[int]) -> dict[int, dict]:
        if not ids:
            return {}
        rows = self.store._rows(
            f"SELECT * FROM tx WHERE tx_id IN ({', '.join('?' * len(ids))})", ids
        )
        with_memo = getattr(self.store, "_with_memo", None)
        out = {}
        for r in rows:
            rec = self.store._tx_record(r)
            out[rec["tx_id"]] = with_memo(rec) if with_memo else rec
        return out

    def _in_case(self, rec: dict) -> bool:
        acc = self.case.accounts
        return rec["from_account"] in acc and rec["to_account"] in acc

    def current(self) -> tuple[dict[int, dict], list[str]]:
        """{tx_id: record + retrieved_by} (in-case only), and in-case accounts seen."""
        sources, accounts = read_ledgers(self.case.ledger_dir)
        sources.setdefault(self.alert_tx_id, set()).add("alert")
        recs = self._records(sorted(sources))
        ev = {
            t: {**r, "retrieved_by": sorted(sources[t])}
            for t, r in sorted(recs.items())
            if self._in_case(r)
        }
        return ev, sorted(a for a in accounts if a in self.case.accounts)

    def list(
        self,
        limit: int = MAX_EVIDENCE,
        after_tx_id: int | None = None,
        response_format: str = DETAILED,
    ) -> dict[str, Any]:
        """The evidence, oldest tx_id first. ``limit``/``after_tx_id`` page through it;
        ``n_transactions`` is always the whole ledger's count. With the defaults the result is
        the same as before paging existed."""
        ev, accounts = self.current()
        txs = list(ev.values())
        n = len(txs)
        if after_tx_id is not None:
            txs = [t for t in txs if t["tx_id"] > int(after_tx_id)]
        limit = max(1, min(int(limit), MAX_EVIDENCE))
        page = txs[:limit]
        out = {
            "case_id": self.case.case_id,
            "alert_tx_id": self.alert_tx_id,
            "n_transactions": n,
            "returned": len(page),
            "truncated": len(txs) > len(page),
            "order": "tx_id ascending",
            "transactions": page,
            "accounts": accounts,
        }
        if response_format == CONCISE:
            out["transactions"] = [concise_tx(t) for t in page]
            out["response_format"] = CONCISE
        return out

    def get(self, tx_id: int) -> dict[str, Any]:
        ev, _ = self.current()
        rec = ev.get(int(tx_id))
        if rec is None:
            return {
                "found": False,
                "tx_id": int(tx_id),
                "transaction": None,
                "error": NOT_IN_EVIDENCE,
                "hint": NOT_IN_EVIDENCE_HINT,
            }
        retrieved_by = rec.pop("retrieved_by")
        return {
            "found": True,
            "tx_id": int(tx_id),
            "transaction": rec,
            "retrieved_by": retrieved_by,
        }


def save_draft_file(case_dir: Path, case_id: str, draft: Any) -> dict[str, Any]:
    """Write ``draft.json`` atomically and keep a numbered copy in ``drafts/``."""
    if not isinstance(draft, dict):
        raise ValueError(
            'draft must be a JSON object, e.g. {"summary": "...", "cited_tx_ids": [4012]}'
        )
    body = json.dumps(draft, ensure_ascii=False)
    if len(body.encode("utf-8")) > MAX_DRAFT_BYTES:
        raise ValueError(
            f"draft is larger than {MAX_DRAFT_BYTES} bytes; cite tx_ids instead of copying "
            "records into the draft, and shorten the narrative"
        )
    hist = case_dir / "drafts"
    hist.mkdir(parents=True, exist_ok=True)
    version = 1 + max((int(p.stem.split("-")[-1]) for p in hist.glob("draft-*.json")), default=0)
    saved_at = datetime.now(UTC).isoformat(timespec="seconds")
    doc = {"case_id": case_id, "version": version, "saved_at": saved_at, "draft": draft}
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    (hist / f"draft-{version:04d}.json").write_text(text, encoding="utf-8")
    tmp = case_dir / f".draft.json.tmp{os.getpid()}"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, case_dir / "draft.json")
    return {"saved": True, "case_id": case_id, "version": version, "saved_at": saved_at}


EXAMPLES = {
    "list_evidence": 'list_evidence(response_format="concise", limit=100)',
    "get_evidence": "get_evidence(tx_id=4012)",
    "save_draft": (
        'save_draft(draft={"recommendation": "escalate_for_review", "typology": "fan-in", '
        '"cited_tx_ids": [4012, 4013], "open_issues": {"count": 0, "kinds": []}})'
    ),
}
DESCRIPTIONS = {
    "list_evidence": (
        "Every transaction retrieved so far in this case (deduplicated), with its fields and "
        f"the tools that retrieved it, plus in-case accounts seen. Oldest tx_id first, at most "
        f"{MAX_EVIDENCE} per call; when 'truncated' is true, page on with after_tx_id = the "
        "largest tx_id you received. response_format='concise' drops the receiving-side, format "
        "and retrieved_by fields."
    ),
    "get_evidence": (
        "One transaction from the evidence ledger, with every field. Ids not yet retrieved by a "
        "transaction tool in this case return found=false, error 'not in evidence', and a hint."
    ),
    "save_draft": (
        "Save the case draft (a JSON object, at most 256 KB) for the human analyst. Each save is "
        "a new version; the latest is the case's draft. Drafts are never filed or sent."
    ),
}


def build_server(case: Case, store: TxStore) -> MCPServer:
    evidence = Evidence(case, store)
    mcp = ContractServer(
        SERVER_NAME,
        instructions=(
            "The case's evidence ledger: transactions the transaction tools have already "
            "returned in this case. Cite only these. save_draft stores the case draft for a "
            "human analyst."
        ),
        examples=EXAMPLES,
    )

    def tool(name: str, annotations: ToolAnnotations):
        return mcp.tool(
            name=name,
            description=describe(DESCRIPTIONS[name], EXAMPLES[name]),
            annotations=annotations,
        )

    @tool("list_evidence", _RO)
    def list_evidence(
        limit: Annotated[
            int, Field(ge=1, le=MAX_EVIDENCE, description="Max records.")
        ] = MAX_EVIDENCE,
        after_tx_id: Annotated[
            int | None,
            Field(description="Paging: only evidence with tx_id above this."),
        ] = None,
        response_format: ResponseFormatArg = DETAILED,
    ) -> dict[str, Any]:
        return evidence.list(limit, after_tx_id, response_format)

    @tool("get_evidence", _RO)
    def get_evidence(
        tx_id: Annotated[int, Field(description="Transaction id from the evidence ledger.")],
    ) -> dict[str, Any]:
        return evidence.get(tx_id)

    @tool("save_draft", _WRITE)
    def save_draft(
        draft: Annotated[dict[str, Any], Field(description="The case draft, a JSON object.")],
    ) -> dict[str, Any]:
        try:
            return save_draft_file(case.case_dir, case.case_id, draft)
        except ValueError as exc:
            code = TOO_LARGE if "larger than" in str(exc) else INVALID_ARGUMENT
            raise ContractError(code, str(exc)) from exc

    return mcp


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="AML evidence-ledger MCP server (stdio).")
    p.add_argument("--case-dir", required=True, type=Path, help="outputs/cases/<case_id>")
    p.add_argument("--tx", type=Path, help="agent_tx.parquet (default: the case's tx_view)")
    p.add_argument("--memos", type=Path, help="memo overlay (same as agent.server --memos)")
    p.add_argument("--memory", default="256MB", help="DuckDB memory limit")
    p.add_argument("--threads", type=int, default=1)
    return p.parse_args(argv)


def open_store(case: Case, tx: Path | None, memos: Path | None, memory: str, threads: int):
    view = tx or (Path(case.tx_view) if case.tx_view else DEFAULT_VIEW)
    kw: dict[str, Any] = {"memory_limit": memory, "threads": threads}
    if memos is not None:
        kw["memos"] = memos
    return TxStore(view, case.cutoff, **kw)


def main(argv: list[str] | None = None) -> None:
    os.umask(0o077)  # drafts are private (docs/security-review.md, finding 10)
    args = parse_args(argv)
    case = load_case_dir(args.case_dir)
    (args.case_dir / LEDGER_DIR).mkdir(parents=True, exist_ok=True)
    store = open_store(case, args.tx, args.memos, args.memory, args.threads)
    print(f"aml evidence server: case={case.case_id} cutoff={case.cutoff}", file=sys.stderr)
    build_server(case, store).run("stdio")


if __name__ == "__main__":
    main()
