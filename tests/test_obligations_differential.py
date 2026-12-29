"""Differential random testing: the compiled Lean AmlRules checker vs the pure-Python reference
(``test_obligations_reference.py``) on the same randomized cases, compared after normalisation
(order-free; ids, totals, windows, aggregation keys, receipt and deadline days, needs_human sets).

Two domains:
- ``mapped``: only what ``rules/mapping.py`` produces from HI-Small (cash / virtual_currency /
  other, conductor = sender, beneficiary = receiver, no flags). This is the production domain.
- ``full``: every input field (EFT with international / intermediary, third parties, financial
  entity and exempt-beneficiary exceptions, directive countries, holidays, window starts).

Cases are small, clustered in time and over few parties, near the $10,000 threshold and near
window boundaries, so aggregation, straddles and deadlines are exercised. Seeds are fixed (no
hypothesis dependency); ``AML_RULES_DIFF_N`` sets the number of cases per domain.

Skips when the Lean binary is not built (``cd lean && lake build amlrules``).
"""

from __future__ import annotations

import json
import os
import random

import pytest
from test_obligations_reference import THRESHOLD, WINDOW, normalise, reference_check

from aml_triage.rules import checker as ck

BIN = ck.default_checker_path()
pytestmark = pytest.mark.skipif(
    not (BIN.is_file() and os.access(BIN, os.X_OK)),
    reason=f"AmlRules checker not built at {BIN} ({ck.BUILD_HINT})",
)
N = int(os.environ.get("AML_RULES_DIFF_N", "150"))
BASE_DAY = 19_236  # 2022-09-01


def _amount(rng: random.Random) -> int:
    r = rng.random()
    if r < 0.15:
        return THRESHOLD + rng.choice([-1, 0, 1])  # the boundary
    if r < 0.6:
        return rng.randint(THRESHOLD // 4, THRESHOLD - 1)  # sub-threshold, aggregates
    if r < 0.85:
        return rng.randint(0, THRESHOLD // 4)
    return rng.randint(THRESHOLD, 3 * THRESHOLD)


def _ts(rng: random.Random, offset: int) -> int:
    day = BASE_DAY + rng.randint(0, 9)
    if rng.random() < 0.35:  # near a window boundary
        edge = day * WINDOW + offset
        return max(WINDOW, edge + rng.randint(-5, 5))
    return day * WINDOW + rng.randint(0, WINDOW - 1)


def random_case(rng: random.Random, domain: str) -> dict:
    full = domain == "full"
    offset = rng.choice([0, 0, 540, 1439, 720]) if full else 0
    parties = [f"p{i}" for i in range(rng.randint(2, 6))]
    kinds = ["cash", "virtual_currency", "eft", "other"] if full else ["cash", "virtual_currency"]
    kinds_w = [4, 3, 3, 1] if full else [3, 2]
    txs = []
    for i in range(rng.randint(0, 25)):
        t = {
            "id": f"t{i}",
            "ts_minute": _ts(rng, offset),
            "amount_cents": _amount(rng),
            "kind": rng.choices(kinds, kinds_w)[0] if rng.random() > 0.1 else "other",
            "conductor": rng.choice(parties),
            "beneficiary": rng.choice(parties),
            "on_behalf_of": None,
        }
        if full:
            t["on_behalf_of"] = rng.choice([None, None, rng.choice(parties)])
            t["international"] = rng.random() < 0.6
            t["eft_intermediary"] = rng.random() < 0.15
            t["from_financial_entity_or_public_body"] = rng.random() < 0.1
            t["exempt_beneficiary"] = rng.random() < 0.15
            t["directive_country"] = rng.choice([None] * 12 + ["IR", "KP", "RU"])
        else:
            t.update(
                international=False,
                eft_intermediary=False,
                from_financial_entity_or_public_body=False,
                exempt_beneficiary=False,
                directive_country=None,
            )
        txs.append(t)
    holidays = (
        sorted({BASE_DAY + rng.randint(0, 25) for _ in range(rng.randint(0, 4))}) if full else []
    )
    cfg = {
        "window_start_minute": offset + (1440 * rng.randint(0, 1) if full else 0),
        "holidays": holidays,
        "weekends_non_working": True if not full else rng.random() < 0.9,
    }
    return {"config": cfg, "transactions": txs}


def _diff(payload: dict) -> str | None:
    lean = ck.run_checker(payload, BIN).output  # also certificate-checks the Lean output
    ref = reference_check(payload)
    a, b = normalise(lean), normalise(ref)
    if a == b:
        return None
    lines = [json.dumps(payload)]
    for part in ("obligations", "needs_human"):
        only_lean, only_ref = a[part] - b[part], b[part] - a[part]
        if only_lean:
            lines.append(f"{part} only in Lean: {sorted(map(str, only_lean))}")
        if only_ref:
            lines.append(f"{part} only in reference: {sorted(map(str, only_ref))}")
    return "\n".join(lines)


@pytest.mark.parametrize("domain", ["mapped", "full"])
def test_lean_checker_matches_reference(domain):
    rng = random.Random(f"amlrules-diff-{domain}")
    failures = []
    for _ in range(N):
        d = _diff(random_case(rng, domain))
        if d:
            failures.append(d)
    assert not failures, f"{len(failures)}/{N} cases differ; first:\n{failures[0]}"


def test_permutation_does_not_change_the_lean_answer():
    """Theorem 6 (order independence) from the outside: shuffling the input changes nothing
    after normalisation."""
    rng = random.Random("amlrules-perm")
    for _ in range(min(N, 60)):
        p = random_case(rng, "full")
        shuffled = {**p, "transactions": rng.sample(p["transactions"], len(p["transactions"]))}
        a = normalise(ck.run_checker(p, BIN).output)
        b = normalise(ck.run_checker(shuffled, BIN).output)
        assert a == b


def test_boundary_and_straddle_on_lean():
    base = (BASE_DAY + 1) * WINDOW

    def one(*txs, offset=0):
        rows = [
            {
                "id": str(i),
                "ts_minute": ts,
                "amount_cents": c,
                "kind": "cash",
                "conductor": "A",
                "beneficiary": "B",
            }
            for i, (ts, c) in enumerate(txs)
        ]
        return ck.run_checker(
            {"config": {"window_start_minute": offset}, "transactions": rows}, BIN
        ).output

    assert len(one((base + 60, THRESHOLD))["obligations"]) == 1
    assert one((base + 60, THRESHOLD - 1))["obligations"] == []
    out = one((base - 1, 900_000), (base + 1, 900_000))
    assert out["obligations"] == []
    assert {n["kind"] for n in out["needs_human"]} == {"window_straddle"}
    assert len(one((base - 1, 900_000), (base + 1, 900_000), offset=540)["obligations"]) == 1
