"""Figures for the headroom-test write-up (docs/archive/headroom-audit.md).

Visualisations of the two pre-specified metrics only (analysis plan, "Primary metric"):
1. ROC curves of the two frozen scores on the frozen 200-alert sample (AUROC is a planned metric).
2. FP cleared vs TP lost, the sweep behind the planned "FP cleared at <= 2% TP lost" metric.

No new analysis. The script reads the frozen report (outputs/headroom_report.json) and the inputs
that report names (alerts, sample, agent runs, re-ranker scores). It scores alerts with the same
code the frozen analysis used (aml_triage.analysis), then checks that its point estimates equal the
report's numbers before drawing anything. All CIs shown are copied from the report.

Usage (matplotlib is not a project dependency, so add it for this run only):
    nice -n 10 ~/.local/bin/uv run --with matplotlib python scripts/make_headroom_figures.py
Writes docs/archive/figures/headroom_roc.{png,svg} and
docs/archive/figures/headroom_fp_vs_tp.{png,svg}.
"""

import argparse
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

from aml_triage.analysis import (  # noqa: E402
    MODE_PAST,
    agent_view,
    auroc,
    fp_cleared_at_tp_loss,
    load_runs,
)
from aml_triage.sample import load_alert_labels, load_sample  # noqa: E402

# Reference palette (dataviz skill, light mode): categorical slots 1 and 2, recessive ink.
SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK_2 = "#52514e"
GRID = "#e4e3df"
C_RERANKER = "#2a78d6"  # slot 1, blue
C_AGENT = "#eb6834"  # slot 2, orange
C_REF = "#8a8984"  # chance line / reference marks

plt.rcParams.update(
    {
        "font.family": "sans-serif",
        "font.size": 10,
        "axes.edgecolor": INK_2,
        "axes.labelcolor": INK,
        "axes.titlecolor": INK,
        "xtick.color": INK_2,
        "ytick.color": INK_2,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "figure.facecolor": SURFACE,
        "axes.facecolor": SURFACE,
        "savefig.facecolor": SURFACE,
        "svg.fonttype": "none",
    }
)


def load_scores(report: dict) -> dict:
    inp = report["inputs"]
    labels_df = load_alert_labels(inp["alerts"])
    labels = dict(zip(labels_df["edge_id"].to_list(), labels_df["label"].to_list(), strict=True))
    sample = load_sample(inp["sample"])
    tp_ids = sorted(i for i in sample["ids"] if labels[i] == 1)
    fp_ids = sorted(i for i in sample["ids"] if labels[i] == 0)

    runs = load_runs(inp["runs"])
    ag_tp = agent_view(runs, tp_ids, MODE_PAST, 0)
    ag_fp = agent_view(runs, fp_ids, MODE_PAST, 0)

    import polars as pl

    rr = pl.read_parquet(inp["reranker"])
    id_col = "edge_id" if "edge_id" in rr.columns else "alert_id"
    rmap = dict(zip(rr[id_col].cast(pl.Int64).to_list(), rr["score"].to_list(), strict=True))
    return {
        "agent": (ag_tp["scores"], ag_fp["scores"]),
        "reranker": (
            np.array([rmap[i] for i in tp_ids], dtype=float),
            np.array([rmap[i] for i in fp_ids], dtype=float),
        ),
        "agent_decisions": (ag_tp["decisions"], ag_fp["decisions"]),
    }


def check_against_report(report: dict, scores: dict) -> None:
    """Refuse to draw if the recomputed point estimates differ from the frozen report."""
    for m in ("agent", "reranker"):
        s_tp, s_fp = scores[m]
        rep = report["methods"][m]
        pt = fp_cleared_at_tp_loss(s_tp, s_fp)
        assert pt["fp_cleared"] == rep["fp_cleared"]["fp_cleared"], m
        assert pt["tp_cleared"] == rep["fp_cleared"]["tp_cleared"], m
        assert abs(auroc(s_tp, s_fp) - rep["auroc"]["value"]) < 1e-9, m
    d_tp, d_fp = scores["agent_decisions"]
    op = report["methods"]["agent"]["decision_operating_point"]
    assert sum(d == "clear" for d in d_tp) == op["tp_cleared"]
    assert sum(d == "clear" for d in d_fp) == op["fp_cleared"]


def roc_points(s_tp: np.ndarray, s_fp: np.ndarray):
    """(FPR, TPR) for "flag if s >= t" over every distinct score; ties move diagonally."""
    ts = np.unique(np.concatenate([s_tp, s_fp]))[::-1]
    fpr = [0.0] + [float((s_fp >= t).mean()) for t in ts]
    tpr = [0.0] + [float((s_tp >= t).mean()) for t in ts]
    return np.array(fpr), np.array(tpr)


def clear_sweep(s_tp: np.ndarray, s_fp: np.ndarray):
    """(share of TPs cleared, share of FPs cleared) for "clear if s < t" over every distinct t."""
    ts = np.concatenate([np.unique(np.concatenate([s_tp, s_fp])), [np.inf]])
    tp = [0.0] + [float((s_tp < t).mean()) for t in ts]
    fp = [0.0] + [float((s_fp < t).mean()) for t in ts]
    return np.array(tp), np.array(fp)


def _style(ax):
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def _save(fig, out_dir: Path, stem: str) -> None:
    for ext in ("png", "svg"):
        fig.savefig(out_dir / f"{stem}.{ext}", dpi=200, bbox_inches="tight")
    plt.close(fig)


def fig_roc(report: dict, scores: dict, out_dir: Path) -> None:
    fig, ax = plt.subplots(figsize=(4.6, 4.4))
    _style(ax)
    ax.plot([0, 1], [0, 1], color=C_REF, linewidth=1, linestyle=(0, (4, 3)), zorder=1)
    ax.text(0.86, 0.79, "chance", color=INK_2, fontsize=8, rotation=45)
    for m, name, color in (
        ("reranker", "Re-ranker", C_RERANKER),
        ("agent", "Agent (Haiku)", C_AGENT),
    ):
        fpr, tpr = roc_points(*scores[m])
        a = report["methods"][m]["auroc"]
        lo, hi = a["ci95"]
        ax.plot(
            fpr,
            tpr,
            color=color,
            linewidth=2,
            label=f"{name}  AUROC {a['value']:.3f} [{lo:.3f}, {hi:.3f}]",
            zorder=3,
        )
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1.01)
    ax.set_xlabel("False positives flagged (share of 100)")
    ax.set_ylabel("True positives flagged (share of 100)")
    ax.set_title("ROC of the two frozen scores, 200-alert sample", fontsize=10, loc="left")
    ax.legend(loc="lower right", frameon=False, fontsize=8, labelcolor=INK)
    fig.text(
        0.0,
        -0.04,
        "Visualisation of the pre-specified AUROC metric. 95% CIs from the frozen report "
        "(2,000 within-class bootstrap resamples).",
        fontsize=7,
        color=INK_2,
        wrap=True,
    )
    _save(fig, out_dir, "headroom_roc")


def fig_fp_vs_tp(report: dict, scores: dict, out_dir: Path) -> None:
    fig, ax = plt.subplots(figsize=(5.6, 4.2))
    _style(ax)
    x_max = 0.20
    # Pre-specified reference lines: the 2-TP limit and the 15% kill bar.
    ax.axvline(0.02, color=C_REF, linewidth=1, linestyle=(0, (4, 3)), zorder=1)
    ax.text(0.022, 0.97, "2% TP lost\n(plan limit)", color=INK_2, fontsize=7.5, va="top")
    ax.axhline(0.15, color=C_REF, linewidth=1, linestyle=(0, (1, 2)), zorder=1)
    ax.text(x_max * 0.99, 0.155, "15% kill bar", color=INK_2, fontsize=7.5, ha="right")

    for m, name, color in (
        ("reranker", "Re-ranker", C_RERANKER),
        ("agent", "Agent (Haiku), p_laundering", C_AGENT),
    ):
        tp, fp = clear_sweep(*scores[m])
        ax.step(tp, fp, where="post", color=color, linewidth=2, label=name, zorder=3)
        r = report["methods"][m]["fp_cleared"]
        x = r["tp_cleared"] / r["n_tp"]
        y = r["fp_cleared_share"]
        lo, hi = r["ci95"]
        ax.errorbar(
            x,
            y,
            yerr=[[y - lo], [hi - y]],
            fmt="o",
            color=color,
            markersize=7,
            markeredgecolor=SURFACE,
            markeredgewidth=2,
            elinewidth=1.2,
            capsize=3,
            zorder=4,
        )
        ax.annotate(
            f"{name.split(',')[0]}: {y:.0%} of FPs cleared\n95% CI [{lo:.0%}, {hi:.0%}]",
            (x, y),
            xytext=(0.045, 0.32 if m == "agent" else 0.50),
            textcoords="data",
            fontsize=8,
            color=INK,
            va="center",
            arrowprops={
                "arrowstyle": "-",
                "color": INK_2,
                "linewidth": 0.8,
                "shrinkA": 2,
                "shrinkB": 5,
            },
        )

    op = report["methods"]["agent"]["decision_operating_point"]
    ax.plot(
        op["tp_cleared_share"],
        op["fp_cleared_share"],
        marker="D",
        markersize=7,
        color=SURFACE,
        markeredgecolor=C_AGENT,
        markeredgewidth=2,
        linestyle="none",
        label="Agent binary decision",
        zorder=4,
    )
    ax.annotate(
        f"clears {op['fp_cleared']} FPs and {op['tp_cleared']} TPs",
        (op["tp_cleared_share"], op["fp_cleared_share"]),
        xytext=(8, -16),
        textcoords="offset points",
        fontsize=8,
        color=INK,
        ha="left",
    )

    ax.set_xlim(0, x_max)
    ax.set_ylim(0, 1.0)
    ax.set_xticks([0, 0.02, 0.05, 0.10, 0.15, 0.20])
    ax.xaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0, decimals=0))
    ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0, decimals=0))
    ax.set_xlabel("True positives cleared (of 100)")
    ax.set_ylabel("False positives cleared (of 100)")
    ax.set_title(
        "False alarms cleared vs true cases lost, 200-alert sample", fontsize=10, loc="left"
    )
    ax.legend(loc="upper right", bbox_to_anchor=(1.0, 0.86), frameon=False, fontsize=8)
    fig.text(
        0.0,
        -0.05,
        "Sweep of 'clear if score < t', the pre-specified primary metric. Dots = frozen values at "
        "<= 2 TPs cleared, bars = their 95% bootstrap CIs from the report. Diamond = the agent's "
        "clear/escalate output. x-axis cut at 20%.",
        fontsize=7,
        color=INK_2,
        wrap=True,
    )
    _save(fig, out_dir, "headroom_fp_vs_tp")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--report", type=Path, default=Path("outputs/headroom_report.json"))
    p.add_argument("--out-dir", type=Path, default=Path("docs/archive/figures"))
    args = p.parse_args(argv)

    report = json.loads(args.report.read_text())
    scores = load_scores(report)
    check_against_report(report, scores)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    fig_roc(report, scores, args.out_dir)
    fig_fp_vs_tp(report, scores, args.out_dir)
    print(f"point estimates match {args.report}; wrote figures to {args.out_dir}")


if __name__ == "__main__":
    main()
