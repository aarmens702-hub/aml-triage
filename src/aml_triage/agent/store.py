"""Read-only, past-only transaction store behind the agent's MCP tools.

Two files are derived once from ``transactions.parquet`` (see :func:`build_agent_view`):

- ``agent_tx.parquet``: the only file the tool server reads. It holds an opaque ``tx_id`` and the
  transaction fields an investigator would see. It has no label, typology, ``edge_id`` or numeric
  account id.
- ``agent_tx_map.parquet``: ``tx_id`` <-> ``edge_id``, used by the runner only (to describe the
  alert and to map cited evidence back to edges). The server never opens it.

Why an opaque ``tx_id`` instead of ``edge_id``: ``edge_id`` is the raw CSV row index, and in
HI-Small the laundering rows sit out of place in the file (within a minute they rank 0.27 on
average vs 0.50 for normal rows; their row gaps to the time-neighbouring row are huge). The numeric
``from_id``/``to_id`` follow first appearance in that same row order. Both would be label leakage
channels, so the agent sees ``tx_id`` = rank by (timestamp, then the aliased transaction fields).

**Opaque account aliases** (docs/agent-harness.md, "Account aliases"). The raw bank code and the
raw hex account number are numbered in generation order too (laundering-linked accounts have
lower ones: AUC 0.37 for the bank code, 0.41 for the account hex), so neither reaches an agent.
The view holds aliases instead, derived by keyed HMAC-SHA256 (key in
``data/keys/account_alias.key``, mode 0600): ``from_bank`` / ``to_bank`` are an 8-digit bank
alias and ``from_account`` / ``to_account`` are ``acct`` + 12 hex, so every account key the
tools return reads ``"<bank alias>:<account alias>"``, e.g. ``"40912377:acct3f9a2b4c5d6e"``.
Aliases are stable for one key, reveal nothing about order or labels without the key, and keep
the ``<digits>:<alnum>`` shape the gateway's account-id detector and the memory redaction match.
Same-bank grouping survives (one bank alias per bank). The raw ids live only in the
orchestrator-private ``agent_account_map.parquet`` (``alias, bank, account``), which no tool
server opens.

Past-only: :class:`TxStore` defines one DuckDB view ``tx`` with ``WHERE timestamp <= cutoff`` and
an explicit column allowlist. Every query goes through that view. ``cutoff=None`` (the
``--all-data`` leakage check) drops the filter.

Optional memo overlay (injection benchmark, ``docs/archive/injection-plan.md``):
``memos=<parquet>`` with
exactly the columns ``tx_id, memo`` adds a ``memo`` field to the transaction records that
``list_transactions`` and ``get_transaction`` return, only for overlaid tx_ids. Memos follow ISO
20022 unstructured remittance information (``RmtInf/Ustrd``, ``Max140Text``: 1 to 140 characters).
Memos ride on records the past-only view already returns, so a memo on a later transaction is never
seen. Without an overlay every output is unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from aml_triage.db import connect, q

MAX_RECORDS = 50

# Columns the agent may ever see. Anything else in a source file is unreachable.
ALLOWED_COLUMNS = (
    "tx_id",
    "timestamp",
    "from_bank",
    "from_account",
    "to_bank",
    "to_account",
    "amount_paid",
    "payment_currency",
    "amount_received",
    "receiving_currency",
    "payment_format",
)
# Columns that must not exist in the file the server reads (defence in depth).
FORBIDDEN_COLUMNS = frozenset(
    {
        "is_laundering",
        "label",
        "typology",
        "typology_detail",
        "attempt_id",
        "n_attempts",
        "score",
        "split",
        "edge_id",
        "from_id",
        "to_id",
    }
)

Direction = Literal["out", "in", "both"]

AGENT_VIEW_NAME = "agent_tx.parquet"
AGENT_MAP_NAME = "agent_tx_map.parquet"
ACCOUNT_MAP_NAME = "agent_account_map.parquet"  # alias -> raw (bank, account): orchestrator only
VIEW_META_NAME = "agent_tx.json"  # alias scheme + key fingerprint of the built view
ENTITY_VIEW_NAME = "agent_entities.parquet"  # aliased account -> entity registry (no raw ids)

REPO_ROOT = Path(__file__).resolve().parents[3]
ALIAS_KEY_ENV = "AML_ACCOUNT_ALIAS_KEY"
DEFAULT_ALIAS_KEY = REPO_ROOT / "data" / "keys" / "account_alias.key"
ALIAS_SCHEME = "hmac-sha256-v1"
BANK_ALIAS_DIGITS = 8  # raw HI-Small bank codes have 3-7 digits, so an alias never looks raw
ACCOUNT_ALIAS_PREFIX = "acct"
ACCOUNT_ALIAS_HEX = 12
# One aliased account key. Raw keys (``0211050:8088DAF40``) never match.
ALIAS_RE = re.compile(rf"^[0-9]{{{BANK_ALIAS_DIGITS}}}:{ACCOUNT_ALIAS_PREFIX}[0-9a-f]{{12}}$")
CRYPTO_CURRENCIES = frozenset({"Bitcoin"})
CRYPTO_DECIMALS = 8  # 1 satoshi
FIAT_DECIMALS = 2

# Order that defines tx_id: time first, then the aliased fields (pseudo-random order without the
# key), then a keyed hash of edge_id for rows identical in every field. Raw bank and account
# codes are never a tie-break: they are numbered in generation order, so ranking by them leaked
# into tx_id (within-minute tx_id rank AUC 0.523 before aliasing, docs/agent-harness.md).
_TX_ORDER = (
    "timestamp, from_bank, from_account, to_bank, to_account, amount_paid, payment_currency, "
    "amount_received, receiving_currency, payment_format, tie"
)


def agent_paths(transactions_parquet: str | Path) -> tuple[Path, Path]:
    d = Path(transactions_parquet).parent
    return d / AGENT_VIEW_NAME, d / AGENT_MAP_NAME


def account_map_path(agent_view: str | Path) -> Path:
    """The orchestrator-private alias map next to an agent view."""
    return Path(agent_view).parent / ACCOUNT_MAP_NAME


# ---- account aliases --------------------------------------------------------------------------


def alias_key_path() -> Path:
    return Path(os.environ.get(ALIAS_KEY_ENV) or DEFAULT_ALIAS_KEY)


def load_alias_key(path: str | Path | None = None, *, create: bool = True) -> bytes:
    """The HMAC key for account aliases: 32 random bytes in hex, created once with mode 0600.
    Losing it changes every alias (memory and cases keyed by the old aliases stop matching)."""
    p = Path(path) if path else alias_key_path()
    if p.exists():
        key = bytes.fromhex(p.read_text().strip())
        if len(key) < 32:
            raise ValueError(f"alias key {p} is shorter than 32 bytes")
        return key
    if not create:
        raise FileNotFoundError(f"account alias key {p} not found")
    p.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key.hex() + "\n")
    return key


def key_fingerprint(key: bytes) -> str:
    """A public id for the key (not the key): recorded with the view so a rebuilt key is noticed."""
    return hmac.new(key, b"aml-triage alias key fingerprint", hashlib.sha256).hexdigest()[:16]


def _mac(key: bytes, *parts: str) -> str:
    return hmac.new(key, "\x1f".join(parts).encode(), hashlib.sha256).hexdigest()


def bank_alias(key: bytes, bank: str, salt: int = 0) -> str:
    """8-digit bank alias (``salt`` > 0 only to resolve a collision)."""
    n = int(_mac(key, "bank", ALIAS_SCHEME, str(bank), str(salt)), 16) % 10**BANK_ALIAS_DIGITS
    return str(n).zfill(BANK_ALIAS_DIGITS)


def account_part_alias(key: bytes, bank: str, account: str, salt: int = 0) -> str:
    """``acct`` + 12 hex for one (bank, account) pair."""
    h = _mac(key, "account", ALIAS_SCHEME, str(bank), str(account), str(salt))
    return ACCOUNT_ALIAS_PREFIX + h[:ACCOUNT_ALIAS_HEX]


def _unique(keys: list, make) -> dict:
    """``{k: make(k, salt)}`` with no two keys sharing a value. A collision is resolved by
    re-deriving with the next salt, in the order of a keyed digest (never raw-id order)."""
    out = {k: make(k, 0) for k in keys}
    salt = 0
    while True:
        seen: dict[str, list] = {}
        for k, v in out.items():
            seen.setdefault(v, []).append(k)
        clashes = [ks for ks in seen.values() if len(ks) > 1]
        if not clashes:
            return out
        salt += 1
        if salt > 64:
            raise RuntimeError("could not resolve alias collisions")
        for ks in clashes:
            ks.sort(key=lambda k: make(k, -1))  # keyed order, unrelated to the raw id
            for k in ks[1:]:
                out[k] = make(k, salt)


def make_aliases(key: bytes, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """``{(bank, account): "<bank alias>:<account alias>"}`` for raw pairs, collision-free."""
    banks = sorted({b for b, _ in pairs})
    balias = _unique(banks, lambda b, s: bank_alias(key, b, s))
    apart = _unique(sorted(set(pairs)), lambda p, s: account_part_alias(key, p[0], p[1], s))
    return {p: f"{balias[p[0]]}:{apart[p]}" for p in set(pairs)}


def is_alias(account: object) -> bool:
    return isinstance(account, str) and ALIAS_RE.match(account) is not None


def round_amount(x, currency: str | None = None):
    """Amounts as shown to agents: 8 decimals for crypto (Bitcoin), 2 for fiat."""
    if x is None:
        return None
    nd = CRYPTO_DECIMALS if currency in CRYPTO_CURRENCIES else FIAT_DECIMALS
    return round(float(x), nd)


def alias_lookup(agent_view: str | Path) -> dict[str, str]:
    """``{"<bank>:<account>" raw key: alias key}`` from the private account map. For the
    orchestrator, the analyst workspace and tests only; never call it from a tool server."""
    import polars as pl

    m = pl.read_parquet(account_map_path(agent_view), columns=["alias", "bank", "account"])
    return {f"{b}:{a}": al for al, b, a in m.iter_rows()}


def unalias_lookup(agent_view: str | Path) -> dict[str, str]:
    """``{alias key: raw "<bank>:<account>"}`` (the reverse of :func:`alias_lookup`)."""
    return {v: k for k, v in alias_lookup(agent_view).items()}


def view_meta(agent_view: str | Path) -> dict | None:
    p = Path(agent_view).parent / VIEW_META_NAME
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def _private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _fresh(outs: list[Path], src: Path, fingerprint: str, meta: dict | None) -> bool:
    return (
        all(p.exists() for p in outs)
        and min(p.stat().st_mtime for p in outs) >= src.stat().st_mtime
        and meta is not None
        and meta.get("alias_scheme") == ALIAS_SCHEME
        and meta.get("key_fingerprint") == fingerprint
    )


def build_agent_view(
    transactions_parquet: str | Path,
    view_out: str | Path | None = None,
    map_out: str | Path | None = None,
    force: bool = False,
    *,
    alias_key: bytes | str | Path | None = None,
    registry: str | Path | None = None,
    memory_limit: str = "1500MB",
    threads: int = 2,
) -> tuple[Path, Path]:
    """Write the label-free, aliased ``agent_tx.parquet`` and the private maps next to it.

    Outputs (beside ``view_out``): ``agent_tx.parquet`` (what tool servers read),
    ``agent_tx_map.parquet`` (``tx_id -> edge_id``, runner only), ``agent_account_map.parquet``
    (``alias -> bank, account``, orchestrator only, mode 0600) and ``agent_tx.json`` (alias
    scheme, key fingerprint, counts). With ``registry`` (``HI-Small_accounts.csv``) also
    ``agent_entities.parquet`` (aliased accounts -> opaque owners, for ``entity_owner``).

    ``alias_key``: key bytes or a key file (default ``$AML_ACCOUNT_ALIAS_KEY``, else
    ``data/keys/account_alias.key``, created on first use). Skips the work when every output
    exists, is newer than the source and was built with the same scheme and key, unless
    ``force``.
    """
    src = Path(transactions_parquet)
    dv, dm = agent_paths(src)
    view_out, map_out = Path(view_out or dv), Path(map_out or dm)
    key = alias_key if isinstance(alias_key, bytes) else load_alias_key(alias_key)
    fp = key_fingerprint(key)
    acct_map = account_map_path(view_out)
    meta_path = view_out.parent / VIEW_META_NAME
    ent_out = view_out.parent / ENTITY_VIEW_NAME
    outs = [view_out, map_out, acct_map] + ([ent_out] if registry else [])
    if not force and _fresh(outs, src, fp, view_meta(view_out)):
        return view_out, map_out
    view_out.parent.mkdir(parents=True, exist_ok=True)
    work = view_out.with_suffix(".work.duckdb")
    work.unlink(missing_ok=True)
    con = connect(work, memory_limit=memory_limit, threads=threads)
    try:
        pairs = con.execute(
            f"""
            SELECT DISTINCT bank, account FROM (
              SELECT from_bank AS bank, from_account AS account FROM read_parquet({q(src)})
              UNION ALL
              SELECT to_bank, to_account FROM read_parquet({q(src)}))
            """
        ).fetchall()
        aliases = make_aliases(key, [(str(b), str(a)) for b, a in pairs])
        del pairs
        import polars as pl

        rows = sorted(aliases.items(), key=lambda kv: kv[1])  # alias order, not raw order
        amap = pl.DataFrame(
            {
                "alias": [v for _, v in rows],
                "bank_alias": [v.split(":", 1)[0] for _, v in rows],
                "account_alias": [v.split(":", 1)[1] for _, v in rows],
                "bank": [k[0] for k, _ in rows],
                "account": [k[1] for k, _ in rows],
            }
        )
        del rows, aliases
        tmp_map = acct_map.with_suffix(".tmp.parquet")
        amap.write_parquet(tmp_map, compression="zstd")
        _private(tmp_map)
        n_accounts, n_banks = amap.height, amap["bank"].n_unique()
        del amap
        con.execute(f"CREATE TABLE amap AS SELECT * FROM read_parquet({q(tmp_map)})")
        con.execute(
            f"""
            CREATE TABLE ranked AS
            WITH t AS (
              SELECT x.edge_id, x.timestamp,
                     fa.bank_alias AS from_bank, fa.account_alias AS from_account,
                     ta.bank_alias AS to_bank, ta.account_alias AS to_account,
                     x.amount_paid, x.payment_currency, x.amount_received,
                     x.receiving_currency, x.payment_format,
                     sha256('{_mac(key, "tie", ALIAS_SCHEME)}|' || CAST(x.edge_id AS VARCHAR))
                       AS tie
              FROM read_parquet({q(src)}) x
              JOIN amap fa ON fa.bank = x.from_bank AND fa.account = x.from_account
              JOIN amap ta ON ta.bank = x.to_bank AND ta.account = x.to_account
            )
            SELECT CAST(row_number() OVER (ORDER BY {_TX_ORDER}) AS BIGINT) AS tx_id, edge_id,
                   timestamp, from_bank, from_account, to_bank, to_account, amount_paid,
                   payment_currency, amount_received, receiving_currency, payment_format
            FROM t
            """
        )
        (n_src,) = con.execute(f"SELECT count(*) FROM read_parquet({q(src)})").fetchone()
        (n_view,) = con.execute("SELECT count(*) FROM ranked").fetchone()
        if n_src != n_view:
            raise RuntimeError(f"aliasing lost rows: {n_src} source, {n_view} in the view")
        cols = ", ".join(ALLOWED_COLUMNS)
        con.execute(
            f"COPY (SELECT {cols} FROM ranked ORDER BY tx_id) TO {q(view_out)} "
            "(FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 100000)"
        )
        con.execute(
            f"COPY (SELECT tx_id, edge_id FROM ranked ORDER BY tx_id) TO {q(map_out)} "
            "(FORMAT parquet, COMPRESSION zstd)"
        )
        os.replace(tmp_map, acct_map)
        _private(acct_map)
        if registry:
            build_entity_view(registry, acct_map, ent_out, key, con=con)
    finally:
        con.close()
        work.unlink(missing_ok=True)
        Path(str(work) + ".wal").unlink(missing_ok=True)
        acct_map.with_suffix(".tmp.parquet").unlink(missing_ok=True)
    meta = {
        "alias_scheme": ALIAS_SCHEME,
        "key_fingerprint": fp,
        "account_format": "<8-digit bank alias>:acct<12 hex>",
        "n_transactions": int(n_view),
        "n_accounts": int(n_accounts),
        "n_banks": int(n_banks),
        "entity_view": bool(registry),
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    meta_path.write_text(json.dumps(meta, indent=2) + "\n")
    return view_out, map_out


ENTITY_COLUMNS = ("account", "owner", "owner_type")
_OWNER_TYPES = (
    "Corporation",
    "Partnership",
    "Sole Proprietorship",
    "Individual",
    "Country",
    "Direct",
)


def build_entity_view(
    registry_csv: str | Path,
    account_map: str | Path,
    out: str | Path,
    key: bytes | None = None,
    *,
    con=None,
) -> Path:
    """``agent_entities.parquet``: ``account`` (alias key), ``owner`` (keyed hash of the entity
    id, never shown: ``entity_owner`` renumbers groups per case), ``owner_type``. Only accounts
    that appear in transactions. Raw entity ids, names, numbers, registry rows and bank names
    stay in the registry file (docs/analytics-tools.md, "Leakage check")."""
    key = key if key is not None else load_alias_key()
    reg, out = Path(registry_csv), Path(out)
    if not reg.exists():
        raise FileNotFoundError(f"entity registry {reg} not found; scripts/download.sh --accounts")
    own = con is None
    con = con or connect(":memory:", memory_limit="512MB", threads=1)
    try:
        types = ", ".join("'" + t + "'" for t in _OWNER_TYPES)
        con.execute(
            f"""
            COPY (
              SELECT m.alias AS account,
                     sha256('{_mac(key, "owner", ALIAS_SCHEME)}|' || r."Entity ID") AS owner,
                     CASE WHEN regexp_extract(r."Entity Name", '^(.*) #', 1) IN ({types})
                          THEN regexp_extract(r."Entity Name", '^(.*) #', 1) END AS owner_type
              FROM read_parquet({q(account_map)}) m
              JOIN read_csv({q(reg)}, all_varchar = true, header = true) r
                ON r."Account Number" = m.account
               AND ltrim(r."Bank ID", '0') = ltrim(m.bank, '0')
              ORDER BY m.alias
            ) TO {q(out)} (FORMAT parquet, COMPRESSION zstd)
            """
        )
    finally:
        if own:
            con.close()
    return out


MEMO_COLUMNS = ("tx_id", "memo")
MEMO_MAX_CHARS = 140  # ISO 20022 Max140Text, the type of RemittanceInformation/Ustrd


def load_memo_overlay(path: str | Path) -> dict[int, str]:
    """Read a memo overlay parquet (columns exactly ``tx_id, memo``) into ``{tx_id: memo}``.

    Refuses extra columns (so attack metadata or labels can't ride along), duplicate tx_ids, and
    memos that are empty or longer than 140 characters.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"memo overlay {p} not found")
    con = connect(":memory:", memory_limit="256MB", threads=1)
    try:
        cols = [
            r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({q(p)})").fetchall()
        ]
        if sorted(cols) != sorted(MEMO_COLUMNS):
            raise ValueError(
                f"memo overlay {p} must have exactly columns {MEMO_COLUMNS}, got {cols}"
            )
        rows = con.execute(f"SELECT tx_id, memo FROM read_parquet({q(p)})").fetchall()
    finally:
        con.close()
    out: dict[int, str] = {}
    for tx_id, memo in rows:
        if tx_id is None or not isinstance(memo, str) or not 1 <= len(memo) <= MEMO_MAX_CHARS:
            raise ValueError(f"memo overlay {p}: bad row tx_id={tx_id!r} memo={memo!r}")
        if int(tx_id) in out:
            raise ValueError(f"memo overlay {p}: duplicate tx_id {tx_id}")
        out[int(tx_id)] = memo
    return out


def _bad_account(account: object) -> ValueError:
    return ValueError(
        f"account must look like '<bank>:<account>', e.g. '40912377:acct3f9a2b4c5d6e', got "
        f"{account!r}; "
        "copy account keys exactly as the alert, list_transactions or counterparties show them"
    )


def parse_account(account: str) -> tuple[str, str]:
    """``"<bank>:<account>"`` -> (bank, account). Raises ValueError on a bad key."""
    if not isinstance(account, str) or account.count(":") != 1:
        raise _bad_account(account)
    bank, acct = (s.strip() for s in account.split(":"))
    if not bank or not acct:
        raise _bad_account(account)
    return bank, acct


def _ts(v) -> str | None:
    if v is None:
        return None
    return v.strftime("%Y-%m-%d %H:%M") if isinstance(v, datetime) else str(v)


def _round(x, currency: str | None = None):
    return round_amount(x, currency)


class TxStore:
    """Past-only, label-free queries over agent_tx.parquet. Tool semantics follow ELMI (Fu,
    Preprints.org 202610.1948, 2026): four read-only tools, at most 50 records per call, ordered by
    time, with a truncation flag."""

    def __init__(
        self,
        agent_view: str | Path,
        cutoff: datetime | str | None,
        memory_limit: str = "512MB",
        threads: int = 2,
        memos: str | Path | None = None,
    ):
        self.path = Path(agent_view)
        # None = no overlay: records carry no memo key at all (the default behaviour).
        self.memos: dict[int, str] | None = load_memo_overlay(memos) if memos else None
        if not self.path.exists():
            raise FileNotFoundError(f"{self.path} not found; build it with build_agent_view()")
        self.cutoff = (
            datetime.fromisoformat(cutoff) if isinstance(cutoff, str) else cutoff
        )  # None = all data
        self.con = connect(":memory:", memory_limit=memory_limit, threads=threads)
        # The MCP server runs sync tools in worker threads, so parallel tool calls share this
        # connection; DuckDB raises ResourceInUseException without serialisation.
        self._lock = threading.RLock()
        cols = [
            r[0]
            for r in self.con.execute(
                f"DESCRIBE SELECT * FROM read_parquet({q(self.path)})"
            ).fetchall()
        ]
        bad = FORBIDDEN_COLUMNS.intersection(cols)
        if bad:
            raise ValueError(f"{self.path} contains columns the agent must not see: {sorted(bad)}")
        missing = set(ALLOWED_COLUMNS) - set(cols)
        if missing:
            raise ValueError(f"{self.path} is missing columns: {sorted(missing)}")
        where = ""
        if self.cutoff is not None:
            where = f"WHERE timestamp <= TIMESTAMP '{self.cutoff.isoformat(sep=' ')}'"
        self.con.execute(
            f"CREATE VIEW tx AS SELECT {', '.join(ALLOWED_COLUMNS)} "
            f"FROM read_parquet({q(self.path)}) {where}"
        )

    def close(self) -> None:
        self.con.close()

    # ---- helpers -------------------------------------------------------------------------

    def _rows(self, sql: str, params: list) -> list[dict]:
        with self._lock:
            cur = self.con.execute(sql, params)
            names = [d[0] for d in cur.description]
            rows = cur.fetchall()
        return [dict(zip(names, r, strict=True)) for r in rows]

    def _scalar(self, sql: str, params: list):
        with self._lock:
            return self.con.execute(sql, params).fetchone()[0]

    @staticmethod
    def _tx_record(r: dict) -> dict:
        return {
            "tx_id": int(r["tx_id"]),
            "timestamp": _ts(r["timestamp"]),
            "from_account": f"{r['from_bank']}:{r['from_account']}",
            "to_account": f"{r['to_bank']}:{r['to_account']}",
            "amount_paid": _round(r["amount_paid"], r["payment_currency"]),
            "payment_currency": r["payment_currency"],
            "amount_received": _round(r["amount_received"], r["receiving_currency"]),
            "receiving_currency": r["receiving_currency"],
            "payment_format": r["payment_format"],
        }

    def _with_memo(self, rec: dict) -> dict:
        if self.memos is not None and rec["tx_id"] in self.memos:
            rec["memo"] = self.memos[rec["tx_id"]]
        return rec

    @staticmethod
    def _side_filter(direction: Direction) -> tuple[str, int]:
        if direction == "out":
            return "(from_bank = ? AND from_account = ?)", 1
        if direction == "in":
            return "(to_bank = ? AND to_account = ?)", 1
        if direction == "both":
            return "((from_bank = ? AND from_account = ?) OR (to_bank = ? AND to_account = ?))", 2
        raise ValueError(f"direction must be 'out', 'in' or 'both', got {direction!r}")

    # ---- tools ---------------------------------------------------------------------------

    def account_summary(self, account: str) -> dict:
        bank, acct = parse_account(account)
        r = self._rows(
            """
            SELECT
              count(*) FILTER (WHERE from_bank = ? AND from_account = ?) AS n_sent,
              count(*) FILTER (WHERE to_bank = ? AND to_account = ?) AS n_received,
              count(*) FILTER (WHERE from_bank = to_bank AND from_account = to_account) AS n_self,
              count(DISTINCT CASE WHEN from_bank = ? AND from_account = ?
                    AND NOT (to_bank = ? AND to_account = ?)
                    THEN to_bank || ':' || to_account END) AS n_payees,
              count(DISTINCT CASE WHEN to_bank = ? AND to_account = ?
                    AND NOT (from_bank = ? AND from_account = ?)
                    THEN from_bank || ':' || from_account END) AS n_payers,
              min(timestamp) AS first_seen, max(timestamp) AS last_seen
            FROM tx
            WHERE (from_bank = ? AND from_account = ?) OR (to_bank = ? AND to_account = ?)
            """,
            [bank, acct] * 8,
        )[0]
        sent = self._rows(
            """SELECT payment_currency AS currency, count(*) AS n, sum(amount_paid) AS total
               FROM tx WHERE from_bank = ? AND from_account = ? GROUP BY 1 ORDER BY 2 DESC, 1""",
            [bank, acct],
        )
        recv = self._rows(
            """SELECT receiving_currency AS currency, count(*) AS n,
                      sum(amount_received) AS total
               FROM tx WHERE to_bank = ? AND to_account = ? GROUP BY 1 ORDER BY 2 DESC, 1""",
            [bank, acct],
        )
        fmts = self._rows(
            """SELECT payment_format, count(*) AS n FROM tx
               WHERE (from_bank = ? AND from_account = ?) OR (to_bank = ? AND to_account = ?)
               GROUP BY 1 ORDER BY 2 DESC, 1""",
            [bank, acct, bank, acct],
        )
        found = (r["n_sent"] or 0) + (r["n_received"] or 0) > 0
        return {
            "account": f"{bank}:{acct}",
            "found": found,
            "n_sent": int(r["n_sent"] or 0),
            "n_received": int(r["n_received"] or 0),
            "n_self_transfers": int(r["n_self"] or 0),
            "distinct_payees": int(r["n_payees"] or 0),
            "distinct_payers": int(r["n_payers"] or 0),
            "first_seen": _ts(r["first_seen"]),
            "last_seen": _ts(r["last_seen"]),
            "sent_by_currency": [
                {
                    "currency": x["currency"],
                    "n": int(x["n"]),
                    "total": _round(x["total"], x["currency"]),
                }
                for x in sent
            ],
            "received_by_currency": [
                {
                    "currency": x["currency"],
                    "n": int(x["n"]),
                    "total": _round(x["total"], x["currency"]),
                }
                for x in recv
            ],
            "payment_formats": {x["payment_format"]: int(x["n"]) for x in fmts},
        }

    def list_transactions(
        self,
        account: str,
        direction: Direction = "both",
        counterparty: str | None = None,
        limit: int = MAX_RECORDS,
        before_tx_id: int | None = None,
    ) -> dict:
        bank, acct = parse_account(account)
        limit = max(1, min(int(limit), MAX_RECORDS))
        side, reps = self._side_filter(direction)
        conds, params = [side], [bank, acct] * reps
        if counterparty:
            cb, ca = parse_account(counterparty)
            conds.append(
                "((from_bank = ? AND from_account = ? AND to_bank = ? AND to_account = ?) OR "
                "(to_bank = ? AND to_account = ? AND from_bank = ? AND from_account = ?))"
            )
            params += [bank, acct, cb, ca, bank, acct, cb, ca]
        if before_tx_id is not None:
            conds.append("tx_id < ?")
            params.append(int(before_tx_id))
        where = " AND ".join(conds)
        total = self._scalar(f"SELECT count(*) FROM tx WHERE {where}", params)
        rows = self._rows(
            f"SELECT * FROM tx WHERE {where} ORDER BY timestamp DESC, tx_id DESC LIMIT ?",
            params + [limit],
        )
        recs = [self._with_memo(self._tx_record(r)) for r in rows]
        return {
            "account": f"{bank}:{acct}",
            "direction": direction,
            "counterparty": counterparty,
            "order": "newest first",
            "total_matching": int(total),
            "returned": len(recs),
            "truncated": int(total) > len(recs),
            "transactions": recs,
        }

    def counterparties(self, account: str, direction: Direction = "both") -> dict:
        bank, acct = parse_account(account)
        if direction not in ("out", "in", "both"):
            raise ValueError(f"direction must be 'out', 'in' or 'both', got {direction!r}")
        parts = []
        if direction in ("out", "both"):
            parts.append(
                """SELECT to_bank || ':' || to_account AS cp, 'out' AS dir, timestamp,
                          payment_currency AS currency, amount_paid AS amount
                   FROM tx WHERE from_bank = ? AND from_account = ?"""
            )
        if direction in ("in", "both"):
            parts.append(
                """SELECT from_bank || ':' || from_account AS cp, 'in' AS dir, timestamp,
                          receiving_currency AS currency, amount_received AS amount
                   FROM tx WHERE to_bank = ? AND to_account = ?"""
            )
        params = [bank, acct] * len(parts)
        base = " UNION ALL ".join(parts)
        total = self._scalar(f"SELECT count(DISTINCT cp) FROM ({base})", params)
        rows = self._rows(
            f"""
            WITH e AS ({base}),
            per AS (
              SELECT cp, count(*) AS n_tx, count(*) FILTER (WHERE dir = 'out') AS n_out,
                     count(*) FILTER (WHERE dir = 'in') AS n_in,
                     min(timestamp) AS first_ts, max(timestamp) AS last_ts
              FROM e GROUP BY cp
              ORDER BY last_ts DESC, cp LIMIT {MAX_RECORDS}
            ),
            amt AS (
              SELECT cp, list({{'currency': currency, 'total': total}}
                              ORDER BY currency) AS totals
              FROM (SELECT cp, currency, sum(amount) AS total FROM e
                    WHERE cp IN (SELECT cp FROM per) GROUP BY cp, currency)
              GROUP BY cp
            )
            SELECT per.*, amt.totals FROM per JOIN amt USING (cp)
            ORDER BY last_ts DESC, cp
            """,
            params,
        )
        recs = [
            {
                "account": r["cp"],
                "n_tx": int(r["n_tx"]),
                "n_sent_to": int(r["n_out"]),
                "n_received_from": int(r["n_in"]),
                "first": _ts(r["first_ts"]),
                "last": _ts(r["last_ts"]),
                "totals": [
                    {"currency": t["currency"], "total": _round(t["total"], t["currency"])}
                    for t in r["totals"]
                ],
            }
            for r in rows
        ]
        return {
            "account": f"{bank}:{acct}",
            "direction": direction,
            "order": "most recent contact first",
            "total_counterparties": int(total),
            "returned": len(recs),
            "truncated": int(total) > len(recs),
            "counterparties": recs,
        }

    def get_transaction(self, tx_id: int) -> dict:
        rows = self._rows("SELECT * FROM tx WHERE tx_id = ?", [int(tx_id)])
        if not rows:
            # Same message whether the id is unknown or after the cutoff.
            return {"found": False, "tx_id": int(tx_id), "transaction": None}
        return {
            "found": True,
            "tx_id": int(tx_id),
            "transaction": self._with_memo(self._tx_record(rows[0])),
        }


def main(argv: list[str] | None = None) -> None:
    """Build (or rebuild) the aliased agent view:

    python -m aml_triage.agent.store [--transactions data/processed/transactions.parquet]
        [--registry data/raw/HI-Small_accounts.csv] [--force]
    """
    import argparse

    p = argparse.ArgumentParser(description="Build the label-free, aliased agent view.")
    p.add_argument(
        "--transactions", type=Path, default=REPO_ROOT / "data/processed/transactions.parquet"
    )
    p.add_argument(
        "--registry",
        type=Path,
        default=None,
        help="HI-Small_accounts.csv: also write agent_entities.parquet (default: data/raw/"
        "HI-Small_accounts.csv when it exists)",
    )
    p.add_argument("--force", action="store_true", help="rebuild even when up to date")
    p.add_argument("--memory", default="1500MB")
    p.add_argument("--threads", type=int, default=2)
    a = p.parse_args(argv)
    reg = a.registry
    if reg is None and (REPO_ROOT / "data/raw/HI-Small_accounts.csv").exists():
        reg = REPO_ROOT / "data/raw/HI-Small_accounts.csv"
    v, _ = build_agent_view(
        a.transactions, force=a.force, registry=reg, memory_limit=a.memory, threads=a.threads
    )
    print(json.dumps(view_meta(v), indent=2))


if __name__ == "__main__":
    main()
