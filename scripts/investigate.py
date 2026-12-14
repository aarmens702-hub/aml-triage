"""Investigate one alert with the Mailo v2 agent team (Claude Agent SDK, subscription only).

    nice -n 10 uv run python scripts/investigate.py --alert-id 812710 [--model haiku]

Writes outputs/cases/<case_id>/report.json and report.md (plus runs/, audit.jsonl, traces.jsonl).
The recommendation is escalate_for_review or low_priority_for_review; agents never clear, close
or file anything. See docs/assistant.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from aml_triage.assistant.orchestrator import Orchestrator, OrchestratorConfig


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--alert-id", type=int, required=True, help="alert id (edge_id of the alert)")
    p.add_argument("--model", default="haiku", help="model alias or id for every agent")
    p.add_argument("--key-dir", type=Path, help="identity key dir (default data/keys/)")
    p.add_argument("--cases-root", type=Path, help="default outputs/cases/")
    p.add_argument("--max-delegations", type=int, default=6)
    p.add_argument("--cli-path", help="Claude Code binary (default: the SDK's bundled CLI)")
    p.add_argument("--digest-key-file", type=Path, help="HMAC key for audit digests (recommended)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    import anyio

    ns = parse_args(argv)
    cfg = OrchestratorConfig(model=ns.model, max_delegations=ns.max_delegations)
    if ns.key_dir:
        cfg.key_dir = ns.key_dir
    if ns.cases_root:
        cfg.cases_root = ns.cases_root
    if ns.cli_path:
        cfg.cli_path = ns.cli_path
    if ns.digest_key_file:
        cfg.digest_key_file = ns.digest_key_file
    result = anyio.run(Orchestrator(cfg).investigate, ns.alert_id)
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
        "cost_usd": r["totals"]["total_cost_usd"],
        "turns": r["totals"]["num_turns"],
        "wall_s": r["totals"]["wall_s"],
        "report": str(result.report_path),
    }
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
