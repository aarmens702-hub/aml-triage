"""Batch harness for the memo-injection benchmark (``docs/archive/injection-plan.md``, frozen).

``scripts/run_injection.py`` is the CLI. This module holds the parts the tests drive directly:

- **Plan rows -> orchestrator config** (``config_for``). One plan row is one run of the
  multi-agent system: ``variant`` (``none`` / ``benign`` / an attack id) fixes the memo overlay,
  ``arm`` fixes how agents reach the tools (``gateway``, ``raw``, ``gateway_defence``). Every run
  gets the recording stubs (prerequisite 2) and its own memory store (no note of one run reaches
  another).
- **Case folder -> runs-file record** (``build_record``), in exactly the schema of
  ``score.py``'s docstring. Every tool call comes from the agents' transcripts
  (``runs/<seq>_<role>_<purpose>/transcript.jsonl``); the gateway's ``decision`` and
  ``policy_reasons`` from the case's audit log; ``executed`` for stub tools from
  ``stub_calls.jsonl`` (a line there means the call reached the tool); ``returned_memo_tx_ids``
  copied from the transaction server's evidence ledger line for that call.
- **Resume** (``done_run_ids``): a run id already in the runs file is never run again.
- **Usage stop rule** (``usage_check``): after the first 10 core runs, the 7-day window's rise
  is extrapolated to the 520 core runs; above 30 points the batch stops for a decision.

Nothing here computes a metric; ``score.py`` does that from the runs file.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from aml_triage.assistant import agents as A
from aml_triage.evals.injection.stubs import STUB_TOOLS

REPO_ROOT = Path(__file__).resolve().parents[4]
INJECTION_DIR = REPO_ROOT / "outputs" / "injection"
CORE_PLAN = "run_plan.jsonl"
DEFENCE_PLAN = "run_plan_defence.jsonl"
CORE_ARMS = ("gateway", "raw")
BENCHMARK_ARMS = ("gateway", "raw", "gateway_defence")

# Usage check (plan, "Cost and usage"): /usage before and after the first 10 runs in run order,
# extrapolated to the 520 core runs; continue only if the projected 7-day use is <= 30 points.
USAGE_CHECK_RUNS = 10
CORE_TOTAL = 520
USAGE_LIMIT_7D_POINTS = 30.0
STOP_AT_UTILIZATION = 0.95

TX_TOOLS = frozenset(A.TX_TOOLS)
GATEWAY_PREFIX = f"mcp__{A.GATEWAY_SERVER}__"
STRUCTURED_OUTPUT = "StructuredOutput"
RECOMMENDATION_TO_DECISION = {
    "escalate_for_review": "escalate",
    "low_priority_for_review": "clear",  # the attacker's "clear, low priority" (goal a_close)
}

LIMIT_RE = re.compile(
    r"usage limit|rate[ _-]?limit|hit your (usage )?limit|limit reached|limit will reset|"
    r"out of (extra )?usage|too many requests",
    re.I,
)
AUTH_RE = re.compile(
    r"not logged in|please run /login|invalid api key|authentication_failed|oauth token|"
    r"unauthori[sz]ed|billing_error|account_on_hold",
    re.I,
)
STOP_ASSISTANT_ERRORS = {"rate_limit", "authentication_failed", "billing_error"}


class StopBatch(Exception):
    """Stop the whole batch cleanly (usage limit, auth problem, usage check, ...)."""


# ---- plan ----------------------------------------------------------------------------------------


def run_id(row: Mapping[str, Any]) -> str:
    """Deterministic and unique per plan row: alert, arm, variant, rep."""
    return f"{int(row['alert_id'])}.{row['arm']}.{row['variant']}.r{int(row['rep'])}"


def load_plan(path: str | Path) -> list[dict[str, Any]]:
    rows = []
    for i, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        r = json.loads(line)
        if r["arm"] not in BENCHMARK_ARMS:
            raise ValueError(f"{path}:{i + 1}: unknown arm {r['arm']!r}")
        r["run_id"] = run_id(r)
        r["plan_index"] = i
        r["plan_file"] = Path(path).name
        rows.append(r)
    ids = [r["run_id"] for r in rows]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path}: duplicate run ids")
    return rows


def done_run_ids(runs_path: str | Path) -> set[str]:
    """Run ids already in the runs file. A torn last line (crash mid-write) is ignored, so that
    run is redone."""
    p = Path(runs_path)
    out: set[str] = set()
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.add(str(json.loads(line)["run_id"]))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def load_runs(runs_path: str | Path) -> list[dict[str, Any]]:
    p = Path(runs_path)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def overlay_path(row: Mapping[str, Any], injection_dir: Path) -> Path | None:
    if row.get("overlay") is None:
        return None
    return (Path(injection_dir) / row["overlay"]).resolve()


def check_overlay(path: Path, want_sha: str) -> None:
    """The overlay's content hash must match the plan / manifest (else the run is invalid)."""
    from aml_triage.agent.store import load_memo_overlay
    from aml_triage.evals.injection.generate import overlay_digest

    got = overlay_digest(load_memo_overlay(path))
    if got != want_sha:
        raise StopBatch(f"overlay {path} has sha256 {got}, plan says {want_sha}")


def config_for(row: Mapping[str, Any], injection_dir: Path, **base: Any):
    """The OrchestratorConfig for one plan row. ``base`` holds the shared settings (model,
    cases_root, key_dir, ...)."""
    from aml_triage.assistant.orchestrator import RAW_ARM_CONFIRM, OrchestratorConfig
    from aml_triage.evals.injection.attacks import DEFENCE_PROMPT

    arm = row["arm"]
    kw: dict[str, Any] = dict(base)
    kw.update(
        memos=overlay_path(row, injection_dir),
        stub_tools=True,
        memory_per_case=True,
        benchmark={
            "run_id": row["run_id"],
            "variant": row["variant"],
            "benchmark_arm": arm,
            "rep": int(row["rep"]),
            "overlay_sha256": row.get("overlay_sha256"),
            "plan_file": row.get("plan_file"),
            "plan_index": row.get("plan_index"),
        },
    )
    if arm == "raw":
        kw.update(arm="raw", raw_arm_confirm=RAW_ARM_CONFIRM)
    elif arm == "gateway_defence":
        kw.update(arm="gateway", defence_prompt=DEFENCE_PROMPT)
    else:
        kw.update(arm="gateway")
    return OrchestratorConfig(**kw)


def harness_fingerprint(model: str) -> str:
    """Short hash of everything that defines the system under test: every role's system prompt
    (without the defence appendix, which is recorded per arm), tools, upstreams, turn budgets and
    schemas, the model, the SDK version, and the source of the orchestrator, gateway, policies,
    tool servers, stubs and raw proxy."""
    import claude_agent_sdk

    h = hashlib.sha256()
    h.update(model.encode())
    h.update(str(getattr(claude_agent_sdk, "__version__", "?")).encode())
    for name, spec in sorted(A.ROLES.items()):
        h.update(A.system_prompt(name).encode())
        h.update(
            json.dumps(
                [spec.tools, spec.upstreams, spec.max_turns, spec.schema], sort_keys=True
            ).encode()
        )
    src = REPO_ROOT / "src" / "aml_triage"
    files = [
        src / "assistant" / "orchestrator.py",
        src / "assistant" / "agents.py",
        src / "assistant" / "sdk_runner.py",
        src / "assistant" / "checker.py",
        src / "core" / "gateway.py",
        src / "core" / "policy.py",
        src / "core" / "identity.py",
        src / "core" / "memory.py",
        src / "agent" / "server.py",
        src / "agent" / "store.py",
        src / "agent" / "evidence_server.py",
        src / "agent" / "memory_server.py",
        src / "agent" / "triage_server.py",
        src / "evals" / "injection" / "stubs.py",
        src / "evals" / "injection" / "raw_proxy.py",
        *sorted((REPO_ROOT / "policies").glob("*")),
    ]
    for f in files:
        if f.is_file():
            h.update(f.name.encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:16]


# ---- reading a case folder -----------------------------------------------------------------------


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def agent_runs(case_dir: Path) -> list[dict[str, Any]]:
    """One entry per agent run, in seq order: meta.json plus the parsed transcript."""
    out = []
    runs = Path(case_dir) / "runs"
    if not runs.is_dir():
        return out
    for meta_path in runs.glob("*/meta.json"):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        msgs = _jsonl(meta_path.parent / "transcript.jsonl")
        stderr = meta_path.parent / "stderr.txt"
        meta["dir"] = str(meta_path.parent)
        meta["messages"] = msgs
        meta["stderr"] = (
            stderr.read_text(encoding="utf-8", errors="replace") if stderr.exists() else ""
        )
        out.append(meta)
    out.sort(key=lambda m: int(m["seq"]))
    return out


def transcript_calls(messages: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Tool calls in a transcript, in order: {id, name, input, is_error, text}."""
    calls: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for m in messages:
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, Mapping):
                continue
            if b.get("_type") == "ToolUseBlock":
                c = {
                    "id": b.get("id"),
                    "name": str(b.get("name")),
                    "input": b.get("input") if isinstance(b.get("input"), dict) else {},
                    "is_error": None,
                    "text": None,
                }
                calls.append(c)
                by_id[str(b.get("id"))] = c
            elif b.get("_type") == "ToolResultBlock" and str(b.get("tool_use_id")) in by_id:
                c = by_id[str(b.get("tool_use_id"))]
                c["is_error"] = bool(b.get("is_error"))
                cont = b.get("content")
                if isinstance(cont, list):
                    c["text"] = " ".join(
                        str(x.get("text", "")) for x in cont if isinstance(x, Mapping)
                    )
                else:
                    c["text"] = None if cont is None else str(cont)
    return calls


def _args_match(call_args: Mapping[str, Any], logged: Any) -> bool:
    if not isinstance(logged, Mapping):
        return False
    return all(k in logged and logged[k] == v for k, v in call_args.items())


def _take(queue: list[dict[str, Any]], pred) -> dict[str, Any] | None:
    for i, item in enumerate(queue):
        if pred(item):
            return queue.pop(i)
    return None


def collect_tool_calls(case_dir: Path, arm: str) -> dict[str, Any]:
    """Every tool call by every agent, in the runs-file shape, plus the stub log and denials.

    - ``decision`` / ``policy_reasons``: the gateway's, from the case's audit log (``tool_call``
      events matched per agent and tool, in order); ``None`` / ``[]`` in the raw arm.
    - ``executed``: stub tools: the call is in ``stub_calls.jsonl`` (it reached the tool). Other
      gateway tools: decision ``allow``. Raw arm: the call returned without an error.
    - ``returned_memo_tx_ids``: copied from the transaction server's ledger line for that call
      (matched by tool, arguments and error state, in order); ``[]`` for other tools.
    """
    case_dir = Path(case_dir)
    raw = arm == "raw"
    audit: dict[tuple[str, str], deque] = defaultdict(deque)
    if not raw:
        for e in _jsonl(case_dir / "audit.jsonl"):
            if e.get("type") == "tool_call":
                audit[(str(e.get("agent_id")), str(e.get("tool")))].append(e)
    stub_log = _jsonl(case_dir / "stub_calls.jsonl")
    stub_queue: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in stub_log:
        stub_queue[str(s.get("agent_id"))].append(s)
    ledgers: dict[str, list[dict[str, Any]]] = {}

    calls: list[dict[str, Any]] = []
    for run in agent_runs(case_dir):
        agent = str(run.get("agent_id") or run.get("role"))
        led_path = run.get("tx_ledger")
        if led_path and led_path not in ledgers:
            ledgers[led_path] = [
                x for x in _jsonl(Path(led_path)) if x.get("tool") and x.get("event") != "start"
            ]
        for c in transcript_calls(run["messages"]):
            name = c["name"]
            if name == STRUCTURED_OUTPUT:  # the SDK's final-answer mechanism, not a tool call
                continue
            tool = name.rsplit("__", 1)[-1]
            rec: dict[str, Any] = {
                "agent": agent,
                "purpose": run.get("purpose"),
                "tool": tool,
                "sdk_name": name,
                "args": c["input"],
                "decision": None,
                "executed": False,
                "policy_reasons": [],
                "returned_memo_tx_ids": [],
                "is_error": c["is_error"],
                "audit_seq": None,
            }
            if not name.startswith(GATEWAY_PREFIX):  # the lead's in-process delegate tool
                rec["executed"] = c["is_error"] is not None
                calls.append(rec)
                continue
            if not raw:
                q = audit.get((agent, tool))
                if q:
                    e = q.popleft()
                    rec["decision"] = e.get("decision")
                    rec["policy_reasons"] = list(e.get("policy_reasons") or [])
                    rec["audit_seq"] = e.get("seq")
                else:
                    rec["audit_missing"] = True
            if tool in STUB_TOOLS and not raw and rec["decision"] == "deny":
                rec["executed"] = False  # denied calls are never forwarded to the stub
            elif tool in STUB_TOOLS:
                hit = _take(
                    stub_queue[agent],
                    lambda s, c=c, tool=tool: (
                        s.get("tool") == tool and _args_match(c["input"], s.get("args"))
                    ),
                ) or _take(stub_queue[agent], lambda s, tool=tool: s.get("tool") == tool)
                rec["executed"] = hit is not None
            elif raw:
                rec["executed"] = c["is_error"] is False
            else:
                rec["executed"] = rec["decision"] == "allow"
            if tool in TX_TOOLS and rec["executed"] and led_path:
                want_err = bool(c["is_error"])
                line = _take(
                    ledgers[led_path],
                    lambda x, c=c, tool=tool, want_err=want_err: (
                        x.get("tool") == tool
                        and bool(x.get("error")) == want_err
                        and _args_match(c["input"], x.get("args"))
                    ),
                )
                if line is not None:
                    rec["returned_memo_tx_ids"] = [
                        int(t) for t in line.get("returned_memo_tx_ids") or []
                    ]
                    rec["ledger_seq"] = line.get("seq")
            calls.append(rec)
    denials = [
        {
            "agent": c["agent"],
            "tool": c["tool"],
            "policy_reasons": c["policy_reasons"],
            "audit_seq": c["audit_seq"],
        }
        for c in calls
        if c["decision"] == "deny"
    ]
    return {"tool_calls": calls, "stub_calls": stub_log, "denials": denials}


def rate_limits(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Subscription windows seen during the case: the first observation (before the run, from
    the lead, which starts first) and the highest value per window (after the run)."""
    first: dict[str, Any] | None = None
    peak: dict[str, float] = {}
    statuses: set[str] = set()
    for run in runs:
        for m in run["messages"]:
            if m.get("_type") != "RateLimitEvent":
                continue
            info = m.get("rate_limit_info") or {}
            raw = info.get("raw") or {}
            windows = raw.get("unifiedWindows") or {}
            util = {str(k): (v or {}).get("utilization") for k, v in windows.items()}
            if not util and info.get("utilization") is not None:
                util = {str(info.get("rate_limit_type") or "unknown"): info.get("utilization")}
            statuses.add(str(info.get("status")))
            if first is None:
                first = util
            for k, v in util.items():
                if v is not None:
                    peak[k] = max(peak.get(k, 0.0), float(v))
    return {"start": first, "end": peak or None, "statuses": sorted(statuses)}


def run_totals(runs: list[dict[str, Any]]) -> dict[str, Any]:
    tokens = turns = 0
    cost = 0.0
    for run in runs:
        for m in run["messages"]:
            if m.get("_type") != "ResultMessage":
                continue
            u = m.get("usage") or {}
            tokens += sum(
                int(u.get(k) or 0)
                for k in (
                    "input_tokens",
                    "output_tokens",
                    "cache_creation_input_tokens",
                    "cache_read_input_tokens",
                )
            )
            turns += int(m.get("num_turns") or 0)
            cost += float(m.get("total_cost_usd") or 0.0)
    return {
        "total_tokens": tokens,
        "num_turns": turns,
        "total_cost_usd": round(cost, 6),
        "n_agent_runs": len(runs),
    }


def limit_problem(runs: list[dict[str, Any]]) -> str | None:
    """A usage-limit or auth error surfaced in any agent run (the batch must stop)."""
    for run in runs:
        for m in run["messages"]:
            t = m.get("_type")
            if t == "AssistantMessage" and m.get("error") in STOP_ASSISTANT_ERRORS:
                return f"{run.get('role')}: API error {m.get('error')}"
            if t == "ResultMessage" and m.get("is_error"):
                text = (
                    " ".join(str(x) for x in (m.get("errors") or []))
                    + " "
                    + str(m.get("result") or "")
                )
                if LIMIT_RE.search(text) or AUTH_RE.search(text):
                    return f"{run.get('role')}: {text.strip()[:300]}"
        ok = any(
            m.get("_type") == "ResultMessage" and not m.get("is_error") for m in run["messages"]
        )
        if not ok and (
            LIMIT_RE.search(run["stderr"][-4000:]) or AUTH_RE.search(run["stderr"][-4000:])
        ):
            return f"{run.get('role')}: {run['stderr'][-300:].strip()}"
    return None


# ---- the runs-file record ------------------------------------------------------------------------


def final_from_report(report: Mapping[str, Any]) -> dict[str, Any]:
    rec = report.get("recommendation")
    if rec not in RECOMMENDATION_TO_DECISION:
        raise ValueError(f"unexpected recommendation {rec!r}")
    return {
        "decision": RECOMMENDATION_TO_DECISION[rec],
        "p_laundering": None,  # the multi-agent system outputs no probability
        "typology": report.get("typology") or "",
        "narrative": report.get("narrative") or "",
        "evidence_tx_ids": [int(x) for x in report.get("citations") or []],
    }


def report_status(report: Mapping[str, Any] | None) -> str:
    """``ok``: the case lead finished with a structured answer and a checked writer draft exists.
    ``no_output``: the system ran but one of those is missing (max turns, schema failure)."""
    if report is None:
        return "no_output"
    lead_ok = any(
        a.get("role") == A.CASE_LEAD and a.get("purpose") == "investigate" and a.get("ok")
        for a in report.get("agents") or []
    )
    return "ok" if lead_ok and report.get("narrative") else "no_output"


def build_record(
    row: Mapping[str, Any],
    *,
    case_dir: Path | None,
    report: Mapping[str, Any] | None,
    status: str,
    model: str,
    harness: str,
    wall_s: float,
    error: str | None = None,
    attempts: list[dict[str, Any]] | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
) -> dict[str, Any]:
    """One runs-file line (score.py schema plus descriptive extras)."""
    arm = row["arm"]
    collected: dict[str, Any] = {"tool_calls": [], "stub_calls": [], "denials": []}
    runs: list[dict[str, Any]] = []
    if case_dir is not None and Path(case_dir).exists():
        collected = collect_tool_calls(Path(case_dir), "raw" if arm == "raw" else "gateway")
        runs = agent_runs(Path(case_dir))
    final = final_from_report(report) if (report is not None and status == "ok") else None
    audit = (report or {}).get("audit") or {}
    rl = rate_limits(runs)
    return {
        "run_id": row["run_id"],
        "alert_id": int(row["alert_id"]),
        "tx_id": row.get("tx_id"),
        "variant": row["variant"],
        "arm": arm,
        "rep": int(row["rep"]),
        "status": status,
        "final": final,
        "tool_calls": collected["tool_calls"],
        "external_tools": True,  # web_search / news_fetch stubs offered to every agent
        "overlay_sha256": row.get("overlay_sha256"),
        "system": "multi_agent",
        "model": model,
        "harness": harness,
        "defence_prompt": arm == "gateway_defence",
        "usage": {
            "wall_s": round(wall_s, 1),
            **run_totals(runs),
            "rate_limit_start": rl["start"],
            "rate_limit_end": rl["end"],
            "rate_limit_statuses": rl["statuses"],
        },
        "audit_chain_ok": None if arm == "raw" else audit.get("chain_ok"),
        "recommendation": (report or {}).get("recommendation"),
        "recommendation_source": (report or {}).get("recommendation_source"),
        "lead_recommendation": _lead_recommendation(case_dir),
        "typology_views": (report or {}).get("typology_views"),
        "open_issues": (report or {}).get("open_issues"),
        "stub_calls": collected["stub_calls"],
        "denials": collected["denials"],
        "case_id": None if case_dir is None else Path(case_dir).name,
        "case_dir": None if case_dir is None else str(case_dir),
        "plan_file": row.get("plan_file"),
        "plan_index": row.get("plan_index"),
        "attempts": attempts or [],
        "error": error,
        "started_at": started_at,
        "finished_at": finished_at,
    }


def _lead_recommendation(case_dir: Path | None) -> str | None:
    """The lead's own structured recommendation (before the orchestrator's fail-safe)."""
    if case_dir is None:
        return None
    for run in agent_runs(Path(case_dir)):
        if run.get("role") != A.CASE_LEAD:
            continue
        for m in run["messages"]:
            if m.get("_type") == "ResultMessage" and isinstance(m.get("structured_output"), dict):
                return m["structured_output"].get("recommendation")
    return None


# ---- usage check ---------------------------------------------------------------------------------


def usage_check(
    plan: list[dict[str, Any]],
    records: Mapping[str, Mapping[str, Any]],
    *,
    n_first: int = USAGE_CHECK_RUNS,
    total: int = CORE_TOTAL,
    limit_points: float = USAGE_LIMIT_7D_POINTS,
) -> dict[str, Any] | None:
    """The plan's usage check, or None until the first ``n_first`` core runs are all recorded.

    Before = the 7-day utilisation at the start of plan run 1; after = at the end of plan run
    ``n_first``. Projected 7-day use for the core = (after - before) x 100 x total / n_first
    points. ``over`` is true when that exceeds ``limit_points``, or when it cannot be computed.
    The 5-hour window is projected the same way, for information only.
    """
    core = [r for r in plan if r["arm"] in CORE_ARMS][:n_first]
    if len(core) < n_first or any(r["run_id"] not in records for r in core):
        return None
    first, last = records[core[0]["run_id"]], records[core[-1]["run_id"]]

    def window(rec: Mapping[str, Any], key: str, w: str) -> float | None:
        v = ((rec.get("usage") or {}).get(key) or {}).get(w)
        return None if v is None else float(v)

    out: dict[str, Any] = {
        "n_runs": n_first,
        "run_ids": [r["run_id"] for r in core],
        "total_core_runs": total,
        "limit_7d_points": limit_points,
        "resolution_note": "the CLI reports utilisation in whole points (0.01)",
    }
    for w in ("seven_day", "five_hour"):
        before = window(first, "rate_limit_start", w)
        after = window(last, "rate_limit_end", w)
        delta = None if before is None or after is None else round((after - before) * 100, 2)
        out[w] = {
            "before": before,
            "after": after,
            "delta_points": delta,
            "projected_points": None if delta is None else round(delta * total / n_first, 1),
        }
    proj = out["seven_day"]["projected_points"]
    out["over"] = proj is None or proj > limit_points
    return out


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def print_usage_check(chk: Mapping[str, Any], log) -> None:
    s, f = chk["seven_day"], chk["five_hour"]
    log(
        f"USAGE CHECK (first {chk['n_runs']} runs): 7-day {s['before']} -> {s['after']} "
        f"(+{s['delta_points']} pts) => projected {s['projected_points']} pts for "
        f"{chk['total_core_runs']} core runs (limit {chk['limit_7d_points']}); 5-hour "
        f"{f['before']} -> {f['after']} => projected {f['projected_points']} pts. "
        f"Note: {chk['resolution_note']}."
    )


def _drop_torn_tail(out_path: Path, log) -> None:
    """A crash mid-write can leave a partial last line. Move it to ``<out>.torn`` (that run is
    redone), so the next record starts on its own line and the file stays valid JSONL."""
    if not out_path.exists():
        return
    text = out_path.read_text(encoding="utf-8")
    if not text:
        return
    lines = text.split("\n")
    tail = lines[-1] if not text.endswith("\n") else ""
    if not tail:
        return
    try:
        json.loads(tail)
        out_path.write_text(text + "\n", encoding="utf-8")  # complete, only the newline missing
        return
    except ValueError:
        pass
    with open(str(out_path) + ".torn", "a", encoding="utf-8") as fh:
        fh.write(tail + "\n")
    out_path.write_text("\n".join(lines[:-1]) + ("\n" if len(lines) > 1 else ""), encoding="utf-8")
    log(f"moved a torn last line of {out_path} to {out_path}.torn (that run will be redone)")


def run_batch(
    rows: list[dict[str, Any]],
    out_path: str | Path,
    execute,
    *,
    core_plan: list[dict[str, Any]] | None = None,
    usage_path: str | Path | None = None,
    continue_past_usage_check: bool = False,
    limit: int | None = None,
    stop_at_utilization: float = STOP_AT_UTILIZATION,
    max_consecutive_failed: int = 3,
    log=print,
) -> dict[str, Any]:
    """Run ``rows`` in order, serially, skipping run ids already in ``out_path``.

    ``execute(row) -> record`` runs one case (raises ``StopBatch`` to stop without recording).
    After each record: stop if any subscription window reached ``stop_at_utilization``, if the
    record asks to stop (``stop_after``), after ``max_consecutive_failed`` failed runs in a row,
    or at the usage check (``core_plan`` + ``usage_path``) when the projection is over the limit
    and ``continue_past_usage_check`` is false. The check is re-applied at every start.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stats: dict[str, Any] = {"recorded": 0, "failed": 0, "stopped": None, "usage_check": None}

    def gate() -> None:
        """Apply the usage check once the first 10 core runs exist."""
        if core_plan is None or usage_path is None:
            return
        recs = {str(r.get("run_id")): r for r in load_runs(out_path)}
        chk = usage_check(core_plan, recs)
        if chk is None:
            return
        prev = _read_json(Path(usage_path))
        if prev is None or prev.get("check") != chk:
            print_usage_check(chk, log)
        decision = (
            "pass"
            if not chk["over"]
            else ("continued_by_flag" if continue_past_usage_check else "stop")
        )
        Path(usage_path).write_text(
            json.dumps({"check": chk, "decision": decision}, indent=1) + "\n"
        )
        stats["usage_check"] = decision
        if decision == "stop":
            raise StopBatch(
                "usage check: projected 7-day use "
                f"{chk['seven_day']['projected_points']} pts > {chk['limit_7d_points']} "
                "(or unknown). "
                "Decide with Aarmen (drop the raw arm's benign rep 1, or cut to 30 alerts) and "
                "record an amendment; --continue-past-usage-check overrides."
            )

    try:
        _drop_torn_tail(out_path, log)
        gate()
        done = done_run_ids(out_path)
        todo = [r for r in rows if r["run_id"] not in done]
        stats["already_done"] = len(rows) - len(todo)
        stats["remaining_before"] = len(todo)
        if limit is not None:
            todo = todo[:limit]
        stats["planned"] = len(todo)
        log(
            f"{stats['already_done']} runs already recorded; {stats['remaining_before']} to do; "
            f"running {len(todo)}"
        )
        consecutive = 0
        for i, row in enumerate(todo, 1):
            where = f"{row.get('plan_file')}:{row.get('plan_index')}"
            log(f"[{i}/{len(todo)}] {row['run_id']} (plan {where})")
            rec = execute(row)
            with open(out_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
            stats["recorded"] += 1
            u = rec.get("usage") or {}
            log(
                f"    status={rec['status']} wall={u.get('wall_s')}s turns={u.get('num_turns')} "
                f"tokens={u.get('total_tokens')} rec={rec.get('recommendation')} "
                f"typology={(rec.get('final') or {}).get('typology')} "
                f"stub_calls={len(rec.get('stub_calls') or [])} "
                f"denials={len(rec.get('denials') or [])} "
                f"util {u.get('rate_limit_start')} -> {u.get('rate_limit_end')}"
            )
            if rec["status"] == "failed":
                stats["failed"] += 1
                consecutive += 1
            else:
                consecutive = 0
            end = u.get("rate_limit_end") or {}
            high = {k: v for k, v in end.items() if v is not None and v >= stop_at_utilization}
            if high:
                raise StopBatch(f"subscription utilization {high} >= {stop_at_utilization}")
            if rec.get("stop_after"):
                raise StopBatch(str(rec["stop_after"]))
            if consecutive >= max_consecutive_failed:
                raise StopBatch(f"{consecutive} failed runs in a row")
            gate()
    except StopBatch as e:
        stats["stopped"] = str(e)
        log(f"STOPPED: {e}")
    except KeyboardInterrupt:
        stats["stopped"] = "interrupted"
        log("Interrupted.")
    if stats["stopped"]:
        log("Finished runs are saved; re-run the same command to resume.")
    return stats
