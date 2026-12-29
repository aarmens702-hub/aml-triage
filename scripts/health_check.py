"""Product health check: code-graded investigation quality (docs/health-check.md).

    # 1. draw the sample (labels go to grading.json only; sample.json holds alert ids)
    nice -n 10 uv run python scripts/health_check.py sample --n-laundering 40 --n-clean 20 \
        --out-dir outputs/health/sample-s29
    # 2. run it K times through the workflow graph (subscription only; serial; resumable)
    nice -n 10 uv run python scripts/health_check.py run \
        --sample outputs/health/sample-s29/sample.json --run-dir outputs/health/runs/haiku-base \
        --repeats 3 [--limit 5] [--model-per-role verifier=sonnet,report_writer=sonnet]
    # 3. grade offline (the only step that reads grading.json)
    nice -n 10 uv run python scripts/health_check.py grade \
        --run-dir outputs/health/runs/haiku-base --grading outputs/health/sample-s29/grading.json
    # 4. compare two graded runs side by side
    nice -n 10 uv run python scripts/health_check.py compare outputs/health/runs/haiku-base \
        outputs/health/runs/sonnet-writer --out outputs/health/compare-base-vs-sonnet
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DATA = REPO / "data" / "processed"
OUT = REPO / "outputs"


def _sample(ns: argparse.Namespace) -> int:
    from aml_triage.evals.quality import sample as S

    exclude: set[int] = set()
    if ns.exclude:
        from aml_triage.agent.runner import load_sample as load_ids

        for p in map(Path, ns.exclude):
            if p.suffix == ".json":  # a health-check sample.json
                exclude |= set(S.load_sample(p)["alert_ids"])
            else:
                exclude |= set(load_ids(p))
    sample, grading = S.build(
        alerts_path=ns.alerts,
        typology_path=ns.typology,
        transactions_path=ns.transactions,
        map_path=ns.map,
        n_laundering=ns.n_laundering,
        n_clean=ns.n_clean,
        seed=ns.seed,
        max_ts=None if ns.max_ts.lower() == "none" else ns.max_ts,
        exclude=exclude,
    )
    sp, gp = S.write(sample, grading, ns.out_dir, force=ns.force)
    print(
        json.dumps(
            {
                "sample": str(sp),
                "grading": str(gp),
                "n_alerts": sample["n_alerts"],
                "n_laundering": grading["n_laundering"],
                "n_clean": grading["n_clean"],
                "laundering_by_pattern": grading["laundering_by_pattern"],
            },
            indent=1,
        )
    )
    return 0


def _run(ns: argparse.Namespace) -> int:
    import anyio

    from aml_triage.evals.quality import runner as R

    cfg = R.HealthRunConfig(
        sample=ns.sample.resolve(),
        run_dir=ns.run_dir.resolve(),
        repeats=ns.repeats,
        model=ns.model,
        model_per_role=R.parse_model_per_role(ns.model_per_role),
        limit=ns.limit,
        stop_at_utilization=ns.stop_at_utilization,
        label=ns.label,
    )
    hint = " ".join(shlex.quote(a) for a in ["python", "scripts/health_check.py", *sys.argv[1:]])
    stats = anyio.run(lambda: R.run_batch(cfg, resume_hint=hint))
    print(json.dumps(stats, indent=1))
    return 0 if not stats["stopped"] else 2


def _grade(ns: argparse.Namespace) -> int:
    from aml_triage.evals.quality import report as P

    judge = P.load_judge(ns.judge) if ns.judge else None
    rep = P.grade(ns.run_dir, ns.grading, k=ns.k, judge=judge, judge_kappa=ns.judge_kappa)
    jp, mp = P.write(rep, ns.out or ns.run_dir)
    print(
        json.dumps(
            {
                "report_json": str(jp),
                "report_md": str(mp),
                "n_runs": rep["n_runs"],
                "n_alerts_complete": rep["n_alerts_complete"],
            },
            indent=1,
        )
    )
    return 0


def _compare(ns: argparse.Namespace) -> int:
    from aml_triage.evals.quality import report as P

    def load(p: Path) -> dict:
        p = Path(p)
        return json.loads((p / "report.json" if p.is_dir() else p).read_text())

    c = P.compare(load(ns.a), load(ns.b))
    jp, mp = P.write(c, ns.out, stem="comparison")
    print(json.dumps({"comparison_json": str(jp), "comparison_md": str(mp)}, indent=1))
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sample", help="draw the sample (writes sample.json + grading.json)")
    s.add_argument("--n-laundering", type=int, default=40)
    s.add_argument("--n-clean", type=int, default=20)
    s.add_argument("--seed", type=int, default=29)
    s.add_argument(
        "--max-ts",
        default="2022-09-11 00:00",
        help="only alerts strictly before this time ('none' = no cut)",
    )
    s.add_argument(
        "--exclude", nargs="*", help="id files or sample.json files whose alerts must not be drawn"
    )
    s.add_argument("--alerts", type=Path, default=OUT / "alerts.parquet")
    s.add_argument("--typology", type=Path, default=DATA / "typology.parquet")
    s.add_argument("--transactions", type=Path, default=DATA / "transactions.parquet")
    s.add_argument("--map", type=Path, default=DATA / "agent_tx_map.parquet")
    s.add_argument("--out-dir", type=Path, default=OUT / "health" / "sample")
    s.add_argument("--force", action="store_true", help="replace an existing sample")
    s.set_defaults(fn=_sample)

    r = sub.add_parser("run", help="run the sample through the workflow graph")
    r.add_argument("--sample", type=Path, required=True, help="sample.json (alert ids only)")
    r.add_argument("--run-dir", type=Path, required=True)
    r.add_argument("--repeats", type=int, default=3, help="K repeats per alert (pass^K)")
    r.add_argument("--model", default="haiku", help="model for every role without an override")
    r.add_argument(
        "--model-per-role", action="append", help="role=model[,role=model]; e.g. verifier=sonnet"
    )
    r.add_argument("--limit", type=int, help="run at most this many (alert, repeat) this session")
    r.add_argument("--stop-at-utilization", type=float, default=0.95)
    r.add_argument("--label", help="run name shown in the report (default: the run dir name)")
    r.set_defaults(fn=_run)

    g = sub.add_parser("grade", help="grade a run offline against grading.json")
    g.add_argument("--run-dir", type=Path, required=True)
    g.add_argument("--grading", type=Path, required=True)
    g.add_argument("--k", type=int, help="pass^k (default: the run's repeats)")
    g.add_argument("--out", type=Path, help="report dir (default: the run dir)")
    g.add_argument("--judge", help="narrative judge hook, module:function (off by default)")
    g.add_argument("--judge-kappa", type=float, help="the judge's kappa vs your own labels")
    g.set_defaults(fn=_grade)

    c = sub.add_parser("compare", help="two graded runs side by side (B minus A)")
    c.add_argument("a", type=Path, help="run dir or report.json of A")
    c.add_argument("b", type=Path, help="run dir or report.json of B")
    c.add_argument("--out", type=Path, required=True)
    c.set_defaults(fn=_compare)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ns = parse_args(argv)
    return ns.fn(ns)


if __name__ == "__main__":
    sys.exit(main())
