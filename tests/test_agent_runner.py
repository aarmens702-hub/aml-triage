"""Runner: loop, resume, error handling and wiring, with a fake `claude` executable.

The fake is written to tmp_path and selected with AML_CLAUDE_BIN. Its behaviour is set by
FAKE_CLAUDE_MODE; it appends what it saw (argv, env, cwd) to FAKE_CLAUDE_RECORD.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import polars as pl
import pytest

from aml_triage.agent import runner as R
from aml_triage.agent.prompt import SYSTEM_PROMPT
from aml_triage.agent.store import build_agent_view
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV

FAKE = r"""#!__PY__
import json, os, re, sys

argv = sys.argv[1:]
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
rec_path = os.environ["FAKE_CLAUDE_RECORD"]
counter = rec_path + ".count"
n = int(open(counter).read()) if os.path.exists(counter) else 0
open(counter, "w").write(str(n + 1))

def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None

prompt = opt("-p")
with open(rec_path, "a") as fh:
    fh.write(json.dumps({
        "argv": argv, "cwd": os.getcwd(), "cwd_files": os.listdir("."),
        "env_api_key": "ANTHROPIC_API_KEY" in os.environ,
        "env_auto_memory": os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY"),
        "env_claudecode": "CLAUDECODE" in os.environ,
    }) + "\n")

fmt = opt("--output-format")
tx_id = int(re.search(r"tx_id: (\d+)", prompt).group(1))
from_acct = re.search(r"from account: (\S+)", prompt).group(1)
key_source = "ANTHROPIC_API_KEY" if mode == "apikey" else "none"
init = {"type": "system", "subtype": "init", "model": "claude-haiku-x", "apiKeySource": key_source,
        "tools": ["mcp__aml__account_summary", "mcp__aml__list_transactions",
                  "mcp__aml__counterparties", "mcp__aml__get_transaction"],
        "mcp_servers": [{"name": "aml", "status": "connected"}], "plugins": []}
out = {"decision": "escalate", "p_laundering": 0.8, "typology": "fan-out",
       "evidence_tx_ids": [tx_id], "rationale": "fake"}

if mode == "mcp":
    import anyio
    from mcp import Client, StdioServerParameters
    cfg = json.load(open(opt("--mcp-config")))["mcpServers"]["aml"]
    async def go():
        params = StdioServerParameters(command=cfg["command"], args=cfg["args"],
                                       env=dict(os.environ))
        async with Client(params) as c:
            r = await c.call_tool("list_transactions", {"account": from_acct})
            return r.structured_content
    lt = anyio.run(go)
    ids = [t["tx_id"] for t in lt["transactions"]][:3]
    out["evidence_tx_ids"] = ids + [999999999]

result = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 4,
          "duration_ms": 1234, "duration_api_ms": 1000, "total_cost_usd": 0.01,
          "usage": {"input_tokens": 429, "output_tokens": 401}, "session_id": "s",
          "result": "", "structured_output": out}

limit_after = os.environ.get("FAKE_LIMIT_AFTER")
if mode == "crash":
    sys.stderr.write("boom\n"); sys.exit(1)
if mode == "max_turns":
    result.update(subtype="error_max_turns", is_error=True)
    result.pop("structured_output")
if mode == "api_error":
    result.update(is_error=True, result="API Error: 500 internal server error")
    result.pop("structured_output")
if mode == "auth":
    result.update(is_error=True, result="Not logged in · Please run /login")
    result.pop("structured_output")
if limit_after is not None and n >= int(limit_after):
    result.update(is_error=True, result="Claude AI usage limit reached|1765000000")
    result.pop("structured_output", None)

util = float(os.environ.get("FAKE_UTILIZATION", "0.2"))
rate = {"type": "rate_limit_event", "rate_limit_info": {
    "status": "allowed", "rateLimitType": "five_hour", "resetsAt": 1797225600,
    "unifiedWindows": {"five_hour": {"utilization": util}, "seven_day": {"utilization": 0.1}}}}
if fmt == "stream-json":
    print(json.dumps(init))
    print(json.dumps(rate))
    print(json.dumps({"type": "assistant", "message": {"content": []}}))
    print(json.dumps(result))
else:
    print(json.dumps(result))
sys.exit(1 if result["is_error"] else 0)
"""


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    d = tmp_path_factory.mktemp("runner_data")
    tx = d / "transactions.parquet"
    convert_transactions(TRANS_CSV, tx)
    build_agent_view(tx)
    df = pl.read_parquet(tx).sort("timestamp")
    # 2 laundering + 2 normal alerts from the second half of the period
    late = df.tail(df.height // 2)
    pick = pl.concat(
        [
            late.filter(pl.col("is_laundering") == 1).head(2),
            late.filter(pl.col("is_laundering") == 0).head(2),
        ]
    )
    alerts = pick.select(
        "edge_id",
        "is_laundering",
        pl.lit(0.9).alias("score"),
        pl.lit("FAN-OUT").alias("typology"),
        pl.lit("test").alias("split"),
    )
    alerts_p = d / "alerts.parquet"
    alerts.write_parquet(alerts_p)
    sample = d / "sample.txt"
    sample.write_text("# sampled alert ids\n" + "\n".join(map(str, pick["edge_id"])) + "\n")
    return {
        "tx": tx,
        "alerts": alerts_p,
        "sample": sample,
        "ids": pick["edge_id"].to_list(),
        "dir": d,
    }


@pytest.fixture()
def fake(tmp_path, monkeypatch):
    path = tmp_path / "fake_claude"
    path.write_text(FAKE.replace("__PY__", sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    record = tmp_path / "fake_record.jsonl"
    monkeypatch.setenv(R.CLAUDE_BIN_ENV, str(path))
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ok")
    monkeypatch.delenv("FAKE_LIMIT_AFTER", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-never-reach-the-child")
    monkeypatch.setenv("CLAUDECODE", "1")
    return {"record": record}


def cfg(data, tmp_path, **kw) -> R.Config:
    base = dict(
        alerts=data["alerts"],
        sample=data["sample"],
        transactions=data["tx"],
        out=tmp_path / "out" / "agent_runs.jsonl",
        runs_dir=tmp_path / "out" / "runs",
    )
    base.update(kw)
    return R.Config(**base)


def lines(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def seen(fake) -> list[dict]:
    return lines(fake["record"])


def test_loop_records_every_run_with_clean_command_and_env(data, fake, tmp_path):
    c = cfg(data, tmp_path, runs=2)
    stats = R.run_batch(c)
    assert stats["recorded"] == 8 and stats["stopped"] is None
    recs = lines(c.out)
    assert {(r["alert_id"], r["run_idx"], r["mode"]) for r in recs} == {
        (a, i, "past") for a in data["ids"] for i in range(2)
    }
    # run index is the outer loop: a full pass before repeats
    assert [r["run_idx"] for r in recs] == [0] * 4 + [1] * 4
    r0 = recs[0]
    assert r0["output"]["decision"] == "escalate" and r0["has_output"]
    assert r0["num_turns"] == 4 and r0["usage"]["input_tokens"] == 429
    assert r0["evidence"]["all_cited_retrieved"]  # the alert itself counts as given
    assert r0["evidence_edge_ids"] == [r0["alert_id"]]
    assert r0["non_mcp_tools"] == [] and r0["init"]["apiKeySource"] == "none"
    assert r0["cutoff"] and Path(r0["tool_log"]).parent.exists()

    calls = seen(fake)
    assert len(calls) == 8
    for call in calls:
        a = call["argv"]
        assert not call["env_api_key"] and not call["env_claudecode"]
        assert call["env_auto_memory"] == "1"
        assert call["cwd_files"] == [] and "aml_agent_cwd_" in call["cwd"]
        assert "--bare" not in a
        assert a[a.index("--model") + 1] == "haiku"
        assert a[a.index("--max-turns") + 1] == "15"
        assert a[a.index("--tools") + 1] == ""
        assert a[a.index("--allowedTools") + 1] == "mcp__aml__*"
        assert a[a.index("--permission-mode") + 1] == "dontAsk"
        for flag in (
            "--strict-mcp-config",
            "--no-session-persistence",
            "--json-schema",
            "--system-prompt-file",
            "--mcp-config",
        ):
            assert flag in a
        assert Path(a[a.index("--system-prompt-file") + 1]).read_text() == SYSTEM_PROMPT
        mcp = json.loads(Path(a[a.index("--mcp-config") + 1]).read_text())
        sargs = mcp["mcpServers"]["aml"]["args"]
        assert "--cutoff" in sargs and "--all-data" not in sargs
        prompt = a[a.index("-p") + 1]
        for leak in ("laundering", "score", "FAN-OUT", "edge", "synthetic"):
            assert leak.lower() not in prompt.lower()
    assert "synthetic" not in SYSTEM_PROMPT.lower()


def test_resume_and_limit(data, fake, tmp_path):
    c = cfg(data, tmp_path, runs=2, limit=3)
    assert R.run_batch(c)["recorded"] == 3
    assert len(lines(c.out)) == 3
    c.limit = None
    assert R.run_batch(c)["recorded"] == 5
    assert R.run_batch(c)["recorded"] == 0
    keys = [(r["alert_id"], r["run_idx"], r["mode"]) for r in lines(c.out)]
    assert len(keys) == len(set(keys)) == 8
    assert len(seen(fake)) == 8  # no call was repeated
    # the other mode is tracked separately
    c.mode, c.runs = "all", 1
    assert R.run_batch(c)["recorded"] == 4
    a = seen(fake)[-1]["argv"]
    sargs = json.loads(Path(a[a.index("--mcp-config") + 1]).read_text())["mcpServers"]["aml"]
    assert "--all-data" in sargs["args"] and "--cutoff" not in sargs["args"]


def test_usage_limit_stops_cleanly_and_resumes(data, fake, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_LIMIT_AFTER", "2")
    c = cfg(data, tmp_path)
    stats = R.run_batch(c, resume_hint="uv run python scripts/run_agent.py --sample s.txt")
    assert stats["recorded"] == 2 and "limit" in stats["stopped"]
    assert len(seen(fake)) == 3  # stopped right after the limited call
    err = capsys.readouterr().err
    assert "To resume" in err and "scripts/run_agent.py" in err
    assert len(lines(c.out)) == 2  # the limited run was not recorded
    monkeypatch.delenv("FAKE_LIMIT_AFTER")
    stats = R.run_batch(c)
    assert stats["recorded"] == 2 and stats["stopped"] is None
    assert {r["alert_id"] for r in lines(c.out)} == set(data["ids"])


def test_high_subscription_utilization_stops_after_recording(data, fake, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_UTILIZATION", "0.97")
    c = cfg(data, tmp_path)
    stats = R.run_batch(c)
    assert stats["recorded"] == 1 and "utilization" in stats["stopped"]
    r = lines(c.out)[0]
    assert r["rate_limit"]["utilization"]["five_hour"] == 0.97
    assert r["rate_limit"]["status"] == "allowed"


def test_max_turns_is_recorded_as_agent_outcome(data, fake, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "max_turns")
    c = cfg(data, tmp_path, limit=1)
    assert R.run_batch(c)["recorded"] == 1
    r = lines(c.out)[0]
    assert r["is_error"] and r["subtype"] == "error_max_turns" and r["output"] is None
    assert not r["has_output"]


@pytest.mark.parametrize("mode", ["crash", "api_error"])
def test_infra_failures_not_recorded_and_stop_after_three(data, fake, tmp_path, monkeypatch, mode):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", mode)
    c = cfg(data, tmp_path)
    stats = R.run_batch(c)
    assert stats["recorded"] == 0 and stats["failed"] == 3
    assert "in a row" in stats["stopped"]
    assert not c.out.exists() or lines(c.out) == []


@pytest.mark.parametrize("mode,msg", [("auth", "authentication"), ("apikey", "apiKeySource")])
def test_auth_problems_and_api_key_billing_stop_the_batch(
    data, fake, tmp_path, monkeypatch, mode, msg
):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", mode)
    c = cfg(data, tmp_path)
    stats = R.run_batch(c)
    assert msg in stats["stopped"] and stats["recorded"] == 0
    assert len(seen(fake)) == 1


def test_relative_paths_are_made_absolute(data, fake, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "mcp")  # the fake opens the mcp config + server
    monkeypatch.chdir(tmp_path)
    c = cfg(data, tmp_path, limit=1, out=Path("rel/agent_runs.jsonl"), runs_dir=Path("rel/runs"))
    assert R.run_batch(c)["recorded"] == 1
    a = seen(fake)[0]["argv"]
    for flag in ("--system-prompt-file", "--mcp-config"):
        assert Path(a[a.index(flag) + 1]).is_absolute()
    assert lines(tmp_path / "rel/agent_runs.jsonl")[0]["n_tool_calls"] == 1


def test_json_output_format_is_parsed(data, fake, tmp_path):
    c = cfg(data, tmp_path, output_format="json", limit=1)
    assert R.run_batch(c)["recorded"] == 1
    r = lines(c.out)[0]
    assert r["output"]["decision"] == "escalate" and r["init"] is None
    assert "--verbose" not in seen(fake)[0]["argv"]


def test_end_to_end_through_real_mcp_server(data, fake, tmp_path, monkeypatch):
    """The fake starts our server from the per-run mcp.json and calls a tool over stdio."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "mcp")
    c = cfg(data, tmp_path, limit=1)
    assert R.run_batch(c)["recorded"] == 1
    r = lines(c.out)[0]
    ledger = [json.loads(x) for x in Path(r["tool_log"]).read_text().splitlines()]
    assert ledger[0]["event"] == "start" and ledger[0]["cutoff"] == r["cutoff"]
    assert not ledger[0]["all_data"]
    call = ledger[1]
    assert call["tool"] == "list_transactions" and call["returned_tx_ids"]
    assert r["n_tool_calls"] == 1 and r["tool_calls_by_name"] == {"list_transactions": 1}
    # every returned transaction is at or before the alert time
    view = pl.read_parquet(data["tx"].parent / "agent_tx.parquet")
    got = view.filter(pl.col("tx_id").is_in(call["returned_tx_ids"]))
    assert got["timestamp"].max().isoformat(sep=" ") <= r["cutoff"]
    # cited ids: 3 retrieved + 1 fabricated
    assert r["evidence"]["cited_not_retrieved"] == [999999999]
    assert r["evidence_edge_ids"][-1] is None and all(
        e is not None for e in r["evidence_edge_ids"][:-1]
    )


def test_sample_loading_and_validation(data, tmp_path):
    ids = data["ids"]
    assert R.load_sample(data["sample"]) == ids
    p = tmp_path / "s.parquet"
    pl.DataFrame({"alert_id": ids}).write_parquet(p)
    assert R.load_sample(p) == ids
    bad = tmp_path / "bad.txt"
    bad.write_text("123456789\n")
    from aml_triage.agent.store import agent_paths

    view, mp = agent_paths(data["tx"])
    with pytest.raises(ValueError, match="not in"):
        R.load_alerts(data["alerts"], [123456789], view, mp)
    a = R.load_alerts(data["alerts"], ids, view, mp)
    assert set(a) == set(ids)
    assert set(a[ids[0]]) >= {"tx_id", "cutoff", "from_account", "to_account"}
    assert not {"is_laundering", "score", "typology"} & set(a[ids[0]])


def test_child_env_strips_api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "y")
    env = R.child_env()
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert os.environ["ANTHROPIC_API_KEY"] == "x"  # parent untouched
