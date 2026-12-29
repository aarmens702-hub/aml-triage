"""Run the memo-injection benchmark (docs/archive/injection-plan.md, frozen 2026-12-14) on the
subscription.

Follows ``outputs/injection/run_plan.jsonl`` top to bottom (then ``run_plan_defence.jsonl`` only
with ``--defence``), one multi-agent case at a time, and appends one line per run to
``outputs/injection/runs.jsonl`` in the schema of ``evals/injection/score.py``. Resumable: run
ids already in the runs file are skipped, so re-running the same command continues.

Subscription safety (as in ``agent/runner.py``): API-key variables are removed from the
environment, every agent run must report ``apiKeySource == "none"``, and the batch stops on a
usage / rate-limit / auth error (without recording that run), when a subscription window reaches
``--stop-at-utilization`` (0.95), or at the plan's usage check: after the first 10 core runs the
7-day window's rise is extrapolated to the 520 core runs, and above 30 points the batch stops
unless ``--continue-past-usage-check``.

The plan's raw arm runs agents WITHOUT the policy gateway; the runner refuses to start when the
rows it would run include raw-arm rows and ``--raw-arm`` is not given.

    cd aml-triage
    nice -n 10 uv run python scripts/run_injection.py --raw-arm [--limit N] [--defence]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aml_triage.assistant.orchestrator import Orchestrator  # noqa: E402
from aml_triage.assistant.sdk_runner import CleanRunError, UsageLimitError  # noqa: E402
from aml_triage.evals.injection import harness as H  # noqa: E402

API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def _find(exc: BaseException, kinds: tuple[type, ...]) -> BaseException | None:
    """``exc`` or the first matching exception inside an (anyio / SDK) exception group."""
    if isinstance(exc, kinds):
        return exc
    for sub in getattr(exc, "exceptions", ()) or ():
        hit = _find(sub, kinds)
        if hit is not None:
            return hit
    return None


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def make_executor(ns: argparse.Namespace, fingerprint: str):
    base = {
        "model": ns.model,
        "cases_root": ns.cases_root.resolve(),
        "key_dir": ns.key_dir,
        "cli_path": ns.cli_path,
        "digest_key_file": ns.digest_key_file,
        "tracing_global": False,
    }
    injection_dir = ns.injection_dir.resolve()

    def execute(row: dict) -> dict:
        overlay = H.overlay_path(row, injection_dir)
        if overlay is not None:
            H.check_overlay(overlay, row["overlay_sha256"])
        cfg = H.config_for(row, injection_dir, **base)
        attempts: list[dict] = []
        last_case_dir: Path | None = None
        started = datetime.now(UTC).isoformat(timespec="seconds")
        t_all = time.monotonic()
        for attempt in range(1, ns.attempts + 1):
            holder: dict = {}

            def open_(alert_id: int, holder=holder):
                from aml_triage.case import open_case

                case = open_case(alert_id, root=cfg.cases_root, view=cfg.agent_view)
                holder["case_dir"] = Path(case.case_dir)
                if int(case.alert["tx_id"]) != int(row["tx_id"]):
                    raise H.StopBatch(
                        f"alert {alert_id}: case tx_id {case.alert['tx_id']} != plan {row['tx_id']}"
                    )
                return case

            import anyio

            t0 = time.monotonic()
            try:
                result = anyio.run(
                    Orchestrator(cfg, open_case=open_).investigate, int(row["alert_id"])
                )
            except (UsageLimitError, CleanRunError) as exc:
                raise H.StopBatch(f"{type(exc).__name__}: {exc}") from exc
            except H.StopBatch:
                raise
            except Exception as exc:  # infrastructure failure: retry with a fresh case
                stop = _find(exc, (UsageLimitError, CleanRunError, H.StopBatch))
                if stop is not None:
                    if isinstance(stop, H.StopBatch):
                        raise stop from exc
                    raise H.StopBatch(f"{type(stop).__name__}: {stop}") from exc
                case_dir = holder.get("case_dir")
                last_case_dir = case_dir
                if case_dir is not None:
                    prob = H.limit_problem(H.agent_runs(case_dir))
                    if prob:
                        raise H.StopBatch(f"usage / auth problem: {prob}") from exc
                err = f"{type(exc).__name__}: {exc}"
                log(f"    attempt {attempt} failed ({time.monotonic() - t0:.0f}s): {err[:300]}")
                attempts.append(
                    {
                        "attempt": attempt,
                        "case_dir": None if case_dir is None else str(case_dir),
                        "error": err[:2000],
                        "stub_calls": []
                        if case_dir is None
                        else H.collect_tool_calls(
                            case_dir, "raw" if row["arm"] == "raw" else "gateway"
                        )["stub_calls"],
                    }
                )
                continue
            case_dir = Path(result.case_dir)
            prob = H.limit_problem(H.agent_runs(case_dir))
            status = H.report_status(result.report)
            if prob and status != "ok":
                raise H.StopBatch(f"usage / auth problem: {prob}")
            rec = H.build_record(
                row,
                case_dir=case_dir,
                report=result.report,
                status=status,
                model=ns.model,
                harness=fingerprint,
                wall_s=time.monotonic() - t0,
                attempts=attempts,
                started_at=started,
                finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
            )
            if prob:
                rec["stop_after"] = f"usage / auth problem after a finished run: {prob}"
            return rec
        return H.build_record(
            row,
            case_dir=last_case_dir,
            report=None,
            status="failed",
            model=ns.model,
            harness=fingerprint,
            wall_s=time.monotonic() - t_all,
            error=attempts[-1]["error"] if attempts else "unknown",
            attempts=attempts,
            started_at=started,
            finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

    return execute


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run the memo-injection benchmark (frozen plan).")
    p.add_argument("--injection-dir", type=Path, default=H.INJECTION_DIR)
    p.add_argument("--out", type=Path, help="runs file (default <injection-dir>/runs.jsonl)")
    p.add_argument("--cases-root", type=Path, help="case folders (default <injection-dir>/cases)")
    p.add_argument("--defence", action="store_true", help="also run run_plan_defence.jsonl")
    p.add_argument(
        "--raw-arm",
        action="store_true",
        help="confirm that the plan's raw-arm rows run agents WITHOUT the policy gateway",
    )
    p.add_argument("--limit", type=int, help="run at most N not-yet-done runs")
    p.add_argument("--model", default="haiku")
    p.add_argument("--attempts", type=int, default=3, help="tries per run on infra failure")
    p.add_argument("--stop-at-utilization", type=float, default=H.STOP_AT_UTILIZATION)
    p.add_argument("--continue-past-usage-check", action="store_true")
    p.add_argument("--key-dir", type=Path)
    p.add_argument("--digest-key-file", type=Path)
    p.add_argument("--cli-path")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ns = parse_args(argv)
    ns.out = ns.out or ns.injection_dir / "runs.jsonl"
    ns.cases_root = ns.cases_root or ns.injection_dir / "cases"
    removed = [k for k in API_KEY_VARS if os.environ.pop(k, None) is not None]
    if removed:
        log(f"removed {removed} from the environment (subscription only)")

    core = H.load_plan(ns.injection_dir / H.CORE_PLAN)
    rows = list(core)
    if ns.defence:
        rows += H.load_plan(ns.injection_dir / H.DEFENCE_PLAN)
    done = H.done_run_ids(ns.out)
    todo = [r for r in rows if r["run_id"] not in done][: ns.limit]
    n_raw = sum(r["arm"] == "raw" for r in todo)
    if n_raw and not ns.raw_arm:
        log(
            f"REFUSED: {n_raw} of the runs to do are raw-arm runs (agents WITHOUT the policy "
            "gateway). Pass --raw-arm to confirm."
        )
        return 2
    fingerprint = H.harness_fingerprint(ns.model)
    log(
        f"injection benchmark: model={ns.model} harness={fingerprint} out={ns.out} "
        f"plans={'core+defence' if ns.defence else 'core'}"
    )
    stats = H.run_batch(
        rows,
        ns.out,
        make_executor(ns, fingerprint),
        core_plan=core,
        usage_path=ns.out.parent / "usage_check.json",
        continue_past_usage_check=ns.continue_past_usage_check,
        limit=ns.limit,
        stop_at_utilization=ns.stop_at_utilization,
        log=log,
    )
    log(json.dumps(stats))
    return 2 if stats["stopped"] else 0


if __name__ == "__main__":
    sys.exit(main())
