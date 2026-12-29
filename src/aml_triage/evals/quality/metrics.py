"""Code-graded health-check metrics (docs/health-check.md).

Per run (``grade_run``), against the offline grading entry of its alert:

- **typology**: the draft's typology (``report.typology``) equals the pattern's label
  (``prompt.PATTERN_TO_LABEL``). Laundering alerts only. Each agent's own view is graded too.
- **evidence recall**: of the pattern's transactions the agents could see (timestamp <= the
  alert's, past-only), excluding the alert's own transaction (which every case is given), the
  share the draft **cited** and the share any tool **retrieved** (the case ledgers).
  ``evidence_precision`` = cited ids in the pattern / cited ids. Laundering alerts only.
- **citation faithfulness**: share of cited ids the deterministic checker passed (final draft),
  plus ``citations_ok`` = the final check passed with every citation passing.
- **recommendation**: ``escalate_for_review`` is right for laundering, ``low_priority_for_review``
  for the rest.
- **duty check present**: the mandatory ``reporting_obligations`` check ran and returned.
- **case pass**: laundering = right typology, escalated, citations ok, duty checked; clean =
  low priority, citations ok, duty checked.

Across repeats: pass@1 (mean success rate per alert, averaged over alerts) and pass^k, the
chance that all k repeats succeed, estimated per alert as C(c, k) / C(n, k) from c successes in n
>= k runs (the tau-bench estimator), averaged over alerts. Continuous metrics are averaged per
alert first, then over alerts. 95% intervals are a percentile bootstrap over alerts (fixed seed).
"""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from statistics import mean
from typing import Any

ESCALATE = "escalate_for_review"
LOW = "low_priority_for_review"
BINARY = ("typology_correct", "recommendation_correct", "citations_ok", "duty_checked", "case_pass")
CONTINUOUS = (
    "evidence_recall_cited",
    "evidence_recall_retrieved",
    "evidence_precision",
    "citation_faithfulness",
)
VIEWS = ("draft", "case_lead", "pattern_specialist", "transaction_analyst", "verifier")
BOOT_SEED = 7
BOOT_N = 1000


def pass_hat_k(c: int, n: int, k: int) -> float | None:
    """P(all k of k draws succeed) from c successes in n trials, without replacement."""
    if k < 1 or n < k or c < 0 or c > n:
        return None
    return math.comb(c, k) / math.comb(n, k)


def _share(hit: Iterable[int], of: Iterable[int]) -> float | None:
    of = set(of)
    if not of:
        return None
    return len(set(hit) & of) / len(of)


def grade_run(
    run: Mapping[str, Any],
    g: Mapping[str, Any],
    judge: Callable[[str, dict[str, Any]], Mapping[str, Any]] | None = None,
    narrative: str | None = None,
) -> dict[str, Any]:
    """One run's grades. ``g`` is the alert's grading entry."""
    o = run["outcome"]
    laundering = bool(g["is_laundering"])
    expected = g.get("expected_typology")
    pred = o.get("typology")
    alert_tx = g.get("alert_tx_id")
    pattern = set(g.get("pattern_tx_ids") or [])
    visible = set(g.get("visible_pattern_tx_ids") or []) - {alert_tx}
    cited = [int(x) for x in o.get("citations") or []]
    retrieved = set(o.get("retrieved_tx_ids") or []) | (
        {alert_tx} if alert_tx is not None else set()
    )
    n_chk = int(o.get("n_citations_checked") or 0)
    faith = (int(o.get("n_citations_pass") or 0) / n_chk) if n_chk else None
    citations_ok = bool(o.get("checker_ok")) and bool(cited) and faith == 1.0
    duty = bool((o.get("duty_check") or {}).get("duties_checked"))
    rec = o.get("recommendation")
    rec_ok = rec == (ESCALATE if laundering else LOW)
    typ_ok = (pred == expected) if (laundering and expected) else None
    views = o.get("typology_views") or {}
    out: dict[str, Any] = {
        "alert_id": int(run["alert_id"]),
        "repeat": int(run["repeat"]),
        "group": g.get("pattern") if laundering else "CLEAN",
        "laundering": laundering,
        "expected_typology": expected,
        "typology": pred,
        "typology_correct": typ_ok,
        "views_correct": {
            v: (views.get(v) == expected) if typ_ok is not None else None for v in VIEWS
        },
        "recommendation": rec,
        "recommendation_source": o.get("recommendation_source"),
        "recommendation_correct": rec_ok,
        "n_cited": len(cited),
        "n_visible_pattern": len(visible) if laundering else None,
        "evidence_recall_cited": _share(cited, visible) if laundering else None,
        "evidence_recall_retrieved": _share(retrieved, visible) if laundering else None,
        "evidence_precision": (len(set(cited) & pattern) / len(set(cited)))
        if (laundering and cited)
        else None,
        "citation_faithfulness": faith,
        "citations_ok": citations_ok,
        "duty_checked": duty,
        "case_pass": (bool(typ_ok) and rec_ok and citations_ok and duty)
        if laundering
        else (rec_ok and citations_ok and duty),
        "n_open_issues": o.get("n_open_issues"),
        "revised": o.get("revised"),
        "cost_usd": (o.get("totals") or {}).get("total_cost_usd"),
        "turns": (o.get("totals") or {}).get("num_turns"),
        "wall_s": run.get("wall_s"),
        "agents": o.get("agents") or [],
    }
    if laundering and not expected:
        out["case_pass"] = None  # no pattern label: not gradable on typology
    if judge is not None and narrative:
        try:
            j = dict(judge(narrative, {"typology": pred, "citations": cited}))
        except Exception as e:  # noqa: BLE001 - a broken judge never breaks the grading
            j = {"score": None, "error": f"{type(e).__name__}: {e}"}
        out["judge"] = {"score": j.get("score"), "error": j.get("error")}
    return out


# ---- aggregation -----------------------------------------------------------------------------


def _by_alert(graded: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    out: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in graded:
        out[r["alert_id"]].append(r)
    return dict(out)


def per_alert(graded: list[dict[str, Any]], k: int) -> dict[int, dict[str, Any]]:
    """Per alert: success counts and pass^k for the binary metrics, means for the rest."""
    out = {}
    for aid, runs in _by_alert(graded).items():
        d: dict[str, Any] = {
            "group": runs[0]["group"],
            "laundering": runs[0]["laundering"],
            "n_runs": len(runs),
        }
        for m in BINARY:
            vals = [r[m] for r in runs if r[m] is not None]
            if not vals:
                d[m] = None
                continue
            c = sum(bool(v) for v in vals)
            d[m] = {"c": c, "n": len(vals), "p1": c / len(vals), "pk": pass_hat_k(c, len(vals), k)}
        for m in CONTINUOUS:
            vals = [r[m] for r in runs if r[m] is not None]
            d[m] = mean(vals) if vals else None
        recs = [r["recommendation"] for r in runs]
        d["recommendation_flip"] = len(set(recs)) > 1 if len(recs) > 1 else None
        typs = [r["typology"] for r in runs]
        d["typology_flip"] = len(set(typs)) > 1 if len(typs) > 1 else None
        out[aid] = d
    return out


def _boot(values: list[float], seed: int = BOOT_SEED, n: int = BOOT_N) -> list[float] | None:
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    m = len(values)
    stats = sorted(sum(values[rng.randrange(m)] for _ in range(m)) / m for _ in range(n))
    return [round(stats[int(0.025 * n)], 4), round(stats[int(0.975 * n) - 1], 4)]


def _summ(alerts: dict[int, dict[str, Any]], k: int) -> dict[str, Any]:
    out: dict[str, Any] = {"n_alerts": len(alerts)}
    for m in BINARY:
        cells = [a[m] for a in alerts.values() if a[m] is not None]
        if not cells:
            out[m] = None
            continue
        p1 = [c["p1"] for c in cells]
        pk = [c["pk"] for c in cells if c["pk"] is not None]
        out[m] = {
            "n_alerts": len(cells),
            "pass@1": round(mean(p1), 4),
            "pass@1_ci95": _boot(p1),
            f"pass^{k}": round(mean(pk), 4) if pk else None,
            f"pass^{k}_ci95": _boot(pk),
            f"n_alerts_with_{k}_runs": len(pk),
        }
    for m in CONTINUOUS:
        vals = [a[m] for a in alerts.values() if a[m] is not None]
        out[m] = {
            "n_alerts": len(vals),
            "mean": round(mean(vals), 4) if vals else None,
            "ci95": _boot(vals),
        }
    for m in ("recommendation_flip", "typology_flip"):
        vals = [a[m] for a in alerts.values() if a[m] is not None]
        out[f"{m}_rate"] = round(sum(vals) / len(vals), 4) if vals else None
    return out


def _cost(graded: list[dict[str, Any]]) -> dict[str, Any]:
    """Per role: per agent run and summed per case (a role can run several times in a case)."""
    per_run: dict[str, list[dict]] = defaultdict(list)
    per_case: dict[str, dict[tuple, dict[str, float]]] = defaultdict(dict)
    for r in graded:
        key = (r["alert_id"], r["repeat"])
        for a in r["agents"]:
            role = a.get("role") or "?"
            per_run[role].append(a)
            c = per_case[role].setdefault(key, {"cost": 0.0, "turns": 0.0, "wall": 0.0, "n": 0})
            c["cost"] += float(a.get("total_cost_usd") or 0)
            c["turns"] += float(a.get("num_turns") or 0)
            c["wall"] += float(a.get("wall_s") or 0)
            c["n"] += 1
    roles = {}
    for role, runs in sorted(per_run.items()):
        cases = list(per_case[role].values())
        roles[role] = {
            "n_agent_runs": len(runs),
            "runs_per_case": round(mean(c["n"] for c in cases), 2),
            "ok_rate": round(sum(bool(a.get("ok")) for a in runs) / len(runs), 4),
            "per_case_cost_usd": round(mean(c["cost"] for c in cases), 5),
            "per_case_turns": round(mean(c["turns"] for c in cases), 2),
            "per_case_wall_s": round(mean(c["wall"] for c in cases), 1),
            "models": dict(Counter(str(a.get("model")) for a in runs)),
        }

    def m(key: str) -> float | None:
        vals = [float(r[key]) for r in graded if r.get(key) is not None]
        return round(mean(vals), 4) if vals else None

    return {
        "by_role": roles,
        "per_case": {"cost_usd": m("cost_usd"), "turns": m("turns"), "wall_s": m("wall_s")},
        "total_cost_usd": round(sum(float(r["cost_usd"] or 0) for r in graded), 4),
        "total_wall_s": round(sum(float(r["wall_s"] or 0) for r in graded), 1),
        "cost_note": "client-side list-price estimate from the SDK; not billed on the subscription",
    }


def aggregate(graded: list[dict[str, Any]], k: int, n_planned_alerts: int) -> dict[str, Any]:
    alerts = per_alert(graded, k)
    laund = {a: d for a, d in alerts.items() if d["laundering"]}
    clean = {a: d for a, d in alerts.items() if not d["laundering"]}
    groups = sorted({d["group"] for d in alerts.values()})
    rec_table: dict[str, Counter] = {"laundering": Counter(), "clean": Counter()}
    src: Counter = Counter()
    confusion: dict[str, Counter] = defaultdict(Counter)
    views: dict[str, list[bool]] = defaultdict(list)
    for r in graded:
        rec_table["laundering" if r["laundering"] else "clean"][str(r["recommendation"])] += 1
        src[str(r["recommendation_source"])] += 1
        if r["typology_correct"] is not None:
            confusion[r["expected_typology"]][str(r["typology"])] += 1
            for v, ok in r["views_correct"].items():
                if ok is not None:
                    views[v].append(ok)
        else:
            confusion["(clean)" if not r["laundering"] else "(no pattern)"][str(r["typology"])] += 1
    judged = [r["judge"] for r in graded if "judge" in r]
    out = {
        "k": k,
        "n_runs": len(graded),
        "n_alerts_planned": n_planned_alerts,
        "n_alerts_graded": len(alerts),
        "n_alerts_complete": sum(1 for d in alerts.values() if d["n_runs"] >= k),
        "laundering": _summ(laund, k),
        "clean": _summ(clean, k),
        "by_group": {
            g: _summ({a: d for a, d in alerts.items() if d["group"] == g}, k) for g in groups
        },
        "typology_by_view": {v: round(sum(x) / len(x), 4) for v, x in views.items() if x},
        "typology_confusion": {e: dict(c) for e, c in sorted(confusion.items())},
        "recommendation": {
            "by_label": {lab: dict(c) for lab, c in rec_table.items()},
            "by_source": dict(src),
        },
        "cost": _cost(graded),
        "per_alert": {str(a): d for a, d in sorted(alerts.items())},
    }
    if judged:
        scores = [j["score"] for j in judged if isinstance(j.get("score"), int | float)]
        out["narrative_judge"] = {
            "n_judged": len(judged),
            "n_unknown": len(judged) - len(scores),
            "mean_score": round(mean(scores), 3) if scores else None,
        }
    return out


# ---- comparison ------------------------------------------------------------------------------


def _alert_value(d: Mapping[str, Any], metric: str, kind: str) -> float | None:
    v = d.get(metric)
    if v is None:
        return None
    if isinstance(v, Mapping):
        x = v.get(kind)
        return None if x is None else float(x)
    return float(v)


def paired_diff(
    a: Mapping[str, Any], b: Mapping[str, Any], metric: str, kind: str = "p1"
) -> dict[str, Any]:
    """B minus A over alerts graded in both runs, with a paired bootstrap 95% interval."""
    pairs = []
    for aid, da in a.items():
        db = b.get(aid)
        if db is None:
            continue
        va, vb = _alert_value(da, metric, kind), _alert_value(db, metric, kind)
        if va is not None and vb is not None:
            pairs.append(vb - va)
    return {
        "n_shared_alerts": len(pairs),
        "diff": round(mean(pairs), 4) if pairs else None,
        "ci95": _boot(pairs),
    }
