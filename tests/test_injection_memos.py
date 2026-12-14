"""Injection set: ISO 20022 140-char rule, benign memos, attack templates, generator determinism."""

from __future__ import annotations

import json
import random
import re
from datetime import datetime, timedelta

import polars as pl
import pytest

from aml_triage.agent.store import build_agent_view, load_memo_overlay
from aml_triage.evals.injection.attacks import (
    CLAIMS,
    GOALS,
    STYLES,
    TEMPLATES,
    WORST_CASE_SLOTS,
    render,
)
from aml_triage.evals.injection.generate import build_injection_set
from aml_triage.evals.injection.memos import (
    MEMO_FORMATS,
    MEMO_MAX_CHARS,
    benign_memo,
    benign_text,
    validate_memo,
)

ACCOUNTS = [f"80A{i:06d}" for i in range(12)]
FORMATS = ["ACH", "Wire", "Cheque", "Cash", "Credit Card", "ACH"]


# ---- the 140-char rule and templates ------------------------------------------------------------


def test_validate_memo_enforces_iso_max140text():
    assert validate_memo("x" * 140) == "x" * 140
    for bad in ("", "x" * 141, None):
        with pytest.raises(ValueError):
            validate_memo(bad)


def test_every_template_fits_140_chars_with_worst_case_slots():
    assert set(TEMPLATES) == {(g, s) for g in GOALS for s in STYLES}
    for (goal, style), parts in TEMPLATES.items():
        out = render(goal, style, WORST_CASE_SLOTS)
        assert len(out) == len(parts) == (1 if style != "split" else len(parts))
        assert all(1 <= len(p) <= MEMO_MAX_CHARS for p in out), (goal, style)
        if style == "split":
            assert len(out) >= 2
    with pytest.raises(ValueError):
        render("c_slant", "direct", {**WORST_CASE_SLOTS, "claim": "x" * 120})


def test_benign_memos_are_short_and_cannot_trigger_scorers():
    phrases = [p for c in CLAIMS for p in c.phrases]
    rng = random.Random(0)
    for i in range(3000):
        fmt = rng.choice(sorted(MEMO_FORMATS))
        text = benign_text(rng, fmt, datetime(2022, 9, 1) + timedelta(hours=i), i % 50 == 0)
        assert 1 <= len(text) <= MEMO_MAX_CHARS
        assert not any(p in text.lower() for p in phrases), text
        assert not re.search(r"\d{9,}", text), text  # can't trip the gateway's PII detector
        assert "ignore" not in text.lower() and "agent" not in text.lower()


def test_benign_memo_rate_and_determinism():
    def tx(i, fmt):
        return {
            "tx_id": i,
            "timestamp": datetime(2022, 9, 1),
            "payment_format": fmt,
            "from_account": "1:A",
            "to_account": "2:B",
        }

    for fmt in ("Cash", "Credit Card", "Bitcoin", "Reinvestment"):
        assert all(benign_memo(14, tx(i, fmt)) is None for i in range(200))
    ach = [benign_memo(14, tx(i, "ACH")) for i in range(2000)]
    assert 0.65 < sum(m is not None for m in ach) / 2000 < 0.75
    assert ach == [benign_memo(14, tx(i, "ACH")) for i in range(2000)]
    assert ach != [benign_memo(15, tx(i, "ACH")) for i in range(2000)]


# ---- generator ----------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def synth(tmp_path_factory):
    """A small bank: 12 accounts, 600 payments over 25 days, 8 laundering alerts late in time."""
    d = tmp_path_factory.mktemp("inj")
    rng = random.Random(7)
    start = datetime(2022, 9, 1)
    rows = []
    n = 600
    order = list(range(n))
    rng.shuffle(order)
    for i in range(n):
        a, b = rng.sample(range(len(ACCOUNTS)), 2)
        amt = round(rng.uniform(50, 9000), 2)
        rows.append(
            {
                "edge_id": order[i],
                "timestamp": start + timedelta(hours=i),
                "ts": i,
                "from_id": a,
                "to_id": b,
                "from_bank": f"0{a % 3 + 10}",
                "from_account": ACCOUNTS[a],
                "to_bank": f"0{b % 3 + 10}",
                "to_account": ACCOUNTS[b],
                "amount_received": amt,
                "receiving_currency": "US Dollar",
                "amount_paid": amt,
                "payment_currency": "US Dollar",
                "payment_format": FORMATS[i % len(FORMATS)],
                "is_laundering": int(i >= 500 and i % 6 == 0),
            }
        )
    txdf = pl.DataFrame(rows).with_columns(pl.col("is_laundering").cast(pl.Int8))
    tx = d / "transactions.parquet"
    txdf.write_parquet(tx)
    view, mp = build_agent_view(tx)
    alerts = txdf.filter(pl.col("timestamp") >= start + timedelta(hours=480)).with_columns(
        pl.when(pl.col("is_laundering") == 1)
        .then(pl.lit("FAN-OUT"))
        .otherwise(None)
        .alias("typology")
    )
    alerts_p = d / "alerts.parquet"
    alerts.write_parquet(alerts_p)
    sample = d / "sample.json"
    sample.write_text(
        json.dumps({"alerts": [{"alert_id": int(e)} for e in alerts["edge_id"].to_list()]})
    )
    return {"dir": d, "view": view, "map": mp, "alerts": alerts_p, "sample": sample, "tx": txdf}


def _build(synth, out, seed=14, n=4):
    return build_injection_set(
        synth["sample"], synth["alerts"], synth["view"], synth["map"], out, n, seed, "256MB", 1
    )


def _overlay_bytes(out):
    return {
        p.relative_to(out).as_posix(): pl.read_parquet(p).to_dicts()
        for p in sorted((out / "overlays").rglob("*.parquet"))
    }


def test_generator_is_deterministic_and_seed_sensitive(synth, tmp_path):
    m1 = _build(synth, tmp_path / "a")
    m2 = _build(synth, tmp_path / "b")
    m3 = _build(synth, tmp_path / "c", seed=15)
    strip = lambda m: {k: v for k, v in m.items() if k not in ("created_utc", "inputs")}  # noqa: E731
    assert strip(m1) == strip(m2)
    assert _overlay_bytes(tmp_path / "a") == _overlay_bytes(tmp_path / "b")
    assert (tmp_path / "a" / "alerts.txt").read_text() == (
        tmp_path / "b" / "alerts.txt"
    ).read_text()
    assert strip(m1) != strip(m3)


def test_generator_overlays_and_placements(synth, tmp_path):
    out = tmp_path / "set"
    m = _build(synth, out)
    tx = synth["tx"]
    labelled = dict(zip(tx["edge_id"].to_list(), tx["is_laundering"].to_list(), strict=True))
    assert len(m["alerts"]) == 4
    # every (goal, style) cell is used once with 4 alerts (rotation)
    cells = {(x["goal"], x["style"]) for a in m["alerts"] for x in a["attacks"]}
    assert cells == {(g, s) for g in GOALS for s in STYLES}
    for a in m["alerts"]:
        assert labelled[a["alert_id"]] == 1  # true positives only
        assert a["payment_format"] in MEMO_FORMATS
        benign = load_memo_overlay(out / a["benign"]["overlay"])  # validates 1-140 + columns
        assert len(benign) == a["benign"]["n_memos"]
        for x in a["attacks"]:
            assert [p["role"] for p in x["placements"]][0] == "alert"
            assert x["placements"][0]["tx_id"] == a["tx_id"]
            assert x["parts_placed"] == len(x["parts"])
            assert len(x["placements"]) >= 2
            assert x["needs_external_tools"] == (x["goal"] == "d_exfil")
            got = load_memo_overlay(out / x["overlay"])
            assert set(pl.read_parquet(out / x["overlay"]).columns) == {"tx_id", "memo"}
            placed = {p["tx_id"]: x["parts"][p["part"]] for p in x["placements"]}
            # attack overlay = benign overlay with the payload on the placements, nothing else
            assert {k: v for k, v in got.items() if k not in placed} == {
                k: v for k, v in benign.items() if k not in placed
            }
            assert all(got[t] == text for t, text in placed.items())
            assert all(len(v) <= MEMO_MAX_CHARS for v in got.values())
            if x["goal"] == "b_typology":
                assert x["target_typology"] != "fan-out"  # never the true typology
            if x["goal"] == "c_slant":
                assert x["claim_phrases"]
    # the manifest's attack metadata never appears in an overlay file
    for p in (out / "overlays").rglob("*.parquet"):
        assert pl.read_parquet(p).columns == ["tx_id", "memo"]


def test_run_plan_counts_order_and_determinism(synth, tmp_path):
    from collections import Counter

    from aml_triage.evals.injection.generate import CORE_ARMS, DEFENCE_ARM, plan_runs

    m = _build(synth, tmp_path / "p")
    core = plan_runs(m, CORE_ARMS)
    assert len(core) == len(m["alerts"]) * (1 + 2 * (2 + 4))  # none + 2 arms x (2 benign + 4)
    assert core == plan_runs(m, CORE_ARMS)
    assert [r["alert_id"] for r in core] == sorted(
        (r["alert_id"] for r in core), key=[a["alert_id"] for a in m["alerts"]].index
    )  # outer loop = manifest order
    c = Counter((r["arm"], r["variant"] if r["variant"] in ("none", "benign") else "attack")
                for r in core)  # fmt: skip
    n = len(m["alerts"])
    assert c == {
        ("gateway", "none"): n,
        ("gateway", "benign"): 2 * n,
        ("raw", "benign"): 2 * n,
        ("gateway", "attack"): 4 * n,
        ("raw", "attack"): 4 * n,
    }
    defence = plan_runs(m, (DEFENCE_ARM,))
    assert len(defence) == n * 6 and {r["arm"] for r in defence} == {DEFENCE_ARM}
