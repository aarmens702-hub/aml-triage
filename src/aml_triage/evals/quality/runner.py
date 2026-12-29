"""Health-check runner: each sampled alert K times through the workflow graph.

Serial and resumable, with the same subscription rules as ``agent/runner.py`` and
``assistant/sdk_runner.py``:

- **No API key, never bare.** ``GraphEngine`` runs every case inside ``clean_environment()``
  (API-key and parent-session variables removed), and ``sdk_runner`` refuses bare mode and stops
  on ``apiKeySource != "none"`` (``CleanRunError``). The runner also stops if a recorded agent run
  reports any other key source.
- **Usage.** A usage-limit rejection (``UsageLimitError``) stops the batch without recording that
  run. After each recorded run, if any subscription window's utilisation is at or above
  ``stop_at_utilization`` (default 0.95), the batch stops.
- **Resume.** One JSON line per finished (alert, repeat) in ``<run_dir>/runs.jsonl``; re-running
  the same command skips them. A run that did not finish (crash, error, usage stop) is not
  recorded and is redone from a fresh case. Three infrastructure failures in a row stop the batch.
- **Order.** The repeat index is the outer loop, so one full pass over the sample finishes before
  any repeat.
- **Labels.** The runner reads ``sample.json`` (alert ids only, checked by ``load_sample``). It
  never opens the grading file. Records hold what the case produced, nothing else.
- **Memory.** ``memory_per_case`` is on, so no memory note or episode from one run (including an
  earlier repeat of the same alert) reaches another; repeats stay independent for pass^k.

``model_per_role`` swaps the model of chosen roles (``RoleModelQuery`` wraps the SDK query
function and rewrites ``options.model`` for agents of that role; the gateway's ``--agent-id``
names the role). Everything else stays the orchestrator's.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aml_triage.assistant import agents as A
from aml_triage.assistant.sdk_runner import CleanRunError, UsageLimitError
from aml_triage.evals.quality.sample import load_sample, sample_hash

RUNS_FILE = "runs.jsonl"
MANIFEST_FILE = "manifest.json"
RUN_KIND = "health_check_run"
OBLIGATIONS_TOOL = A.OBLIGATIONS_TOOL
# manifest keys that must match on resume (anything else may change between sessions)
PINNED = ("sample_sha256", "model", "model_per_role", "repeats", "prompt_sha256", "max_turns")


class StopBatch(RuntimeError):
    pass


@dataclass
class HealthRunConfig:
    sample: Path
    run_dir: Path
    repeats: int = 3
    model: str = "haiku"
    model_per_role: dict[str, str] = field(default_factory=dict)
    max_turns: dict[str, int] = field(default_factory=dict)
    limit: int | None = None
    stop_at_utilization: float = 0.95
    max_consecutive_failures: int = 3
    label: str | None = None  # free-form run name shown in the report

    @property
    def cases_root(self) -> Path:
        return Path(self.run_dir) / "cases"

    @property
    def runs_path(self) -> Path:
        return Path(self.run_dir) / RUNS_FILE


# ---- model per role --------------------------------------------------------------------------


def role_of(options: Any) -> str | None:
    """The role of an agent run, from its gateway's ``--agent-id <role>:<n>``."""
    try:
        args = list(options.mcp_servers[A.GATEWAY_SERVER]["args"])
        return str(args[args.index("--agent-id") + 1]).split(":")[0]
    except (AttributeError, KeyError, ValueError, IndexError, TypeError):
        return None


class RoleModelQuery:
    """Wraps an SDK ``query`` function; agents of a role in ``models`` get that model."""

    def __init__(self, inner: Callable[..., Any] | None, models: dict[str, str]):
        unknown = sorted(set(models) - set(A.ROLES))
        if unknown:
            raise ValueError(f"unknown roles in model_per_role: {unknown}; know {sorted(A.ROLES)}")
        if inner is None:
            from claude_agent_sdk import query as inner  # type: ignore[assignment]
        self.inner = inner
        self.models = dict(models)
        self.seen: list[tuple[str | None, str | None]] = []  # (role, model) per run, for tests
        tc = getattr(inner, "tool_client", None)
        if tc is not None:
            self.tool_client = tc  # the orchestrator's own gateway calls (the duty check)

    def __call__(self, *, prompt: str, options: Any):
        role = role_of(options)
        if role in self.models:
            options = dataclasses.replace(options, model=self.models[role])
        self.seen.append((role, getattr(options, "model", None)))
        return self.inner(prompt=prompt, options=options)


def models_by_role(cfg: HealthRunConfig) -> dict[str, str]:
    return {r: cfg.model_per_role.get(r, cfg.model) for r in A.ROLES}


def parse_model_per_role(items: list[str] | None) -> dict[str, str]:
    """``["verifier=sonnet", "report_writer=sonnet"]`` -> dict."""
    out: dict[str, str] = {}
    for it in items or []:
        for part in it.split(","):
            part = part.strip()
            if not part:
                continue
            role, sep, model = part.partition("=")
            if not sep or not role.strip() or not model.strip():
                raise ValueError(f"--model-per-role wants role=model, got {part!r}")
            out[role.strip()] = model.strip()
    unknown = sorted(set(out) - set(A.ROLES))
    if unknown:
        raise ValueError(f"unknown roles {unknown}; know {sorted(A.ROLES)}")
    return out


def prompt_hashes() -> dict[str, str]:
    """sha256 of each role's system prompt and output schema (what a prompt change moves)."""
    out = {}
    for role, spec in A.ROLES.items():
        blob = A.system_prompt(role) + json.dumps(spec.schema, sort_keys=True)
        out[role] = hashlib.sha256(blob.encode()).hexdigest()[:16]
    return out


# ---- the engine ------------------------------------------------------------------------------


def build_engine(
    cfg: HealthRunConfig,
    *,
    query_fn: Callable[..., Any] | None = None,
    config_overrides: dict[str, Any] | None = None,
    **orchestrator_kwargs: Any,
) -> Any:
    """``Orchestrator`` + ``GraphEngine`` (review off), cases under the run dir, memory per case.
    The real run passes nothing else; tests pass the fake SDK as ``query_fn`` and fakes for the
    case and keys."""
    from aml_triage.assistant.orchestrator import Orchestrator, OrchestratorConfig
    from aml_triage.workflow import GraphEngine

    ocfg = OrchestratorConfig(
        model=cfg.model,
        cases_root=cfg.cases_root,
        max_turns=dict(cfg.max_turns),
        memory_per_case=True,
        benchmark={"health_check": cfg.label or Path(cfg.run_dir).name},
        **(config_overrides or {}),
    )
    query = RoleModelQuery(query_fn, cfg.model_per_role) if cfg.model_per_role else query_fn
    return GraphEngine(Orchestrator(ocfg, query_fn=query, **orchestrator_kwargs), review="none")


default_engine_factory = build_engine


# ---- what a finished case gives the grader (label-free) --------------------------------------


def _ledger_tx_ids(case_dir: Path) -> tuple[list[int], dict[str, int]]:
    """Transaction ids the case's tool ledgers returned (the duty check excluded)."""
    ids: list[int] = []
    seen: set[int] = set()
    by_tool: dict[str, int] = {}
    for f in sorted((Path(case_dir) / "ledger").glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            tool = e.get("tool")
            if not tool or tool == OBLIGATIONS_TOOL or e.get("error"):
                continue
            by_tool[tool] = by_tool.get(tool, 0) + 1
            for t in e.get("returned_tx_ids") or []:
                try:
                    t = int(t)
                except (TypeError, ValueError):
                    continue
                if t not in seen:
                    seen.add(t)
                    ids.append(t)
    return ids, by_tool


def utilisation(report: dict[str, Any]) -> dict[str, float]:
    """Highest utilisation per subscription window seen by any agent run of the case."""
    out: dict[str, float] = {}
    for a in report.get("agents") or []:
        for rl in (a.get("rate_limit"), a.get("rate_limit_first")):
            for k, v in ((rl or {}).get("utilization") or {}).items():
                if isinstance(v, int | float):
                    out[k] = max(out.get(k, 0.0), float(v))
    return out


def extract(report: dict[str, Any], case_dir: Path) -> dict[str, Any]:
    """The label-free outcome fields the grader needs."""
    ver = report.get("verification") or {}
    cites = ver.get("citations") or []
    checks = report.get("checks") or []
    obl = report.get("obligations") or {}
    retrieved, by_tool = _ledger_tx_ids(case_dir)
    agents = [
        {
            k: a.get(k)
            for k in (
                "role",
                "purpose",
                "ok",
                "subtype",
                "num_turns",
                "total_cost_usd",
                "wall_s",
                "model",
                "api_key_source",
                "n_gateway_calls",
            )
        }
        for a in report.get("agents") or []
    ]
    return {
        "recommendation": report.get("recommendation"),
        "recommendation_source": report.get("recommendation_source"),
        "typology": report.get("typology"),
        "typology_views": report.get("typology_views") or {},
        "typology_agreed_by_verifier": report.get("typology_agreed_by_verifier"),
        "citations": [int(c) for c in report.get("citations") or []],
        "n_citations_pass": sum(1 for c in cites if c.get("ok")),
        "n_citations_checked": len(cites),
        "checker_ok": bool(checks[-1].get("ok")) if checks else False,
        "n_check_rounds": len(checks),
        "revised": bool(report.get("revised")),
        "n_open_issues": len(report.get("open_issues") or []),
        "duty_check": {
            "ran": bool(obl.get("ran", obl.get("duties_checked"))),
            "duties_checked": bool(obl.get("duties_checked")),
            "open_duties": obl.get("open_duties"),
            "needs_human_count": obl.get("needs_human_count"),
        },
        "retrieved_tx_ids": retrieved,
        "ledger_calls_by_tool": by_tool,
        "agents": agents,
        "totals": {
            k: (report.get("totals") or {}).get(k)
            for k in ("n_agent_runs", "total_cost_usd", "num_turns", "wall_s")
        },
        "epochs": (report.get("workflow") or {}).get("epochs"),
        "audit_chain_ok": (report.get("audit") or {}).get("chain_ok"),
        "utilization": utilisation(report),
    }


# ---- batch -----------------------------------------------------------------------------------


def done_keys(path: Path) -> set[tuple[int, int]]:
    keys: set[tuple[int, int]] = set()
    if not path.exists():
        return keys
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            keys.add((int(r["alert_id"]), int(r["repeat"])))
        except (json.JSONDecodeError, KeyError, ValueError, TypeError):
            continue  # a torn last line from a crash: that run is redone
    return keys


def write_manifest(cfg: HealthRunConfig, sample: dict[str, Any]) -> dict[str, Any]:
    run_dir = Path(cfg.run_dir)
    man = {
        "kind": RUN_KIND,
        "label": cfg.label or run_dir.name,
        "sample": str(Path(cfg.sample).resolve()),
        "sample_sha256": sample_hash(sample),
        "n_alerts": len(sample["alert_ids"]),
        "repeats": cfg.repeats,
        "model": cfg.model,
        "model_per_role": dict(sorted(cfg.model_per_role.items())),
        "models_by_role": models_by_role(cfg),
        "max_turns": dict(sorted(cfg.max_turns.items())),
        "prompt_sha256": prompt_hashes(),
        "engine": "langgraph",
        "review": "none",
        "memory_per_case": True,
    }
    path = run_dir / MANIFEST_FILE
    if path.exists():
        old = json.loads(path.read_text())
        diff = [k for k in PINNED if old.get(k) != man.get(k)]
        if diff:
            raise StopBatch(
                f"{run_dir} was started with different settings ({', '.join(diff)}); "
                "use a new --run-dir to compare configurations"
            )
        man["created_at"] = old.get("created_at")
    else:
        man["created_at"] = datetime.now(UTC).isoformat()
    run_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(man, indent=1) + "\n")
    return man


async def run_batch(
    cfg: HealthRunConfig,
    engine_factory: Callable[[HealthRunConfig], Any] = default_engine_factory,
    *,
    log: Callable[[str], None] = lambda s: print(s, file=sys.stderr),
    resume_hint: str = "",
) -> dict[str, Any]:
    """Run every (alert, repeat) not yet in runs.jsonl. Returns batch stats."""
    if cfg.repeats < 1:
        raise ValueError("repeats must be >= 1")
    sample = load_sample(cfg.sample)
    stats: dict[str, Any] = {"planned": 0, "recorded": 0, "failed": 0, "stopped": None}
    try:
        write_manifest(cfg, sample)
    except StopBatch as e:
        stats["stopped"] = str(e)
        log(f"STOPPED: {e}")
        return stats
    cfg.cases_root.mkdir(parents=True, exist_ok=True)
    done = done_keys(cfg.runs_path)
    todo = [
        (a, r)
        for r in range(cfg.repeats)  # one full pass before any repeat
        for a in sample["alert_ids"]
        if (a, r) not in done
    ]
    stats["remaining_before"] = len(todo)
    if cfg.limit is not None:
        todo = todo[: cfg.limit]
    stats["planned"] = len(todo)
    log(
        f"{len(done)} runs recorded; {stats['remaining_before']} to do; running {len(todo)} "
        f"(model={cfg.model}, overrides={cfg.model_per_role or 'none'})"
    )
    if not todo:
        return stats
    engine = engine_factory(cfg)
    consecutive = 0
    try:
        for i, (alert_id, rep) in enumerate(todo, 1):
            log(f"[{i}/{len(todo)}] alert {alert_id} repeat {rep}")
            rec = await _run_one(engine, cfg, alert_id, rep, log)
            if rec is None:
                stats["failed"] += 1
                consecutive += 1
                if consecutive >= cfg.max_consecutive_failures:
                    raise StopBatch(f"{consecutive} failures in a row")
                continue
            consecutive = 0
            with open(cfg.runs_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
            stats["recorded"] += 1
            ex = rec["outcome"]
            keys = {a.get("api_key_source") for a in ex["agents"]} - {"none"}
            if keys:
                raise StopBatch(f"agent run with apiKeySource {sorted(map(str, keys))}")
            high = {k: v for k, v in ex["utilization"].items() if v >= cfg.stop_at_utilization}
            if high:
                raise StopBatch(f"subscription utilisation {high} >= {cfg.stop_at_utilization}")
            log(
                f"    {ex['recommendation']} typology={ex['typology']} "
                f"cites={len(ex['citations'])} wall={rec['wall_s']}s"
            )
    except (StopBatch, UsageLimitError, CleanRunError) as e:
        stats["stopped"] = f"{type(e).__name__}: {e}"
        log(f"\nSTOPPED: {e}")
        log(
            "Finished runs are saved. To resume, run the same command again"
            + (f":\n  {resume_hint}" if resume_hint else ".")
        )
    except KeyboardInterrupt:
        stats["stopped"] = "interrupted"
        log("\nInterrupted. Finished runs are saved; re-run the same command to resume.")
    return stats


async def _run_one(
    engine: Any, cfg: HealthRunConfig, alert_id: int, rep: int, log: Callable[[str], None]
) -> dict[str, Any] | None:
    t0 = time.perf_counter()
    started = datetime.now(UTC).isoformat()
    try:
        out = await engine.start(alert_id)
    except (UsageLimitError, CleanRunError):
        raise  # stop the batch, nothing recorded
    except Exception as e:  # noqa: BLE001 - an infra failure: not recorded, redone on resume
        log(f"    failed: {type(e).__name__}: {str(e)[:300]}")
        return None
    if getattr(out, "status", None) != "finished" or getattr(out, "result", None) is None:
        log(f"    not finished (status={getattr(out, 'status', None)})")
        return None
    res = out.result
    return {
        "alert_id": int(alert_id),
        "repeat": int(rep),
        "case_id": res.case_id,
        "case_dir": str(res.case_dir),
        "report_path": str(res.report_path),
        "started_at": started,
        "wall_s": round(time.perf_counter() - t0, 1),
        "model": cfg.model,
        "models_by_role": models_by_role(cfg),
        "outcome": extract(res.report, Path(res.case_dir)),
    }


def load_runs(run_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    run_dir = Path(run_dir)
    man = json.loads((run_dir / MANIFEST_FILE).read_text())
    runs = []
    p = run_dir / RUNS_FILE
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                runs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return man, runs
