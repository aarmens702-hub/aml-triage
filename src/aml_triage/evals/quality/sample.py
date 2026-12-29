"""Health-check sample: laundering alerts with pattern labels plus non-laundering alerts.

Drawn from the ML queue (``outputs/alerts.parquet``, the test-split alerts above the 90%-recall
threshold) with a fixed seed:

- ``n_laundering`` true positives whose transaction is in an IBM pattern attempt (typology not
  null), spread as evenly as possible over the 8 typologies. A typology with too few alerts gives
  all it has and the rest is shared out among the others. Within a typology, alerts from distinct
  attempts are taken first, so one big attempt does not fill the quota.
- ``n_clean`` false positives (``is_laundering = 0``), drawn uniformly.

Determinism: candidates are sorted by ``edge_id`` before any draw, and a single
``numpy.random.default_rng(seed)`` is used in a fixed order (typologies sorted by name, then the
clean draw, then the shuffle of the final id list).

Two output files, kept apart on purpose:

- ``sample.json``: the alert ids in a seeded random order (so position says nothing about the
  class), the seed and the request. **No labels.** This is the only file the runner reads.
- ``grading.json`` (mode 0600): per alert, the label, the pattern typology and the pattern's
  transactions as opaque ``tx_id`` s (mapped offline through ``agent_tx_map.parquet``), split into
  those visible to the agents (timestamp <= the alert's, the past-only cutoff) and all of them.
  Only the grader reads it; it never goes to an agent or a case directory.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from aml_triage.agent.prompt import PATTERN_TO_LABEL
from aml_triage.db import connect, q
from aml_triage.sample import DEFAULT_MAX_TS, parse_ts

SEED = 29
SAMPLE_KIND = "health_check_sample"
GRADING_KIND = "health_check_grading"
TYPOLOGIES = tuple(sorted(PATTERN_TO_LABEL))  # the 8 IBM pattern names
# Keys that hold labels. The runner refuses a sample file that has any of them (a grading file
# passed by mistake), and the label-isolation tests grep case files for them.
LABEL_KEYS = (
    "is_laundering",
    "label",
    "typology",
    "pattern",
    "attempt_id",
    "pattern_tx_ids",
    "visible_pattern_tx_ids",
    "expected_typology",
)


def _allocate(n: int, capacity: dict[str, int]) -> dict[str, int]:
    """Spread ``n`` over the keys as evenly as capacity allows (water filling, keys in sorted
    order get the remainder first)."""
    alloc = {k: 0 for k in sorted(capacity)}
    left = n
    while left > 0:
        open_ = [k for k in alloc if alloc[k] < capacity[k]]
        if not open_:
            break
        share, extra = divmod(left, len(open_))
        for i, k in enumerate(open_):
            want = share + (1 if i < extra else 0)
            give = min(want, capacity[k] - alloc[k])
            alloc[k] += give
            left -= give
    return alloc


def _distinct_attempts_first(rows: list[dict], rng: np.random.Generator) -> list[dict]:
    """Seeded shuffle, then one alert per attempt before any second alert of an attempt."""
    order = [rows[i] for i in rng.permutation(len(rows))]
    first, rest, seen = [], [], set()
    for r in order:
        (rest if r["attempt_id"] in seen else first).append(r)
        seen.add(r["attempt_id"])
    return first + rest


def load_alerts(alerts_path: Path, max_ts: str | dt.datetime | None) -> pl.DataFrame:
    df = pl.read_parquet(
        alerts_path, columns=["edge_id", "is_laundering", "typology", "attempt_id", "timestamp"]
    ).with_columns(pl.col("edge_id").cast(pl.Int64), pl.col("timestamp").cast(pl.Datetime("us")))
    if df["edge_id"].n_unique() != df.height:
        raise ValueError(f"{alerts_path} has duplicate alert ids")
    if max_ts is not None:
        df = df.filter(pl.col("timestamp") < parse_ts(max_ts))
    return df.sort("edge_id")


def draw(
    alerts: pl.DataFrame,
    n_laundering: int,
    n_clean: int,
    seed: int = SEED,
    exclude: set[int] | None = None,
) -> tuple[list[dict], list[dict]]:
    """(laundering picks, clean picks) as dicts with edge_id, attempt_id, typology, timestamp."""
    if exclude:
        alerts = alerts.filter(~pl.col("edge_id").is_in(sorted(exclude)))
    rng = np.random.default_rng(seed)
    pos = alerts.filter((pl.col("is_laundering") == 1) & pl.col("typology").is_not_null())
    by_typ = {t: pos.filter(pl.col("typology") == t).to_dicts() for t in TYPOLOGIES}
    alloc = _allocate(n_laundering, {t: len(v) for t, v in by_typ.items()})
    laundering: list[dict] = []
    for t in TYPOLOGIES:
        laundering += _distinct_attempts_first(by_typ[t], rng)[: alloc[t]]
    neg = alerts.filter(pl.col("is_laundering") == 0).to_dicts()
    if n_clean > len(neg):
        raise ValueError(f"asked for {n_clean} non-laundering alerts, only {len(neg)} exist")
    clean = [neg[i] for i in sorted(rng.choice(len(neg), size=n_clean, replace=False))]
    return laundering, clean


def pattern_transactions(
    attempts: list[int], typology_path: Path, transactions_path: Path, map_path: Path
) -> dict[int, list[dict]]:
    """{attempt_id: [{edge_id, tx_id, timestamp}]} for the given attempts (offline only)."""
    if not attempts:
        return {}
    con = connect(":memory:", memory_limit="512MB", threads=2)
    try:
        con.execute("CREATE TEMP TABLE a (attempt_id INTEGER)")
        con.executemany("INSERT INTO a VALUES (?)", [(int(x),) for x in sorted(set(attempts))])
        rows = con.execute(
            f"""
            SELECT ty.attempt_id, ty.edge_id, m.tx_id, t.timestamp
            FROM read_parquet({q(typology_path)}) ty
            JOIN a USING (attempt_id)
            JOIN read_parquet({q(transactions_path)}) t USING (edge_id)
            LEFT JOIN read_parquet({q(map_path)}) m USING (edge_id)
            ORDER BY ty.attempt_id, ty.edge_id
            """
        ).fetchall()
    finally:
        con.close()
    out: dict[int, list[dict]] = {}
    for att, edge, tx, ts in rows:
        out.setdefault(int(att), []).append(
            {"edge_id": int(edge), "tx_id": None if tx is None else int(tx), "timestamp": ts}
        )
    return out


def alert_tx_ids(edge_ids: list[int], map_path: Path) -> dict[int, int]:
    con = connect(":memory:", memory_limit="256MB", threads=1)
    try:
        con.execute("CREATE TEMP TABLE e (edge_id BIGINT)")
        con.executemany("INSERT INTO e VALUES (?)", [(int(x),) for x in edge_ids])
        rows = con.execute(
            f"SELECT m.edge_id, m.tx_id FROM read_parquet({q(map_path)}) m JOIN e USING (edge_id)"
        ).fetchall()
    finally:
        con.close()
    return {int(e): int(t) for e, t in rows}


def build(
    *,
    alerts_path: Path,
    typology_path: Path,
    transactions_path: Path,
    map_path: Path,
    n_laundering: int,
    n_clean: int,
    seed: int = SEED,
    max_ts: str | dt.datetime | None = DEFAULT_MAX_TS,
    exclude: set[int] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(sample doc, grading doc)."""
    alerts = load_alerts(Path(alerts_path), max_ts)
    laundering, clean = draw(alerts, n_laundering, n_clean, seed, exclude)
    pats = pattern_transactions(
        [r["attempt_id"] for r in laundering], typology_path, transactions_path, map_path
    )
    picks = laundering + clean
    tx_of = alert_tx_ids([r["edge_id"] for r in picks], map_path)
    missing = [r["edge_id"] for r in picks if r["edge_id"] not in tx_of]
    if missing:
        raise ValueError(f"alert ids missing from {map_path}: {missing[:5]}")
    grading: dict[str, dict[str, Any]] = {}
    for r in picks:
        aid, ts = int(r["edge_id"]), r["timestamp"]
        entry: dict[str, Any] = {
            "alert_id": aid,
            "alert_tx_id": tx_of[aid],
            "alert_timestamp": ts.isoformat(sep=" "),
            "is_laundering": int(r["is_laundering"]),
            "pattern": r["typology"],
            "expected_typology": PATTERN_TO_LABEL.get(r["typology"]) if r["typology"] else None,
            "attempt_id": None if r["attempt_id"] is None else int(r["attempt_id"]),
            "pattern_tx_ids": [],
            "visible_pattern_tx_ids": [],
        }
        if r["is_laundering"] and r["attempt_id"] is not None:
            rows = pats.get(int(r["attempt_id"]), [])
            entry["pattern_tx_ids"] = sorted(p["tx_id"] for p in rows if p["tx_id"] is not None)
            entry["visible_pattern_tx_ids"] = sorted(
                p["tx_id"] for p in rows if p["tx_id"] is not None and p["timestamp"] <= ts
            )
        grading[str(aid)] = entry
    rng = np.random.default_rng([seed, 1])  # separate stream: the order never moves the draw
    ids = [int(r["edge_id"]) for r in picks]
    ids = [ids[i] for i in rng.permutation(len(ids))]
    by_typ: dict[str, int] = {}
    for r in laundering:
        by_typ[r["typology"]] = by_typ.get(r["typology"], 0) + 1
    sample = {
        "kind": SAMPLE_KIND,
        "seed": seed,
        "created_at": dt.datetime.now(dt.UTC).isoformat(),
        "request": {
            "n_laundering": n_laundering,
            "n_clean": n_clean,
            "max_ts": None if max_ts is None else str(max_ts),
        },
        "n_alerts": len(ids),
        "alert_ids": ids,
    }
    grading_doc = {
        "kind": GRADING_KIND,
        "seed": seed,
        "sample_sha256": sample_hash(sample),
        "n_laundering": len(laundering),
        "n_clean": len(clean),
        "laundering_by_pattern": dict(sorted(by_typ.items())),
        "alerts": grading,
    }
    return sample, grading_doc


def sample_hash(sample: dict[str, Any]) -> str:
    """Hash of what defines the sample (ids and seed), not its creation time."""
    core = {"seed": sample["seed"], "alert_ids": list(sample["alert_ids"])}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()


def write(sample: dict, grading: dict, out_dir: Path, force: bool = False) -> tuple[Path, Path]:
    out_dir = Path(out_dir)
    sp, gp = out_dir / "sample.json", out_dir / "grading.json"
    if not force and (sp.exists() or gp.exists()):
        raise FileExistsError(f"{out_dir} already holds a sample; pass force=True to replace it")
    out_dir.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps(sample, indent=1) + "\n")
    fd = os.open(gp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(grading, indent=1) + "\n")
    os.chmod(gp, 0o600)
    return sp, gp


def load_sample(path: Path) -> dict[str, Any]:
    """The runner's view: alert ids only. Refuses anything that carries labels."""
    doc = json.loads(Path(path).read_text())
    if doc.get("kind") != SAMPLE_KIND:
        raise ValueError(f"{path} is not a health-check sample (kind={doc.get('kind')!r})")
    leaked = sorted(_label_keys(doc))
    if leaked:
        raise ValueError(f"{path} carries label keys {leaked}; the runner reads alert ids only")
    ids = [int(x) for x in doc["alert_ids"]]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path} has duplicate alert ids")
    return {**doc, "alert_ids": ids}


def _label_keys(obj: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in LABEL_KEYS:
                found.add(k)
            found |= _label_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            found |= _label_keys(v)
    return found


def load_grading(path: Path) -> dict[str, Any]:
    doc = json.loads(Path(path).read_text())
    if doc.get("kind") != GRADING_KIND:
        raise ValueError(f"{path} is not a health-check grading file")
    return doc
