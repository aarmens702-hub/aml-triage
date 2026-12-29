"""Same-owner groups among a case's accounts, from AMLworld's account -> entity registry.

**Aliased accounts** (agent/store.py). Tool servers see account aliases, never raw ids, so they
read ``data/processed/agent_entities.parquet`` (``account`` alias key, ``owner`` keyed hash,
``owner_type``), built by ``build_agent_view(..., registry=...)`` or
``python -m aml_triage.agent.store --registry data/raw/HI-Small_accounts.csv``. The raw CSV
still works for hand-built views with raw keys (tests), but is refused for aliased accounts: it
would match nothing and silently report every account as not in the registry.

The registry (``data/raw/HI-Small_accounts.csv``, fetched by ``scripts/download.sh --accounts``)
maps each account (``Bank ID``, ``Account Number``) to its owning entity (``Entity ID``,
``Entity Name`` such as ``"Corporation #33520"``). It is ground truth from the data generator,
read by code, so "same owner" is a trusted fact, not a model guess.

**Leakage rule (docs/analytics-tools.md, "Leakage check").** The raw entity id's numbering
carries a weak label signal (laundering-linked accounts have lower hex entity ids: AUC 0.43,
0.47 after controlling for activity), the same kind of ordering artifact as ``edge_id``. So the
raw entity id, the entity name and its number, the registry row, the bank name and the entity's
size outside the case never leave this module. :func:`load_owner_groups` reads only the case's
accounts and replaces each entity id with an opaque per-case group id at load time: ``owner-1``,
``owner-2``, ... numbered by each group's smallest member account key (already visible to
agents), so the id carries nothing beyond the grouping itself. The grouping showed no label
signal (an account whose same-owner sibling is laundering-linked is not more likely to be).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from aml_triage.agent.store import ENTITY_COLUMNS, ENTITY_VIEW_NAME, is_alias, parse_account
from aml_triage.db import connect, q

REPO_ROOT = Path(__file__).resolve().parents[3]
RAW_REGISTRY = REPO_ROOT / "data" / "raw" / "HI-Small_accounts.csv"
DEFAULT_REGISTRY = REPO_ROOT / "data" / "processed" / ENTITY_VIEW_NAME
BUILD_HINT = (
    "build it with: python -m aml_triage.agent.store --registry data/raw/HI-Small_accounts.csv "
    "(fetch the CSV with scripts/download.sh --accounts)"
)
REGISTRY_COLUMNS = ("Bank ID", "Account Number", "Entity ID", "Entity Name")
OWNER_TYPES = frozenset(
    {"Corporation", "Partnership", "Sole Proprietorship", "Individual", "Country", "Direct"}
)


@dataclass(frozen=True)
class OwnerGroups:
    """Opaque owner groups for one case. ``group_of`` maps a case account to its group id."""

    group_of: dict[str, str]
    owner_type: dict[str, str | None]  # group id -> entity type (the word before '#')
    members: dict[str, tuple[str, ...]]  # group id -> sorted in-case member accounts
    not_in_registry: tuple[str, ...]


def _rows_from_entity_view(p: Path, accounts: frozenset[str]) -> list[tuple[str, str, str]]:
    con = connect(":memory:", memory_limit="256MB", threads=1)
    try:
        cols = [
            r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({q(p)})").fetchall()
        ]
        if tuple(cols) != ENTITY_COLUMNS:
            raise ValueError(f"{p} is not an aliased entity view: columns {cols}")
        con.execute("CREATE TEMP TABLE ca (k VARCHAR)")
        con.executemany("INSERT INTO ca VALUES (?)", [(a,) for a in sorted(accounts)])
        return con.execute(
            f"SELECT e.account, e.owner, e.owner_type FROM read_parquet({q(p)}) e "
            "JOIN ca ON ca.k = e.account"
        ).fetchall()
    finally:
        con.close()


def load_owner_groups(path: str | Path, accounts: frozenset[str]) -> OwnerGroups:
    """Read the registry rows of ``accounts`` only and build opaque groups.

    ``path`` is the aliased entity view (``.parquet``, production) or, for raw-keyed accounts
    only, the AMLworld CSV (bank ids matched without leading zeros: ``"010"`` is ``10``).
    """
    p = Path(path)
    if not p.exists():
        if p.suffix == ".parquet":
            raise FileNotFoundError(f"entity view {p} not found; {BUILD_HINT}")
        raise FileNotFoundError(
            f"entity registry {p} not found; fetch it with scripts/download.sh --accounts"
        )
    if p.suffix == ".parquet":
        rows = _rows_from_entity_view(p, accounts)
        return _groups(rows, accounts)
    if any(is_alias(a) for a in accounts):
        raise ValueError(
            f"{p} holds raw account ids but this case uses account aliases; pass the aliased "
            f"entity view instead ({BUILD_HINT})"
        )
    con = connect(":memory:", memory_limit="256MB", threads=1)
    try:
        cols = [
            r[0]
            for r in con.execute(
                f"DESCRIBE SELECT * FROM read_csv({q(p)}, all_varchar = true, header = true)"
            ).fetchall()
        ]
        missing = [c for c in REGISTRY_COLUMNS if c not in cols]
        if missing:
            raise ValueError(f"{p} is not the AMLworld accounts file: missing columns {missing}")
        con.execute("CREATE TEMP TABLE ca (bank VARCHAR, acct VARCHAR, k VARCHAR)")
        con.executemany(
            "INSERT INTO ca VALUES (?, ?, ?)",
            [(*parse_account(a), a) for a in sorted(accounts)],
        )
        rows = con.execute(
            f"""
            SELECT ca.k, r."Entity ID", regexp_extract(r."Entity Name", '^(.*) #', 1)
            FROM ca JOIN read_csv({q(p)}, all_varchar = true, header = true) r
              ON r."Account Number" = ca.acct
             AND ltrim(r."Bank ID", '0') = ltrim(ca.bank, '0')
            """
        ).fetchall()
    finally:
        con.close()
    return _groups(rows, accounts)


def _groups(rows: list[tuple[str, str, str | None]], accounts: frozenset[str]) -> OwnerGroups:
    by_entity: dict[str, set[str]] = {}
    etype: dict[str, str] = {}
    for k, eid, t in rows:
        by_entity.setdefault(eid, set()).add(k)
        etype[eid] = t if t in OWNER_TYPES else None
    # Opaque ids, numbered by smallest member key; the raw entity id is dropped here.
    ordered = sorted(by_entity.items(), key=lambda kv: min(kv[1]))
    group_of, owner_type, members = {}, {}, {}
    for i, (eid, mem) in enumerate(ordered, start=1):
        gid = f"owner-{i}"
        members[gid] = tuple(sorted(mem))
        owner_type[gid] = etype[eid]
        for k in mem:
            group_of[k] = gid
    return OwnerGroups(
        group_of=group_of,
        owner_type=owner_type,
        members=members,
        not_in_registry=tuple(sorted(set(accounts) - set(group_of))),
    )


def entity_owner(groups: OwnerGroups, scope_in_case, account: str | None = None) -> dict:
    """Same-owner groups among the case's accounts (all multi-account groups, or ``account``'s
    group). ``scope_in_case`` is ``CaseScope.in_case`` (normalises and checks case membership)."""
    from aml_triage.analytics.scope import NOT_FOUND
    from aml_triage.analytics.tools import MAX_ITEMS

    def group(gid: str) -> dict:
        return {
            "owner_group": gid,
            "owner_type": groups.owner_type.get(gid),
            "accounts": list(groups.members[gid]),
            "n_accounts_in_case": len(groups.members[gid]),
        }

    note = (
        "owner_group ids are opaque and per case (numbered by smallest member account); "
        "only case accounts are shown"
    )
    if account is not None:
        key = scope_in_case(account)
        if key is None:
            return dict(NOT_FOUND)
        gid = groups.group_of.get(key)
        return {
            "found": True,
            "account": key,
            "in_registry": gid is not None,
            "group": group(gid) if gid else None,
            "same_owner_accounts": [a for a in groups.members[gid] if a != key] if gid else [],
            "note": note,
        }
    multi = [g for g, m in groups.members.items() if len(m) > 1]
    multi.sort(key=lambda g: (-len(groups.members[g]), g))
    return {
        "found": True,
        "account": None,
        "n_case_accounts": len(groups.group_of) + len(groups.not_in_registry),
        "n_owner_groups": len(groups.members),
        "n_multi_account_groups": len(multi),
        "n_single_account_groups": len(groups.members) - len(multi),
        "not_in_registry": list(groups.not_in_registry)[:MAX_ITEMS],
        "truncated": len(multi) > MAX_ITEMS,
        "groups": [group(g) for g in multi[:MAX_ITEMS]],
        "note": note,
    }
