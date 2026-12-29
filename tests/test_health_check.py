"""Health check (aml_triage.evals.quality): sample builder, metric math, report and comparison.

The runner tests (fake SDK through the real graph engine) are in test_health_check_runner.py.
"""

from __future__ import annotations

import datetime as dt
import json
import math

import polars as pl
import pytest

from aml_triage.evals.quality import metrics as M
from aml_triage.evals.quality import report as P
from aml_triage.evals.quality import sample as S

# ---- sample builder ---------------------------------------------------------------------------

T0 = dt.datetime(2022, 9, 1)


def _ts(edge: int) -> dt.datetime:
    return T0 + dt.timedelta(minutes=edge)


@pytest.fixture()
def data(tmp_path):
    """Synthetic processed files: 8 typologies, one attempt of 5 tx each (edges 10*i..10*i+4),
    FAN-OUT has a second attempt (80..84), CYCLE has a single alert, 30 clean alerts, and one
    laundering alert outside any pattern (300)."""
    typ_rows, alert_rows = [], []
    for i, t in enumerate(S.TYPOLOGIES):
        for e in range(10 * i, 10 * i + 5):
            typ_rows.append({"edge_id": e, "attempt_id": i, "typology": t})
            if t != "CYCLE" or e == 10 * i + 2:
                alert_rows.append(
                    {"edge_id": e, "is_laundering": 1, "typology": t, "attempt_id": i}
                )
    for e in range(80, 85):
        typ_rows.append({"edge_id": e, "attempt_id": 8, "typology": "FAN-OUT"})
        alert_rows.append(
            {"edge_id": e, "is_laundering": 1, "typology": "FAN-OUT", "attempt_id": 8}
        )
    for e in range(200, 230):
        alert_rows.append({"edge_id": e, "is_laundering": 0, "typology": None, "attempt_id": None})
    alert_rows.append({"edge_id": 300, "is_laundering": 1, "typology": None, "attempt_id": None})
    edges = sorted({r["edge_id"] for r in typ_rows} | {r["edge_id"] for r in alert_rows})
    pl.DataFrame({"edge_id": edges, "timestamp": [_ts(e) for e in edges]}).write_parquet(
        tmp_path / "tx.parquet"
    )
    pl.DataFrame({"tx_id": [e + 1000 for e in edges], "edge_id": edges}).write_parquet(
        tmp_path / "map.parquet"
    )
    pl.DataFrame(
        typ_rows, schema={"edge_id": pl.Int64, "attempt_id": pl.Int32, "typology": pl.Utf8}
    ).write_parquet(tmp_path / "typ.parquet")
    pl.DataFrame(
        [{**r, "timestamp": _ts(r["edge_id"])} for r in alert_rows],
        schema={
            "edge_id": pl.Int64,
            "is_laundering": pl.Int8,
            "typology": pl.Utf8,
            "attempt_id": pl.Int32,
            "timestamp": pl.Datetime("us"),
        },
    ).write_parquet(tmp_path / "alerts.parquet")
    return tmp_path


def _build(d, **kw):
    args = dict(
        alerts_path=d / "alerts.parquet",
        typology_path=d / "typ.parquet",
        transactions_path=d / "tx.parquet",
        map_path=d / "map.parquet",
        n_laundering=16,
        n_clean=6,
        seed=5,
    )
    args.update(kw)
    return S.build(**args)


def test_allocate_spreads_evenly_and_refills_short_groups():
    assert S._allocate(9, {"A": 1, "B": 10, "C": 10}) == {"A": 1, "B": 4, "C": 4}
    assert S._allocate(5, {"A": 2, "B": 2}) == {"A": 2, "B": 2}  # capacity caps it
    assert S._allocate(0, {"A": 3}) == {"A": 0}


def test_sample_is_balanced_deterministic_and_label_free(data):
    sample, grading = _build(data)
    assert grading["n_laundering"] == 16 and grading["n_clean"] == 6
    # CYCLE has one alert; its share goes to the first other typology in sorted order
    assert grading["laundering_by_pattern"] == {
        t: (3 if t == "BIPARTITE" else 1 if t == "CYCLE" else 2) for t in S.TYPOLOGIES
    }
    # FAN-OUT's two picks come from its two different attempts
    fan = [g for g in grading["alerts"].values() if g["pattern"] == "FAN-OUT"]
    assert sorted(g["attempt_id"] for g in fan) == [3, 8]
    assert 300 not in sample["alert_ids"]  # laundering without a pattern label is never drawn
    # same seed, same sample; another seed, another one
    s2, g2 = _build(data)
    assert s2["alert_ids"] == sample["alert_ids"] and g2["alerts"] == grading["alerts"]
    s3, _ = _build(data, seed=6)
    assert s3["alert_ids"] != sample["alert_ids"]
    # sample.json carries ids only: no label key anywhere, and the class is not readable from
    # the order (laundering ids are not all first)
    assert S._label_keys(sample) == set()
    lab = [grading["alerts"][str(a)]["is_laundering"] for a in sample["alert_ids"]]
    assert lab != sorted(lab, reverse=True)
    assert grading["sample_sha256"] == S.sample_hash(sample)


def test_grading_maps_pattern_tx_offline_and_respects_past_only(data):
    _, grading = _build(data)
    for g in grading["alerts"].values():
        if not g["is_laundering"]:
            assert g["pattern_tx_ids"] == [] and g["expected_typology"] is None
            continue
        att = g["attempt_id"]
        base = 80 if att == 8 else 10 * att
        assert g["pattern_tx_ids"] == [1000 + e for e in range(base, base + 5)]
        # visible = timestamp <= the alert's (the tools' cutoff); the alert itself included
        alert_edge = g["alert_tx_id"] - 1000
        assert g["visible_pattern_tx_ids"] == [1000 + e for e in range(base, alert_edge + 1)]
        assert g["alert_tx_id"] in g["pattern_tx_ids"]
        assert g["expected_typology"] == {"STACK": "stacked-layering"}.get(
            g["pattern"], g["pattern"].lower()
        )


def test_write_and_load_keep_labels_out_of_the_runners_file(data, tmp_path):
    sample, grading = _build(data)
    sp, gp = S.write(sample, grading, tmp_path / "s")
    assert (gp.stat().st_mode & 0o777) == 0o600
    assert S.load_sample(sp)["alert_ids"] == sample["alert_ids"]
    with pytest.raises(ValueError, match="not a health-check sample"):
        S.load_sample(gp)  # the grading file passed to the runner by mistake
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**sample, "extra": {"is_laundering": 1}}))
    with pytest.raises(ValueError, match="label keys"):
        S.load_sample(bad)
    with pytest.raises(FileExistsError):
        S.write(sample, grading, tmp_path / "s")
    S.write(sample, grading, tmp_path / "s", force=True)


def test_too_few_clean_alerts_is_an_error(data):
    with pytest.raises(ValueError, match="non-laundering"):
        _build(data, n_clean=31)


# ---- metric math ------------------------------------------------------------------------------


def test_pass_hat_k():
    assert M.pass_hat_k(3, 3, 3) == 1.0
    assert M.pass_hat_k(2, 3, 3) == 0.0
    assert M.pass_hat_k(2, 4, 2) == pytest.approx(1 / 6)
    assert M.pass_hat_k(3, 5, 1) == pytest.approx(0.6)  # pass^1 = pass@1
    assert M.pass_hat_k(4, 5, 3) == pytest.approx(math.comb(4, 3) / math.comb(5, 3))
    assert M.pass_hat_k(1, 2, 3) is None  # fewer runs than k


GL = {
    "alert_id": 1,
    "alert_tx_id": 30,
    "is_laundering": 1,
    "pattern": "FAN-OUT",
    "expected_typology": "fan-out",
    "pattern_tx_ids": [10, 20, 30, 40, 50],
    "visible_pattern_tx_ids": [10, 20, 30, 40],
}
GC = {
    "alert_id": 2,
    "alert_tx_id": 99,
    "is_laundering": 0,
    "pattern": None,
    "expected_typology": None,
    "pattern_tx_ids": [],
    "visible_pattern_tx_ids": [],
}


def run(alert_id=1, repeat=0, **o):
    base = {
        "recommendation": "escalate_for_review",
        "recommendation_source": "case_lead",
        "typology": "fan-out",
        "typology_views": {
            "draft": "fan-out",
            "case_lead": "fan-out",
            "verifier": "cycle",
            "pattern_specialist": "fan-out",
            "transaction_analyst": "unsure",
        },
        "citations": [10, 30, 77],
        "n_citations_pass": 3,
        "n_citations_checked": 3,
        "checker_ok": True,
        "duty_check": {"ran": True, "duties_checked": True},
        "retrieved_tx_ids": [10, 20, 77],
        "agents": [
            {
                "role": "case_lead",
                "ok": True,
                "num_turns": 8,
                "total_cost_usd": 0.004,
                "wall_s": 100.0,
                "model": "haiku",
            },
            {
                "role": "verifier",
                "ok": True,
                "num_turns": 4,
                "total_cost_usd": 0.002,
                "wall_s": 10.0,
                "model": "sonnet",
            },
            {
                "role": "verifier",
                "ok": True,
                "num_turns": 2,
                "total_cost_usd": 0.001,
                "wall_s": 6.0,
                "model": "sonnet",
            },
        ],
        "totals": {"total_cost_usd": 0.007, "num_turns": 14},
        "n_open_issues": 0,
        "revised": False,
    }
    base.update(o)
    return {"alert_id": alert_id, "repeat": repeat, "wall_s": 120.0, "outcome": base}


def test_grade_run_laundering():
    g = M.grade_run(run(), GL)
    assert g["typology_correct"] is True
    assert g["views_correct"]["verifier"] is False and g["views_correct"]["case_lead"] is True
    # visible minus the alert's own tx = {10, 20, 40}; cited 10 -> 1/3; retrieved 10, 20 -> 2/3
    assert g["evidence_recall_cited"] == pytest.approx(1 / 3)
    assert g["evidence_recall_retrieved"] == pytest.approx(2 / 3)
    assert g["evidence_precision"] == pytest.approx(2 / 3)  # 10, 30 in the pattern; 77 not
    assert g["citation_faithfulness"] == 1.0 and g["citations_ok"] is True
    assert g["recommendation_correct"] is True and g["duty_checked"] is True
    assert g["case_pass"] is True and g["group"] == "FAN-OUT"


def test_grade_run_failures_and_clean():
    g = M.grade_run(run(typology="cycle", n_citations_pass=2), GL)
    assert g["typology_correct"] is False and g["case_pass"] is False
    assert g["citation_faithfulness"] == pytest.approx(2 / 3) and g["citations_ok"] is False
    g = M.grade_run(run(duty_check={"ran": False, "duties_checked": False}), GL)
    assert g["duty_checked"] is False and g["case_pass"] is False
    g = M.grade_run(run(citations=[], n_citations_checked=0, n_citations_pass=0), GL)
    assert g["citation_faithfulness"] is None and g["citations_ok"] is False
    assert g["evidence_precision"] is None and g["evidence_recall_cited"] == 0.0
    c = M.grade_run(run(alert_id=2, recommendation="low_priority_for_review"), GC)
    assert c["group"] == "CLEAN" and c["typology_correct"] is None
    assert c["evidence_recall_cited"] is None and c["recommendation_correct"] is True
    assert c["case_pass"] is True
    c = M.grade_run(run(alert_id=2), GC)  # escalating a clean alert is the wrong queue position
    assert c["recommendation_correct"] is False and c["case_pass"] is False


def test_aggregate_pass_k_groups_and_cost():
    graded = [
        M.grade_run(run(1, 0), GL),
        M.grade_run(run(1, 1), GL),
        M.grade_run(run(1, 2, typology="cycle"), GL),  # 2 of 3 typology right
        M.grade_run(run(2, 0, recommendation="low_priority_for_review"), GC),
        M.grade_run(run(2, 1, recommendation="low_priority_for_review"), GC),
        M.grade_run(run(2, 2, recommendation="low_priority_for_review"), GC),
    ]
    rep = M.aggregate(graded, k=3, n_planned_alerts=2)
    t = rep["laundering"]["typology_correct"]
    assert t["pass@1"] == pytest.approx(2 / 3, abs=1e-4) and t["pass^3"] == 0.0
    assert rep["clean"]["recommendation_correct"]["pass^3"] == 1.0
    assert rep["laundering"]["typology_flip_rate"] == 1.0
    assert rep["clean"]["recommendation_flip_rate"] == 0.0
    assert set(rep["by_group"]) == {"FAN-OUT", "CLEAN"}
    assert rep["recommendation"]["by_label"] == {
        "laundering": {"escalate_for_review": 3},
        "clean": {"low_priority_for_review": 3},
    }
    assert rep["typology_confusion"]["fan-out"] == {"fan-out": 2, "cycle": 1}
    assert rep["typology_by_view"]["verifier"] == 0.0
    v = rep["cost"]["by_role"]["verifier"]
    assert v["n_agent_runs"] == 12 and v["runs_per_case"] == 2.0
    assert v["per_case_cost_usd"] == pytest.approx(0.003) and v["per_case_wall_s"] == 16.0
    assert v["models"] == {"sonnet": 12}
    assert rep["cost"]["per_case"]["wall_s"] == 120.0
    assert rep["n_alerts_complete"] == 2
    # k=2 from the same runs: C(2,2)/C(3,2) = 1/3 for the typology
    assert M.aggregate(graded, 2, 2)["laundering"]["typology_correct"]["pass^2"] == pytest.approx(
        1 / 3, abs=1e-4
    )


def test_bootstrap_ci_is_deterministic_and_brackets_the_mean():
    vals = [0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 1.0, 0.0]
    lo, hi = M._boot(vals)
    assert lo <= sum(vals) / len(vals) <= hi and M._boot(vals) == [lo, hi]
    assert M._boot([1.0]) is None


def test_paired_diff():
    a = {"1": {"x": {"p1": 0.5, "pk": 0.0}}, "2": {"x": {"p1": 1.0, "pk": 1.0}}, "3": {"x": None}}
    b = {"1": {"x": {"p1": 1.0, "pk": 1.0}}, "2": {"x": {"p1": 1.0, "pk": 1.0}}}
    d = M.paired_diff(a, b, "x", "p1")
    assert d["n_shared_alerts"] == 2 and d["diff"] == 0.25
    assert M.paired_diff(a, b, "x", "pk")["diff"] == 0.5


def test_judge_hook_is_optional_and_never_breaks_grading():
    calls = []

    def judge(narrative, ctx):
        calls.append((narrative, ctx))
        return {"score": 4}

    g = M.grade_run(run(), GL, judge=judge, narrative="[tx:10] moved 5.")
    assert g["judge"]["score"] == 4
    assert calls[0][1] == {"typology": "fan-out", "citations": [10, 30, 77]}  # no label in it
    assert "judge" not in M.grade_run(run(), GL)  # off by default

    def broken(narrative, ctx):
        raise RuntimeError("judge down")

    assert M.grade_run(run(), GL, judge=broken, narrative="x")["judge"]["score"] is None


# ---- report and comparison --------------------------------------------------------------------


def _write_run(d, runs, sample):
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(
        json.dumps(
            {
                "kind": "health_check_run",
                "label": d.name,
                "sample_sha256": S.sample_hash(sample),
                "n_alerts": 2,
                "repeats": 3,
                "model": "haiku",
                "model_per_role": {},
                "prompt_sha256": {"verifier": d.name},
            }
        )
    )
    (d / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs))


def test_grade_render_and_compare(tmp_path):
    sample = {"seed": 1, "alert_ids": [1, 2]}
    grading = {
        "kind": S.GRADING_KIND,
        "sample_sha256": S.sample_hash(sample),
        "alerts": {"1": GL, "2": GC},
    }
    gp = tmp_path / "grading.json"
    gp.write_text(json.dumps(grading))
    low = "low_priority_for_review"
    a_runs = [run(1, i) for i in range(3)] + [run(2, i) for i in range(3)]
    b_runs = [run(1, i, typology="cycle") for i in range(3)] + [
        run(2, i, recommendation=low) for i in range(3)
    ]
    _write_run(tmp_path / "A", a_runs, sample)
    _write_run(tmp_path / "B", b_runs, sample)
    ra, rb = P.grade(tmp_path / "A", gp), P.grade(tmp_path / "B", gp)
    assert ra["laundering"]["typology_correct"]["pass^3"] == 1.0
    jp, mp = P.write(ra, tmp_path / "A")
    md = mp.read_text()
    for h in ("## Headline", "## By typology", "## Recommendation vs label", "## Cost, turns"):
        assert h in md
    assert json.loads(jp.read_text())["kind"] == "health_check_report"
    c = P.compare(ra, rb)
    assert c["same_sample"] and c["prompt_changed"] == ["verifier"]
    row = next(r for r in c["rows"] if r["key"] == "typology_correct")
    assert row["paired_pass@1"]["diff"] == -1.0
    row = next(
        r for r in c["rows"] if r["key"] == "recommendation_correct" and r["group"] == "clean"
    )
    assert row["paired_pass^k"]["diff"] == 1.0
    _, cmd = P.write(c, tmp_path / "cmp", stem="comparison")
    assert "B − A" in cmd.read_text()
    # a grading file for another sample is refused
    other = {**grading, "sample_sha256": "0" * 64}
    gp.write_text(json.dumps(other))
    with pytest.raises(ValueError, match="another sample"):
        P.grade(tmp_path / "A", gp)
