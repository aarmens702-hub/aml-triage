"""Headroom-test analysis, implementing the frozen plan
(docs/archive/analysis-plan.md, 2026-12-13). Nothing here goes beyond that plan; every
choice the plan leaves open is a named constant or a documented rule below.

Scores: higher = more likely laundering. Clearing rule: clear an alert if s < t.

Primary metric, "FP cleared at <= 2% TP lost": with k = floor(0.02 * n_TP) TPs allowed to be
cleared, the largest t with #{TP: s < t} <= k is t* = the (k+1)-th smallest TP score (any larger t
clears >= k+1 TPs). FP cleared = #{FP: s < t*} / n_FP. Ties: an alert whose score equals t* is NOT
cleared, so tied TPs can make fewer than k TPs cleared, and FPs tied with t* stay escalated. If
n_TP <= k, t* = +inf and every FP with a finite score is cleared.

Agent score: p_laundering of the agent's past-only run 0 ("mean over runs" with one run). The
binary decision of the same run is also reported as a single operating point (not used by the
decision rules).

Missing / failed agent runs: a run is valid only if it has no error and its output has
decision in {clear, escalate} and 0 <= p_laundering <= 1. A missing or failed run is treated as
"escalate" (score +inf, never cleared), the way an alert would go to a human if the agent fails.
Every missing or failed run is counted and listed; none is dropped. If one (alert, mode, run) has
several records (e.g. retries), the first valid one in file order is used and the extras counted.

AUROC: P(s_TP > s_FP) + 0.5 * P(s_TP = s_FP) (Mann-Whitney, ties count half).

Bootstrap: 2,000 resamples, seed 13, resampling alerts with replacement within class (TPs and FPs
separately, so each resample has 100 + 100). The same resample indices are used for every method.
95% CIs are percentile intervals (2.5th and 97.5th percentiles).

Decision rules (point estimates, as written in the plan):
- KILL (agent too weak): agent FP cleared < 15%.
- KILL (no added value): re-ranker FP cleared >= agent FP cleared - 5 points.
- FLAG (leakage / tool bug; Amendment 2, inspect by hand): on the 50-alert subset,
  |FP_all - FP_past| / FP_past > 50%, where
  both use run 0 and the same metric with k = floor(0.02 * 25) = 0 TPs lost. If FP_past = 0 the
  relative difference is 0 when FP_all = 0 and infinite otherwise.
- FLAG (not kill): decisions flip on > 15% of the 50-alert subset across past-only runs 0, 1, 2.
  An alert "flips" if its three decisions are not all equal. An alert missing any of the three
  runs counts as unstable (the share is reported with and without these).
- GO if no kill rule fires and every rule could be evaluated; INCOMPLETE if no kill rule fires but
  some rule could not be evaluated (its inputs are missing).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# ---- constants from the plan ---------------------------------------------------------------
MAX_TP_LOST_FRAC = 0.02
N_BOOT = 2000
BOOT_SEED = 13
CI_LEVEL = 0.95
KILL_AGENT_MIN_FP_CLEARED = 0.15
KILL_RERANKER_MARGIN = 0.05
KILL_LEAKAGE_REL_DIFF = 0.50
FLAG_FLIP_SHARE = 0.15
N_REPEAT_RUNS = 3

MODE_PAST = "past"
MODE_ALL = "all"
DECISIONS = ("clear", "escalate")
_EPS_DIGITS = 9  # comparisons of shares are rounded to this many digits (float noise only)


# ---- metrics ------------------------------------------------------------------------------
def max_tp_lost(n_tp: int, frac: float = MAX_TP_LOST_FRAC) -> int:
    """Number of TPs allowed to be cleared: floor(frac * n_tp) (100 -> 2, 25 -> 0)."""
    return int(math.floor(frac * n_tp + 1e-9))


def _check_scores(s: np.ndarray, name: str) -> np.ndarray:
    s = np.asarray(s, dtype=float)
    if s.ndim != 1 or len(s) == 0:
        raise ValueError(f"{name} must be a non-empty 1-D array")
    if np.isnan(s).any():
        raise ValueError(f"{name} has NaN scores; encode missing as +inf (never cleared)")
    return s


def fp_cleared_at_tp_loss(s_tp, s_fp, k: int | None = None) -> dict:
    """Share of FPs cleared by "clear if s < t" at the largest t clearing <= k TPs."""
    s_tp = _check_scores(s_tp, "s_tp")
    s_fp = _check_scores(s_fp, "s_fp")
    k = max_tp_lost(len(s_tp)) if k is None else int(k)
    srt = np.sort(s_tp)
    t = float(srt[k]) if k < len(srt) else math.inf
    tp_cleared = int((s_tp < t).sum())
    fp_cleared = int((s_fp < t).sum())
    return {
        "threshold": t,
        "max_tp_lost": k,
        "tp_cleared": tp_cleared,
        "fp_cleared": fp_cleared,
        "n_tp": len(s_tp),
        "n_fp": len(s_fp),
        "fp_cleared_share": fp_cleared / len(s_fp),
    }


def auroc(s_tp, s_fp) -> float:
    s_tp = _check_scores(s_tp, "s_tp")
    s_fp = _check_scores(s_fp, "s_fp")
    gt = (s_tp[:, None] > s_fp[None, :]).sum()
    eq = (s_tp[:, None] == s_fp[None, :]).sum()
    return float((gt + 0.5 * eq) / (len(s_tp) * len(s_fp)))


def _fp_cleared_batch(tp: np.ndarray, fp: np.ndarray, k: int) -> np.ndarray:
    """Row-wise fp_cleared_share for (B, n_tp) and (B, n_fp) score matrices."""
    if k < tp.shape[1]:
        t = np.partition(tp, k, axis=1)[:, k]
    else:
        t = np.full(tp.shape[0], np.inf)
    return (fp < t[:, None]).mean(axis=1)


def _auroc_batch(tp: np.ndarray, fp: np.ndarray) -> np.ndarray:
    out = np.empty(tp.shape[0])
    for b in range(tp.shape[0]):  # 100 x 100 per resample; a loop keeps memory flat
        gt = (tp[b][:, None] > fp[b][None, :]).sum()
        eq = (tp[b][:, None] == fp[b][None, :]).sum()
        out[b] = (gt + 0.5 * eq) / (tp.shape[1] * fp.shape[1])
    return out


@dataclass
class BootIndex:
    tp: np.ndarray  # (B, n_tp)
    fp: np.ndarray  # (B, n_fp)


def bootstrap_indices(n_tp: int, n_fp: int, n_boot: int = N_BOOT, seed: int = BOOT_SEED):
    """Within-class resample indices, shared by every method (draw TPs, then FPs)."""
    rng = np.random.default_rng(seed)
    return BootIndex(
        tp=rng.integers(0, n_tp, size=(n_boot, n_tp)),
        fp=rng.integers(0, n_fp, size=(n_boot, n_fp)),
    )


def _ci(x: np.ndarray, level: float = CI_LEVEL) -> list[float]:
    a = (1 - level) / 2
    return [float(np.quantile(x, a)), float(np.quantile(x, 1 - a))]


def evaluate_scores(s_tp, s_fp, boot: BootIndex | None = None, k: int | None = None) -> dict:
    """Point estimates and bootstrap CIs of FP cleared (at <= k TPs lost) and AUROC."""
    s_tp = _check_scores(s_tp, "s_tp")
    s_fp = _check_scores(s_fp, "s_fp")
    k = max_tp_lost(len(s_tp)) if k is None else int(k)
    boot = boot or bootstrap_indices(len(s_tp), len(s_fp))
    tp_b, fp_b = s_tp[boot.tp], s_fp[boot.fp]
    fp_dist = _fp_cleared_batch(tp_b, fp_b, k)
    auc_dist = _auroc_batch(tp_b, fp_b)
    point = fp_cleared_at_tp_loss(s_tp, s_fp, k)
    return {
        "fp_cleared": {**point, "ci95": _ci(fp_dist)},
        "auroc": {"value": auroc(s_tp, s_fp), "ci95": _ci(auc_dist)},
        "n_boot": int(boot.tp.shape[0]),
    }


def decision_operating_point(dec_tp: list[str], dec_fp: list[str]) -> dict:
    """The agent's binary decision as one operating point (missing = escalate)."""
    tp_lost = sum(d == "clear" for d in dec_tp)
    fp_cleared = sum(d == "clear" for d in dec_fp)
    k = max_tp_lost(len(dec_tp))
    return {
        "tp_cleared": tp_lost,
        "tp_cleared_share": tp_lost / len(dec_tp),
        "fp_cleared": fp_cleared,
        "fp_cleared_share": fp_cleared / len(dec_fp),
        "within_tp_loss_limit": tp_lost <= k,
        "max_tp_lost": k,
    }


# ---- agent runs ---------------------------------------------------------------------------
@dataclass
class Runs:
    """Valid runs keyed by (alert_id, mode, run_idx), plus everything that went wrong."""

    valid: dict[tuple[int, str, int], dict] = field(default_factory=dict)
    failed: list[dict] = field(default_factory=list)  # records present but unusable
    duplicates: list[dict] = field(default_factory=list)  # extra records for a used key
    n_lines: int = 0

    def get(self, alert_id: int, mode: str, run_idx: int) -> dict | None:
        return self.valid.get((int(alert_id), mode, int(run_idx)))


def _first(rec: dict, keys: tuple[str, ...]):
    for k in keys:
        if k in rec and rec[k] is not None:
            return rec[k]
    return None


def _error_of(rec: dict) -> str | None:
    if rec.get("ok") is False:
        return "ok=false"
    for k, v in rec.items():
        if k.lower().startswith("error") and v not in (None, "", False, [], {}):
            return f"{k}={str(v)[:200]}"
    return None


def parse_run_record(rec: dict) -> tuple[tuple[int, str, int] | None, dict | None, str | None]:
    """Return (key, parsed, problem). parsed has decision and p_laundering if valid."""
    aid = _first(rec, ("alert_id", "edge_id"))
    run_idx = _first(rec, ("run_idx", "run"))
    mode = rec.get("mode")
    try:
        key = (int(aid), str(mode), int(run_idx))
    except (TypeError, ValueError):
        return None, None, f"missing/invalid alert_id, run_idx or mode: {str(rec)[:200]}"
    if mode not in (MODE_PAST, MODE_ALL):
        return key, None, f"mode must be 'past' or 'all', got {mode!r}"
    err = _error_of(rec)
    if err:
        return key, None, err
    out = rec.get("output")
    if isinstance(out, str):
        try:
            out = json.loads(out)
        except json.JSONDecodeError:
            return key, None, "output is not valid JSON"
    if not isinstance(out, dict):
        return key, None, "no output object"
    dec = out.get("decision")
    if dec not in DECISIONS:
        return key, None, f"invalid decision {dec!r}"
    p = out.get("p_laundering")
    if isinstance(p, bool) or not isinstance(p, int | float) or not (0.0 <= float(p) <= 1.0):
        return key, None, f"invalid p_laundering {p!r}"
    if math.isnan(float(p)):
        return key, None, "p_laundering is NaN"
    return key, {"decision": dec, "p_laundering": float(p)}, None


def load_runs(path: str | Path | None) -> Runs:
    runs = Runs()
    if path is None or not Path(path).exists():
        return runs
    with open(path) as fh:
        for lineno, line in enumerate(fh, 1):
            if not line.strip():
                continue
            runs.n_lines += 1
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                runs.failed.append({"line": lineno, "key": None, "reason": "line is not JSON"})
                continue
            if not isinstance(rec, dict):
                runs.failed.append({"line": lineno, "key": None, "reason": "line is not an object"})
                continue
            key, parsed, problem = parse_run_record(rec)
            if problem:
                runs.failed.append({"line": lineno, "key": key, "reason": problem})
            elif key in runs.valid:
                runs.duplicates.append({"line": lineno, "key": key})
            else:
                runs.valid[key] = {**parsed, "line": lineno}
    return runs


def agent_view(runs: Runs, ids: list[int], mode: str, run_idx: int) -> dict:
    """Scores and decisions for ids; missing/failed runs become +inf / escalate and are listed."""
    scores, decisions, missing = [], [], []
    failed_by_key: dict = {}
    for f in runs.failed:
        if f["key"] is not None:
            failed_by_key.setdefault(f["key"], []).append(f["reason"])
    for i in ids:
        r = runs.get(i, mode, run_idx)
        if r is None:
            key = (int(i), mode, int(run_idx))
            reasons = failed_by_key.get(key)
            missing.append(
                {
                    "alert_id": int(i),
                    "mode": mode,
                    "run_idx": int(run_idx),
                    "reason": "; ".join(reasons) if reasons else "no record",
                }
            )
            scores.append(math.inf)
            decisions.append("escalate")
        else:
            scores.append(r["p_laundering"])
            decisions.append(r["decision"])
    return {"scores": np.array(scores, dtype=float), "decisions": decisions, "missing": missing}


# ---- decision rules -----------------------------------------------------------------------
def _r(x: float) -> float:
    return round(float(x), _EPS_DIGITS)


def rule_agent_min(agent_fp: float | None) -> dict:
    if agent_fp is None:
        return {"evaluated": False, "fires": None, "reason": "no agent scores"}
    fires = _r(agent_fp) < _r(KILL_AGENT_MIN_FP_CLEARED)
    return {
        "evaluated": True,
        "fires": bool(fires),
        "detail": f"agent FP cleared {agent_fp:.1%} vs kill below {KILL_AGENT_MIN_FP_CLEARED:.0%}",
    }


def rule_reranker(agent_fp: float | None, reranker_fp: float | None) -> dict:
    if agent_fp is None or reranker_fp is None:
        return {"evaluated": False, "fires": None, "reason": "agent or re-ranker scores missing"}
    fires = _r(reranker_fp) >= _r(agent_fp - KILL_RERANKER_MARGIN)
    return {
        "evaluated": True,
        "fires": bool(fires),
        "detail": (
            f"re-ranker {reranker_fp:.1%} vs agent {agent_fp:.1%} - "
            f"{KILL_RERANKER_MARGIN * 100:.0f} pts = {agent_fp - KILL_RERANKER_MARGIN:.1%}"
        ),
    }


def leakage_rel_diff(fp_past: float, fp_all: float) -> float:
    if _r(fp_past) == 0:
        return 0.0 if _r(fp_all) == 0 else math.inf
    return abs(fp_all - fp_past) / fp_past


def rule_leakage(fp_past: float | None, fp_all: float | None) -> dict:
    if fp_past is None or fp_all is None:
        return {"evaluated": False, "fires": None, "reason": "subset past or all-data runs missing"}
    rel = leakage_rel_diff(fp_past, fp_all)
    fires = _r(rel) > _r(KILL_LEAKAGE_REL_DIFF)
    return {
        "evaluated": True,
        "fires": bool(fires),
        "relative_difference": rel,
        "detail": (
            f"subset FP cleared past-only {fp_past:.1%} vs all-data {fp_all:.1%}: "
            f"relative difference {rel:.1%} (kill above {KILL_LEAKAGE_REL_DIFF:.0%})"
        ),
    }


def flip_stats(runs: Runs, subset_ids: list[int], n_runs: int = N_REPEAT_RUNS) -> dict:
    flipped, incomplete, stable = [], [], 0
    for i in subset_ids:
        decs = [runs.get(i, MODE_PAST, r) for r in range(n_runs)]
        if any(d is None for d in decs):
            incomplete.append(int(i))
        elif len({d["decision"] for d in decs}) > 1:
            flipped.append(int(i))
        else:
            stable += 1
    n = len(subset_ids)
    complete = n - len(incomplete)
    return {
        "n_subset": n,
        "flipped": flipped,
        "incomplete": incomplete,
        "stable": stable,
        "share_flipped_counting_missing": (len(flipped) + len(incomplete)) / n if n else None,
        "share_flipped_complete_only": len(flipped) / complete if complete else None,
    }


def rule_flip(stats: dict, any_repeat_runs: bool) -> dict:
    if not any_repeat_runs:
        return {"evaluated": False, "fires": None, "reason": "no repeat runs (run_idx 1, 2)"}
    share = stats["share_flipped_counting_missing"]
    fires = _r(share) > _r(FLAG_FLIP_SHARE)
    return {
        "evaluated": True,
        "fires": bool(fires),
        "detail": (
            f"{len(stats['flipped'])} flipped + {len(stats['incomplete'])} with a missing run "
            f"of {stats['n_subset']} = {share:.1%} (flag above {FLAG_FLIP_SHARE:.0%})"
        ),
    }


def verdict(rules: dict) -> dict:
    # Amendment 2: the leakage check is a flag (inspect tool logs by hand), not an automatic kill,
    # because on 25 TPs "<= 2% lost" allows zero misses and one noisy run could fire it.
    kills = [k for k in ("kill_agent_min", "kill_reranker") if rules[k]["fires"]]
    unevaluated = [k for k, v in rules.items() if not v["evaluated"]]
    flags = [k for k in ("flag_flip", "flag_leakage") if rules[k]["fires"]]
    flagged = bool(flags)
    if kills:
        status = "KILL"
    elif any(k.startswith("kill") or k == "flag_leakage" for k in unevaluated):
        status = "INCOMPLETE"
    else:
        status = "GO"
    return {
        "status": status,
        "kill_rules_fired": kills,
        "flag": flagged,
        "flags_fired": flags,
        "not_evaluated": unevaluated,
    }


# ---- whole analysis -----------------------------------------------------------------------
def run_analysis(
    labels: dict[int, int],
    sample_ids: list[int],
    subset_ids: list[int],
    runs: Runs,
    reranker_scores: dict[int, float] | None,
    n_boot: int = N_BOOT,
    seed: int = BOOT_SEED,
) -> dict:
    """labels: alert_id -> 0/1 for (at least) every sampled alert."""
    miss = [i for i in sample_ids if i not in labels]
    if miss:
        raise ValueError(f"{len(miss)} sampled alerts have no label, e.g. {miss[:5]}")
    tp_ids = sorted(i for i in sample_ids if labels[i] == 1)
    fp_ids = sorted(i for i in sample_ids if labels[i] == 0)
    sub_tp = sorted(i for i in subset_ids if labels[i] == 1)
    sub_fp = sorted(i for i in subset_ids if labels[i] == 0)
    if not set(subset_ids) <= set(sample_ids):
        raise ValueError("subset contains alerts outside the sample")
    boot = bootstrap_indices(len(tp_ids), len(fp_ids), n_boot=n_boot, seed=seed)

    sample_set = set(sample_ids)
    unexpected = sorted({k[0] for k in runs.valid if k[0] not in sample_set})

    report: dict = {
        "plan": "docs/analysis-plan.md (frozen 2026-12-13)",
        "n_tp": len(tp_ids),
        "n_fp": len(fp_ids),
        "subset": {"n_tp": len(sub_tp), "n_fp": len(sub_fp)},
        "sample_as_planned": (len(tp_ids), len(fp_ids), len(sub_tp), len(sub_fp))
        == (100, 100, 25, 25),
        "max_tp_lost": max_tp_lost(len(tp_ids)),
        "bootstrap": {"n": n_boot, "seed": seed, "scheme": "within-class, percentile 95% CI"},
        "agent_score_definition": (
            "p_laundering of the past-only run 0 (mean over runs, with one run); missing or "
            "failed runs = escalate (score +inf, never cleared)"
        ),
        "runs_file": {
            "lines": runs.n_lines,
            "valid": len(runs.valid),
            "failed_records": runs.failed,
            "duplicate_records": [
                {"line": d["line"], "key": list(d["key"])} for d in runs.duplicates
            ],
            "valid_runs_for_unsampled_alerts": unexpected,
        },
        "methods": {},
    }

    # Agent, main run.
    have_main = any(runs.get(i, MODE_PAST, 0) is not None for i in sample_ids)
    agent_fp = None
    if have_main:
        a_tp = agent_view(runs, tp_ids, MODE_PAST, 0)
        a_fp = agent_view(runs, fp_ids, MODE_PAST, 0)
        res = evaluate_scores(a_tp["scores"], a_fp["scores"], boot)
        res["missing_runs"] = a_tp["missing"] + a_fp["missing"]
        res["n_missing"] = len(res["missing_runs"])
        res["decision_operating_point"] = decision_operating_point(
            a_tp["decisions"], a_fp["decisions"]
        )
        report["methods"]["agent"] = res
        agent_fp = res["fp_cleared"]["fp_cleared_share"]
    else:
        report["methods"]["agent"] = {"available": False, "n_missing": len(sample_ids)}

    # Re-ranker.
    rer_fp = None
    if reranker_scores is not None:
        missing_r = [i for i in sample_ids if i not in reranker_scores]
        s_tp = np.array([reranker_scores.get(i, math.inf) for i in tp_ids], dtype=float)
        s_fp = np.array([reranker_scores.get(i, math.inf) for i in fp_ids], dtype=float)
        res = evaluate_scores(s_tp, s_fp, boot)
        res["missing_alerts"] = missing_r
        res["n_missing"] = len(missing_r)
        report["methods"]["reranker"] = res
        rer_fp = res["fp_cleared"]["fp_cleared_share"]
    else:
        report["methods"]["reranker"] = {"available": False}

    # Leakage check on the subset (run 0, past vs all).
    k_sub = max_tp_lost(len(sub_tp))
    have_sub_past = any(runs.get(i, MODE_PAST, 0) is not None for i in subset_ids)
    have_sub_all = any(runs.get(i, MODE_ALL, 0) is not None for i in subset_ids)
    leak: dict = {"max_tp_lost": k_sub}
    fp_past = fp_all = None
    if have_sub_past and have_sub_all:
        for mode in (MODE_PAST, MODE_ALL):
            vt = agent_view(runs, sub_tp, mode, 0)
            vf = agent_view(runs, sub_fp, mode, 0)
            m = fp_cleared_at_tp_loss(vt["scores"], vf["scores"], k_sub)
            m["missing_runs"] = vt["missing"] + vf["missing"]
            m["n_missing"] = len(m["missing_runs"])
            leak[mode] = m
        fp_past = leak[MODE_PAST]["fp_cleared_share"]
        fp_all = leak[MODE_ALL]["fp_cleared_share"]
    report["leakage_check"] = leak

    # Repeat-run stability.
    flips = flip_stats(runs, subset_ids)
    any_repeat = any(
        runs.get(i, MODE_PAST, r) is not None for i in subset_ids for r in range(1, N_REPEAT_RUNS)
    )
    report["repeat_runs"] = flips

    rules = {
        "kill_agent_min": rule_agent_min(agent_fp),
        "kill_reranker": rule_reranker(agent_fp, rer_fp),
        "flag_leakage": rule_leakage(fp_past, fp_all),
        "flag_flip": rule_flip(flips, any_repeat),
    }
    report["rules"] = rules
    report["verdict"] = verdict(rules)
    return report


RULE_TEXT = {
    "kill_agent_min": "Kill: agent clears < 15% of FPs at <= 2% TP lost",
    "kill_reranker": "Kill (no added value): re-ranker FP cleared >= agent - 5 points",
    "flag_leakage": (
        "Flag (leakage, inspect by hand): subset past vs all-data FP cleared differ > 50% relative"
    ),
    "flag_flip": "Flag: decisions flip on > 15% of the subset across 3 runs",
}


def _fmt_ci(ci) -> str:
    return f"[{ci[0]:.1%}, {ci[1]:.1%}]"


def summary_lines(report: dict) -> list[str]:
    v = report["verdict"]
    head = v["status"]
    if v["kill_rules_fired"]:
        head += " (" + ", ".join(v["kill_rules_fired"]) + ")"
    if v["flag"]:
        head += " + FLAG (decision instability)"
    lines = [f"VERDICT: {head}"]
    for k, r in report["rules"].items():
        state = "not evaluated" if not r["evaluated"] else ("FIRES" if r["fires"] else "ok")
        lines.append(f"  [{state:>13}] {RULE_TEXT[k]} :: {r.get('detail', r.get('reason'))}")
    return lines


def to_markdown(report: dict) -> str:
    out = ["# Headroom test report", ""]
    out += [f"Plan: `{report['plan']}`. Only the analyses below count for go/kill.", ""]
    out += ["## Verdict", "", "```", *summary_lines(report), "```", ""]
    if not report.get("sample_as_planned", True):
        out += ["**Warning: the sample is not 100 TP / 100 FP with a 25 / 25 subset.**", ""]
    out += [
        "## Methods (main sample)",
        "",
        f"{report['n_tp']} TPs, {report['n_fp']} FPs; at most {report['max_tp_lost']} TPs cleared. "
        f"Bootstrap: {report['bootstrap']['n']} resamples, seed {report['bootstrap']['seed']}, "
        f"{report['bootstrap']['scheme']}.",
        "",
        "| Method | FP cleared (95% CI) | TPs cleared | threshold | AUROC (95% CI) | missing |",
        "|---|---|---|---|---|---|",
    ]
    for name, m in report["methods"].items():
        if m.get("available") is False:
            out.append(f"| {name} | not available | | | | {m.get('n_missing', '')} |")
            continue
        f, a = m["fp_cleared"], m["auroc"]
        out.append(
            f"| {name} | {f['fp_cleared_share']:.1%} {_fmt_ci(f['ci95'])} | {f['tp_cleared']} | "
            f"{f['threshold']:.4g} | {a['value']:.3f} [{a['ci95'][0]:.3f}, {a['ci95'][1]:.3f}] | "
            f"{m['n_missing']} |"
        )
    out += ["", f"Agent score: {report['agent_score_definition']}.", ""]
    ag = report["methods"].get("agent", {})
    if "decision_operating_point" in ag:
        d = ag["decision_operating_point"]
        out += [
            "Agent binary decision (single operating point, not used by the rules): "
            f"FP cleared {d['fp_cleared_share']:.1%}, TPs cleared {d['tp_cleared']} "
            f"({'within' if d['within_tp_loss_limit'] else 'OVER'} the "
            f"{d['max_tp_lost']}-TP limit).",
            "",
        ]
    lk = report["leakage_check"]
    out += ["## Leakage check (50-alert subset, run 0)", ""]
    if MODE_PAST in lk:
        for mode in (MODE_PAST, MODE_ALL):
            m = lk[mode]
            out.append(
                f"- {mode}: FP cleared {m['fp_cleared_share']:.1%} "
                f"({m['fp_cleared']}/{m['n_fp']}), TPs cleared {m['tp_cleared']} "
                f"(limit {m['max_tp_lost']}), missing runs {m['n_missing']}"
            )
    else:
        out.append("- not run")
    rr = report["repeat_runs"]
    out += [
        "",
        "## Repeat runs (subset, past-only runs 0-2)",
        "",
        f"- flipped: {len(rr['flipped'])}, missing a run: {len(rr['incomplete'])}, "
        f"stable: {rr['stable']} of {rr['n_subset']}",
        "",
        "## Missing and failed runs",
        "",
        f"- runs file lines: {report['runs_file']['lines']}, "
        f"valid: {report['runs_file']['valid']}, "
        f"failed records: {len(report['runs_file']['failed_records'])}, "
        f"duplicates ignored: {len(report['runs_file']['duplicate_records'])}",
    ]
    for name, m in report["methods"].items():
        lst = m.get("missing_runs") or m.get("missing_alerts") or []
        if lst:
            out.append(f"- {name}: {len(lst)} missing (treated as escalate / never cleared):")
            for x in lst:
                out.append(f"  - {x}")
    out.append("")
    return "\n".join(out)
