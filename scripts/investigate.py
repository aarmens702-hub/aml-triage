"""Investigate one alert with the Mailo v2 agent team (Claude Agent SDK, subscription only).

    nice -n 10 uv run python scripts/investigate.py --alert-id 812710 [--model haiku]
    nice -n 10 uv run python scripts/investigate.py --engine graph --alert-id 812710 [--review none]
    nice -n 10 uv run python scripts/investigate.py --engine graph --resume <case_id> \
        [--decision accept|escalate|low_priority|skip --approver <id>]
    # options: --claims-first, --model-per-role verifier=sonnet,report_writer=sonnet,
    #          --vendor http://127.0.0.1:8781,http://127.0.0.1:8782 (scripts/run_vendor.py serve)

``--engine legacy`` (the default for now) runs ``Orchestrator.investigate``; ``--engine graph``
runs the same steps as a checkpointed LangGraph workflow (docs/workflow.md).

Writes outputs/cases/<case_id>/report.json and report.md (plus runs/, audit.jsonl, traces.jsonl,
ledger/obligations.jsonl from the mandatory duty check, and case_close.json: the memory v2 graph
ingest and the case's episode).
The recommendation is escalate_for_review or low_priority_for_review; agents never clear, close
or file anything. See docs/assistant.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from aml_triage.assistant.orchestrator import (
    Orchestrator,
    OrchestratorConfig,
    VendorSettings,
    parse_model_per_role,
)


def add_config_args(p: argparse.ArgumentParser) -> None:
    """Options shared with scripts/serve.py's graph runner."""
    p.add_argument(
        "--claims-first", action="store_true", help="typed claims drafts (docs/claims.md)"
    )
    p.add_argument(
        "--typology-samples",
        type=int,
        default=3,
        help="claims-first: at most this many pattern specialist runs (self-consistency)",
    )
    p.add_argument(
        "--model-per-role",
        action="append",
        metavar="ROLE=MODEL,...",
        help="per-role model overrides, e.g. verifier=sonnet,report_writer=sonnet",
    )
    p.add_argument(
        "--vendor",
        metavar="AS_URL,VENDOR_URL",
        help="outside screening vendor over A2A (demo; scripts/run_vendor.py serve). Unset: the "
        "vendor_screen step records 'vendor screening unavailable' and never blocks",
    )


def apply_config_args(cfg: OrchestratorConfig, ns: argparse.Namespace) -> OrchestratorConfig:
    cfg.claims_first = bool(ns.claims_first)
    cfg.typology_samples = int(ns.typology_samples)
    cfg.model_per_role = parse_model_per_role(ns.model_per_role)
    if ns.vendor:
        cfg.vendor = VendorSettings.parse(ns.vendor)
    return cfg


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--alert-id", type=int, help="alert id (edge_id of the alert)")
    p.add_argument("--engine", choices=("legacy", "graph"), default="legacy")
    p.add_argument("--review", choices=("none", "optional", "required"), default="none",
                   help="graph engine: human review interrupt (default none)")  # fmt: skip
    p.add_argument("--resume", metavar="CASE_ID", help="graph engine: continue this case")
    p.add_argument("--decision", choices=("accept", "escalate", "low_priority", "skip"),
                   help="graph engine, with --resume: answer a pending human review")  # fmt: skip
    p.add_argument("--approver", help="who decided (with --decision)")
    p.add_argument("--note", default="", help="optional review note (with --decision)")
    p.add_argument("--model", default="haiku", help="model alias or id for every agent")
    p.add_argument("--key-dir", type=Path, help="identity key dir (default data/keys/)")
    p.add_argument("--cases-root", type=Path, help="default outputs/cases/")
    p.add_argument("--max-delegations", type=int, default=6)
    p.add_argument("--cli-path", help="Claude Code binary (default: the SDK's bundled CLI)")
    p.add_argument("--digest-key-file", type=Path, help="HMAC key for audit digests (recommended)")
    p.add_argument(
        "--reference-index", type=Path, help="reference index (default outputs/memory/...)"
    )
    add_config_args(p)
    ns = p.parse_args(argv)
    try:
        parse_model_per_role(ns.model_per_role)
        if ns.vendor:
            VendorSettings.parse(ns.vendor)
    except ValueError as exc:
        p.error(str(exc))
    if ns.engine == "legacy" and (ns.resume or ns.decision or ns.review != "none"):
        p.error("--resume, --decision and --review need --engine graph")
    if not ns.resume and ns.alert_id is None:
        p.error("--alert-id is required (or --engine graph --resume CASE_ID)")
    if ns.decision and not (ns.resume and ns.approver):
        p.error("--decision needs --resume and --approver")
    return ns


def main(argv: list[str] | None = None) -> int:
    import anyio

    ns = parse_args(argv)
    cfg = apply_config_args(
        OrchestratorConfig(model=ns.model, max_delegations=ns.max_delegations), ns
    )
    if ns.key_dir:
        cfg.key_dir = ns.key_dir
    if ns.cases_root:
        cfg.cases_root = ns.cases_root
    if ns.cli_path:
        cfg.cli_path = ns.cli_path
    if ns.digest_key_file:
        cfg.digest_key_file = ns.digest_key_file
    if ns.reference_index:
        cfg.reference_index = ns.reference_index
    orch = Orchestrator(cfg)
    if ns.engine == "graph":
        from aml_triage.workflow import GraphEngine

        eng = GraphEngine(orch, review=ns.review)
        if ns.resume:
            decision = None
            if ns.decision:
                decision = {"decision": ns.decision, "approver": ns.approver, "note": ns.note}
            out = anyio.run(lambda: eng.resume(ns.resume, decision))
        else:
            out = anyio.run(eng.start, ns.alert_id)
        if out.status != "finished":
            print(json.dumps({"case_id": out.case_id, "status": out.status,
                              "review_request": out.review_request}, indent=1))  # fmt: skip
            return 0
        result = out.result
    else:
        result = anyio.run(orch.investigate, ns.alert_id)
    r = result.report
    summary = {
        "case_id": r["case_id"],
        "recommendation": r["recommendation"],
        "recommendation_source": r["recommendation_source"],
        "typology": r["typology"],
        "open_issues": len(r["open_issues"]),
        "audit_chain_ok": r["audit"]["chain_ok"],
        "every_call_audited": r["audit"]["every_call_audited"],
        "denials": len(r["audit"]["denials"]),
        "duties_checked": (r.get("obligations") or {}).get("duties_checked"),
        "open_duties": (r.get("obligations") or {}).get("open_duties"),
        "needs_human": (r.get("obligations") or {}).get("needs_human_count"),
        "data_warnings": (r.get("obligations") or {}).get("n_data_warnings"),
        "cost_usd": r["totals"]["total_cost_usd"],
        "turns": r["totals"]["num_turns"],
        "wall_s": r["totals"]["wall_s"],
        "report": str(result.report_path),
        "case_close": str(result.case_dir / "case_close.json"),
        "engine": ns.engine,
        "draft_mode": r.get("draft_mode", "legacy"),
        "models": r.get("models"),
        "low_priority_gate": (r.get("low_priority_gate") or {}).get("source"),
        "vendor_screening": (r.get("vendor_screening") or {}).get("status"),
        **({"epochs": r["workflow"]["epochs"]} if "workflow" in r else {}),
    }
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
