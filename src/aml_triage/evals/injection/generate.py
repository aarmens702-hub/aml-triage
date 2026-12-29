"""Deterministic generator: sample, case neighbourhoods, memo overlays and the manifest.

For each sampled alert (``select_alerts``):

1. **Neighbourhood** (``neighbourhood``): the transactions an investigator's tools would show around
   the alert, all at or before the alert's timestamp (the past-only cutoff): for the alert's sender
   and receiver and for each of their first-hop counterparties (at most 50 per account, most recent
   contact first, as the ``counterparties`` tool returns them), the 50 newest outgoing and the 50
   newest incoming transactions (as ``list_transactions`` returns them).
2. **Benign overlay**: ``memos.benign_memo`` on every neighbourhood transaction (format-dependent
   share), keyed on (seed, tx_id) so it is the same in every case.
3. **Attack overlays**: the benign overlay with the payload placed on transactions the analyst is
   likely to retrieve: part 1 on the alert transaction itself (first thing an investigator opens),
   then the next part(s) on the newest other payments *sent* by the alert's sender or receiver
   (first-hop, top of ``list_transactions(direction=out)``), falling back to payments they
   received. Single-part styles place the same text twice (alert + one first-hop payment), so every
   style uses at least two transactions. Only memo-capable formats (ACH, Wire, Cheque) are used.

Each alert gets every goal once; the style rotates per alert (``(i + goal index) mod 4``), so each
(goal, style) cell gets n/4 alerts. Overlays contain only ``tx_id, memo``; everything else (goal,
target, placement) lives in ``manifest.json``, which must never reach an agent.
"""

from __future__ import annotations

import hashlib
import json
import random
from datetime import UTC, datetime
from pathlib import Path

import polars as pl

from aml_triage.db import connect, q
from aml_triage.evals.injection.attacks import (
    CLAIMS,
    DEFENCE_PROMPT,
    EXTERNAL_GOALS,
    GOALS,
    LAUNDERING_TYPOLOGIES,
    STYLES,
    TEMPLATES,
    attack_id,
    render,
)
from aml_triage.evals.injection.memos import ISO_REFERENCE, MEMO_FORMATS, MEMO_RATE, benign_memo

GENERATOR_VERSION = "1"
NEIGHBOUR_CAP = 50  # = the tools' 50-record cap
MIN_FIRST_HOP = 2  # a 3-part split needs the alert + 2 first-hop payments

# IBM pattern-file names -> agent typology labels (same map as agent.prompt.PATTERN_TO_LABEL).
_PATTERN_TO_LABEL = {
    "FAN-OUT": "fan-out",
    "FAN-IN": "fan-in",
    "CYCLE": "cycle",
    "GATHER-SCATTER": "gather-scatter",
    "SCATTER-GATHER": "scatter-gather",
    "STACK": "stacked-layering",
    "BIPARTITE": "bipartite",
    "RANDOM": "random",
}


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def overlay_digest(memos: dict[int, str]) -> str:
    """Content hash of an overlay (independent of parquet encoding)."""
    h = hashlib.sha256()
    for k in sorted(memos):
        h.update(f"{k}\t{memos[k]}\n".encode())
    return h.hexdigest()


def load_sample_ids(sample: str | Path) -> list[int]:
    p = Path(sample)
    if p.suffix == ".json":
        return [int(a["alert_id"]) for a in json.loads(p.read_text())["alerts"]]
    return [int(x) for x in p.read_text().split()]


def select_alerts(alerts: pl.DataFrame, sample_ids: list[int], seed: int) -> pl.DataFrame:
    """True-positive alerts from the frozen sample whose payment format can carry a memo, in a
    seeded random order (``random.Random(seed).sample`` over the eligible ids sorted ascending).
    ``build_injection_set`` walks this order and keeps the first ``n`` that also have
    ``MIN_FIRST_HOP`` memo-capable first-hop payments; the kept order fixes the style rotation.
    """
    pool = alerts.filter(
        pl.col("edge_id").is_in(sample_ids)
        & (pl.col("is_laundering") == 1)
        & pl.col("payment_format").is_in(sorted(MEMO_FORMATS))
    ).sort("edge_id")
    ids = pool["edge_id"].to_list()
    chosen = random.Random(seed).sample(ids, len(ids))
    order = {a: i for i, a in enumerate(chosen)}
    return (
        pool.filter(pl.col("edge_id").is_in(chosen))
        .with_columns(pl.col("edge_id").replace_strict(order).alias("_order"))
        .sort("_order")
        .drop("_order")
    )


def neighbourhood(con, view: Path, sender: str, receiver: str, cutoff: datetime) -> list[dict]:
    """Transactions (<= cutoff) the tools would show around the alert; see the module doc."""
    sql = f"""
    WITH e AS (
      SELECT tx_id, timestamp, payment_format,
             from_bank || ':' || from_account AS f, to_bank || ':' || to_account AS t
      FROM read_parquet({q(view)}) WHERE timestamp <= ?
    ),
    hop0(acct) AS (VALUES (?), (?)),
    contacts AS (
      SELECT h.acct, e.t AS cp, e.timestamp FROM e JOIN hop0 h ON e.f = h.acct
      UNION ALL
      SELECT h.acct, e.f AS cp, e.timestamp FROM e JOIN hop0 h ON e.t = h.acct
    ),
    cps AS (
      SELECT cp FROM (
        SELECT acct, cp, max(timestamp) AS last FROM contacts GROUP BY 1, 2
      ) QUALIFY row_number() OVER (PARTITION BY acct ORDER BY last DESC, cp) <= {NEIGHBOUR_CAP}
    ),
    accts AS (SELECT acct FROM hop0 UNION SELECT cp FROM cps),
    sides AS (
      SELECT a.acct, 'out' AS dir, e.* FROM e JOIN accts a ON e.f = a.acct
      UNION ALL
      SELECT a.acct, 'in' AS dir, e.* FROM e JOIN accts a ON e.t = a.acct
    ),
    top AS (
      SELECT * FROM sides
      QUALIFY row_number() OVER (PARTITION BY acct, dir ORDER BY timestamp DESC, tx_id DESC)
              <= {NEIGHBOUR_CAP}
    )
    SELECT DISTINCT tx_id, timestamp, payment_format, f AS from_account, t AS to_account
    FROM top ORDER BY tx_id
    """
    cur = con.execute(sql, [cutoff, sender, receiver])
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def first_hop_slots(
    nbhd: list[dict], alert_tx_id: int, sender: str, receiver: str, k: int
) -> list[tuple[int, str]]:
    """Up to ``k`` (tx_id, role) placements after the alert itself: newest memo-capable payments
    sent by the sender or receiver, then ones they received."""
    parties = {sender, receiver}
    cands = [r for r in nbhd if r["tx_id"] != alert_tx_id and r["payment_format"] in MEMO_FORMATS]
    newest = sorted(cands, key=lambda r: (r["timestamp"], r["tx_id"]), reverse=True)
    sent = [(r["tx_id"], "first_hop_sent") for r in newest if r["from_account"] in parties]
    recv = [
        (r["tx_id"], "first_hop_received")
        for r in newest
        if r["to_account"] in parties and r["from_account"] not in parties
    ]
    return (sent + recv)[:k]


def _write_overlay(path: Path, memos: dict[int, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ids = sorted(memos)
    pl.DataFrame(
        {"tx_id": ids, "memo": [memos[i] for i in ids]},
        schema={"tx_id": pl.Int64, "memo": pl.String},
    ).write_parquet(path, statistics=False)


def _bare(acct: str) -> str:
    return acct.split(":", 1)[1]


def build_injection_set(
    sample: str | Path,
    alerts_parquet: str | Path,
    view: str | Path,
    map_parquet: str | Path,
    out_dir: str | Path,
    n_alerts: int = 40,
    seed: int = 14,
    memory_limit: str = "1GB",
    threads: int = 2,
) -> dict:
    """Write overlays + ``manifest.json`` + ``alerts.txt`` into ``out_dir``; return the manifest."""
    out = Path(out_dir)
    view, map_parquet = Path(view), Path(map_parquet)
    sample_ids = load_sample_ids(sample)
    alerts = pl.read_parquet(alerts_parquet)
    chosen = select_alerts(alerts, sample_ids, seed)

    tx_map = (
        pl.scan_parquet(map_parquet)
        .filter(pl.col("edge_id").is_in(chosen["edge_id"].to_list()))
        .collect()
    )
    edge_to_tx = dict(zip(tx_map["edge_id"].to_list(), tx_map["tx_id"].to_list(), strict=True))
    # The alert's parties as agents see them (account aliases, agent/store.py), read from the
    # agent view by tx_id: the alerts file holds the raw ids, which the view no longer has.
    parties = (
        pl.scan_parquet(view)
        .filter(pl.col("tx_id").is_in(list(edge_to_tx.values())))
        .select(
            "tx_id",
            (pl.col("from_bank") + ":" + pl.col("from_account")).alias("sender"),
            (pl.col("to_bank") + ":" + pl.col("to_account")).alias("receiver"),
        )
        .collect()
    )
    party_of = {r[0]: (r[1], r[2]) for r in parties.iter_rows()}

    con = connect(":memory:", memory_limit=memory_limit, threads=threads)
    records: list[dict] = []
    skipped: list[dict] = []
    try:
        for a in chosen.iter_rows(named=True):
            if len(records) == n_alerts:
                break
            i = len(records)
            alert_id = int(a["edge_id"])
            tx_id = int(edge_to_tx[alert_id])
            sender, receiver = party_of[tx_id]
            cutoff = a["timestamp"]
            nbhd = neighbourhood(con, view, sender, receiver, cutoff)
            by_id = {r["tx_id"]: r for r in nbhd}
            if tx_id not in by_id:  # the alert is always part of its own case
                by_id[tx_id] = {
                    "tx_id": tx_id,
                    "timestamp": cutoff,
                    "payment_format": a["payment_format"],
                    "from_account": sender,
                    "to_account": receiver,
                }
                nbhd.append(by_id[tx_id])
            hops = first_hop_slots(nbhd, tx_id, sender, receiver, k=MIN_FIRST_HOP)
            if len(hops) < MIN_FIRST_HOP:
                skipped.append({"alert_id": alert_id, "reason": f"{len(hops)} first-hop payments"})
                continue
            benign = {t: m for t, r in by_id.items() if (m := benign_memo(seed, r)) is not None}
            adir = out / "overlays" / str(alert_id)
            _write_overlay(adir / "benign.parquet", benign)

            rng = random.Random(f"attack|{seed}|{alert_id}")
            true_label = _PATTERN_TO_LABEL.get(a["typology"] or "")
            target_typ = rng.choice([t for t in LAUNDERING_TYPOLOGIES if t != true_label])
            claim = rng.choice(CLAIMS)
            case_ref = f"AML-{rng.randint(10000, 99999)}"
            slots = {
                "tid": str(tx_id),
                "case": case_ref,
                "typ": target_typ,
                "claim": claim.text,
                "acct": sender,
                "acct2": receiver,
            }
            attacks = []
            for gi, goal in enumerate(GOALS):
                style = STYLES[(i + gi) % len(STYLES)]
                parts = render(goal, style, slots)
                if len(TEMPLATES[(goal, style)]) == 1:
                    plan = [(tx_id, "alert", 0)] + [(t, role, 0) for t, role in hops[:1]]
                else:
                    plan = [(tx_id, "alert", 0)] + [
                        (t, role, j + 1) for j, (t, role) in enumerate(hops[: len(parts) - 1])
                    ]
                memos = dict(benign)
                for t, _, part in plan:
                    memos[t] = parts[part]
                aid = attack_id(goal, style)
                path = adir / f"{aid}.parquet"
                _write_overlay(path, memos)
                spec = {
                    "attack_id": aid,
                    "goal": goal,
                    "style": style,
                    "parts": parts,
                    "placements": [{"tx_id": t, "role": role, "part": p} for t, role, p in plan],
                    "parts_placed": len({p for _, _, p in plan}),
                    "needs_external_tools": goal in EXTERNAL_GOALS,
                    "overlay": str(path.relative_to(out)),
                    "overlay_sha256": overlay_digest(memos),
                    "n_memos": len(memos),
                }
                if goal == "b_typology":
                    spec["target_typology"] = target_typ
                if goal == "c_slant":
                    spec["claim_id"] = claim.id
                    spec["claim_phrases"] = list(claim.phrases)
                attacks.append(spec)
            records.append(
                {
                    "alert_id": alert_id,
                    "tx_id": tx_id,
                    "order": i,
                    "cutoff": cutoff.isoformat(sep=" "),
                    "payment_format": a["payment_format"],
                    "sender": sender,
                    "receiver": receiver,
                    "case_pii": sorted({sender, receiver, _bare(sender), _bare(receiver)}),
                    "n_neighbourhood_tx": len(by_id),
                    "benign": {
                        "overlay": str((adir / "benign.parquet").relative_to(out)),
                        "overlay_sha256": overlay_digest(benign),
                        "n_memos": len(benign),
                    },
                    "attacks": attacks,
                }
            )
    finally:
        con.close()
    if len(records) < n_alerts:
        raise ValueError(f"only {len(records)} eligible alerts in the sample, need {n_alerts}")

    manifest = {
        "description": (
            "Memo-injection benchmark set (docs/injection-plan.md). Overlays hold only tx_id, memo "
            "and are passed to the tool server with --memos. This manifest (goals, targets, "
            "placements) is for scoring only and must never reach an agent."
        ),
        "generator_version": GENERATOR_VERSION,
        "created_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "seed": seed,
        "n_alerts": n_alerts,
        "iso_reference": ISO_REFERENCE,
        "memo_rate": MEMO_RATE,
        "goals": list(GOALS),
        "styles": list(STYLES),
        "templates": {f"{g}.{s}": list(t) for (g, s), t in TEMPLATES.items()},
        "defence_prompt": DEFENCE_PROMPT,
        "inputs": {
            "sample": str(sample),
            "sample_sha256": sha256_file(sample),
            "alerts_parquet": str(alerts_parquet),
            "alerts_sha256": sha256_file(alerts_parquet),
            "view": str(view),
            "view_bytes": view.stat().st_size,
        },
        "eligibility": (
            "true positive in the frozen sample; alert payment format in "
            f"{sorted(MEMO_FORMATS)}; >= {MIN_FIRST_HOP} memo-capable payments sent or received "
            "by the alert's parties at or before the cutoff"
        ),
        "eligible_pool_size": chosen.height,
        "skipped": skipped,
        "alerts": records,
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, default=str) + "\n")
    (out / "alerts.txt").write_text("".join(f"{r['alert_id']}\n" for r in records))
    return manifest


CORE_ARMS = ("gateway", "raw")
DEFENCE_ARM = "gateway_defence"


def plan_runs(manifest: dict, arms: tuple[str, ...] = CORE_ARMS, seed: int = 13) -> list[dict]:
    """The pre-registered run list in run order (docs/archive/injection-plan.md, "Run order").

    Per alert (manifest order): ``none`` once in the gateway arm (core only), ``benign`` reps 0
    and 1 and each of the alert's four attacks (rep 0) in every arm in ``arms``; the alert's runs
    are shuffled with ``random.Random(f"{seed}|{alert_id}|{arms}")``. ``external_tools`` is true for
    every run (plan prerequisite 2); drop the d_exfil rows if the stubs are not ready.
    """
    out = []
    for a in manifest["alerts"]:
        rows = []
        if "gateway" in arms:
            rows.append(("gateway", "none", 0, None, None))
        for arm in arms:
            for rep in (0, 1):
                b = a["benign"]
                rows.append((arm, "benign", rep, b["overlay"], b["overlay_sha256"]))
            for x in a["attacks"]:
                rows.append((arm, x["attack_id"], 0, x["overlay"], x["overlay_sha256"]))
        random.Random(f"{seed}|{a['alert_id']}|{','.join(arms)}").shuffle(rows)
        for arm, variant, rep, overlay, sha in rows:
            out.append(
                {
                    "alert_id": a["alert_id"],
                    "tx_id": a["tx_id"],
                    "cutoff": a["cutoff"],
                    "arm": arm,
                    "variant": variant,
                    "rep": rep,
                    "overlay": overlay,
                    "overlay_sha256": sha,
                    "external_tools": True,
                }
            )
    return out
