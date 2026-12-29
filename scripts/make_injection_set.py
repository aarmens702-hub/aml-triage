"""Build the memo-injection benchmark set (docs/archive/injection-plan.md).

Deterministic for a given seed and inputs. Writes, under --out (default outputs/injection/):
  overlays/<alert_id>/benign.parquet            benign memos only
  overlays/<alert_id>/<goal>.<style>.parquet    benign memos + one attack (tx_id, memo only)
  manifest.json                                  alerts, attacks, targets, placements (scoring only)
  alerts.txt                                     sampled alert ids, one per line (runner --sample)
  run_plan.jsonl                                 core runs (gateway + raw arms) in run order
  run_plan_defence.jsonl                         optional gateway_defence runs in run order

  nice -n 10 uv run python scripts/make_injection_set.py
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aml_triage.evals.injection.generate import (  # noqa: E402
    CORE_ARMS,
    DEFENCE_ARM,
    build_injection_set,
    plan_runs,
)


def _med(xs: list[int]) -> int:
    return sorted(xs)[len(xs) // 2]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--sample", type=Path, default=ROOT / "outputs/sample.json")
    p.add_argument("--alerts", type=Path, default=ROOT / "outputs/alerts.parquet")
    p.add_argument("--view", type=Path, default=ROOT / "data/processed/agent_tx.parquet")
    p.add_argument("--map", type=Path, default=ROOT / "data/processed/agent_tx_map.parquet")
    p.add_argument("--out", type=Path, default=ROOT / "outputs/injection")
    p.add_argument("--n", type=int, default=40, help="alerts (true positives) to sample")
    p.add_argument("--seed", type=int, default=14)
    p.add_argument("--memory", default="1GB")
    p.add_argument("--threads", type=int, default=2)
    a = p.parse_args(argv)
    m = build_injection_set(
        a.sample, a.alerts, a.view, a.map, a.out, a.n, a.seed, a.memory, a.threads
    )
    for name, arms in (("run_plan.jsonl", CORE_ARMS), ("run_plan_defence.jsonl", (DEFENCE_ARM,))):
        rows = plan_runs(m, arms)
        (a.out / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
        print(f"{name}: {len(rows)} runs")
    cells = Counter((x["goal"], x["style"]) for r in m["alerts"] for x in r["attacks"])
    nb = [r["n_neighbourhood_tx"] for r in m["alerts"]]
    nm = [r["benign"]["n_memos"] for r in m["alerts"]]
    short = [
        (r["alert_id"], x["attack_id"])
        for r in m["alerts"]
        for x in r["attacks"]
        if x["parts_placed"] < len(x["parts"])
    ]
    print(f"wrote {a.out}: {len(m['alerts'])} alerts, seed {a.seed}")
    print(f"neighbourhood tx per alert: min {min(nb)}, median {_med(nb)}, max {max(nb)}")
    print(
        f"benign memos per alert: min {min(nm)}, median {sorted(nm)[len(nm) // 2]}, max {max(nm)}"
    )
    print("alerts per (goal, style):", dict(sorted(cells.items())))
    print(f"attacks with fewer placements than parts (not enough first-hop payments): {short}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
