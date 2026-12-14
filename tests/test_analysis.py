"""Headroom analysis: metric, ties, bootstrap, run parsing, missing runs and decision rules."""

import json
import math
import subprocess
import sys
from pathlib import Path

import numpy as np
import polars as pl
import pytest
from sklearn.metrics import roc_auc_score

from aml_triage.analysis import (
    _fp_cleared_batch,
    auroc,
    bootstrap_indices,
    evaluate_scores,
    fp_cleared_at_tp_loss,
    leakage_rel_diff,
    load_runs,
    max_tp_lost,
    rule_agent_min,
    rule_flip,
    rule_leakage,
    rule_reranker,
    run_analysis,
    verdict,
)

ROOT = Path(__file__).resolve().parents[1]


# ---- primary metric ------------------------------------------------------------------------
def test_max_tp_lost():
    assert max_tp_lost(100) == 2 and max_tp_lost(25) == 0 and max_tp_lost(50) == 1


def test_perfect_separation_clears_all():
    tp = np.linspace(0.6, 0.99, 100)
    fp = np.linspace(0.0, 0.5, 100)
    m = fp_cleared_at_tp_loss(tp, fp)
    assert m["fp_cleared_share"] == 1.0 and m["tp_cleared"] == 2
    assert auroc(tp, fp) == 1.0


def test_reversed_clears_none():
    m = fp_cleared_at_tp_loss(np.linspace(0, 0.4, 100), np.linspace(0.5, 1, 100))
    assert m["fp_cleared_share"] == 0.0 and auroc(np.zeros(3) + 0.1, np.ones(3)) == 0.0


def test_random_scores_clear_few():
    rng = np.random.default_rng(1)
    shares = [
        fp_cleared_at_tp_loss(rng.random(100), rng.random(100))["fp_cleared_share"]
        for _ in range(200)
    ]
    assert np.mean(shares) < 0.06  # expected ~ 3/101
    assert auroc(rng.random(5000), rng.random(5000)) == pytest.approx(0.5, abs=0.02)


def test_hand_case_threshold_is_third_lowest_tp():
    tp = [0.1, 0.2, 0.3] + [0.9] * 97
    fp = [0.05, 0.25, 0.3, 0.35] + [1.0] * 96
    m = fp_cleared_at_tp_loss(tp, fp)
    assert m["threshold"] == 0.3
    assert m["tp_cleared"] == 2
    assert m["fp_cleared"] == 2  # 0.05 and 0.25; the FP tied at 0.3 is NOT cleared


def test_ties_at_boundary_among_tps():
    tp = [0.1, 0.3, 0.3, 0.3] + [0.9] * 96
    fp = [0.2] * 10 + [0.95] * 90
    m = fp_cleared_at_tp_loss(tp, fp)
    assert m["threshold"] == 0.3 and m["tp_cleared"] == 1 and m["fp_cleared"] == 10
    # All TPs tied at the minimum: nothing below the threshold can be cleared.
    m = fp_cleared_at_tp_loss([0.5] * 100, [0.5] * 100)
    assert m["tp_cleared"] == 0 and m["fp_cleared"] == 0
    assert auroc([0.5] * 100, [0.5] * 100) == 0.5


def test_coarse_scores_ties():
    """Agent-style coarse confidences: ties everywhere."""
    tp = [0.1] * 2 + [0.2] * 5 + [0.9] * 93
    fp = [0.1] * 30 + [0.2] * 40 + [0.9] * 30
    m = fp_cleared_at_tp_loss(tp, fp)
    assert m["threshold"] == 0.2 and m["tp_cleared"] == 2 and m["fp_cleared"] == 30


def test_missing_as_inf_never_cleared():
    tp = [0.1, 0.2, math.inf] + [0.9] * 97
    fp = [0.0, math.inf] + [0.5] * 98
    m = fp_cleared_at_tp_loss(tp, fp)
    assert m["threshold"] == 0.9 and m["fp_cleared"] == 99  # inf FP stays escalated
    with pytest.raises(ValueError, match="NaN"):
        fp_cleared_at_tp_loss([np.nan, 1.0], [0.0])


def test_k_at_least_n_tp_clears_every_finite_fp():
    m = fp_cleared_at_tp_loss([0.9, 0.9], [0.1, 0.95, math.inf], k=2)
    assert m["threshold"] == math.inf and m["fp_cleared"] == 2


def test_auroc_matches_sklearn_with_ties():
    rng = np.random.default_rng(3)
    tp = rng.integers(0, 5, 100) / 4
    fp = rng.integers(0, 4, 100) / 4
    y = np.r_[np.ones(100), np.zeros(100)]
    assert auroc(tp, fp) == pytest.approx(roc_auc_score(y, np.r_[tp, fp]))


# ---- bootstrap ----------------------------------------------------------------------------
def test_bootstrap_reproducible_and_seeded():
    rng = np.random.default_rng(5)
    tp, fp = rng.random(100) + 0.3, rng.random(100)
    a = evaluate_scores(tp, fp)
    b = evaluate_scores(tp, fp)
    assert a == b and a["n_boot"] == 2000
    c = evaluate_scores(tp, fp, bootstrap_indices(100, 100, seed=14))
    assert c["fp_cleared"]["ci95"] != a["fp_cleared"]["ci95"]
    lo, hi = a["fp_cleared"]["ci95"]
    assert lo <= a["fp_cleared"]["fp_cleared_share"] <= hi
    lo, hi = a["auroc"]["ci95"]
    assert lo <= a["auroc"]["value"] <= hi


def test_bootstrap_within_class_and_batch_matches_point():
    boot = bootstrap_indices(100, 100, n_boot=50)
    assert boot.tp.shape == (50, 100) and boot.fp.shape == (50, 100)
    assert boot.tp.max() < 100 and boot.fp.max() < 100
    rng = np.random.default_rng(8)
    tp, fp = rng.random(100), rng.random(100)
    batch = _fp_cleared_batch(tp[boot.tp], fp[boot.fp], 2)
    for b in range(50):
        pt = fp_cleared_at_tp_loss(tp[boot.tp[b]], fp[boot.fp[b]], 2)["fp_cleared_share"]
        assert batch[b] == pt


def test_bootstrap_degenerate_perfect():
    r = evaluate_scores(np.ones(100), np.zeros(100), bootstrap_indices(100, 100, n_boot=200))
    assert r["fp_cleared"]["ci95"] == [1.0, 1.0] and r["auroc"]["ci95"] == [1.0, 1.0]


# ---- decision rules -----------------------------------------------------------------------
def test_rule_agent_min_boundary():
    assert rule_agent_min(0.14)["fires"] is True
    assert rule_agent_min(0.15)["fires"] is False
    assert rule_agent_min(15 / 100)["fires"] is False
    assert rule_agent_min(None)["evaluated"] is False


def test_rule_reranker_boundary():
    assert rule_reranker(0.30, 0.25)["fires"] is True  # exactly agent - 5 points
    assert rule_reranker(0.30, 0.24)["fires"] is False
    assert rule_reranker(0.30, 0.40)["fires"] is True
    assert rule_reranker(0.07, 0.03)["fires"] is True
    assert rule_reranker(0.30, None)["evaluated"] is False


def test_rule_leakage():
    assert leakage_rel_diff(0.2, 0.3) == pytest.approx(0.5)
    assert rule_leakage(0.2, 0.3)["fires"] is False  # exactly 50%: not > 50%
    assert rule_leakage(0.2, 0.32)["fires"] is True
    assert rule_leakage(0.2, 0.08)["fires"] is True
    assert rule_leakage(0.0, 0.0)["fires"] is False
    assert rule_leakage(0.0, 0.04)["fires"] is True
    assert rule_leakage(None, 0.1)["evaluated"] is False


def test_rule_flip():
    def stats(flipped, missing):
        n = 50
        return {
            "n_subset": n,
            "flipped": list(range(flipped)),
            "incomplete": list(range(missing)),
            "share_flipped_counting_missing": (flipped + missing) / n,
        }

    assert rule_flip(stats(8, 0), True)["fires"] is True  # 16%
    assert rule_flip(stats(7, 0), True)["fires"] is False  # 14%
    assert rule_flip(stats(7, 1), True)["fires"] is True  # missing counts as unstable
    assert rule_flip(stats(0, 0), False)["evaluated"] is False


def test_verdict_logic():
    ok = {"evaluated": True, "fires": False}
    fire = {"evaluated": True, "fires": True}
    no = {"evaluated": False, "fires": None}
    base = {"kill_agent_min": ok, "kill_reranker": ok, "flag_leakage": ok, "flag_flip": ok}
    assert verdict(base)["status"] == "GO"
    assert verdict({**base, "flag_flip": fire}) == {
        "status": "GO",
        "kill_rules_fired": [],
        "flag": True,
        "flags_fired": ["flag_flip"],
        "not_evaluated": [],
    }
    # Amendment 2: leakage firing is a flag, not a kill.
    lv = verdict({**base, "flag_leakage": fire})
    assert lv["status"] == "GO" and lv["flags_fired"] == ["flag_leakage"]
    v = verdict({**base, "kill_reranker": fire, "flag_leakage": no})
    assert v["status"] == "KILL" and v["kill_rules_fired"] == ["kill_reranker"]
    assert verdict({**base, "flag_leakage": no})["status"] == "INCOMPLETE"


# ---- agent runs and the whole analysis ----------------------------------------------------
def _rec(aid, mode, run, decision, p, **extra):
    return {
        "alert_id": aid,
        "run_idx": run,
        "mode": mode,
        "output": {"decision": decision, "p_laundering": p},
        "error": None,
        **extra,
    }


def _write(path, recs, raw_lines=()):
    with open(path, "w") as fh:
        for r in recs:
            fh.write(json.dumps(r) + "\n")
        for line in raw_lines:
            fh.write(line + "\n")


def test_load_runs_failures_and_duplicates(tmp_path):
    p = tmp_path / "runs.jsonl"
    recs = [
        _rec(1, "past", 0, "clear", 0.1),
        _rec(1, "past", 0, "escalate", 0.9),  # duplicate: first valid wins
        _rec(2, "past", 0, "clear", 0.1, error="timeout"),
        _rec(3, "past", 0, "maybe", 0.1),
        _rec(4, "past", 0, "clear", 1.5),
        {
            "alert_id": 5,
            "run_idx": 0,
            "mode": "past",
            "output": '{"decision": "clear", "p_laundering": 0.2}',
            "error": None,
        },
        _rec(6, "sideways", 0, "clear", 0.1),
        {"alert_id": 7, "run_idx": 0, "mode": "past", "output": None, "error": None},
        _rec(8, "past", 0, "clear", True),
    ]
    _write(p, recs, raw_lines=["{not json"])
    runs = load_runs(p)
    assert runs.get(1, "past", 0)["decision"] == "clear"
    assert runs.get(5, "past", 0)["p_laundering"] == 0.2
    assert len(runs.duplicates) == 1
    reasons = {f["key"][0] if f["key"] else None: f["reason"] for f in runs.failed}
    assert "error=timeout" in reasons[2]
    assert "decision" in reasons[3] and "p_laundering" in reasons[4]
    assert "mode" in reasons[6] and "output" in reasons[7] and "p_laundering" in reasons[8]
    assert reasons[None] == "line is not JSON"
    assert load_runs(tmp_path / "absent.jsonl").n_lines == 0


def _world(n=100, n_sub=25):
    tp = list(range(1000, 1000 + n))
    fp = list(range(2000, 2000 + n))
    labels = {**dict.fromkeys(tp, 1), **dict.fromkeys(fp, 0)}
    subset = tp[:n_sub] + fp[:n_sub]
    return labels, tp, fp, subset


def _good_runs(tp, fp, subset, fp_clear=60, flips=0):
    """Agent: TPs p=0.9; first fp_clear FPs p=0.1 (clear), the rest p=0.9."""
    recs = []
    for i in tp:
        recs.append(_rec(i, "past", 0, "escalate", 0.9))
    for j, i in enumerate(fp):
        low = j < fp_clear
        recs.append(_rec(i, "past", 0, "clear" if low else "escalate", 0.1 if low else 0.9))
    sub_fp = [i for i in subset if i in set(fp)]
    for i in subset:
        base = next(r for r in recs if r["alert_id"] == i)
        recs.append(_rec(i, "all", 0, base["output"]["decision"], base["output"]["p_laundering"]))
        for run in (1, 2):
            dec = base["output"]["decision"]
            if i in sub_fp[:flips] and run == 2:
                dec = "escalate" if dec == "clear" else "clear"
            recs.append(_rec(i, "past", run, dec, base["output"]["p_laundering"]))
    return recs


def test_run_analysis_go(tmp_path):
    labels, tp, fp, subset = _world()
    p = tmp_path / "runs.jsonl"
    _write(p, _good_runs(tp, fp, subset, fp_clear=60))
    rer = {i: 0.5 for i in tp + fp}  # uninformative: clears nothing
    rep = run_analysis(labels, tp + fp, subset, load_runs(p), rer, n_boot=200)
    assert rep["methods"]["agent"]["fp_cleared"]["fp_cleared_share"] == 0.6
    assert rep["methods"]["agent"]["n_missing"] == 0
    assert rep["methods"]["reranker"]["fp_cleared"]["fp_cleared_share"] == 0.0
    assert rep["leakage_check"]["max_tp_lost"] == 0
    assert rep["verdict"]["status"] == "GO" and rep["verdict"]["flag"] is False
    op = rep["methods"]["agent"]["decision_operating_point"]
    assert op["fp_cleared"] == 60 and op["tp_cleared"] == 0


def test_run_analysis_kills(tmp_path):
    labels, tp, fp, subset = _world()
    p = tmp_path / "runs.jsonl"
    _write(p, _good_runs(tp, fp, subset, fp_clear=10))
    rep = run_analysis(labels, tp + fp, subset, load_runs(p), {i: 0.5 for i in tp + fp}, 200)
    assert rep["verdict"]["status"] == "KILL"
    assert rep["verdict"]["kill_rules_fired"] == ["kill_agent_min"]
    # Re-ranker as good as the agent -> no added value.
    _write(p, _good_runs(tp, fp, subset, fp_clear=60))
    rer = {i: (0.9 if labels[i] else 0.1) for i in tp + fp}
    rep = run_analysis(labels, tp + fp, subset, load_runs(p), rer, 200)
    assert rep["verdict"]["kill_rules_fired"] == ["kill_reranker"]


def test_run_analysis_leakage_and_flip(tmp_path):
    labels, tp, fp, subset = _world()
    recs = _good_runs(tp, fp, subset, fp_clear=60, flips=8)
    # All-data mode clears every subset FP (past-only clears 25 of 25 too -> make past lower).
    sub_fp = [i for i in subset if labels[i] == 0]
    recs = [
        r
        for r in recs
        if not (r["mode"] == "past" and r["run_idx"] == 0 and r["alert_id"] in sub_fp[10:])
    ]
    p = tmp_path / "runs.jsonl"
    _write(p, recs)
    rep = run_analysis(labels, tp + fp, subset, load_runs(p), None, 200)
    lk = rep["leakage_check"]
    assert lk["past"]["fp_cleared"] == 10 and lk["past"]["n_missing"] == 15
    assert lk["all"]["fp_cleared"] == 25
    assert rep["rules"]["flag_leakage"]["fires"] is True
    assert rep["rules"]["flag_flip"]["fires"] is True  # 8 flipped + 15 missing run 0
    assert rep["methods"]["agent"]["n_missing"] == 15
    assert rep["rules"]["kill_reranker"]["evaluated"] is False
    assert "flag_leakage" in rep["verdict"]["flags_fired"]
    assert "flag_leakage" not in rep["verdict"]["kill_rules_fired"]


def test_missing_runs_are_listed_and_escalated(tmp_path):
    labels, tp, fp, subset = _world()
    recs = [r for r in _good_runs(tp, fp, subset, fp_clear=60) if r["alert_id"] != fp[0]]
    recs.append(_rec(fp[0], "past", 0, "clear", 0.1, error_message="rate limited"))
    p = tmp_path / "runs.jsonl"
    _write(p, recs)
    rep = run_analysis(labels, tp + fp, subset, load_runs(p), None, 200)
    ag = rep["methods"]["agent"]
    assert ag["n_missing"] == 1
    assert ag["missing_runs"][0]["alert_id"] == fp[0]
    assert "rate limited" in ag["missing_runs"][0]["reason"]
    assert ag["fp_cleared"]["fp_cleared"] == 59  # the failed FP is not cleared
    assert ag["decision_operating_point"]["fp_cleared"] == 59


def test_no_runs_is_incomplete():
    labels, tp, fp, subset = _world()
    rep = run_analysis(labels, tp + fp, subset, load_runs(None), None, 200)
    assert rep["verdict"]["status"] == "INCOMPLETE"


def test_script_end_to_end(tmp_path):
    from aml_triage.sample import build_sample_doc, write_sample

    labels, tp, fp, subset = _world(n=150)
    ids = sorted(labels)
    import datetime as dt

    pl.DataFrame(
        {
            "edge_id": ids,
            "is_laundering": [labels[i] for i in ids],
            "timestamp": [dt.datetime(2022, 9, 9)] * len(ids),
        }
    ).write_parquet(tmp_path / "alerts.parquet")
    doc = build_sample_doc(tmp_path / "alerts.parquet")
    write_sample(doc, tmp_path / "sample.json")
    smp = [a["alert_id"] for a in doc["alerts"]]
    sub = doc["subset_ids"]
    s_tp = sorted(i for i in smp if labels[i])
    s_fp = sorted(i for i in smp if not labels[i])
    _write(tmp_path / "runs.jsonl", _good_runs(s_tp, s_fp, sub, fp_clear=60))
    pl.DataFrame({"edge_id": smp, "score": [0.5] * 200}).write_parquet(tmp_path / "rr.parquet")

    def go(*extra):
        return subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "analyze_headroom.py"),
                "--alerts", str(tmp_path / "alerts.parquet"),
                "--sample", str(tmp_path / "sample.json"),
                "--runs", str(tmp_path / "runs.jsonl"),
                "--reranker", str(tmp_path / "rr.parquet"),
                "--out", str(tmp_path / "report"),
                "--n-boot", "200",
                *extra,
            ],
            cwd=ROOT, capture_output=True, text=True,
        )  # fmt: skip

    r = go()
    assert r.returncode == 0, r.stderr
    assert "VERDICT: GO" in r.stdout
    rep = json.loads((tmp_path / "report.json").read_text())
    assert rep["verdict"]["status"] == "GO"
    assert "# Headroom test report" in (tmp_path / "report.md").read_text()
    # Alerts changed after the draw -> refuse.
    pl.read_parquet(tmp_path / "alerts.parquet").with_columns(
        is_laundering=1 - pl.col("is_laundering")
    ).write_parquet(tmp_path / "alerts.parquet")
    r = go()
    assert r.returncode != 0 and "fingerprint" in r.stderr
