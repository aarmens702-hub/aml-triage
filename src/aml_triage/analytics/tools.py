"""Code-derived investigation analytics over one case (no LLM, no labels, past-only).

Each function takes a :class:`~aml_triage.analytics.scope.CaseScope` and returns a JSON-ready
dict in ``detailed`` form. The server (``agent/analytics_server.py``) trims it for
``response_format="concise"``. Every parameter and threshold is documented in
``docs/analytics-tools.md``. A bad argument raises ``ValueError`` (``invalid_argument``); a
result too large to return raises :class:`TooLarge` (``too_large``, with a suggested fix).

CAD values: a transaction's CAD value is its ``amount_paid`` converted with the pinned rate
table (``rules/rates_cad.json``, illustrative, implied by the synthetic data). Structuring uses
the side's own amount (``amount_received`` for money coming in, ``amount_paid`` going out).
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from aml_triage.agent.store import round_amount
from aml_triage.analytics.scope import NOT_FOUND, CaseScope, Tx, cad, ts_str

MAX_ITEMS = 50  # list length cap in any result
MAX_BUCKETS = 200
MAX_TX_IDS_PER_ITEM = 20

_EPOCH = datetime(1970, 1, 1)
BUCKETS = {"15min": 15, "hour": 60, "6h": 360, "day": 1440}

# flow_summary
MAX_DEPTH = 3
BEAM = 500  # partial paths kept per depth (by bottleneck amount)
FAN_MIN = 5  # fan-in / fan-out needs at least this many distinct counterparties ...
FAN_RATIO = 3  # ... and this many times the other side's count
PASS_THROUGH = (0.8, 1.05)  # out/in CAD ratio counted as pass-through

# counterparty_risk (fixed, documented thresholds)
NEW_RELATIONSHIP_HOURS = 24
HIGH_VELOCITY_PER_HOUR = 10
MANY_NEW_COUNTERPARTIES_24H = 5
ROUND_SHARE = 0.5
ROUND_MIN_SENT = 3
HIGH_VOLUME_CASE_PERCENTILE = 90.0


class TooLarge(ValueError):
    """The result would exceed a cap; the message says how to narrow the call."""


def _ids(txs: list[Tx]) -> tuple[list[int], bool]:
    ids = [t.tx_id for t in txs]
    return ids[:MAX_TX_IDS_PER_ITEM], len(ids) > MAX_TX_IDS_PER_ITEM


def _sum_cents(vals: list[int | None]) -> int:
    return sum(v for v in vals if v is not None)


def _scope_note(scope: CaseScope) -> dict[str, Any]:
    return {
        "cutoff": ts_str(scope.cutoff),
        "scope": "in-case transactions (both accounts in the case) at or before the alert time",
        "rate_table": scope.rates.id,
    }


# ---- case_timeline ----------------------------------------------------------------------------


def _floor(ts: datetime, minutes: int) -> datetime:
    m = int((ts - _EPOCH).total_seconds() // 60)  # timestamps are naive, minute resolution
    return _EPOCH + timedelta(minutes=m - m % minutes)


def case_timeline(
    scope: CaseScope,
    account: str | None = None,
    bucket: str = "day",
    window_days: float | None = None,
) -> dict[str, Any]:
    """In-case transactions (of one account, or the whole case) in time buckets, oldest
    first, with bursts (busy buckets) and the longest quiet gaps."""
    if bucket not in BUCKETS:
        raise ValueError(f"bucket must be one of {sorted(BUCKETS)}, got {bucket!r}")
    key = None
    if account is not None:
        key = scope.in_case(account)
        if key is None:
            return dict(NOT_FOUND)
    txs = [t for t in scope.in_window(window_days) if key is None or key in (t.src, t.dst)]
    minutes = BUCKETS[bucket]
    groups: dict[datetime, list[Tx]] = defaultdict(list)
    for t in txs:
        groups[_floor(t.ts, minutes)].append(t)
    if len(groups) > MAX_BUCKETS:
        bigger = [b for b, m in BUCKETS.items() if m > minutes]
        raise TooLarge(
            f"{len(groups)} non-empty buckets (max {MAX_BUCKETS}); use bucket="
            f"{bigger[0]!r} or a smaller window_days"
            if bigger
            else "use a smaller window_days"
        )
    counts = [len(v) for v in groups.values()]
    burst_min = max(3, 3 * statistics.median(counts)) if counts else math.inf
    buckets = []
    for start in sorted(groups):
        g = groups[start]
        ids, more = _ids(g)
        formats: dict[str, int] = defaultdict(int)
        for t in g:
            formats[t.payment_format] += 1
        rec: dict[str, Any] = {
            "start": ts_str(start),
            "n_tx": len(g),
            "total_cad": cad(_sum_cents([t.paid_cents for t in g])),
            "burst": len(g) >= burst_min,
            "n_accounts": len({a for t in g for a in (t.src, t.dst)}),
            "payment_formats": dict(sorted(formats.items())),
            "tx_ids": ids,
            "tx_ids_truncated": more,
        }
        if key is not None:
            rec["n_in"] = sum(1 for t in g if t.dst == key and t.src != key)
            rec["n_out"] = sum(1 for t in g if t.src == key and t.dst != key)
            rec["n_self"] = sum(1 for t in g if t.is_self)
        buckets.append(rec)
    gaps = []
    for a, b in zip(txs, txs[1:], strict=False):
        h = (b.ts - a.ts).total_seconds() / 3600
        if h > 0:
            gaps.append({"from": ts_str(a.ts), "to": ts_str(b.ts), "hours": round(h, 2)})
    gaps.sort(key=lambda g: (-g["hours"], g["from"]))
    ooc = scope.out_of_case_counts()
    n_ooc = ooc.get(key, 0) if key else sum(ooc.values())
    return {
        "found": True,
        "account": key,
        "bucket": bucket,
        "window_days": window_days,
        **_scope_note(scope),
        "n_tx": len(txs),
        "first": ts_str(txs[0].ts) if txs else None,
        "last": ts_str(txs[-1].ts) if txs else None,
        "n_buckets": len(buckets),
        "burst_rule": f"bucket with n_tx >= max(3, 3 x median non-empty bucket) = {burst_min:g}",
        "bursts": [b["start"] for b in buckets if b["burst"]],
        "longest_gaps": gaps[:3],
        "out_of_case_tx": n_ooc,
        "buckets": buckets,
    }


# ---- flow_summary -----------------------------------------------------------------------------


def _shape(n_in: int, n_out: int, in_c: int, out_c: int) -> tuple[str, str]:
    if n_out >= FAN_MIN and n_out >= FAN_RATIO * max(n_in, 1):
        return "fan-out", f"{n_out} receivers >= {FAN_MIN} and >= {FAN_RATIO}x {n_in} senders"
    if n_in >= FAN_MIN and n_in >= FAN_RATIO * max(n_out, 1):
        return "fan-in", f"{n_in} senders >= {FAN_MIN} and >= {FAN_RATIO}x {n_out} receivers"
    if n_in >= 3 and n_out >= 3:
        return "hub", f"{n_in} senders and {n_out} receivers (both >= 3)"
    if n_in and n_out and in_c and PASS_THROUGH[0] <= out_c / in_c <= PASS_THROUGH[1]:
        return "pass-through", f"sent {out_c / in_c:.2f}x what it received (in {PASS_THROUGH})"
    if not n_in and not n_out:
        return "isolated", "no in-case transactions with other accounts"
    return "simple", "none of the fan-in, fan-out, hub or pass-through rules fired"


def flow_summary(
    scope: CaseScope,
    source: str | None = None,
    direction: str = "out",
    depth: int = 2,
    window_days: float | None = None,
    top_k: int = 10,
) -> dict[str, Any]:
    """Time-respecting money paths from (``out``) or into (``in``) ``source`` over in-case
    transactions, up to ``depth`` hops, with the amount carried per hop, cycle closures back to
    the source, and the source's fan-in / fan-out shape."""
    if direction not in ("out", "in"):
        raise ValueError(f"direction must be 'out' or 'in', got {direction!r}")
    if not 1 <= int(depth) <= MAX_DEPTH:
        raise ValueError(f"depth must be 1 to {MAX_DEPTH}, got {depth!r}")
    if not 1 <= int(top_k) <= MAX_ITEMS:
        raise ValueError(f"top_k must be 1 to {MAX_ITEMS}, got {top_k!r}")
    depth, top_k = int(depth), int(top_k)
    if source is None:
        source = scope.alert.get("from_account")
        if not source:
            raise ValueError("source is required (no alert account to default to)")
    key = scope.in_case(source)
    if key is None:
        return dict(NOT_FOUND)
    txs = [t for t in scope.in_window(window_days) if not t.is_self]

    # Shape of the source among in-case counterparties.
    sent = [t for t in txs if t.src == key]
    recv = [t for t in txs if t.dst == key]
    out_c, in_c = _sum_cents([t.paid_cents for t in sent]), _sum_cents([t.paid_cents for t in recv])
    receivers, senders = {t.dst for t in sent}, {t.src for t in recv}
    shape, why = _shape(len(senders), len(receivers), in_c, out_c)

    # adjacency in the walking direction: u -> [(ts, next, tx)]
    adj: dict[str, list[Tx]] = defaultdict(list)
    for t in txs:
        adj[t.src if direction == "out" else t.dst].append(t)

    # state: (accounts, bound_ts, hops); out: next tx ts >= bound; in: next tx ts <= bound
    states: list[tuple[tuple[str, ...], datetime | None, list[dict]]] = [((key,), None, [])]
    paths: list[dict] = []
    cycles: list[dict] = []
    reached: list[int] = []
    seen: set[str] = {key}
    for d in range(1, depth + 1):
        nxt: list[tuple[tuple[str, ...], datetime | None, list[dict]]] = []
        level: set[str] = set()
        for accs, bound, hops in states:
            u = accs[-1]
            groups: dict[str, list[Tx]] = defaultdict(list)
            for t in adj.get(u, []):
                if bound is not None and (t.ts < bound if direction == "out" else t.ts > bound):
                    continue
                v = t.dst if direction == "out" else t.src
                groups[v].append(t)
            extended = False
            for v, g in groups.items():
                g.sort(key=lambda t: (t.ts, t.tx_id))
                ids, more = _ids(g)
                hop = {
                    "from": u if direction == "out" else v,
                    "to": v if direction == "out" else u,
                    "n_tx": len(g),
                    "cad": cad(_sum_cents([t.paid_cents for t in g])),
                    "_cents": _sum_cents([t.paid_cents for t in g]),
                    "first": ts_str(g[0].ts),
                    "last": ts_str(g[-1].ts),
                    "tx_ids": ids,
                    "tx_ids_truncated": more,
                }
                new_hops = hops + [hop]
                if v == key and d >= 2:
                    cycles.append(_path(accs + (v,), new_hops, direction))
                    extended = True
                    continue
                if v in accs:
                    continue
                extended = True
                level.add(v)
                new_bound = g[0].ts if direction == "out" else g[-1].ts
                nxt.append((accs + (v,), new_bound, new_hops))
            if not extended and hops:
                paths.append(_path(accs, hops, direction))
        reached.append(len(level - seen))
        seen |= level
        nxt.sort(key=lambda s: (-min(h["_cents"] for h in s[2]), s[0]))
        states = nxt[:BEAM]
    paths += [_path(a, h, direction) for a, h in ((s[0], s[2]) for s in states)]
    rank = lambda p: (-p["bottleneck_cents"], -p["n_hops"], p["accounts"])  # noqa: E731
    paths.sort(key=rank)
    cycles.sort(key=rank)
    for p in paths + cycles:
        p.pop("bottleneck_cents")
    return {
        "found": True,
        "source": key,
        "direction": direction,
        "depth": depth,
        "window_days": window_days,
        **_scope_note(scope),
        "time_rule": (
            "each hop uses transactions at or after the earliest one of the previous hop"
            if direction == "out"
            else "each earlier hop uses transactions at or before the latest one of the next hop"
        ),
        "shape": shape,
        "shape_rule": why,
        "n_senders": len(senders),
        "n_receivers": len(receivers),
        "received_cad": cad(in_c),
        "sent_cad": cad(out_c),
        "net_cad": cad(in_c - out_c),
        "out_of_case_tx": scope.out_of_case_counts().get(key, 0),
        "accounts_reached_per_hop": reached,
        "n_paths": len(paths),
        "paths_truncated": len(paths) > top_k,
        "paths": paths[:top_k],
        "n_cycles": len(cycles),
        "cycles": cycles[:top_k],
    }


def _path(accs: tuple[str, ...], hops: list[dict], direction: str) -> dict[str, Any]:
    hops = [dict(h) for h in hops]
    if direction == "in":
        hops = hops[::-1]
        accs = accs[::-1]
    cents = [h.pop("_cents") for h in hops]
    for i, h in enumerate(hops):
        h["retained_vs_previous"] = (
            None if i == 0 or not cents[i - 1] else round(cents[i] / cents[i - 1], 3)
        )
    return {
        "accounts": list(accs),
        "n_hops": len(hops),
        "bottleneck_cad": cad(min(cents)),
        "bottleneck_cents": min(cents),
        "retained_end_to_end": round(cents[-1] / cents[0], 3) if cents[0] else None,
        "hops": hops,
    }


# ---- counterparty_risk ------------------------------------------------------------------------


def _percentile(value: int, population: list[int]) -> float:
    if not population:
        return 0.0
    return round(100.0 * sum(1 for v in population if v <= value) / len(population), 1)


def counterparty_risk(scope: CaseScope, account: str, top: int = 20) -> dict[str, Any]:
    """Each in-case counterparty of ``account`` with simple, documented risk flags computed from
    past activity only (no labels, no model): new relationship, high velocity, many new
    counterparties, round amounts, high volume within the case."""
    if not 1 <= int(top) <= MAX_ITEMS:
        raise ValueError(f"top must be 1 to {MAX_ITEMS}, got {top!r}")
    key = scope.in_case(account)
    if key is None:
        return dict(NOT_FOUND)
    rel: dict[str, list[Tx]] = defaultdict(list)
    for t in scope.txs:
        if t.is_self:
            continue
        if t.src == key:
            rel[t.dst].append(t)
        elif t.dst == key:
            rel[t.src].append(t)
    hist = scope.history()
    vols = [h["volume_cad_cents"] for h in hist.values()]
    new_since = scope.cutoff - timedelta(hours=NEW_RELATIONSHIP_HOURS)
    rows = []
    for cp, g in rel.items():
        h = hist.get(cp, {})
        pct = _percentile(h.get("volume_cad_cents", 0), vols)
        n_sent = h.get("n_sent", 0)
        round_share = round(h.get("n_round_sent", 0) / n_sent, 3) if n_sent else 0.0
        first = min(t.ts for t in g)
        flags = []
        if first > new_since:
            flags.append("new_relationship")
        if h.get("max_tx_in_one_hour", 0) >= HIGH_VELOCITY_PER_HOUR:
            flags.append("high_velocity")
        if h.get("n_new_counterparties_24h", 0) >= MANY_NEW_COUNTERPARTIES_24H:
            flags.append("many_new_counterparties")
        if n_sent >= ROUND_MIN_SENT and round_share >= ROUND_SHARE:
            flags.append("round_amounts")
        if pct >= HIGH_VOLUME_CASE_PERCENTILE:
            flags.append("high_volume")
        score = len(flags)
        rows.append(
            {
                "account": cp,
                "n_flags": score,
                "level": "high" if score >= 3 else "medium" if score else "low",
                "flags": flags,
                "relationship": {
                    "n_tx": len(g),
                    "sent_to_cad": cad(_sum_cents([t.paid_cents for t in g if t.dst == cp])),
                    "received_from_cad": cad(_sum_cents([t.paid_cents for t in g if t.src == cp])),
                    "first": ts_str(first),
                    "last": ts_str(max(t.ts for t in g)),
                },
                "activity": {
                    "n_tx": h.get("n_tx", 0),
                    "n_counterparties": h.get("n_counterparties", 0),
                    "max_tx_in_one_hour": h.get("max_tx_in_one_hour", 0),
                    "n_tx_last_24h": h.get("n_tx_last_24h", 0),
                    "n_new_counterparties_24h": h.get("n_new_counterparties_24h", 0),
                    "round_sent_share": round_share,
                    "volume_cad": cad(h.get("volume_cad_cents", 0)),
                    "volume_percentile_in_case": pct,
                },
                "_vol": sum(t.paid_cents or 0 for t in g),
            }
        )
    rows.sort(key=lambda r: (-r["n_flags"], -r["_vol"], r["account"]))
    for r in rows:
        r.pop("_vol")
    return {
        "found": True,
        "account": key,
        **_scope_note(scope),
        "rules": {
            "new_relationship": (
                f"first in-case contact within {NEW_RELATIONSHIP_HOURS}h of the alert"
            ),
            "high_velocity": f">= {HIGH_VELOCITY_PER_HOUR} transactions in one clock hour",
            "many_new_counterparties": (
                f">= {MANY_NEW_COUNTERPARTIES_24H} first contacts in the 24h before the alert"
            ),
            "round_amounts": (
                f">= {ROUND_SHARE:.0%} of >= {ROUND_MIN_SENT} sent amounts are multiples of 100"
            ),
            "high_volume": (
                f"past volume at or above the {HIGH_VOLUME_CASE_PERCENTILE:g}th percentile of "
                "the case's accounts"
            ),
            "n_flags": (
                "number of flags fired; level high >= 3, medium 1-2, low 0 "
                "(a heuristic, not a model score)"
            ),
        },
        "n_counterparties_in_case": len(rows),
        "out_of_case_tx": scope.out_of_case_counts().get(key, 0),
        "truncated": len(rows) > int(top),
        "counterparties": rows[: int(top)],
    }


# ---- normalise_amounts ------------------------------------------------------------------------

TARGETS = {"CAD": "Canadian Dollar"}


def normalise_amounts(scope: CaseScope, tx_ids: list[int], to: str = "CAD") -> dict[str, Any]:
    """In-case transactions' amounts in CAD cents from the pinned rate table."""
    if to not in TARGETS:
        raise ValueError(f"to must be one of {sorted(TARGETS)}, got {to!r}")
    if not tx_ids:
        raise ValueError("tx_ids must list 1 to 50 transaction ids")
    if len(tx_ids) > MAX_ITEMS:
        raise TooLarge(f"{len(tx_ids)} tx_ids (max {MAX_ITEMS}); split into calls of 50")
    out, missing = [], []
    for i in dict.fromkeys(int(x) for x in tx_ids):
        t = scope.tx(i)
        if t is None:
            missing.append(i)  # unknown, after the alert time or outside the case: same answer
            continue
        out.append(
            {
                "tx_id": t.tx_id,
                "from_account": t.src,
                "to_account": t.dst,
                "amount_paid": round_amount(t.amount_paid, t.payment_currency),
                "payment_currency": t.payment_currency,
                "paid_cad_cents": t.paid_cents,
                "paid_cad": cad(t.paid_cents),
                "amount_received": round_amount(t.amount_received, t.receiving_currency),
                "receiving_currency": t.receiving_currency,
                "received_cad_cents": t.received_cents,
                "received_cad": cad(t.received_cents),
                "cad_per_unit_paid": _rate(scope, t.payment_currency),
            }
        )
    return {
        "to": to,
        "rate_table": {
            "id": scope.rates.id,
            "sha256": scope.rates.sha256,
            "status": "illustrative; implied by the synthetic data, never for real reporting",
            "rounding": "CAD cents, ROUND_HALF_UP, decimal arithmetic",
        },
        "transactions": out,
        "returned": len(out),
        "not_found": missing,
        "not_found_note": (
            "ids unknown to this case (no such id, after the alert time, or outside the case); "
            "take ids from case_timeline, flow_summary or list_transactions"
        )
        if missing
        else None,
    }


def _rate(scope: CaseScope, currency: str) -> str | None:
    try:
        return format(scope.rates.cad_per_unit(currency).normalize(), "f")
    except Exception:  # unknown currency: amounts are null too
        return None


# ---- structuring_scan -------------------------------------------------------------------------


def structuring_scan(
    scope: CaseScope,
    account: str,
    direction: str = "in",
    threshold_cad: float = 10000.0,
    margin_pct: float = 10.0,
    window_hours: float = 24.0,
    min_count: int = 2,
    payment_format: str | None = None,
    window_start_minute: int = 0,
) -> dict[str, Any]:
    """Repeated amounts just under a reporting threshold within a time window, and clusters
    that straddle a fixed 24-hour window boundary (FINTRAC 24-hour rule; see
    docs/fintrac-rules.md ``window_straddle``)."""
    if direction not in ("in", "out", "both"):
        raise ValueError(f"direction must be 'in', 'out' or 'both', got {direction!r}")
    if not 0 < threshold_cad <= 1e9:
        raise ValueError("threshold_cad must be positive (CAD dollars, e.g. 10000)")
    if not 0 < margin_pct < 100:
        raise ValueError("margin_pct must be between 0 and 100 (e.g. 10 = within 10% below)")
    if not 0 < window_hours <= 24 * 30:
        raise ValueError("window_hours must be positive and at most 720")
    if int(min_count) < 2:
        raise ValueError("min_count must be at least 2")
    key = scope.in_case(account)
    if key is None:
        return dict(NOT_FOUND)
    thr = int(round(threshold_cad * 100))
    low = int(math.ceil(thr * (1 - margin_pct / 100)))
    start_min = int(window_start_minute) % 1440

    def side_cents(t: Tx) -> int | None:
        return t.received_cents if t.dst == key else t.paid_cents

    cand = []
    for t in scope.txs:
        if t.is_self:
            continue
        if direction == "in" and t.dst != key or direction == "out" and t.src != key:
            continue
        if direction == "both" and key not in (t.src, t.dst):
            continue
        if payment_format and t.payment_format != payment_format:
            continue
        cand.append(t)
    near = [t for t in cand if (c := side_cents(t)) is not None and low <= c < thr]
    win = timedelta(hours=float(window_hours))

    def fixed_window(ts: datetime) -> int:
        m = int((ts - _EPOCH).total_seconds() // 60)
        return (m - start_min) // 1440

    # Clusters: maximal runs where each near-threshold amount is within window_hours of the
    # run's first one (greedy, oldest first).
    clusters, i = [], 0
    while i < len(near):
        j = i
        while j + 1 < len(near) and near[j + 1].ts - near[i].ts <= win:
            j += 1
        run = near[i : j + 1]
        if len(run) >= int(min_count):
            total = _sum_cents([side_cents(t) for t in run])
            windows = sorted({fixed_window(t.ts) for t in run})
            ids, more = _ids(run)
            clusters.append(
                {
                    "n_tx": len(run),
                    "total_cad": cad(total),
                    "reaches_threshold": total >= thr,
                    "first": ts_str(run[0].ts),
                    "last": ts_str(run[-1].ts),
                    "fixed_windows": len(windows),
                    "straddles_fixed_window": len(windows) > 1 and total >= thr,
                    "counterparties": sorted({t.src if t.dst == key else t.dst for t in run}),
                    "tx_ids": ids,
                    "tx_ids_truncated": more,
                }
            )
            i = j + 1
        else:
            i += 1
    return {
        "found": True,
        "account": key,
        "direction": direction,
        **_scope_note(scope),
        "parameters": {
            "threshold_cad": threshold_cad,
            "near_band_cad": [cad(low), cad(thr)],
            "margin_pct": margin_pct,
            "window_hours": window_hours,
            "min_count": int(min_count),
            "payment_format": payment_format,
            "window_start_minute": start_min,
            "self_transfers": "excluded",
        },
        "n_scanned": len(cand),
        "n_near_threshold": len(near),
        "n_clusters": len(clusters),
        "n_straddling": sum(c["straddles_fixed_window"] for c in clusters),
        "clusters_truncated": len(clusters) > MAX_ITEMS,
        "clusters": clusters[:MAX_ITEMS],
        "transactions_truncated": len(near) > MAX_ITEMS,
        "transactions": [t.record() for t in near[:MAX_ITEMS]],
        "note": (
            "a cluster is a lead, not a finding: structuring is a human judgement (STR). "
            "Reporting duties come from reporting_obligations, not from this scan"
        ),
    }
