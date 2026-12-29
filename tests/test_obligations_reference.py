"""A plain-Python reference implementation of the AmlRules checker, for TESTS ONLY.

It re-implements docs/fintrac-rules.md ("JSON interface") and lean/AmlRules/{Basic,Rules,
Deadlines}.lean as directly as possible, so ``test_obligations_differential.py`` can run it and
the compiled Lean checker on the same randomized cases and compare (differential random testing,
the way Cedar checks its Rust engine against its Lean model). It is also the fake checker in
``test_obligations.py``'s interface round trip.

It is never imported by production code (``src/`` imports nothing from ``tests/``; a test below
checks that), so "the rules run in Lean" stays true.

The self-tests at the bottom pin the reference to the guidance on the cases that matter (the
$10,000.00 boundary, the window straddle, the exemption, deadlines over weekends and holidays),
so a disagreement in the differential test points at one side, not at both.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

THRESHOLD = 1_000_000
WINDOW = 1440
SEARCH_LIMIT = 400
DUTY_OF_KIND = {"cash": "LCTR", "virtual_currency": "LVCTR", "eft": "EFTR"}
BASES = ("conductor", "on_behalf_of", "beneficiary")
RULE_REF = {
    "LCTR": "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lctr-doie/lctr-doie-eng",
    "LVCTR": "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lvctr/lvctr-eng",
    "EFTR": "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/eft-dt/eft-dt-eng",
    "IRAN_DIRECTIVE": "https://fintrac-canafe.canada.ca/obligations/directives-eng",
    "window_straddle": "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/24hour/1-eng",
}


def _norm(t: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(t["id"]),
        "ts": int(t["ts_minute"]),
        "cents": int(t["amount_cents"]),
        "kind": t["kind"],
        "conductor": t["conductor"],
        "beneficiary": t["beneficiary"],
        "on_behalf_of": t.get("on_behalf_of"),
        "international": bool(t.get("international", False)),
        "eft_intermediary": bool(t.get("eft_intermediary", False)),
        "fe": bool(t.get("from_financial_entity_or_public_body", False)),
        "exempt": bool(t.get("exempt_beneficiary", False)),
        "country": t.get("directive_country"),
    }


def duty_of(t: dict[str, Any]) -> str | None:
    if t["kind"] == "eft":
        return "EFTR" if t["international"] and not t["eft_intermediary"] else None
    return DUTY_OF_KIND.get(t["kind"])


def counts(t: dict[str, Any]) -> bool:
    fe = t["fe"] if t["kind"] in ("cash", "virtual_currency") else False
    return not fe and (not t["exempt"] or t["cents"] >= THRESHOLD)


def window_of(offset: int, ts: int) -> int:
    return (ts + WINDOW - offset) // WINDOW


def window_lo(offset: int, w: int) -> int:
    return w * WINDOW + offset - WINDOW


def is_working(cfg: dict[str, Any], d: int) -> bool:
    wd = (d + 4) % 7  # 1970-01-01 was a Thursday; Sunday = 0
    weekend = cfg["weekends"] and wd in (0, 6)
    return not weekend and d not in cfg["holidays"]


def add_working(cfg: dict[str, Any], n: int, d: int) -> int:
    for _ in range(n):
        for _step in range(SEARCH_LIMIT):
            d += 1
            if is_working(cfg, d):
                break
        else:
            d += 1
    return d


def deadline_day(cfg: dict[str, Any], duty: str, receipt: int) -> int:
    return receipt + 15 if duty == "LCTR" else add_working(cfg, 5, receipt)


def _iso(day: int) -> str:
    return date.fromordinal(date(1970, 1, 1).toordinal() + day).isoformat()


def reference_check(payload: dict[str, Any]) -> dict[str, Any]:
    c = payload.get("config") or {}
    cfg = {
        "offset": int(c.get("window_start_minute", 0)) % WINDOW,
        "holidays": {int(h) for h in c.get("holidays") or []},
        "weekends": bool(c.get("weekends_non_working", True)),
    }
    txs = [_norm(t) for t in payload["transactions"]]
    off = cfg["offset"]

    # groups: (duty, window, basis, party) -> member txns (input order)
    groups: dict[tuple, list[dict]] = {}
    for t in txs:
        d = duty_of(t)
        if d is None or not counts(t):
            continue
        for b in BASES:
            p = t[b]
            if p is None:
                continue
            groups.setdefault((d, window_of(off, t["ts"]), b, p), []).append(t)

    merged: dict[tuple, dict[str, Any]] = {}
    for (d, w, b, p), g in groups.items():
        total = sum(t["cents"] for t in g)
        if total < THRESHOLD:
            continue
        ids = tuple(t["id"] for t in g)
        key = (d, w, ids)
        if key not in merged:
            receipt = min(t["ts"] for t in g) // WINDOW
            dl = deadline_day(cfg, d, receipt)
            merged[key] = {
                "duty": d,
                "transaction_ids": list(ids),
                "total_cents": total,
                "window": {
                    "index": w,
                    "start_minute": window_lo(off, w),
                    "end_minute": window_lo(off, w) + WINDOW,
                },
                "aggregation": [],
                "single_transaction": len(ids) == 1,
                "receipt_day": receipt,
                "receipt_date": _iso(receipt),
                "deadline_day": dl,
                "deadline_date": _iso(dl),
                "rule_ref": RULE_REF[d],
            }
        merged[key]["aggregation"].append(f"{b}:{p}")
    obligations = []
    for ob in merged.values():
        ob["aggregation"] = sorted(ob["aggregation"])
        first = ob["aggregation"][0]
        ob["id"] = f"{ob['duty']}:{ob['window']['index']}:{first}"
        obligations.append(ob)
    for t in txs:
        if t["country"] == "IR":
            obligations.append(
                {
                    "id": f"IRAN_DIRECTIVE:{t['id']}",
                    "duty": "IRAN_DIRECTIVE",
                    "transaction_ids": [t["id"]],
                    "total_cents": t["cents"],
                    "window": None,
                    "aggregation": [],
                    "single_transaction": True,
                    "receipt_day": t["ts"] // WINDOW,
                    "receipt_date": _iso(t["ts"] // WINDOW),
                    "deadline_day": None,
                    "deadline_date": None,
                    "rule_ref": RULE_REF["IRAN_DIRECTIVE"],
                }
            )

    needs: list[dict[str, Any]] = []
    seen: set[tuple] = set()

    def add(kind: str, g: list[dict], reason: str) -> None:
        ids = tuple(t["id"] for t in g)
        if (kind, ids) in seen:
            return
        seen.add((kind, ids))
        needs.append(
            {
                "kind": kind,
                "transaction_ids": list(ids),
                "total_cents": sum(t["cents"] for t in g),
                "reason": reason,
                "rule_ref": RULE_REF.get(kind, RULE_REF["IRAN_DIRECTIVE"]),
            }
        )

    for t in txs:
        d = duty_of(t)
        if d is None or not counts(t):
            continue
        for b in BASES:
            p = t[b]
            if p is None:
                continue
            g = [
                u
                for u in txs
                if duty_of(u) == d
                and counts(u)
                and u[b] == p
                and t["ts"] <= u["ts"] < t["ts"] + WINDOW
            ]
            wins = {window_of(off, u["ts"]) for u in g}
            if sum(u["cents"] for u in g) >= THRESHOLD and len(wins) > 1:
                add("window_straddle", g, "straddle")
    for t in txs:
        if t["country"] is not None:
            add("directive_high_risk", [t], "directive")
    for t in txs:
        if duty_of(t) is not None and not counts(t):
            add("exemption_relied_on", [t], "exemption")
    return {"amlrules_version": "reference", "obligations": obligations, "needs_human": needs}


def normalise(out: dict[str, Any]) -> dict[str, Any]:
    """What the differential test compares: order-free, wording-free."""
    obs = set()
    for o in out["obligations"]:
        w = o.get("window") or {}
        obs.add(
            (
                o["duty"],
                frozenset(map(str, o["transaction_ids"])),
                int(o["total_cents"]),
                w.get("start_minute"),
                w.get("end_minute"),
                frozenset(o.get("aggregation") or ()),
                bool(o.get("single_transaction")),
                o.get("receipt_day"),
                o.get("deadline_day"),
            )
        )
    needs = {
        (n["kind"], frozenset(map(str, n["transaction_ids"])), n.get("total_cents"))
        for n in out["needs_human"]
    }
    return {"obligations": obs, "needs_human": needs}


def _main() -> None:  # used as a fake checker executable
    print(json.dumps(reference_check(json.load(sys.stdin))))


# ---- self-tests: the reference agrees with the guidance on the cases that matter ----------

DAY = 20_000  # 2024-10-04, a Friday


def _tx(i, ts, cents, kind="cash", conductor="A", beneficiary="B", **kw):
    return {
        "id": str(i),
        "ts_minute": ts,
        "amount_cents": cents,
        "kind": kind,
        "conductor": conductor,
        "beneficiary": beneficiary,
        **kw,
    }


def _run(txs, **cfg):
    return reference_check({"config": cfg, "transactions": txs})


def test_reference_boundary_ten_thousand_or_more():
    base = DAY * WINDOW + 600
    assert len(_run([_tx(1, base, 1_000_000)])["obligations"]) == 1
    assert _run([_tx(1, base, 999_999)])["obligations"] == []
    two = _run([_tx(1, base, 500_000), _tx(2, base + 60, 500_000)])["obligations"]
    assert len(two) == 1 and two[0]["total_cents"] == 1_000_000
    # conductor and beneficiary give the same set: one report, both keys
    assert two[0]["aggregation"] == ["beneficiary:B", "conductor:A"]


def test_reference_window_straddle_is_needs_human_not_a_duty():
    edge = (DAY + 1) * WINDOW  # midnight
    out = _run([_tx(1, edge - 1, 900_000), _tx(2, edge + 1, 900_000)])
    assert out["obligations"] == []
    kinds = {n["kind"] for n in out["needs_human"]}
    assert kinds == {"window_straddle"}
    # the same pair with a 9:00 window start falls in one window: an LCTR, no straddle
    out9 = _run([_tx(1, edge - 1, 900_000), _tx(2, edge + 1, 900_000)], window_start_minute=540)
    assert len(out9["obligations"]) == 1 and out9["needs_human"] == []


def test_reference_kinds_exemptions_and_directive():
    base = DAY * WINDOW
    out = _run(
        [
            _tx(1, base, 600_000, kind="cash"),
            _tx(2, base, 600_000, kind="virtual_currency"),  # never aggregated with cash
            _tx(3, base, 5_000_000, kind="other"),
            _tx(4, base, 2_000_000, kind="eft", international=False),
            _tx(5, base, 900_000, conductor="C", exempt_beneficiary=True),
            _tx(6, base, 900_000, conductor="C"),
            _tx(7, base, 1_500_000, conductor="D", beneficiary="F", exempt_beneficiary=True),
            _tx(8, base, 10, kind="other", conductor="E", directive_country="IR"),
        ]
    )
    duties = sorted((o["duty"], tuple(o["transaction_ids"])) for o in out["obligations"])
    # A->B cash: 1 alone (600k) is under; 6 (C->B) joins it on the beneficiary key: 1.5M
    assert ("LCTR", ("1", "6")) in duties
    assert ("LCTR", ("7",)) in duties  # exempt, but $10,000 or more on its own
    assert ("IRAN_DIRECTIVE", ("8",)) in duties
    assert not any(d == "LVCTR" for d, _ in duties)
    assert not any(d == "EFTR" for d, _ in duties)
    kinds = {(n["kind"], tuple(n["transaction_ids"])) for n in out["needs_human"]}
    assert ("exemption_relied_on", ("5",)) in kinds
    assert ("directive_high_risk", ("8",)) in kinds


def test_reference_deadlines_skip_weekends_and_holidays():
    fri = DAY  # Friday
    assert (fri + 4) % 7 == 5
    cfg = {"offset": 0, "holidays": set(), "weekends": True}
    assert deadline_day(cfg, "LCTR", fri) == fri + 15
    assert deadline_day(cfg, "LVCTR", fri) == fri + 7  # Mon..Fri of the next week
    cfg["holidays"] = {fri + 3}  # Monday off: Tue, Wed, Thu, Fri, then the next Monday
    assert deadline_day(cfg, "LVCTR", fri) == fri + 10


def test_reference_is_not_imported_by_production_code():
    src = Path(__file__).resolve().parents[1] / "src"
    for p in src.rglob("*.py"):
        for line in p.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith(("import ", "from ")):
                assert "test_obligations" not in s and "tests" not in s.split(), (p, s)


if __name__ == "__main__":
    _main()
