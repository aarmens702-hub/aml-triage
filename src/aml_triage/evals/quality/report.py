"""Grade a health-check run and write its report; compare two runs side by side.

``grade(run_dir, grading)`` reads the run's ``manifest.json`` and ``runs.jsonl`` and the offline
grading file, checks they belong to the same sample, and returns the report dict (also written as
``report.json`` + ``report.md`` by ``write``). ``compare(a, b)`` takes two such reports.

The narrative judge is a hook, off by default: ``judge(narrative, context) -> {"score": 1-5 |
None}`` (None = "Unknown"). The context holds the draft's typology and cited ids, never a label.
Its scores are reported as uncalibrated unless a Cohen's kappa against your own labels is given
(docs/research/agents-meta-2026.md: calibrate on about 40 hand-labelled cases first).
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aml_triage.evals.quality import metrics as M
from aml_triage.evals.quality.runner import load_runs
from aml_triage.evals.quality.sample import load_grading

Judge = Callable[[str, dict[str, Any]], Mapping[str, Any]]
HEADLINE = (
    ("laundering", "typology_correct", "Typology right (laundering)"),
    ("laundering", "recommendation_correct", "Escalated (laundering)"),
    ("clean", "recommendation_correct", "Low priority (clean)"),
    ("laundering", "citations_ok", "Citations all pass (laundering)"),
    ("clean", "citations_ok", "Citations all pass (clean)"),
    ("laundering", "duty_checked", "Duty check present (laundering)"),
    ("clean", "duty_checked", "Duty check present (clean)"),
    ("laundering", "case_pass", "Case pass (laundering)"),
    ("clean", "case_pass", "Case pass (clean)"),
)
CONT = (
    ("evidence_recall_cited", "Evidence recall, cited"),
    ("evidence_recall_retrieved", "Evidence recall, retrieved"),
    ("evidence_precision", "Evidence precision, cited"),
    ("citation_faithfulness", "Citation faithfulness"),
)


def load_judge(spec: str) -> Judge:
    """``package.module:function``."""
    mod, _, fn = spec.partition(":")
    if not mod or not fn:
        raise ValueError(f"--judge wants module:function, got {spec!r}")
    return getattr(importlib.import_module(mod), fn)


def grade(
    run_dir: Path,
    grading_path: Path,
    *,
    k: int | None = None,
    judge: Judge | None = None,
    judge_kappa: float | None = None,
) -> dict[str, Any]:
    man, runs = load_runs(run_dir)
    grading = load_grading(grading_path)
    if grading["sample_sha256"] != man["sample_sha256"]:
        raise ValueError(
            f"{grading_path} is for another sample ({grading['sample_sha256'][:12]}) than "
            f"{run_dir} ({man['sample_sha256'][:12]})"
        )
    k = int(k or man["repeats"])
    entries = grading["alerts"]
    graded = []
    for r in runs:
        g = entries.get(str(r["alert_id"]))
        if g is None:
            raise ValueError(f"alert {r['alert_id']} in runs.jsonl is not in the grading file")
        narrative = None
        if judge is not None:
            try:
                narrative = json.loads(Path(r["report_path"]).read_text()).get("narrative")
            except (OSError, ValueError):
                narrative = None
        graded.append(M.grade_run(r, g, judge=judge, narrative=narrative))
    rep = M.aggregate(graded, k, n_planned_alerts=man["n_alerts"])
    if "narrative_judge" in rep:
        rep["narrative_judge"]["kappa"] = judge_kappa
        rep["narrative_judge"]["calibrated"] = judge_kappa is not None
    return {
        "kind": "health_check_report",
        "generated_at": datetime.now(UTC).isoformat(),
        "run": {
            kk: man.get(kk)
            for kk in (
                "label",
                "sample_sha256",
                "repeats",
                "model",
                "model_per_role",
                "models_by_role",
                "max_turns",
                "prompt_sha256",
                "created_at",
            )
        },
        "run_dir": str(Path(run_dir).resolve()),
        **rep,
        "runs": graded,
    }


def write(report: dict[str, Any], out_dir: Path, stem: str = "report") -> tuple[Path, Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    jp, mp = out_dir / f"{stem}.json", out_dir / f"{stem}.md"
    jp.write_text(json.dumps(report, indent=1, default=str) + "\n")
    mp.write_text(
        render(report) if report.get("kind") == "health_check_report" else render_compare(report)
    )
    return jp, mp


# ---- Markdown --------------------------------------------------------------------------------


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{100 * x:.1f}%"


def _ci(ci: list[float] | None) -> str:
    return "–" if not ci else f"{100 * ci[0]:.0f}–{100 * ci[1]:.0f}%"


def _table(head: list[str], rows: list[list[Any]]) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + " - |" * len(head)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def render(rep: dict[str, Any]) -> str:
    k = rep["k"]
    run = rep["run"]
    lines = [
        f"# Health check: {run['label']}",
        "",
        f"Generated {rep['generated_at'][:19]}Z. Model `{run['model']}`"
        + (f", overrides {run['model_per_role']}" if run.get("model_per_role") else "")
        + f". {rep['n_runs']} runs over {rep['n_alerts_graded']}/{rep['n_alerts_planned']} "
        f"alerts; {rep['n_alerts_complete']} alerts have all {k} repeats.",
        "",
        "Product health check, not a study: use it to compare prompts and models. pass^k is the "
        f"chance that all {k} repeats of an alert succeed. Intervals are a bootstrap over alerts.",
        "",
        "## Headline",
        "",
    ]
    rows = []
    for grp, m, name in HEADLINE:
        s = (rep.get(grp) or {}).get(m)
        if not s:
            continue
        rows.append(
            [
                name,
                s["n_alerts"],
                _pct(s["pass@1"]),
                _ci(s["pass@1_ci95"]),
                _pct(s[f"pass^{k}"]),
                _ci(s[f"pass^{k}_ci95"]),
            ]
        )
    lines += [_table(["Metric", "Alerts", "pass@1", "95% CI", f"pass^{k}", "95% CI"], rows), ""]
    rows = []
    for m, name in CONT:
        for grp in ("laundering", "clean"):
            s = (rep.get(grp) or {}).get(m)
            if s and s["mean"] is not None:
                rows.append([f"{name} ({grp})", s["n_alerts"], _pct(s["mean"]), _ci(s["ci95"])])
    lines += [_table(["Metric", "Alerts", "Mean", "95% CI"], rows), ""]
    flips = [
        [
            grp,
            _pct(rep[grp].get("recommendation_flip_rate")),
            _pct(rep[grp].get("typology_flip_rate")),
        ]
        for grp in ("laundering", "clean")
        if rep.get(grp, {}).get("n_alerts")
    ]
    lines += [
        "Repeat-to-repeat changes (share of alerts whose answer differs across repeats):",
        "",
        _table(["Group", "Recommendation flips", "Typology flips"], flips),
        "",
    ]

    lines += ["## By typology", ""]
    rows = []
    for g, s in rep["by_group"].items():

        def p(m: str, s: dict = s) -> str:
            x = s.get(m)
            return "–" if not x else f"{_pct(x['pass@1'])} / {_pct(x[f'pass^{k}'])}"

        rc = (s.get("evidence_recall_cited") or {}).get("mean")
        rr = (s.get("evidence_recall_retrieved") or {}).get("mean")
        rows.append(
            [
                g,
                s["n_alerts"],
                p("typology_correct"),
                p("recommendation_correct"),
                _pct(rc),
                _pct(rr),
                p("case_pass"),
            ]
        )
    lines += [
        _table(
            [
                "Group",
                "Alerts",
                f"Typology (pass@1 / ^{k})",
                f"Recommendation (@1 / ^{k})",
                "Recall cited",
                "Recall retrieved",
                f"Case pass (@1 / ^{k})",
            ],
            rows,
        ),
        "",
    ]

    lines += ["## Typology by agent (laundering runs)", ""]
    lines += [
        _table(["View", "Right"], [[v, _pct(x)] for v, x in rep["typology_by_view"].items()]),
        "",
    ]
    conf = rep["typology_confusion"]
    preds = sorted({p for c in conf.values() for p in c})
    lines += [
        "Confusion (rows: expected, columns: the draft's typology; run counts):",
        "",
        _table(["expected"] + preds, [[e] + [c.get(p, 0) for p in preds] for e, c in conf.items()]),
        "",
    ]

    rec = rep["recommendation"]
    recs = sorted({r for c in rec["by_label"].values() for r in c})
    lines += [
        "## Recommendation vs label (runs)",
        "",
        _table(
            ["label"] + recs,
            [[lab] + [c.get(r, 0) for r in recs] for lab, c in rec["by_label"].items()],
        ),
        "",
        "By source: "
        + ", ".join(f"`{s}` {n}" for s, n in sorted(rec["by_source"].items(), key=lambda x: -x[1])),
        "",
    ]

    cost = rep["cost"]
    pc = cost["per_case"]
    lines += [
        "## Cost, turns and time",
        "",
        f"Per case: ${pc['cost_usd']}, {pc['turns']} turns, {pc['wall_s']} s wall. Total "
        f"${cost['total_cost_usd']}, {cost['total_wall_s'] / 3600:.2f} h. "
        f"({cost['cost_note']}.)",
        "",
    ]
    rows = [
        [
            r,
            d["n_agent_runs"],
            d["runs_per_case"],
            _pct(d["ok_rate"]),
            d["per_case_cost_usd"],
            d["per_case_turns"],
            d["per_case_wall_s"],
            ", ".join(d["models"]),
        ]
        for r, d in cost["by_role"].items()
    ]
    lines += [
        _table(
            ["Agent", "Runs", "Runs/case", "OK", "$/case", "Turns/case", "Wall s/case", "Model"],
            rows,
        ),
        "",
    ]
    if "narrative_judge" in rep:
        j = rep["narrative_judge"]
        lines += [
            "## Narrative judge",
            "",
            f"{j['n_judged']} judged, {j['n_unknown']} unknown, mean score {j['mean_score']}. "
            + (
                "Calibrated, kappa " + str(j["kappa"]) + "."
                if j["calibrated"]
                else "**Uncalibrated**: do not compare runs on it until it is checked against your "
                "own labels (kappa)."
            ),
            "",
        ]
    lines += [
        "## Prompts",
        "",
        _table(
            ["Role", "Prompt + schema sha256"],
            [[r, h] for r, h in (run.get("prompt_sha256") or {}).items()],
        ),
        "",
    ]
    return "\n".join(lines)


# ---- comparison ------------------------------------------------------------------------------


def compare(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """B minus A. Paired over the alerts graded in both, when both used the same sample."""
    same = a["run"]["sample_sha256"] == b["run"]["sample_sha256"]
    ka, kb = a["k"], b["k"]
    rows = []
    for grp, m, name in HEADLINE:
        sa, sb = (a.get(grp) or {}).get(m), (b.get(grp) or {}).get(m)
        if not sa or not sb:
            continue
        pa = {x: d for x, d in a["per_alert"].items() if d["laundering"] == (grp == "laundering")}
        pb = {x: d for x, d in b["per_alert"].items() if d["laundering"] == (grp == "laundering")}
        rows.append(
            {
                "metric": name,
                "group": grp,
                "key": m,
                "a_pass@1": sa["pass@1"],
                "b_pass@1": sb["pass@1"],
                "a_pass^k": sa[f"pass^{ka}"],
                "b_pass^k": sb[f"pass^{kb}"],
                "paired_pass@1": M.paired_diff(pa, pb, m, "p1") if same else None,
                "paired_pass^k": M.paired_diff(pa, pb, m, "pk") if same and ka == kb else None,
            }
        )
    for m, name in CONT:
        for grp in ("laundering", "clean"):
            sa, sb = (a.get(grp) or {}).get(m), (b.get(grp) or {}).get(m)
            if not sa or not sb or sa["mean"] is None or sb["mean"] is None:
                continue
            pa = {
                x: d for x, d in a["per_alert"].items() if d["laundering"] == (grp == "laundering")
            }
            pb = {
                x: d for x, d in b["per_alert"].items() if d["laundering"] == (grp == "laundering")
            }
            rows.append(
                {
                    "metric": f"{name} ({grp})",
                    "group": grp,
                    "key": m,
                    "a_mean": sa["mean"],
                    "b_mean": sb["mean"],
                    "paired": M.paired_diff(pa, pb, m) if same else None,
                }
            )
    ca, cb = a["cost"]["per_case"], b["cost"]["per_case"]
    roles = sorted(set(a["cost"]["by_role"]) | set(b["cost"]["by_role"]))
    return {
        "kind": "health_check_comparison",
        "generated_at": datetime.now(UTC).isoformat(),
        "a": a["run"],
        "b": b["run"],
        "same_sample": same,
        "k": [ka, kb],
        "rows": rows,
        "cost_per_case": {"a": ca, "b": cb},
        "cost_by_role": {
            r: {"a": a["cost"]["by_role"].get(r), "b": b["cost"]["by_role"].get(r)} for r in roles
        },
        "prompt_changed": sorted(
            r
            for r in set(a["run"].get("prompt_sha256") or {})
            | set(b["run"].get("prompt_sha256") or {})
            if (a["run"].get("prompt_sha256") or {}).get(r)
            != (b["run"].get("prompt_sha256") or {}).get(r)
        ),
    }


def _d(x: dict[str, Any] | None) -> str:
    if not x or x["diff"] is None:
        return "–"
    ci = x["ci95"]
    s = f"{100 * x['diff']:+.1f} pts"
    return s + (f" ({100 * ci[0]:+.0f} to {100 * ci[1]:+.0f})" if ci else "")


def render_compare(c: dict[str, Any]) -> str:
    a, b = c["a"], c["b"]
    lines = [
        f"# Health check comparison: {a['label']} (A) vs {b['label']} (B)",
        "",
        f"A: model `{a['model']}` {a.get('model_per_role') or ''}; "
        f"B: model `{b['model']}` {b.get('model_per_role') or ''}.",
        f"Prompts changed: {', '.join(c['prompt_changed']) or 'none'}.",
        "Same sample: "
        + (
            "yes; differences are paired over shared alerts (bootstrap 95% CI)."
            if c["same_sample"]
            else "**no**; only the two summaries are shown."
        ),
        "",
    ]
    rows = []
    for r in c["rows"]:
        if "a_pass@1" in r:
            rows.append(
                [
                    r["metric"],
                    f"{_pct(r['a_pass@1'])} / {_pct(r['a_pass^k'])}",
                    f"{_pct(r['b_pass@1'])} / {_pct(r['b_pass^k'])}",
                    _d(r["paired_pass@1"]),
                    _d(r["paired_pass^k"]),
                ]
            )
        else:
            rows.append([r["metric"], _pct(r["a_mean"]), _pct(r["b_mean"]), _d(r["paired"]), "–"])
    k = c["k"]
    lines += [
        _table(
            ["Metric", f"A (@1 / ^{k[0]})", f"B (@1 / ^{k[1]})", "B − A, @1 / mean", "B − A, ^k"],
            rows,
        ),
        "",
    ]
    ca, cb = c["cost_per_case"]["a"], c["cost_per_case"]["b"]
    lines += [
        "## Cost per case",
        "",
        _table(
            ["", "A", "B"],
            [
                ["$", ca["cost_usd"], cb["cost_usd"]],
                ["turns", ca["turns"], cb["turns"]],
                ["wall s", ca["wall_s"], cb["wall_s"]],
            ],
        ),
        "",
    ]
    rows = []
    for role, d in c["cost_by_role"].items():
        da, db = d["a"] or {}, d["b"] or {}
        rows.append(
            [
                role,
                da.get("per_case_cost_usd", "–"),
                db.get("per_case_cost_usd", "–"),
                da.get("per_case_wall_s", "–"),
                db.get("per_case_wall_s", "–"),
                ", ".join(da.get("models") or []),
                ", ".join(db.get("models") or []),
            ]
        )
    lines += [
        _table(
            ["Agent", "$/case A", "$/case B", "Wall s A", "Wall s B", "Model A", "Model B"], rows
        ),
        "",
    ]
    return "\n".join(lines)
