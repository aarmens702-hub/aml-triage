"""Entity graph (memory v2): who paid whom, built by code from transaction tool results.

AML is a graph problem, and the transaction view already *is* the graph, so the trusted part of
entity memory needs no model: ``ingest_records`` / ``ingest_tool_result`` / ``ingest_ledger``
take the structured records the transaction tools returned (``tx_id``, timestamp, accounts,
amount, currency, format; never memo text) and store them. Only code calls these; no agent tool
writes ``paid`` edges, so they are trusted by construction (``source = tool_result``, lineage =
the ``graph_tx`` rows they aggregate).

Tables (``<memory dir>/entity_graph.sqlite``):

- ``graph_tx``: one row per transaction seen in any case (immutable; a second sighting with
  different fields is refused as a conflict).
- ``nodes``: accounts with bank, first and last activity.
- ``edges``: ``paid`` edges (one per ordered account pair, aggregated from ``graph_tx``, with
  ``valid_from``/``valid_to`` = first and last payment), analyst-asserted ``same_owner`` /
  ``controls`` edges (trusted, ``source = human``) and model-proposed candidates (always
  ``untrusted``, status ``candidate``; never followed unless asked for, never promoted).
- ``graph_cases``: which accounts each case covered (for the cross-case aggregate).
- ``history``: hash-chained, append-only log of every ingest, assertion and retraction.

Queries are recursive SQL (``WITH RECURSIVE``): ``neighbours`` (k-hop reach with a time
window), ``flow_paths`` (time-respecting money paths, cycles when ``dst == src``) and
``crosscase`` (aggregate counts only). With a ``Scope`` every query walks only through the
case's accounts; out-of-case accounts are never named, only counted
(``withheld_out_of_case``). Every edge in a result carries its ``label``, and the result carries
``untrusted_count`` so the memory server can taint the session on read.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from aml_triage.agent.store import round_amount
from aml_triage.core.memory import (
    DEFAULT_DIR,
    HISTORY_SQL,
    TRUSTED,
    UNTRUSTED,
    MemoryDenied,
    MemoryStoreError,
    NotFound,
    Scope,
    _now,
    chain_append,
    chain_verify,
    is_agent_id,
    norm_ts,
    private_connect,
    redact_payload,
)

GRAPH_FILE = "entity_graph.sqlite"
PAID = "paid"
ASSERTED_KINDS = ("same_owner", "controls")
EDGE_KINDS = (PAID, *ASSERTED_KINDS)
# same_bank is not stored: it is the ``bank`` column of ``nodes`` (code-derived, trusted).
STATUSES = ("active", "candidate", "retracted", "rejected")
SOURCE_TOOLS = ("list_transactions", "get_transaction", "get_evidence", "list_evidence")
BUILDER = "graph_builder"

MAX_HOPS = 3
MAX_PATH_HOPS = 4
MAX_RESULTS = 50
MAX_PATH_ROWS = 20000  # cap on rows the recursive path search may generate
TX_SAMPLE = 10  # tx ids shown per edge (newest first), for citation
MAX_NOTE = 1000

_ACCOUNT = re.compile(r"^[0-9A-Za-z]{1,32}:[0-9A-Za-z]{1,32}$")
_TX_REF = re.compile(r"^tx:\d{1,18}$")
_EDGE_ID = re.compile(r"^e-(paid|same_owner|controls)-[0-9a-f]{16}$")
_CURRENCY = re.compile(r"^[A-Za-z0-9 ._()-]{1,40}$")
_FORMAT = re.compile(r"^[A-Za-z0-9 ._()-]{1,40}$")


class GraphError(MemoryStoreError):
    code = "graph_error"


class GraphConflict(GraphError):
    """A transaction was seen again with different fields (a bug or tampering)."""

    code = "graph_conflict"


_SQL = (
    """
CREATE TABLE IF NOT EXISTS graph_tx (
  tx_id INTEGER PRIMARY KEY,
  src TEXT NOT NULL,
  dst TEXT NOT NULL,
  ts TEXT NOT NULL,
  amount REAL,
  currency TEXT,
  payment_format TEXT,
  case_id TEXT NOT NULL,
  recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS graph_tx_src ON graph_tx(src, ts);
CREATE INDEX IF NOT EXISTS graph_tx_dst ON graph_tx(dst, ts);
CREATE TRIGGER IF NOT EXISTS graph_tx_immutable BEFORE UPDATE ON graph_tx BEGIN
  SELECT RAISE(ABORT, 'transactions are immutable');
END;
CREATE TRIGGER IF NOT EXISTS graph_tx_no_delete BEFORE DELETE ON graph_tx BEGIN
  SELECT RAISE(ABORT, 'transactions are never deleted');
END;
CREATE TABLE IF NOT EXISTS nodes (
  account TEXT PRIMARY KEY,
  bank TEXT NOT NULL,
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_cases (
  case_id TEXT NOT NULL,
  account TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  PRIMARY KEY (case_id, account)
);
CREATE TABLE IF NOT EXISTS edges (
  edge_id TEXT PRIMARY KEY,
  src TEXT NOT NULL,
  dst TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('paid', 'same_owner', 'controls')),
  n_tx INTEGER,
  totals TEXT,
  first_ts TEXT,
  last_ts TEXT,
  valid_from TEXT NOT NULL,
  valid_to TEXT,
  recorded_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  case_id TEXT,
  source TEXT NOT NULL
    CHECK (source IN ('tool_result', 'agent_inference', 'untrusted_text', 'human')),
  derived_from TEXT NOT NULL,
  label TEXT NOT NULL CHECK (label IN ('trusted', 'untrusted')),
  status TEXT NOT NULL CHECK (status IN ('active', 'candidate', 'retracted', 'rejected')),
  asserted_by TEXT NOT NULL,
  note TEXT,
  session_tainted INTEGER NOT NULL DEFAULT 0,
  closed_at TEXT,
  closed_by TEXT
);
CREATE INDEX IF NOT EXISTS edges_src ON edges(src, kind, status);
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst, kind, status);
CREATE TRIGGER IF NOT EXISTS edges_no_delete BEFORE DELETE ON edges BEGIN
  SELECT RAISE(ABORT, 'edges are never deleted; retract them');
END;
-- paid edges come only from the builder, are trusted and active
CREATE TRIGGER IF NOT EXISTS edges_paid_rules BEFORE INSERT ON edges
WHEN NEW.kind = 'paid' AND (NEW.source <> 'tool_result' OR NEW.label <> 'trusted'
  OR NEW.status <> 'active' OR NEW.asserted_by <> 'graph_builder') BEGIN
  SELECT RAISE(ABORT, 'paid edges are built by code from transaction records');
END;
-- a trusted asserted edge is a person's; anything an agent proposes is an untrusted candidate
CREATE TRIGGER IF NOT EXISTS edges_asserted_rules BEFORE INSERT ON edges
WHEN NEW.kind <> 'paid' AND NOT (
  (NEW.source = 'human' AND NEW.label = 'trusted' AND NEW.status = 'active')
  OR (NEW.source IN ('agent_inference', 'untrusted_text') AND NEW.label = 'untrusted'
      AND NEW.status = 'candidate')) BEGIN
  SELECT RAISE(ABORT, 'asserted edges are human (trusted) or untrusted candidates');
END;
CREATE TRIGGER IF NOT EXISTS edges_identity_fixed BEFORE UPDATE ON edges
WHEN NEW.edge_id IS NOT OLD.edge_id OR NEW.src IS NOT OLD.src OR NEW.dst IS NOT OLD.dst
  OR NEW.kind IS NOT OLD.kind OR NEW.source IS NOT OLD.source
  OR NEW.asserted_by IS NOT OLD.asserted_by OR NEW.recorded_at IS NOT OLD.recorded_at
  OR NEW.session_tainted IS NOT OLD.session_tainted OR NEW.case_id IS NOT OLD.case_id BEGIN
  SELECT RAISE(ABORT, 'edge identity and provenance are fixed');
END;
CREATE TRIGGER IF NOT EXISTS edges_label_down_only BEFORE UPDATE OF label ON edges
WHEN OLD.label = 'untrusted' AND NEW.label = 'trusted' BEGIN
  SELECT RAISE(ABORT, 'an untrusted edge can never become trusted');
END;
CREATE TRIGGER IF NOT EXISTS edges_candidate_stays BEFORE UPDATE OF status ON edges
WHEN OLD.status = 'candidate' AND NEW.status NOT IN ('candidate', 'rejected') BEGIN
  SELECT RAISE(ABORT, 'a candidate edge is never promoted; a person asserts a new edge');
END;
CREATE TRIGGER IF NOT EXISTS edges_closed_stay_closed BEFORE UPDATE ON edges
WHEN OLD.status IN ('retracted', 'rejected') BEGIN
  SELECT RAISE(ABORT, 'a retracted or rejected edge is history');
END;
"""
    + HISTORY_SQL
)


def _check_account(a: Any, what: str = "account") -> str:
    a = str(a)
    if not _ACCOUNT.match(a):
        raise ValueError(f"invalid {what} {a!r}: expected '<bank>:<account>'")
    return a


def _account_of(rec: Mapping[str, Any], side: str) -> str:
    """'<bank>:<account>' from a tool record (``from_account`` = '<bank>:<acct>') or a ledger
    ``records`` row (``from_bank`` and ``from_account`` split)."""
    acct = rec.get(f"{side}_account")
    bank = rec.get(f"{side}_bank")
    if bank is not None and acct is not None and ":" not in str(acct):
        return _check_account(f"{bank}:{acct}", f"{side} account")
    return _check_account(acct, f"{side} account")


def _paid_edge_id(src: str, dst: str) -> str:
    return "e-paid-" + hashlib.sha256(f"{src}|{dst}".encode()).hexdigest()[:16]


def _record(
    rec: Mapping[str, Any],
) -> tuple[int, str, str, str, float | None, str | None, str | None]:
    """Validate one transaction record; memo text and any other field is ignored."""
    tx_id = rec.get("tx_id")
    if isinstance(tx_id, bool) or not isinstance(tx_id, int) or tx_id < 0:
        raise ValueError(f"bad tx_id {tx_id!r}")
    src, dst = _account_of(rec, "from"), _account_of(rec, "to")
    if rec.get("timestamp") is None:
        raise ValueError(f"tx {tx_id}: no timestamp")
    ts = norm_ts(rec["timestamp"])
    amount = rec.get("amount_paid")
    cur = rec.get("payment_currency")
    if cur is not None and not _CURRENCY.match(str(cur)):
        raise ValueError(f"tx {tx_id}: bad currency")
    if amount is not None:
        if isinstance(amount, bool) or not isinstance(amount, int | float):
            raise ValueError(f"tx {tx_id}: bad amount")
        amount = round_amount(amount, None if cur is None else str(cur))  # 8 dp for Bitcoin
    fmt = rec.get("payment_format")
    if fmt is not None and not _FORMAT.match(str(fmt)):
        raise ValueError(f"tx {tx_id}: bad payment format")
    return (
        tx_id,
        src,
        dst,
        ts,
        amount,
        None if cur is None else str(cur),
        (None if fmt is None else str(fmt)),
    )


def records_from_result(result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The transaction records in a tool result (``transactions`` list and/or ``transaction``)."""
    recs = [r for r in (result.get("transactions") or []) if isinstance(r, Mapping)]
    one = result.get("transaction")
    if isinstance(one, Mapping):
        recs.append(one)
    return recs


class EntityGraph:
    """The entity graph store. ``ingest_*`` are code-only (orchestrator / seal); the query
    methods take an agent ``Scope``; ``add_edge`` / ``retract_edge`` / ``reject_candidate`` are
    for people; ``propose_edge`` is the only agent write, and it only makes candidates."""

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root else DEFAULT_DIR
        self.path = self.root / GRAPH_FILE
        self.con = private_connect(self.path)
        self.con.executescript(_SQL)

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> EntityGraph:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- building (code only) ----------------------------------------------------------------

    def ingest_records(
        self,
        records: Iterable[Mapping[str, Any]],
        case_id: str,
        case_accounts: Iterable[str] = (),
        actor: str = BUILDER,
    ) -> dict[str, int]:
        """Store transaction records from a transaction tool (code path only, never an agent
        tool) and refresh the ``paid`` edges they touch. All or nothing: one bad or conflicting
        record refuses the batch. Returns counts (new transactions, edges refreshed)."""
        case_id = str(case_id)
        rows = [_record(r) for r in records]
        accounts = sorted({_check_account(a) for a in case_accounts})
        con = self.con
        now = _now()
        new = 0
        pairs: set[tuple[str, str]] = set()
        try:
            con.execute("BEGIN IMMEDIATE")
            for tx_id, src, dst, ts, amount, cur, fmt in rows:
                old = con.execute(
                    "SELECT src, dst, ts, amount, currency FROM graph_tx WHERE tx_id = ?",
                    (tx_id,),
                ).fetchone()
                if old is not None:
                    if tuple(old) != (src, dst, ts, amount, cur):
                        raise GraphConflict(
                            f"tx {tx_id} was seen before with different fields; refusing the batch"
                        )
                    continue
                con.execute(
                    "INSERT INTO graph_tx(tx_id, src, dst, ts, amount, currency, payment_format, "
                    "case_id, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (tx_id, src, dst, ts, amount, cur, fmt, case_id, now),
                )
                new += 1
                pairs.add((src, dst))
                for a in (src, dst):
                    con.execute(
                        "INSERT INTO nodes(account, bank, first_seen, last_seen, recorded_at) "
                        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(account) DO UPDATE SET "
                        "first_seen = min(first_seen, excluded.first_seen), "
                        "last_seen = max(last_seen, excluded.last_seen)",
                        (a, a.split(":", 1)[0], ts, ts, now),
                    )
            for src, dst in sorted(pairs):
                self._refresh_paid(src, dst, case_id, now)
            for a in accounts:
                con.execute(
                    "INSERT OR IGNORE INTO graph_cases(case_id, account, recorded_at) "
                    "VALUES (?, ?, ?)",
                    (case_id, a, now),
                )
            if new or accounts:
                chain_append(
                    con,
                    "ingest",
                    None,
                    actor,
                    {"case_id": case_id, "new_tx": new, "edges": len(pairs), "accounts": accounts},
                )
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        return {"new_tx": new, "edges_refreshed": len(pairs), "case_accounts": len(accounts)}

    def _refresh_paid(self, src: str, dst: str, case_id: str, now: str) -> None:
        agg = self.con.execute(
            "SELECT count(*), min(ts), max(ts) FROM graph_tx WHERE src = ? AND dst = ?",
            (src, dst),
        ).fetchone()
        totals = {
            (r[0] or "unknown"): round_amount(r[1] or 0.0, r[0])
            for r in self.con.execute(
                "SELECT currency, sum(amount) FROM graph_tx WHERE src = ? AND dst = ? "
                "GROUP BY currency ORDER BY currency",
                (src, dst),
            )
        }
        eid = _paid_edge_id(src, dst)
        exists = self.con.execute("SELECT 1 FROM edges WHERE edge_id = ?", (eid,)).fetchone()
        if exists:
            self.con.execute(
                "UPDATE edges SET n_tx = ?, totals = ?, first_ts = ?, last_ts = ?, "
                "valid_from = ?, valid_to = ?, updated_at = ? WHERE edge_id = ?",
                (agg[0], json.dumps(totals), agg[1], agg[2], agg[1], agg[2], now, eid),
            )
        else:
            self.con.execute(
                "INSERT INTO edges(edge_id, src, dst, kind, n_tx, totals, first_ts, last_ts, "
                "valid_from, valid_to, recorded_at, updated_at, case_id, source, derived_from, "
                "label, status, asserted_by) VALUES (?, ?, ?, 'paid', ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "'tool_result', '[\"graph_tx\"]', 'trusted', 'active', ?)",
                (
                    eid,
                    src,
                    dst,
                    agg[0],
                    json.dumps(totals),
                    agg[1],
                    agg[2],
                    agg[1],
                    agg[2],
                    now,
                    now,
                    case_id,
                    BUILDER,
                ),
            )

    def ingest_tool_result(
        self,
        tool: str,
        result: Mapping[str, Any],
        case_id: str,
        case_accounts: Iterable[str] = (),
    ) -> dict[str, int]:
        """Ingest one transaction tool result (as the tool server returned it). Other tools are
        refused: only transaction records become ``paid`` edges."""
        if tool not in SOURCE_TOOLS:
            raise GraphError(f"{tool!r} is not a transaction tool; nothing is ingested", "bad_tool")
        return self.ingest_records(records_from_result(result), case_id, case_accounts)

    def ingest_ledger(
        self, ledger_dir: str | Path, case_id: str, case_accounts: Iterable[str] = ()
    ) -> dict[str, int]:
        """Ingest a case's evidence ledger (``<case dir>/ledger/*.jsonl``, written by the
        transaction tool server). Uses each line's ``records`` (label-free ``agent_tx`` rows,
        no memo text). Lines without ``records`` (older ledgers) add nothing."""
        recs: list[Mapping[str, Any]] = []
        for path in sorted(Path(ledger_dir).glob("*.jsonl")):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise GraphError(f"{path.name}: unreadable ledger line") from exc
                    if obj.get("tool") in SOURCE_TOOLS:
                        recs += [r for r in obj.get("records") or [] if isinstance(r, Mapping)]
        return self.ingest_records(recs, case_id, case_accounts)

    # ---- people ------------------------------------------------------------------------------

    @staticmethod
    def _person(actor: str) -> str:
        actor = str(actor).strip()
        if not actor or not re.match(r"^[A-Za-z0-9_.:@/-]{1,128}$", actor) or is_agent_id(actor):
            raise MemoryDenied("asserted edges are added by a named person", "agent_approver")
        return actor

    def _check_refs(self, refs: Sequence[str]) -> list[str]:
        if isinstance(refs, str | bytes):
            raise ValueError("derived_from must be a list")
        out = []
        for r in map(str, refs):
            if _TX_REF.match(r):
                if not self.con.execute(
                    "SELECT 1 FROM graph_tx WHERE tx_id = ?", (int(r[3:]),)
                ).fetchone():
                    raise NotFound(f"{r} is not a transaction in the graph")
            elif _EDGE_ID.match(r):
                row = self.con.execute("SELECT label FROM edges WHERE edge_id = ?", (r,)).fetchone()
                if row is None:
                    raise NotFound(f"no edge {r!r}")
                if row[0] != TRUSTED:
                    raise MemoryDenied(
                        f"{r} is untrusted; an asserted edge may not derive from it", "untrusted"
                    )
            else:
                raise ValueError(f"bad reference {r!r}: use 'tx:<id>' or an edge id")
            if r not in out:
                out.append(r)
        if len(out) > 50:
            raise ValueError("at most 50 references")
        return out

    def add_edge(
        self,
        src: str,
        dst: str,
        kind: str,
        approver: str,
        *,
        valid_from: str | None = None,
        valid_to: str | None = None,
        note: str = "",
        derived_from: Sequence[str] = (),
    ) -> dict[str, Any]:
        """An analyst asserts ``same_owner`` or ``controls`` (trusted, ``source = human``). It may
        cite transactions and trusted edges, never a candidate (candidates are untrusted)."""
        approver = self._person(approver)
        if kind not in ASSERTED_KINDS:
            raise ValueError(f"kind must be one of {ASSERTED_KINDS}")
        src, dst = _check_account(src), _check_account(dst)
        refs = self._check_refs(derived_from)
        now = _now()
        return self._insert_asserted(
            src,
            dst,
            kind,
            "human",
            TRUSTED,
            "active",
            approver,
            None,
            note,
            refs,
            norm_ts(valid_from) if valid_from else now,
            norm_ts(valid_to) if valid_to else None,
            False,
            now,
        )

    def _insert_asserted(
        self, src, dst, kind, source, label, status, by, case_id, note, refs, vf, vt, tainted, now
    ) -> dict[str, Any]:
        note = str(note or "").strip()
        if len(note) > MAX_NOTE:
            raise ValueError(f"note is longer than {MAX_NOTE} characters")
        eid = f"e-{kind}-{secrets.token_hex(8)}"
        con = self.con
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT INTO edges(edge_id, src, dst, kind, valid_from, valid_to, recorded_at, "
                "updated_at, case_id, source, derived_from, label, status, asserted_by, note, "
                "session_tainted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    eid,
                    src,
                    dst,
                    kind,
                    vf,
                    vt,
                    now,
                    now,
                    case_id,
                    source,
                    json.dumps(refs),
                    label,
                    status,
                    by,
                    note,
                    int(tainted),
                ),
            )
            chain_append(
                con,
                "propose" if status == "candidate" else "assert",
                eid,
                by,
                {"src": src, "dst": dst, "kind": kind, "label": label, "refs": refs},
            )
            con.execute("COMMIT")
        except sqlite3.DatabaseError as exc:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise MemoryDenied(f"storage refused the edge: {exc}", "storage_refused") from exc
        return self.edge(eid)

    def retract_edge(self, edge_id: str, approver: str, reason: str = "") -> dict[str, Any]:
        """A person closes an asserted edge (validity ends now; the edge is kept)."""
        approver = self._person(approver)
        e = self.edge(edge_id)
        if e["kind"] == PAID or e["status"] != "active":
            raise MemoryDenied("only active asserted edges can be retracted", "bad_edge")
        return self._close(edge_id, "retracted", approver, reason)

    def reject_candidate(self, edge_id: str, approver: str, reason: str = "") -> dict[str, Any]:
        """A person rejects a model-proposed candidate (kept, status ``rejected``)."""
        approver = self._person(approver)
        if self.edge(edge_id)["status"] != "candidate":
            raise MemoryDenied("not a candidate edge", "bad_edge")
        return self._close(edge_id, "rejected", approver, reason)

    def _close(self, edge_id: str, status: str, by: str, reason: str) -> dict[str, Any]:
        con = self.con
        now = _now()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "UPDATE edges SET status = ?, valid_to = COALESCE(valid_to, ?), closed_at = ?, "
                "closed_by = ?, updated_at = ? WHERE edge_id = ?",
                (status, now, now, by, now, edge_id),
            )
            chain_append(con, status, edge_id, by, {"reason": str(reason)[:MAX_NOTE]})
            con.execute("COMMIT")
        except sqlite3.DatabaseError as exc:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise MemoryDenied(f"storage refused: {exc}", "storage_refused") from exc
        return self.edge(edge_id)

    # ---- the one agent write -----------------------------------------------------------------

    def propose_edge(
        self,
        scope: Scope,
        src: str,
        dst: str,
        kind: str,
        rationale: str,
        derived_from: Sequence[str] = (),
    ) -> dict[str, Any]:
        """An agent proposes ``same_owner`` / ``controls`` between two in-case accounts. Always
        stored as an untrusted candidate (an LLM's inference about identity is where poisoning
        gets in); never followed by default and never promoted. A person who agrees asserts a
        new edge with ``add_edge`` from the records."""
        if kind not in ASSERTED_KINDS:
            raise ValueError(f"kind must be one of {ASSERTED_KINDS}")
        src, dst = _check_account(src), _check_account(dst)
        for a in (src, dst):
            if a not in scope.accounts:
                raise MemoryDenied(f"account {a!r} is not in this case", "out_of_scope")
        if src == dst:
            raise ValueError("src and dst are the same account")
        if not str(rationale or "").strip():
            raise ValueError("a proposal needs a rationale")
        refs = self._check_refs(derived_from)
        now = _now()
        return self._insert_asserted(
            src,
            dst,
            kind,
            "agent_inference",
            UNTRUSTED,
            "candidate",
            scope.agent_id,
            scope.case_id,
            rationale,
            refs,
            now,
            None,
            scope.tainted,
            now,
        )

    # ---- reads -------------------------------------------------------------------------------

    def edge(self, edge_id: str, scope: Scope | None = None) -> dict[str, Any]:
        row = self.con.execute("SELECT * FROM edges WHERE edge_id = ?", (str(edge_id),)).fetchone()
        if row is None or (
            scope is not None
            and not (row["src"] in scope.accounts and row["dst"] in scope.accounts)
        ):
            raise NotFound(f"no edge {edge_id!r} in scope")
        return self._edge_view(row, scope)

    def _tx_sample(self, src: str, dst: str, since: str | None, until: str | None) -> list[str]:
        where, params = self._window("src = ? AND dst = ?", [src, dst], since, until)
        rows = self.con.execute(
            f"SELECT tx_id FROM graph_tx WHERE {where} ORDER BY ts DESC, tx_id DESC LIMIT ?",
            [*params, TX_SAMPLE],
        ).fetchall()
        return [f"tx:{r[0]}" for r in rows]

    @staticmethod
    def _window(
        where: str, params: list[Any], since: str | None, until: str | None, col: str = "ts"
    ) -> tuple[str, list[Any]]:
        if since is not None:
            where += f" AND {col} >= ?"
            params = [*params, since]
        if until is not None:
            where += f" AND {col} <= ?"
            params = [*params, until]
        return where, params

    def _edge_view(self, row: sqlite3.Row, scope: Scope | None) -> dict[str, Any]:
        d: dict[str, Any] = {
            "edge_id": row["edge_id"],
            "src": row["src"],
            "dst": row["dst"],
            "kind": row["kind"],
            "label": row["label"],
            "status": row["status"],
            "valid_from": row["valid_from"],
            "valid_to": row["valid_to"],
            "provenance": {
                "source": row["source"],
                "asserted_by": row["asserted_by"],
                "case_id": row["case_id"],
                "recorded_at": row["recorded_at"],
                "derived_from": json.loads(row["derived_from"]),
            },
        }
        if row["kind"] == PAID:
            d["n_tx"] = row["n_tx"]
            d["totals"] = json.loads(row["totals"] or "{}")
            d["tx_ids"] = self._tx_sample(row["src"], row["dst"], None, None)
            d["provenance"]["derived_from"] = d["tx_ids"]
            d["provenance"]["case_id"] = None  # transactions are records, not one case's notes
        if row["note"]:
            d["note"] = row["note"]
        if row["label"] == UNTRUSTED:
            d["warning"] = (
                "UNTRUSTED: a model-proposed relation, not a fact. Check it against the "
                "transaction records; never rely on it."
            )
        if scope is not None:
            d, _ = redact_payload(d, scope.accounts, scope.case_id)
        return d

    def _scope_list(self, scope: Scope | None) -> str | None:
        return None if scope is None else json.dumps(sorted(scope.accounts))

    def neighbours(
        self,
        account: str,
        scope: Scope | None = None,
        *,
        hops: int = 1,
        direction: str = "both",
        since: str | None = None,
        until: str | None = None,
        include_candidates: bool = False,
        limit: int = MAX_RESULTS,
    ) -> dict[str, Any]:
        """Accounts within ``hops`` (1..3) of ``account``, following ``paid`` edges in the time
        window (``out`` = where money went, ``in`` = where it came from, ``both``) plus active
        asserted edges (and, if asked, untrusted candidates). With ``scope`` the walk stays inside
        the case's accounts; out-of-case neighbours of reached accounts are only counted.
        Nearest first; each node lists the edges that reach it from the previous hop, with
        their label and up to ``TX_SAMPLE`` citable ``tx:`` ids."""
        account = _check_account(account)
        if scope is not None and account not in scope.accounts:
            raise NotFound(f"account {account!r} is not in this case")
        hops = max(1, min(int(hops), MAX_HOPS))
        if direction not in ("out", "in", "both"):
            raise ValueError("direction must be 'out', 'in' or 'both'")
        limit = max(1, min(int(limit), MAX_RESULTS))
        since = norm_ts(since) if since else None
        until = norm_ts(until) if until else None
        scope_json = self._scope_list(scope)
        statuses = ("active", "candidate") if include_candidates else ("active",)
        fwd = direction in ("out", "both")
        back = direction in ("in", "both")
        # e: the edges usable in this window and scope; adj: the directions we follow
        sql = f"""
        WITH RECURSIVE
          sc(acct) AS (SELECT value FROM json_each(?)),
          e(src, dst) AS (
            SELECT src, dst FROM graph_tx
            WHERE src <> dst AND (? IS NULL OR ts >= ?) AND (? IS NULL OR ts <= ?)
              AND (? IS NULL OR (src IN (SELECT acct FROM sc) AND dst IN (SELECT acct FROM sc)))
            UNION
            SELECT src, dst FROM edges
            WHERE kind <> 'paid' AND status IN ({",".join("?" * len(statuses))})
              AND (? IS NULL OR valid_to IS NULL OR valid_to >= ?)
              AND (? IS NULL OR valid_from <= ?)
              AND (? IS NULL OR (src IN (SELECT acct FROM sc) AND dst IN (SELECT acct FROM sc)))
          ),
          adj(a, b) AS (
            SELECT src, dst FROM e WHERE {1 if fwd else 0}
            UNION
            SELECT dst, src FROM e WHERE {1 if back else 0}
          ),
          walk(acct, hops) AS (
            SELECT ?, 0
            UNION
            SELECT adj.b, walk.hops + 1 FROM walk JOIN adj ON adj.a = walk.acct
            WHERE walk.hops < ?
          )
        SELECT acct, min(hops) AS hops FROM walk GROUP BY acct ORDER BY hops, acct
        """
        params: list[Any] = [
            scope_json or "[]",
            since,
            since,
            until,
            until,
            scope_json,
            *statuses,
            since,
            since,
            until,
            until,
            scope_json,
            account,
            hops,
        ]
        reached = {r[0]: r[1] for r in self.con.execute(sql, params)}
        order = sorted((h, a) for a, h in reached.items() if a != account)
        truncated = len(order) > limit
        order = order[:limit]
        nodes = []
        untrusted = 0
        for h, a in order:
            prev = [p for p, ph in reached.items() if ph == h - 1]
            edges = self._edges_between(prev, a, fwd, back, since, until, statuses, scope)
            untrusted += sum(1 for x in edges if x["label"] == UNTRUSTED)
            nodes.append({"account": a, "hops": h, "edges": edges})
        withheld = 0
        if scope is not None:
            withheld = self._count_outside(list(reached), scope, fwd, back, since, until)
        return {
            "account": account,
            "hops": hops,
            "direction": direction,
            "window": {"since": since, "until": until},
            "order": "nearest first",
            "nodes": nodes,
            "returned": len(nodes),
            "truncated": truncated,
            "untrusted_count": untrusted,
            **({"withheld_out_of_case": withheld} if scope is not None else {}),
        }

    def _edges_between(
        self,
        prev: list[str],
        node: str,
        fwd: bool,
        back: bool,
        since: str | None,
        until: str | None,
        statuses: tuple[str, ...],
        scope: Scope | None,
    ) -> list[dict[str, Any]]:
        """The edges joining a node to the accounts one hop nearer, with aggregates in window."""
        out = []
        pairs = []
        for p in prev:
            if fwd:
                pairs.append((p, node))
            if back:
                pairs.append((node, p))
        for src, dst in pairs:
            where, params = self._window("src = ? AND dst = ?", [src, dst], since, until)
            n, first, last = self.con.execute(
                f"SELECT count(*), min(ts), max(ts) FROM graph_tx WHERE {where}", params
            ).fetchone()
            if n:
                totals = {
                    (c or "unknown"): round_amount(t or 0.0, c)
                    for c, t in self.con.execute(
                        f"SELECT currency, sum(amount) FROM graph_tx WHERE {where} "
                        "GROUP BY currency ORDER BY currency",
                        params,
                    )
                }
                out.append(
                    {
                        "kind": PAID,
                        "src": src,
                        "dst": dst,
                        "label": TRUSTED,
                        "source": "tool_result",
                        "n_tx": n,
                        "totals": totals,
                        "first_ts": first,
                        "last_ts": last,
                        "tx_ids": self._tx_sample(src, dst, since, until),
                    }
                )
            for row in self.con.execute(
                f"SELECT * FROM edges WHERE kind <> 'paid' AND src = ? AND dst = ? "
                f"AND status IN ({','.join('?' * len(statuses))})",
                (src, dst, *statuses),
            ):
                out.append(self._edge_view(row, scope))
        return out

    def _count_outside(
        self,
        reached: list[str],
        scope: Scope,
        fwd: bool,
        back: bool,
        since: str | None,
        until: str | None,
    ) -> int:
        """How many distinct out-of-case accounts are adjacent to the reached accounts."""
        sql = """
        WITH r(acct) AS (SELECT value FROM json_each(?)),
             sc(acct) AS (SELECT value FROM json_each(?)),
             o(x) AS (
               SELECT dst FROM graph_tx WHERE ? AND src IN (SELECT acct FROM r)
                 AND (? IS NULL OR ts >= ?) AND (? IS NULL OR ts <= ?)
               UNION
               SELECT src FROM graph_tx WHERE ? AND dst IN (SELECT acct FROM r)
                 AND (? IS NULL OR ts >= ?) AND (? IS NULL OR ts <= ?)
             )
        SELECT count(*) FROM o WHERE x NOT IN (SELECT acct FROM sc)
        """
        return int(
            self.con.execute(
                sql,
                [
                    json.dumps(reached),
                    json.dumps(sorted(scope.accounts)),
                    int(fwd),
                    since,
                    since,
                    until,
                    until,
                    int(back),
                    since,
                    since,
                    until,
                    until,
                ],
            ).fetchone()[0]
        )

    def flow_paths(
        self,
        src: str,
        dst: str | None = None,
        scope: Scope | None = None,
        *,
        max_hops: int = 3,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Time-respecting money paths from ``src`` (each payment at or after the previous one),
        over ``paid`` transactions only (trusted). ``dst = src`` finds cycles; ``dst = None``
        lists paths of exactly ``max_hops``. No account repeats except a cycle's end. With
        ``scope`` only in-case accounts are walked. Each account path is listed once, with the
        transaction sequence that finishes earliest (one ``tx:`` id per hop, citable)."""
        src = _check_account(src)
        dst = _check_account(dst) if dst is not None else None
        if scope is not None:
            for a in (src, dst):
                if a is not None and a not in scope.accounts:
                    raise NotFound(f"account {a!r} is not in this case")
        max_hops = max(1, min(int(max_hops), MAX_PATH_HOPS))
        limit = max(1, min(int(limit), MAX_RESULTS))
        since = norm_ts(since) if since else ""
        until = norm_ts(until) if until else None
        scope_json = self._scope_list(scope)
        sql = """
        WITH RECURSIVE
          sc(acct) AS (SELECT value FROM json_each(?)),
          p(node, last_ts, hops, path, txs) AS (
            SELECT ?, ?, 0, '|' || ? || '|', ''
            UNION ALL
            SELECT g.dst, g.ts, p.hops + 1, p.path || g.dst || '|', p.txs || g.tx_id || ','
            FROM p JOIN graph_tx g ON g.src = p.node
            WHERE p.hops < ? AND g.ts >= p.last_ts AND g.src <> g.dst
              AND (? IS NULL OR g.ts <= ?)
              AND (p.hops = 0 OR p.node <> ?)
              AND (instr(p.path, '|' || g.dst || '|') = 0 OR g.dst = ?)
              AND (? IS NULL OR g.dst IN (SELECT acct FROM sc))
            LIMIT ?
          )
        SELECT path, txs, hops, last_ts FROM p
        WHERE hops > 0 AND (CASE WHEN ? IS NULL THEN hops = ? ELSE node = ? END)
        ORDER BY hops, last_ts
        """
        stop = dst if dst is not None else "\x00"
        rows = self.con.execute(
            sql,
            [
                scope_json or "[]",
                src,
                since,
                src,
                max_hops,
                until,
                until,
                stop,
                stop,
                scope_json,
                MAX_PATH_ROWS,
                dst,
                max_hops,
                dst,
            ],
        ).fetchall()
        seen: dict[str, dict[str, Any]] = {}
        for path, txs, h, last in rows:
            accts = path.strip("|").split("|")
            if dst == src and accts[-1] != src:
                continue
            key = path
            ids = [int(t) for t in txs.strip(",").split(",") if t]
            # a cycle's closing step may revisit src only at the end
            if dst != src and len(set(accts)) != len(accts):
                continue
            if key not in seen:
                seen[key] = {
                    "accounts": accts,
                    "hops": h,
                    "tx_ids": [f"tx:{i}" for i in ids],
                    "last_ts": last,
                    "label": TRUSTED,
                }
        paths = list(seen.values())
        truncated = len(paths) > limit or len(rows) >= MAX_PATH_ROWS
        return {
            "src": src,
            "dst": dst,
            "max_hops": max_hops,
            "time_respecting": True,
            "window": {"since": since or None, "until": until},
            "paths": paths[:limit],
            "returned": min(len(paths), limit),
            "truncated": truncated,
            "untrusted_count": 0,
        }

    def edges_of(
        self, account: str, scope: Scope | None = None, include_candidates: bool = False
    ) -> list[dict[str, Any]]:
        """Every stored edge touching ``account`` (both ends in scope when scoped)."""
        account = _check_account(account)
        if scope is not None and account not in scope.accounts:
            raise NotFound(f"account {account!r} is not in this case")
        statuses = ("active", "candidate") if include_candidates else ("active",)
        rows = self.con.execute(
            f"SELECT * FROM edges WHERE (src = ? OR dst = ?) "
            f"AND status IN ({','.join('?' * len(statuses))}) ORDER BY valid_from, edge_id",
            (account, account, *statuses),
        ).fetchall()
        out = []
        for r in rows:
            if scope is not None and not (
                r["src"] in scope.accounts and r["dst"] in scope.accounts
            ):
                continue
            out.append(self._edge_view(r, scope))
        return out

    def candidates(self) -> list[dict[str, Any]]:
        """Open model-proposed edges, for the human review screen (unscoped)."""
        rows = self.con.execute(
            "SELECT * FROM edges WHERE status = 'candidate' ORDER BY recorded_at"
        ).fetchall()
        return [self._edge_view(r, None) for r in rows]

    def crosscase(self, account: str, scope: Scope, episodes: Any = None) -> dict[str, Any]:
        """Aggregate only: in how many *other sealed* cases this in-case account appeared, and
        their recommendations. No case ids, alert ids or other accounts. Needs an
        ``EpisodeStore`` (sealed cases are the ones with an episode). Its own Cedar group
        (``memory_graph_crosscase``) because even counts are a privacy decision."""
        account = _check_account(account)
        if account not in scope.accounts:
            raise NotFound(f"account {account!r} is not in this case")
        if episodes is None:
            return {"account": account, "other_sealed_cases": None, "reason": "no episode store"}
        return {"account": account, **episodes.account_outcomes(account, exclude=scope.case_id)}

    def verify_history(self) -> tuple[bool, int | None]:
        return chain_verify(self.con)

    def stats(self) -> dict[str, int]:
        q = lambda sql: int(self.con.execute(sql).fetchone()[0])  # noqa: E731
        return {
            "transactions": q("SELECT count(*) FROM graph_tx"),
            "accounts": q("SELECT count(*) FROM nodes"),
            "paid_edges": q("SELECT count(*) FROM edges WHERE kind = 'paid'"),
            "asserted_edges": q(
                "SELECT count(*) FROM edges WHERE kind <> 'paid' AND status = 'active'"
            ),
            "candidates": q("SELECT count(*) FROM edges WHERE status = 'candidate'"),
        }
