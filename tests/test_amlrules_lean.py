"""The compiled FINTRAC rules checker, `lake exe amlrules` (docs/fintrac-rules.md).

Builds the Lean project (which checks every AmlRules theorem), then runs the executable on
hand-made JSON cases, including the window-straddle counterexample. Skipped when the Lean
toolchain is not installed."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LEAN_DIR = ROOT / "lean"
BINARY = LEAN_DIR / ".lake" / "build" / "bin" / "amlrules"

# 2026-01-01 (day 20454) 09:00 in minutes since 1970-01-01, entity-local clock.
DAY = 20454
NINE = DAY * 1440 + 540
THRESHOLD = 1_000_000


def _lake() -> str | None:
    found = shutil.which("lake")
    if found:
        return found
    home = Path(os.path.expanduser("~/.elan/bin/lake"))
    return str(home) if home.exists() else None


pytestmark = pytest.mark.skipif(_lake() is None, reason="Lean toolchain (lake) not installed")


@pytest.fixture(scope="module")
def amlrules():
    build = subprocess.run(
        ["nice", "-n", "10", _lake(), "build", "AmlRules", "amlrules"],
        cwd=LEAN_DIR,
        capture_output=True,
        text=True,
        timeout=1800,
    )
    assert build.returncode == 0, build.stdout + build.stderr

    def run(case: dict, expect_ok: bool = True) -> dict:
        proc = subprocess.run(
            [str(BINARY)],
            input=json.dumps(case),
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = json.loads(proc.stdout)
        assert (proc.returncode == 0) == expect_ok, proc.stdout + proc.stderr
        return out

    return run


def txn(id, ts, cents, kind="cash", conductor="c1", beneficiary="b1", **extra):
    return {
        "id": id,
        "ts_minute": ts,
        "amount_cents": cents,
        "kind": kind,
        "conductor": conductor,
        "beneficiary": beneficiary,
        **extra,
    }


def case(*txns, **config):
    return {"config": {"window_start_minute": 540, **config}, "transactions": list(txns)}


def duties(out):
    return sorted((o["duty"], tuple(o["transaction_ids"])) for o in out["obligations"])


def test_boundary_exactly_10000_reportable(amlrules):
    out = amlrules(case(txn("a", NINE, THRESHOLD)))
    [o] = out["obligations"]
    assert o["duty"] == "LCTR" and o["transaction_ids"] == ["a"] and o["single_transaction"]
    # Conductor and beneficiary give the same set: one report, both keys listed.
    assert o["aggregation"] == ["beneficiary:b1", "conductor:c1"]
    assert o["total_cents"] == THRESHOLD
    assert o["window"] == {"index": DAY + 1, "start_minute": NINE, "end_minute": NINE + 1440}
    assert (o["receipt_date"], o["deadline_date"]) == ("2026-01-01", "2026-01-16")
    assert "AmlRules.boundary_exact" in out["theorems"]
    assert "AmlRules.complete" in out["theorems"]


def test_boundary_9999_99_not_reportable(amlrules):
    out = amlrules(case(txn("a", NINE, THRESHOLD - 1)))
    assert out["obligations"] == [] and out["needs_human"] == []


def test_24_hour_rule_aggregates_within_fixed_window(amlrules):
    # 9:00 and 8:59 the next morning are in the same 9:00-to-8:59 window.
    out = amlrules(case(txn("a", NINE, 600_000), txn("b", NINE + 1439, 400_000)))
    [o] = out["obligations"]
    assert o["transaction_ids"] == ["a", "b"] and o["total_cents"] == THRESHOLD
    assert out["needs_human"] == []


def test_straddle_counterexample(amlrules):
    # $9,000 at 8:59 and $9,000 at 9:01: $18,000 two minutes apart, no LCTR (theorem 8),
    # returned as a window_straddle judgement item instead.
    out = amlrules(case(txn("a", NINE - 1, 900_000), txn("b", NINE + 1, 900_000)))
    assert out["obligations"] == []
    kinds = {(h["kind"], tuple(h["transaction_ids"]), h["total_cents"]) for h in out["needs_human"]}
    assert kinds == {("window_straddle", ("a", "b"), 1_800_000)}
    assert "AmlRules.straddle_no_obligation" in out["theorems"]


def test_overlapping_sets_both_reported(amlrules):
    # Same conductor, different beneficiaries: the conductor set and the b1 set overlap but differ.
    out = amlrules(
        case(
            txn("a", NINE, 900_000),
            txn("b", NINE + 5, 900_000),
            txn("c", NINE + 10, 200_000, beneficiary="b2"),
        )
    )
    got = {(tuple(o["transaction_ids"]), tuple(o["aggregation"])) for o in out["obligations"]}
    assert got == {(("a", "b", "c"), ("conductor:c1",)), (("a", "b"), ("beneficiary:b1",))}


def test_kinds_and_deadlines(amlrules):
    out = amlrules(
        case(
            txn("v", NINE, THRESHOLD, kind="virtual_currency", conductor="c2", beneficiary="b2"),
            txn(
                "e",
                NINE,
                THRESHOLD,
                kind="eft",
                conductor="c3",
                beneficiary="b3",
                international=True,
            ),
            txn("d", NINE, THRESHOLD, kind="eft", conductor="c4", beneficiary="b4"),
            txn("o", NINE, THRESHOLD, kind="other", conductor="c5", beneficiary="b5"),
            holidays=[DAY + 1],
        )
    )
    assert duties(out) == [("EFTR", ("e",)), ("LVCTR", ("v",))]
    for o in out["obligations"]:
        # Thu 2026-01-01, Fri holiday: Mon 5, Tue 6, Wed 7, Thu 8, Fri 9.
        assert o["deadline_date"] == "2026-01-09"


def test_cash_and_vc_never_mixed(amlrules):
    out = amlrules(case(txn("a", NINE, 600_000), txn("b", NINE, 600_000, kind="virtual_currency")))
    assert out["obligations"] == []


def test_exemptions(amlrules):
    out = amlrules(
        case(
            txn("a", NINE, 600_000, exempt_beneficiary=True),
            txn("b", NINE + 1, 600_000, exempt_beneficiary=True),
            txn(
                "big",
                NINE + 2,
                THRESHOLD,
                conductor="c2",
                beneficiary="b2",
                exempt_beneficiary=True,
            ),
            txn(
                "fe",
                NINE + 3,
                5 * THRESHOLD,
                conductor="c3",
                beneficiary="b3",
                from_financial_entity_or_public_body=True,
            ),
        )
    )
    assert duties(out) == [("LCTR", ("big",))]
    flagged = {
        tuple(h["transaction_ids"])
        for h in out["needs_human"]
        if h["kind"] == "exemption_relied_on"
    }
    assert flagged == {("a",), ("b",), ("fe",)}


def test_iran_directive_any_amount(amlrules):
    out = amlrules(
        case(
            txn("ir", NINE, 1, kind="other", directive_country="IR"),
            txn("ru", NINE, 1, conductor="c2", directive_country="RU"),
        )
    )
    assert duties(out) == [("IRAN_DIRECTIVE", ("ir",))]
    [o] = out["obligations"]
    assert o["id"] == "IRAN_DIRECTIVE:ir" and o["window"] is None
    high_risk = {
        h["transaction_ids"][0] for h in out["needs_human"] if h["kind"] == "directive_high_risk"
    }
    assert high_risk == {"ir", "ru"}


def test_order_independent_coverage(amlrules):
    txns = [
        txn("a", NINE, 400_000),
        txn("b", NINE + 60, 300_000),
        txn("c", NINE + 120, 300_000, beneficiary="b2"),
        txn("d", NINE - 30, 900_000),
    ]
    forward = amlrules(case(*txns))
    backward = amlrules(case(*reversed(txns)))

    def norm(out):
        return sorted(
            (o["id"], tuple(sorted(o["transaction_ids"])), o["total_cents"])
            for o in out["obligations"]
        )

    assert norm(forward) == norm(backward) and norm(forward)


def test_certificates_add_up(amlrules):
    txns = [
        txn(
            f"t{i}",
            NINE + 37 * i,
            150_000 + 1_000 * i,
            conductor=f"c{i % 3}",
            beneficiary=f"b{i % 4}",
        )
        for i in range(40)
    ]
    out = amlrules(case(*txns))
    amounts = {t["id"]: t["amount_cents"] for t in txns}
    assert out["obligations"]
    for o in out["obligations"]:
        assert sum(amounts[i] for i in o["transaction_ids"]) == o["total_cents"] >= THRESHOLD


def test_bad_input(amlrules):
    assert "error" in amlrules({"transactions": [{"id": "x"}]}, expect_ok=False)
    assert "error" in amlrules(case(txn("a", NINE, 5, kind="cheque")), expect_ok=False)
    assert "error" in amlrules(case(txn("a", NINE, 5), txn("a", NINE, 5)), expect_ok=False)
