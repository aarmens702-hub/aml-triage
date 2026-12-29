"""Start the analyst workspace locally: the backend API plus the built UI (docs/workspace-app.md).

    cd ui && npm ci && npm run build && cd ..      # once, or pass --build
    nice -n 10 uv run python scripts/serve.py      # http://127.0.0.1:8765/

The default runner replays the recorded real cases in ui/public/cases/ as live events and calls
no model. ``--runner graph`` runs the LangGraph workflow for real (Claude subscription, minutes
per case); only use it on purpose. One investigation runs at a time; Ctrl-C stops everything.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UI = REPO / "ui"


def build_ui() -> None:
    npm = shutil.which("npm")
    if npm is None:
        sys.exit("npm not found; build the UI with `cd ui && npm ci && npm run build`")
    if not (UI / "node_modules").is_dir():
        subprocess.run([npm, "ci"], cwd=UI, check=True)
    subprocess.run([npm, "run", "build"], cwd=UI, check=True)


def make_runner(a: argparse.Namespace):
    from aml_triage.service.runners import ReplayRunner

    if a.runner == "replay":
        return ReplayRunner(speed=a.speed, review=a.review)
    # real runs: the workflow graph around the orchestrator (agent C's GraphEngine)
    from aml_triage.assistant.orchestrator import Orchestrator, OrchestratorConfig
    from aml_triage.service.runners import GraphRunner
    from aml_triage.workflow import GraphEngine

    sys.path.insert(0, str(REPO / "scripts"))
    from investigate import apply_config_args

    cfg = apply_config_args(OrchestratorConfig(model=a.model), a)
    if a.digest_key_file:
        cfg.digest_key_file = a.digest_key_file
    orch = Orchestrator(cfg)
    engine = GraphEngine(orch, review=a.review)
    return GraphRunner(engine, cases_root=orch.cfg.cases_root)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--host", default="127.0.0.1", help="bind address (keep it local)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--runner", choices=("replay", "graph"), default="replay")
    p.add_argument("--review", choices=("none", "optional", "required"), default="none")
    p.add_argument("--model", default="haiku", help="graph runner: model for every agent")
    p.add_argument("--digest-key-file", type=Path, help="graph runner: HMAC key for audit digests")
    sys.path.insert(0, str(REPO / "scripts"))
    from investigate import add_config_args  # --claims-first, --model-per-role, --vendor

    add_config_args(p)
    p.add_argument("--speed", type=float, default=4.0, help="replay speed-up (replay runner)")
    p.add_argument(
        "--review-timeout",
        type=float,
        default=None,
        help="seconds before a pending review escalates by default",
    )
    p.add_argument("--store", type=Path, default=REPO / "outputs" / "service")
    p.add_argument("--scores", type=Path, default=None, help="triage_scores.parquet")
    p.add_argument("--build", action="store_true", help="npm run build the UI first")
    p.add_argument("--no-ui", action="store_true", help="API only (use `npm run dev` for the UI)")
    a = p.parse_args(argv)

    if a.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"warning: binding {a.host}; the workspace has no login", file=sys.stderr)
    if a.build:
        build_ui()
    dist = UI / "dist"
    if not a.no_ui and not (dist / "index.html").exists():
        sys.exit("ui/dist is missing: run with --build, or `cd ui && npm run build`")

    import uvicorn

    from aml_triage.service.alert_queue import DEFAULT_SCORES, DEFAULT_TX, AlertQueue
    from aml_triage.service.app import create_app
    from aml_triage.service.runs import RunManager

    print("loading the triage queue…", file=sys.stderr)
    queue = AlertQueue.load(a.scores or DEFAULT_SCORES)
    manager = RunManager(
        make_runner(a), queue, a.store, review_timeout_s=a.review_timeout, tx_parquet=DEFAULT_TX
    )
    app = create_app(manager, ui_dist=None if a.no_ui else dist)
    print(
        f"workspace on http://{a.host}:{a.port}/  (runner={a.runner}, review={a.review}, "
        f"{len(queue.items)} alerts)",
        file=sys.stderr,
    )
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning", timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
