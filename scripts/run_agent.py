"""Run the AML investigation agent (headless `claude -p`, Haiku, subscription) on sampled alerts.

Serial, resumable; one JSON line per (alert, run index, mode) in outputs/agent_runs.jsonl.
See docs/agent-harness.md.

    nice -n 10 uv run python scripts/run_agent.py --sample outputs/sample_ids.txt --limit 10
"""

import sys

from aml_triage.agent.runner import main

if __name__ == "__main__":
    sys.exit(main())
