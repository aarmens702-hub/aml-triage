"""Investigation cases: one alert, its account neighbourhood, a cutoff, and a case directory.

``open_case(alert_id)`` builds the case the agents work in:

- ``alert``: the flagged transaction as the agent view shows it (opaque ``tx_id``, minute
  timestamp, aliased ``"<bank alias>:<account alias>"`` accounts, amounts, currencies, payment
  format). It is read
  from the label-free ``agent_tx.parquet`` through :class:`aml_triage.agent.store.TxStore`, so no
  label, typology, detector score or ``edge_id`` can reach it.
- ``cutoff``: the alert's timestamp. Everything below uses only transactions at or before it.
- ``accounts``: the case's account set (need-to-know scope for the gateway). The alert's two
  accounts, then counterparties reachable within ``hops`` hops over past-only transactions,
  breadth first. Each hop expands only from the accounts kept at the previous hop. New accounts
  are ranked by volume (number of transactions linking them to the previous hop's accounts,
  ties by account id) and kept until the set holds ``cap`` accounts. Any cut is recorded
  (``truncated``, ``hop_stats``).

The case lives in ``<root>/<case_id>/`` (default ``outputs/cases/``):

- ``case.json``: this case (the gateway's ``--case-accounts`` reads its ``accounts``);
- ``ledger/``: tool ledgers (``agent.server --log ledger/<agent>.jsonl``), which the evidence
  server reads;
- ``draft.json`` (and ``drafts/``): written by the evidence server's ``save_draft``.

The alert id is the alert's ``edge_id`` (the alerts file's id). It is mapped to the opaque
``tx_id`` through ``agent_tx_map.parquet`` and never shown to an agent.

**Accounts are aliases** (agent/store.py, "Opaque account aliases"): ``case.json`` records
``account_scheme`` (``hmac-sha256-v1``) and ``open_case`` refuses a view whose accounts are raw
ids (an agent view built before aliasing), because the case's accounts reach prompts, tokens,
memory and the audit log. The raw ids are only in the orchestrator-private
``agent_account_map.parquet``.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aml_triage.agent.store import AGENT_MAP_NAME, ALIAS_SCHEME, TxStore, is_alias
from aml_triage.db import connect, q

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ROOT = REPO_ROOT / "outputs" / "cases"
DEFAULT_VIEW = REPO_ROOT / "data" / "processed" / "agent_tx.parquet"
DEFAULT_ALERTS = REPO_ROOT / "outputs" / "alerts.parquet"
CASE_FILE = "case.json"
LEDGER_DIR = "ledger"
# A case id is a directory name and a token identifier: no slashes, no leading dot.
CASE_ID_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$")


@dataclass
class Case:
    """One investigation case. The first five fields are the stable interface."""

    case_id: str
    alert_id: int
    alert: dict  # agent-view fields of the flagged transaction (tx_id, ...), no labels
    accounts: frozenset[str]  # "<bank>:<account>" ids in the case
    cutoff: datetime  # the alert's timestamp; tools see only transactions at or before it
    hops: int = 2
    cap: int = 200
    truncated: bool = False  # the cap cut some reachable accounts
    hop_stats: list[dict] = field(default_factory=list)  # per hop: candidates, kept
    case_dir: Path | None = None
    tx_view: str | None = None
    created_at: str | None = None
    account_scheme: str | None = None  # "hmac-sha256-v1" for aliased accounts; None = legacy raw

    @property
    def ledger_dir(self) -> Path:
        if self.case_dir is None:
            raise ValueError("case has no directory")
        return self.case_dir / LEDGER_DIR

    @property
    def case_file(self) -> Path:
        if self.case_dir is None:
            raise ValueError("case has no directory")
        return self.case_dir / CASE_FILE

    def to_json(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "alert_id": self.alert_id,
            "alert": self.alert,
            "accounts": sorted(self.accounts),
            "cutoff": self.cutoff.isoformat(sep=" "),
            "hops": self.hops,
            "cap": self.cap,
            "truncated": self.truncated,
            "hop_stats": self.hop_stats,
            "tx_view": self.tx_view,
            "created_at": self.created_at,
            "account_scheme": self.account_scheme,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any], case_dir: Path | None = None) -> Case:
        return cls(
            case_id=str(d["case_id"]),
            alert_id=int(d["alert_id"]),
            alert=dict(d["alert"]),
            accounts=frozenset(map(str, d["accounts"])),
            cutoff=datetime.fromisoformat(d["cutoff"]),
            hops=int(d.get("hops", 2)),
            cap=int(d.get("cap", 200)),
            truncated=bool(d.get("truncated", False)),
            hop_stats=list(d.get("hop_stats") or []),
            case_dir=case_dir,
            tx_view=d.get("tx_view"),
            created_at=d.get("created_at"),
            account_scheme=d.get("account_scheme"),
        )

    @property
    def aliased(self) -> bool:
        """True when every case account is an opaque alias (cases opened after aliasing)."""
        return self.account_scheme == ALIAS_SCHEME and all(is_alias(a) for a in self.accounts)


def _new_case_id(alert_id: int) -> str:
    """An opaque case id, ``case-<UTC stamp>-<12 hex>``. It never contains the alert id: the alert
    id is the raw ``edge_id``, whose row order leaks labels (docs/agent-harness.md), and the case
    id reaches prompts, tokens, memory provenance and the audit log. If the stamp itself happens
    to contain the alert id's digits, the id is ``case-<16 hex>``."""
    needle = str(int(alert_id))
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for _ in range(1000):
        cid = (
            f"case-{stamp}-{secrets.token_hex(6)}"
            if needle not in stamp
            else f"case-{secrets.token_hex(8)}"
        )
        if needle not in cid:
            return cid
    raise RuntimeError(f"could not make a case id without {needle!r}")


def _alert_tx_id(map_path: Path, alert_id: int) -> int:
    con = connect(":memory:", memory_limit="256MB", threads=1)
    try:
        row = con.execute(
            f"SELECT tx_id FROM read_parquet({q(map_path)}) WHERE edge_id = ?", [int(alert_id)]
        ).fetchone()
    finally:
        con.close()
    if row is None:
        raise ValueError(f"alert {alert_id} not found in {map_path}")
    return int(row[0])


def _check_alert(alerts: Path, alert_id: int) -> None:
    con = connect(":memory:", memory_limit="256MB", threads=1)
    try:
        (n,) = con.execute(
            f"SELECT count(*) FROM read_parquet({q(alerts)}) WHERE edge_id = ?", [int(alert_id)]
        ).fetchone()
    finally:
        con.close()
    if not n:
        raise ValueError(f"{alert_id} is not an alert in {alerts}")


def neighbourhood(
    store: TxStore, seeds: list[str], hops: int, cap: int
) -> tuple[list[str], list[dict]]:
    """Accounts within ``hops`` hops of ``seeds`` over the store's (past-only) view.

    Returns (accounts in the order kept, per-hop stats). The seeds always come first, even past
    ``cap``. Each hop expands from the accounts kept at the previous hop; new accounts are ranked
    by the number of transactions linking them to that frontier (desc), then account id.
    """
    con = store.con
    con.execute("CREATE OR REPLACE TEMP TABLE case_acc (bank VARCHAR, acct VARCHAR, hop INTEGER)")
    kept: list[str] = []
    for s in seeds:
        if s not in kept:
            kept.append(s)
    con.executemany("INSERT INTO case_acc VALUES (?, ?, 0)", [tuple(a.split(":", 1)) for a in kept])
    stats: list[dict] = []
    for h in range(1, hops + 1):
        rows = con.execute(
            """
            WITH f AS (SELECT bank, acct FROM case_acc WHERE hop = ?),
            e AS (
                SELECT t.to_bank AS bank, t.to_account AS acct
                FROM tx t JOIN f ON t.from_bank = f.bank AND t.from_account = f.acct
                UNION ALL
                SELECT t.from_bank, t.from_account
                FROM tx t JOIN f ON t.to_bank = f.bank AND t.to_account = f.acct
            )
            SELECT e.bank, e.acct, count(*) AS n
            FROM e ANTI JOIN case_acc c ON c.bank = e.bank AND c.acct = e.acct
            GROUP BY 1, 2
            ORDER BY n DESC, e.bank, e.acct
            """,
            [h - 1],
        ).fetchall()
        room = max(0, cap - len(kept))
        take = rows[:room]
        if take:
            con.executemany(
                "INSERT INTO case_acc VALUES (?, ?, ?)", [(b, a, h) for b, a, _ in take]
            )
        kept += [f"{b}:{a}" for b, a, _ in take]
        stats.append({"hop": h, "candidates": len(rows), "kept": len(take)})
        if not take:
            # Nothing kept at this hop: later hops have no frontier. Count what they would
            # have had only when the cap (not the graph) stopped us.
            for h2 in range(h + 1, hops + 1):
                stats.append({"hop": h2, "candidates": None if rows else 0, "kept": 0})
            break
    con.execute("DROP TABLE IF EXISTS case_acc")
    return kept, stats


def _write_json_atomic(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(obj, indent=2, default=str) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def open_case(
    alert_id: int,
    *,
    hops: int = 2,
    cap: int = 200,
    root: Path = DEFAULT_ROOT,
    view: Path = DEFAULT_VIEW,
    alerts: Path | None = DEFAULT_ALERTS,
    case_id: str | None = None,
    memory_limit: str = "512MB",
    threads: int = 2,
) -> Case:
    """Open a case for ``alert_id`` (the alert's ``edge_id``) and persist ``case.json``.

    ``view`` is the label-free ``agent_tx.parquet``; its ``agent_tx_map.parquet`` sibling maps
    the alert id to the opaque ``tx_id``. ``alerts`` (default ``outputs/alerts.parquet``, only
    its ``edge_id`` column is read) checks that the id is an alert; pass ``None`` to skip.
    ``case_id`` defaults to an opaque ``case-<UTC stamp>-<12 hex>`` (never the alert id), so each
    open gets fresh ledgers; an existing ``case.json`` is never overwritten.
    """
    if hops < 0 or cap < 2:
        raise ValueError("need hops >= 0 and cap >= 2")
    view = Path(view)
    if alerts is not None:
        _check_alert(Path(alerts), alert_id)
    tx_id = _alert_tx_id(view.parent / AGENT_MAP_NAME, alert_id)

    full = TxStore(view, None, memory_limit=memory_limit, threads=threads)
    try:
        got = full.get_transaction(tx_id)
        (ts,) = full.con.execute("SELECT timestamp FROM tx WHERE tx_id = ?", [tx_id]).fetchone()
    finally:
        full.close()
    if not got["found"]:
        raise ValueError(f"tx_id {tx_id} missing from {view}")
    alert = {k: v for k, v in got["transaction"].items() if k != "memo"}
    if not (is_alias(alert["from_account"]) and is_alias(alert["to_account"])):
        raise ValueError(
            f"{view} holds raw account ids (built before account aliasing); rebuild it with "
            "python -m aml_triage.agent.store --force"
        )
    cutoff = ts

    store = TxStore(view, cutoff, memory_limit=memory_limit, threads=threads)
    try:
        accounts, stats = neighbourhood(
            store, [alert["from_account"], alert["to_account"]], hops, cap
        )
    finally:
        store.close()
    truncated = any(s["candidates"] is None or s["kept"] < s["candidates"] for s in stats)

    case_id = _new_case_id(alert_id) if case_id is None else case_id
    if not CASE_ID_RE.match(case_id):
        raise ValueError(f"invalid case_id {case_id!r}")
    case_dir = Path(root) / case_id
    if (case_dir / CASE_FILE).exists():
        raise FileExistsError(f"{case_dir / CASE_FILE} already exists")
    (case_dir / LEDGER_DIR).mkdir(parents=True, exist_ok=True)
    case = Case(
        case_id=case_id,
        alert_id=int(alert_id),
        alert=alert,
        accounts=frozenset(accounts),
        cutoff=cutoff,
        hops=hops,
        cap=cap,
        truncated=truncated,
        hop_stats=stats,
        case_dir=case_dir,
        tx_view=str(view.resolve()),
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        account_scheme=ALIAS_SCHEME,
    )
    _write_json_atomic(case_dir / CASE_FILE, case.to_json())
    return case


def load_case_dir(case_dir: Path | str) -> Case:
    """Load ``<case_dir>/case.json``."""
    case_dir = Path(case_dir)
    d = json.loads((case_dir / CASE_FILE).read_text(encoding="utf-8"))
    return Case.from_json(d, case_dir)


def load_case(case_id: str, *, root: Path = DEFAULT_ROOT) -> Case:
    """Load a case opened earlier by ``open_case``."""
    return load_case_dir(Path(root) / case_id)
