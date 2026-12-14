"""Serial runner: one headless ``claude -p`` call per (alert, run index, mode).

See docs/agent-harness.md for the exact command, the flags verified against the CLI docs and the
output record. Main points:

- Subscription only: ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN are removed from the child
  environment (with ``-p`` an API key always wins over the login) and ``--bare`` is never used
  (bare mode reads only API keys). Each run's ``system/init`` event is checked: a run whose
  ``apiKeySource`` is not "none" stops the batch.
- Clean context: empty temp cwd (no CLAUDE.md), our system prompt file, ``--tools ""``, only our
  MCP server (``--strict-mcp-config``), auto memory off, no session persistence, and
  ``--setting-sources project`` so user-level plugins and hooks (which inject context at session
  start) do not load. The init event's tools/plugins are recorded per run.
- Resumable: (alert_id, run_idx, mode) already in the output JSONL are skipped. Usage or rate
  limit errors stop the batch without writing a record, so re-running the same command resumes.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from aml_triage.agent.prompt import (
    OUTPUT_SCHEMA,
    SYSTEM_PROMPT,
    describe_alert,
    harness_fingerprint,
)
from aml_triage.agent.server import SERVER_NAME
from aml_triage.agent.store import ALLOWED_COLUMNS, build_agent_view
from aml_triage.db import connect, q

CLAUDE_BIN_ENV = "AML_CLAUDE_BIN"
MODES = ("past", "all")

# Removed from the child env. API-key vars would bill the API instead of the subscription. The
# others belong to a parent Claude Code session (when the runner is started from inside one) and
# would make the child think it is nested.
STRIP_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
)
SET_ENV = {
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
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
# Error subtypes that are the agent's own outcome (recorded, counted as done). A clean
# "success" is recorded too; an is_error "success" (API error after retries) is an infra failure.
AGENT_ERROR_SUBTYPES = {"error_max_turns", "error_max_structured_output_retries"}


class StopBatch(Exception):
    """Stop the whole batch cleanly (usage limit, auth problem, API key in use, ...)."""


@dataclass
class Config:
    alerts: Path
    sample: Path
    transactions: Path
    out: Path
    runs_dir: Path
    runs: int = 1
    mode: str = "past"
    limit: int | None = None
    model: str = "haiku"
    max_turns: int = 15
    output_format: str = "stream-json"
    keep_user_settings: bool = False
    timeout_s: int = 900
    max_consecutive_failures: int = 3
    stop_at_utilization: float = 0.95
    claude_bin: str | None = None
    extra_args: list[str] = field(default_factory=list)


# ---- inputs --------------------------------------------------------------------------------


def load_sample(path: Path) -> list[int]:
    """Alert ids (= edge_id of the flagged transaction), in file order.

    .txt: one id per line ('#' comments ok). .csv/.parquet/.json(l): column edge_id or alert_id.
    """
    path = Path(path)
    if path.suffix in (".txt", ""):
        ids = []
        for line in path.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                ids.append(int(line))
        return ids
    import polars as pl

    if path.suffix == ".parquet":
        df = pl.read_parquet(path)
    elif path.suffix == ".csv":
        df = pl.read_csv(path)
    elif path.suffix == ".jsonl":
        df = pl.read_ndjson(path)
    elif path.suffix == ".json":
        df = pl.read_json(path)
    else:
        raise ValueError(f"unsupported sample file: {path}")
    col = "alert_id" if "alert_id" in df.columns else "edge_id"
    if col not in df.columns:
        raise ValueError(f"{path} needs an 'edge_id' or 'alert_id' column")
    return [int(x) for x in df[col].to_list()]


def load_alerts(alerts: Path, sample: list[int], view: Path, map_path: Path) -> dict[int, dict]:
    """Agent-view record (tx_id, timestamp, accounts, amounts, ...) for every sampled alert.

    Only the alert ids are read from the alerts file; its label/score/typology columns are never
    passed on.
    """
    con = connect(":memory:", memory_limit="512MB", threads=2)
    try:
        con.execute("CREATE TEMP TABLE s (alert_id BIGINT)")
        con.executemany("INSERT INTO s VALUES (?)", [(i,) for i in sample])
        cols = ", ".join(f"v.{c}" for c in ALLOWED_COLUMNS)
        cur = con.execute(
            f"""
            SELECT s.alert_id, (a.edge_id IS NOT NULL) AS in_alerts, {cols}
            FROM s
            LEFT JOIN (SELECT DISTINCT edge_id FROM read_parquet({q(alerts)})) a
                   ON a.edge_id = s.alert_id
            LEFT JOIN read_parquet({q(map_path)}) m ON m.edge_id = s.alert_id
            LEFT JOIN read_parquet({q(view)}) v ON v.tx_id = m.tx_id
            """
        )
        names = [d[0] for d in cur.description]
        rows = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]
    finally:
        con.close()
    out: dict[int, dict] = {}
    for r in rows:
        if not r["in_alerts"]:
            raise ValueError(f"alert id {r['alert_id']} is not in {alerts}")
        if r["tx_id"] is None:
            raise ValueError(f"alert id {r['alert_id']} not found in the transaction view")
        out[int(r["alert_id"])] = {
            "tx_id": int(r["tx_id"]),
            "timestamp": r["timestamp"].strftime("%Y-%m-%d %H:%M"),
            "cutoff": r["timestamp"].isoformat(sep=" "),
            "from_account": f"{r['from_bank']}:{r['from_account']}",
            "to_account": f"{r['to_bank']}:{r['to_account']}",
            "amount_paid": float(r["amount_paid"]),
            "payment_currency": r["payment_currency"],
            "amount_received": float(r["amount_received"]),
            "receiving_currency": r["receiving_currency"],
            "payment_format": r["payment_format"],
        }
    return out


def tx_to_edge(map_path: Path, tx_ids: list[int]) -> dict[int, int]:
    ids = sorted({int(t) for t in tx_ids if isinstance(t, int) or str(t).lstrip("-").isdigit()})
    if not ids:
        return {}
    con = connect(":memory:", memory_limit="256MB", threads=1)
    try:
        rows = con.execute(
            f"SELECT tx_id, edge_id FROM read_parquet({q(map_path)}) "
            f"WHERE tx_id IN ({', '.join('?' * len(ids))})",
            ids,
        ).fetchall()
    finally:
        con.close()
    return {int(t): int(e) for t, e in rows}


def done_keys(out: Path) -> set[tuple[int, int, str]]:
    keys: set[tuple[int, int, str]] = set()
    if not out.exists():
        return keys
    with open(out, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                keys.add((int(r["alert_id"]), int(r["run_idx"]), str(r["mode"])))
            except (json.JSONDecodeError, KeyError, ValueError):
                continue  # a torn last line from a crash is ignored (that run is redone)
    return keys


# ---- one run ---------------------------------------------------------------------------------


def resolve_claude_bin(cfg: Config) -> str:
    b = cfg.claude_bin or os.environ.get(CLAUDE_BIN_ENV) or shutil.which("claude")
    if not b:
        raise StopBatch("claude executable not found (set AML_CLAUDE_BIN or --claude-bin)")
    return b


def child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
    env.update(SET_ENV)
    return env


def mcp_config(view: Path, cutoff: str | None, tool_log: Path) -> dict:
    args = ["-m", "aml_triage.agent.server", "--tx", str(view), "--log", str(tool_log)]
    args += ["--all-data"] if cutoff is None else ["--cutoff", cutoff]
    return {
        "mcpServers": {
            SERVER_NAME: {"type": "stdio", "command": sys.executable, "args": args, "env": {}}
        }
    }


def build_cmd(cfg: Config, bin_: str, prompt: str, sys_prompt: Path, mcp_json: Path) -> list[str]:
    cmd = [
        bin_,
        "-p",
        prompt,
        "--model",
        cfg.model,
        "--output-format",
        cfg.output_format,
        "--json-schema",
        json.dumps(OUTPUT_SCHEMA, separators=(",", ":")),
        "--system-prompt-file",
        str(sys_prompt),
        "--max-turns",
        str(cfg.max_turns),
        "--tools",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        str(mcp_json),
        "--allowedTools",
        f"mcp__{SERVER_NAME}__*",
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
    ]
    if cfg.output_format == "stream-json":
        cmd.append("--verbose")  # required by stream-json in print mode
    if not cfg.keep_user_settings:
        cmd += ["--setting-sources", "project"]  # cwd is empty, so: no settings files at all
    assert "--bare" not in cfg.extra_args, "--bare breaks subscription login; never use it"
    return cmd + list(cfg.extra_args)


def parse_output(
    stdout_path: Path,
) -> tuple[dict | None, dict | None, list[dict], dict | None]:
    """(init event, final result event, api_retry events, last rate_limit_info) from json or
    stream-json stdout."""
    init = result = rate = None
    retries: list[dict] = []
    text = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.exists() else ""
    stripped = text.strip()
    if stripped.startswith("{") and "\n" not in stripped:
        try:
            ev = json.loads(stripped)
            return (None, ev if ev.get("type") == "result" else None, [], None)
        except json.JSONDecodeError:
            pass
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t, st = ev.get("type"), ev.get("subtype")
        if t == "system" and st == "init":
            init = ev
        elif t == "system" and st == "api_retry":
            retries.append(ev)
        elif t == "rate_limit_event":
            rate = ev.get("rate_limit_info")
        elif t == "result":
            result = ev
    return init, result, retries, rate


def rate_limit_summary(info: dict | None) -> dict | None:
    """Subscription window status reported in the stream (status, utilization per window)."""
    if not info:
        return None
    windows = info.get("unifiedWindows") or {}
    return {
        "status": info.get("status"),
        "type": info.get("rateLimitType"),
        "resets_at": info.get("resetsAt"),
        "is_using_overage": info.get("isUsingOverage"),
        "utilization": {k: (v or {}).get("utilization") for k, v in windows.items()},
    }


def read_tool_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def evidence_check(output: dict | None, calls: list[dict], alert_tx_id: int) -> dict:
    """Are cited ids ones the tools actually returned (or the alert itself, given in the prompt)?"""
    seen = {alert_tx_id}
    for c in calls:
        seen.update(c.get("returned_tx_ids") or [])
    cited = list((output or {}).get("evidence_tx_ids") or [])
    not_retrieved = [t for t in cited if t not in seen]
    return {
        "n_cited": len(cited),
        "cited_not_retrieved": not_retrieved,
        "all_cited_retrieved": not not_retrieved,
    }


def init_summary(init: dict | None) -> dict | None:
    if not init:
        return None
    return {
        k: init.get(k)
        for k in (
            "model",
            "tools",
            "mcp_servers",
            "plugins",
            "apiKeySource",
            "claude_code_version",
            "permissionMode",
            "slash_commands",
            "skills",
            "agents",
        )
        if k in init
    }


def run_one(
    cfg: Config, alert_id: int, run_idx: int, alert: dict, view: Path, map_path: Path, bin_: str
) -> dict | None:
    """Run one alert. Returns the record to append, or None for an infra failure (not done).

    Raises StopBatch for usage limits, auth failures or a billed API key.
    """
    run_dir = cfg.runs_dir / cfg.mode / f"{alert_id}_r{run_idx}"
    if run_dir.exists():
        shutil.rmtree(run_dir)  # leftovers from an unrecorded attempt
    run_dir.mkdir(parents=True)
    tool_log = run_dir / "tools.jsonl"
    stdout_path = run_dir / ("stream.jsonl" if cfg.output_format == "stream-json" else "out.json")
    stderr_path = run_dir / "stderr.txt"
    sys_prompt = run_dir / "system_prompt.txt"
    sys_prompt.write_text(SYSTEM_PROMPT, encoding="utf-8")
    mcp_json = run_dir / "mcp.json"
    cutoff = alert["cutoff"] if cfg.mode == "past" else None
    mcp_json.write_text(json.dumps(mcp_config(view, cutoff, tool_log), indent=2))
    prompt = describe_alert(alert)
    cmd = build_cmd(cfg, bin_, prompt, sys_prompt, mcp_json)
    (run_dir / "cmd.txt").write_text(shlex.join(cmd) + "\n")

    started = datetime.now().isoformat(timespec="seconds")
    t0 = time.monotonic()
    timed_out = False
    with tempfile.TemporaryDirectory(prefix="aml_agent_cwd_") as cwd:
        with open(stdout_path, "wb") as so, open(stderr_path, "wb") as se:
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=child_env(), stdout=so, stderr=se, stdin=subprocess.DEVNULL
            )
            try:
                rc = proc.wait(timeout=cfg.timeout_s)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    rc = proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    rc = proc.wait()
                timed_out = True
            except BaseException:
                proc.terminate()
                proc.wait()
                raise
    wall = time.monotonic() - t0
    init, result, retries, rate_info = parse_output(stdout_path)
    rate = rate_limit_summary(rate_info)
    stderr = stderr_path.read_text(encoding="utf-8", errors="replace")
    calls = [c for c in read_tool_log(tool_log) if c.get("tool")]

    key_source = (init or {}).get("apiKeySource")
    if key_source not in (None, "none"):
        raise StopBatch(
            f"run {alert_id}/r{run_idx} used apiKeySource={key_source!r} (API billing, not the "
            "subscription). Stopped. Remove the key source and re-run."
        )

    subtype = (result or {}).get("subtype")
    is_error = result is None or bool(result.get("is_error"))
    agent_outcome = (
        result is not None
        and not timed_out
        and ((subtype == "success" and not is_error) or subtype in AGENT_ERROR_SUBTYPES)
    )
    if not agent_outcome and rate and rate["status"] == "rejected":
        raise StopBatch(
            f"subscription limit ({rate['type']}) reached on alert {alert_id} run "
            f"{run_idx}; resets at {rate['resets_at']}"
        )
    if not agent_outcome:
        res_text = (result or {}).get("result")
        err_text = " ".join(
            [
                stderr[-4000:],
                res_text if isinstance(res_text, str) else "",
                " ".join(str(r.get("error")) for r in retries[-3:]),
            ]
        )
        if LIMIT_RE.search(err_text):
            raise StopBatch(
                f"usage / rate limit hit on alert {alert_id} run {run_idx}: "
                f"{(res_text or stderr[-300:])!s:.300}"
            )
        if AUTH_RE.search(err_text):
            raise StopBatch(
                f"authentication problem on alert {alert_id} run {run_idx}: "
                f"{(res_text or stderr[-300:])!s:.300}"
            )
        reason = "timeout" if timed_out else f"rc={rc} subtype={subtype} is_error={is_error}"
        print(f"  infra failure on {alert_id}/r{run_idx}: {reason}; see {run_dir}", file=sys.stderr)
        return None

    output = result.get("structured_output")
    ev = evidence_check(output, calls, alert["tx_id"])
    cited = list((output or {}).get("evidence_tx_ids") or [])
    m = tx_to_edge(map_path, cited) if cited else {}
    tools_seen = [t for t in ((init or {}).get("tools") or [])]
    return {
        "alert_id": alert_id,
        "tx_id": alert["tx_id"],
        "run_idx": run_idx,
        "mode": cfg.mode,
        "cutoff": cutoff,
        "model_requested": cfg.model,
        "started_at": started,
        "output": output,
        "has_output": output is not None,
        "is_error": bool(result.get("is_error")),
        "subtype": subtype,
        "stop_reason": result.get("stop_reason"),
        "num_turns": result.get("num_turns"),
        "duration_ms": result.get("duration_ms"),
        "duration_api_ms": result.get("duration_api_ms"),
        "wall_s": round(wall, 2),
        "total_cost_usd": result.get("total_cost_usd"),
        "usage": result.get("usage"),
        "model_usage": result.get("modelUsage"),
        "permission_denials": result.get("permission_denials"),
        "session_id": result.get("session_id"),
        "n_tool_calls": len(calls),
        "tool_calls_by_name": _count(c["tool"] for c in calls),
        "n_tool_errors": sum(1 for c in calls if c.get("error")),
        "evidence": ev,
        "evidence_edge_ids": [m.get(int(t)) for t in cited if str(t).lstrip("-").isdigit()],
        "api_retries": len(retries),
        "rate_limit": rate,
        "init": init_summary(init),
        "non_mcp_tools": [t for t in tools_seen if not str(t).startswith(f"mcp__{SERVER_NAME}__")],
        "harness": harness_fingerprint(),
        "tool_log": str(tool_log),
        "transcript": str(stdout_path),
    }


def _count(names) -> dict[str, int]:
    out: dict[str, int] = {}
    for n in names:
        out[n] = out.get(n, 0) + 1
    return out


# ---- batch -----------------------------------------------------------------------------------


def run_batch(cfg: Config, resume_hint: str = "") -> dict:
    # The child runs in an empty temp cwd, so every path handed to it must be absolute.
    for name in ("alerts", "sample", "transactions", "out", "runs_dir"):
        setattr(cfg, name, Path(getattr(cfg, name)).resolve())
    view, map_path = build_agent_view(cfg.transactions)
    sample = load_sample(cfg.sample)
    if len(set(sample)) != len(sample):
        raise ValueError("sample file has duplicate alert ids")
    alerts = load_alerts(cfg.alerts, sample, view, map_path)
    bin_ = resolve_claude_bin(cfg)
    cfg.out.parent.mkdir(parents=True, exist_ok=True)
    done = done_keys(cfg.out)
    todo = [
        (a, r)
        for r in range(cfg.runs)  # one full pass over the sample before any repeat
        for a in sample
        if (a, r, cfg.mode) not in done
    ]
    total_todo = len(todo)
    if cfg.limit is not None:
        todo = todo[: cfg.limit]
    stats = {
        "planned": len(todo),
        "remaining_before": total_todo,
        "recorded": 0,
        "failed": 0,
        "stopped": None,
    }
    print(
        f"{len(done)} runs already recorded; {total_todo} to do; running {len(todo)} "
        f"(mode={cfg.mode}, model={cfg.model})",
        file=sys.stderr,
    )
    consecutive = 0
    try:
        for i, (alert_id, run_idx) in enumerate(todo, 1):
            print(f"[{i}/{len(todo)}] alert {alert_id} run {run_idx}", file=sys.stderr)
            rec = run_one(cfg, alert_id, run_idx, alerts[alert_id], view, map_path, bin_)
            if rec is None:
                stats["failed"] += 1
                consecutive += 1
                if consecutive >= cfg.max_consecutive_failures:
                    raise StopBatch(f"{consecutive} infra failures in a row")
                continue
            consecutive = 0
            with open(cfg.out, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
            stats["recorded"] += 1
            util = ((rec.get("rate_limit") or {}).get("utilization")) or {}
            high = {k: v for k, v in util.items() if v is not None and v >= cfg.stop_at_utilization}
            if high:
                raise StopBatch(f"subscription utilization {high} >= {cfg.stop_at_utilization}")
            o = rec["output"] or {}
            print(
                f"    {rec['subtype']} turns={rec['num_turns']} "
                f"decision={o.get('decision')} p={o.get('p_laundering')}",
                file=sys.stderr,
            )
    except StopBatch as e:
        stats["stopped"] = str(e)
        print(f"\nSTOPPED: {e}", file=sys.stderr)
        print(
            "Finished runs are saved. To resume, run the same command again"
            + (f":\n  {resume_hint}" if resume_hint else "."),
            file=sys.stderr,
        )
    except KeyboardInterrupt:
        stats["stopped"] = "interrupted"
        print(
            "\nInterrupted. Finished runs are saved; re-run the same command to resume"
            + (f":\n  {resume_hint}" if resume_hint else "."),
            file=sys.stderr,
        )
    return stats


def parse_args(argv: list[str] | None = None) -> Config:
    root = Path(__file__).resolve().parents[3]
    p = argparse.ArgumentParser(description="Run the AML investigation agent (claude -p) serially.")
    p.add_argument("--alerts", type=Path, default=root / "outputs/baseline/alerts.parquet")
    p.add_argument(
        "--sample",
        type=Path,
        required=True,
        help="alert ids (edge_id): .txt one per line, or csv/parquet/json(l) column",
    )
    p.add_argument(
        "--transactions", type=Path, default=root / "data/processed/transactions.parquet"
    )
    p.add_argument("--out", type=Path, default=root / "outputs/agent_runs.jsonl")
    p.add_argument(
        "--runs-dir",
        type=Path,
        default=root / "outputs/agent_runs",
        help="per-run folder: tool ledger, transcript, mcp.json, stderr",
    )
    p.add_argument("--runs", type=int, default=1, help="run indices 0..N-1 per alert")
    p.add_argument(
        "--mode",
        choices=MODES,
        default="past",
        help="past = cutoff at alert time (main run); all = leakage check only",
    )
    p.add_argument("--limit", type=int, help="run at most N not-yet-done runs")
    p.add_argument("--model", default="haiku")
    p.add_argument("--max-turns", type=int, default=15)
    p.add_argument("--output-format", choices=["stream-json", "json"], default="stream-json")
    p.add_argument(
        "--keep-user-settings",
        action="store_true",
        help="do not pass --setting-sources project (loads user plugins/hooks)",
    )
    p.add_argument("--timeout", type=int, default=900, help="seconds per run")
    p.add_argument(
        "--stop-at-utilization",
        type=float,
        default=0.95,
        help="stop after a run whose subscription window utilization reaches this",
    )
    p.add_argument("--claude-bin", help=f"claude executable (default ${CLAUDE_BIN_ENV} or PATH)")
    a = p.parse_args(argv)
    return Config(
        alerts=a.alerts,
        sample=a.sample,
        transactions=a.transactions,
        out=a.out,
        runs_dir=a.runs_dir,
        runs=a.runs,
        mode=a.mode,
        limit=a.limit,
        model=a.model,
        max_turns=a.max_turns,
        output_format=a.output_format,
        keep_user_settings=a.keep_user_settings,
        timeout_s=a.timeout,
        stop_at_utilization=a.stop_at_utilization,
        claude_bin=a.claude_bin,
    )


def main(argv: list[str] | None = None) -> int:
    cfg = parse_args(argv)
    hint = shlex.join([sys.executable, *sys.argv]) if argv is None else ""
    stats = run_batch(cfg, resume_hint=hint)
    print(json.dumps(stats), file=sys.stderr)
    return 2 if stats["stopped"] else 0
