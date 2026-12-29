"""One clean Claude Agent SDK query per agent run (subscription only, no ambient context).

The lessons from the headless harness (docs/agent-harness.md) carried over to the SDK:

- **Subscription only.** ``ANTHROPIC_API_KEY`` / ``ANTHROPIC_AUTH_TOKEN`` (and a parent Claude
  Code session's variables) are removed from this process's environment for the whole
  investigation (``clean_environment``), because the SDK merges ``os.environ`` into the CLI's
  environment and ``options.env`` can only add or override, never remove. Every run's
  ``system/init`` message is checked: ``apiKeySource`` must be ``"none"`` or the run (and the
  investigation) stops.
- **No ambient context.** ``setting_sources=[]`` (no user/project/local settings, so no user
  plugins, hooks or CLAUDE.md), ``CLAUDE_CODE_DISABLE_AUTO_MEMORY=1``, ``tools=[]`` (no built-in
  tools), ``strict_mcp_config=True`` with only the agent's gateway (plus the lead's in-process
  delegate server), ``permission_mode="dontAsk"`` with an exact allowlist, our own system prompt,
  no session persistence, and ``cwd`` = a fresh empty temp dir. The init message's tool list is
  checked against the allowlist.
- **Never bare mode** (``--bare`` reads only API keys, never the claude.ai login). Asserted.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import tempfile
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from aml_triage.agent.runner import SET_ENV, STRIP_ENV

# Gateways start upstream tool servers (DuckDB on the full data) before they answer; the lead's
# delegate tool runs whole specialist agents, so its calls take minutes.
RUN_ENV = {
    **SET_ENV,
    "MCP_TIMEOUT": "90000",
    "MCP_TOOL_TIMEOUT": "1800000",
}
STRUCTURED_OUTPUT_TOOL = "StructuredOutput"
DENIED_PREFIX = "DENIED by the policy gateway"


class CleanRunError(RuntimeError):
    """The run was not clean (API key in use, unexpected tools, gateway not connected, ...).
    Stops the whole investigation."""


class UsageLimitError(RuntimeError):
    """The subscription's usage limit was hit. Stops the whole investigation."""


class QueryFn(Protocol):
    def __call__(self, *, prompt: str, options: Any) -> AsyncIterator[Any]: ...


@contextmanager
def clean_environment() -> Iterator[None]:
    """Remove API-key and parent-session variables from ``os.environ`` for the duration (the SDK
    copies ``os.environ`` into every CLI it starts). Restored afterwards."""
    saved = {k: os.environ.pop(k) for k in STRIP_ENV if k in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


def assert_environment_clean() -> None:
    leaked = [k for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN") if os.environ.get(k)]
    if leaked:
        raise CleanRunError(f"refusing to start an agent with {leaked} set (subscription only)")


@dataclass
class AgentRunSpec:
    role: str
    agent_id: str
    purpose: str  # e.g. "investigate", "draft", "revision", "verify-1"
    prompt: str
    system_prompt: str
    mcp_servers: dict[str, Any]
    allowed_tools: list[str]
    schema: dict[str, Any]
    max_turns: int
    model: str
    run_dir: Path
    cli_path: str | None = None
    # Benchmark runs: every one of these tools must be offered at init (the same tool list in
    # every arm, docs/archive/injection-plan.md prerequisite 2); a missing one stops the run.
    expect_tools: list[str] | None = None


# Tool arguments kept on a ToolCall: the live-event allow-list (mailo-events/1 ``tool_call.args``,
# docs/workspace-app.md). Ids, enums and small numbers only; free text (memory notes, queries,
# drafts) is never kept.
EVENT_ARG_KEYS = (
    "account",
    "counterparty",
    "direction",
    "tx_id",
    "limit",
    "before_tx_id",
    "evidence_id",
    "case_id",
)


def event_args(raw: Any) -> dict[str, Any]:
    """The allow-listed, scalar arguments of one tool call."""
    if not isinstance(raw, dict):
        return {}
    return {
        k: raw[k]
        for k in EVENT_ARG_KEYS
        if k in raw
        and (raw[k] is None or isinstance(raw[k], int | float | str))
        and not isinstance(raw[k], bool)
    }


@dataclass
class ToolCall:
    name: str
    id: str
    is_error: bool | None = None
    denied: bool = False
    text: str | None = None  # result text, kept in memory for the orchestrator (not reported)
    t_start_ns: int | None = None
    t_end_ns: int | None = None
    args: dict[str, Any] | None = None  # allow-listed arguments only (EVENT_ARG_KEYS)


@dataclass
class AgentRunResult:
    role: str
    agent_id: str
    purpose: str
    structured_output: Any = None
    subtype: str | None = None
    is_error: bool = True
    num_turns: int | None = None
    total_cost_usd: float | None = None
    duration_ms: int | None = None
    duration_api_ms: int | None = None
    wall_s: float | None = None
    usage: dict[str, Any] | None = None
    model: str | None = None
    api_key_source: str | None = None
    init_tools: list[str] = field(default_factory=list)
    init_mcp_servers: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    permission_denials: list[Any] = field(default_factory=list)
    rate_limit: dict[str, Any] | None = None  # last rate-limit event seen in the run
    rate_limit_first: dict[str, Any] | None = None  # first one (utilisation before the run)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return (
            not self.is_error and self.subtype == "success" and self.structured_output is not None
        )

    def gateway_calls(self, server: str = "aml") -> list[ToolCall]:
        prefix = f"mcp__{server}__"
        return [c for c in self.tool_calls if c.name.startswith(prefix)]

    def summary(self) -> dict[str, Any]:
        """Per-agent stats for report.json (no tool result text)."""
        gw = self.gateway_calls()
        return {
            "role": self.role,
            "agent_id": self.agent_id,
            "purpose": self.purpose,
            "ok": self.ok,
            "subtype": self.subtype,
            "num_turns": self.num_turns,
            "total_cost_usd": self.total_cost_usd,
            "duration_ms": self.duration_ms,
            "duration_api_ms": self.duration_api_ms,
            "wall_s": self.wall_s,
            "model": self.model,
            "api_key_source": self.api_key_source,
            "n_tool_calls": len(self.tool_calls),
            "n_gateway_calls": len(gw),
            "tool_calls_by_name": dict(Counter(c.name for c in self.tool_calls)),
            "gateway_denials": [c.name for c in gw if c.denied],
            "permission_denials": self.permission_denials,
            "init_tools": self.init_tools,
            "rate_limit": self.rate_limit,
            "rate_limit_first": self.rate_limit_first,
            "usage": self.usage,
            "errors": self.errors,
        }


def build_options(spec: AgentRunSpec, cwd: Path, stderr: Callable[[str], None] | None = None):
    """``ClaudeAgentOptions`` for one clean run."""
    from claude_agent_sdk import ClaudeAgentOptions

    extra_args: dict[str, str | None] = {"no-session-persistence": None}
    if "bare" in extra_args:  # never: bare mode ignores the subscription login
        raise CleanRunError("bare mode is not allowed")
    return ClaudeAgentOptions(
        system_prompt=spec.system_prompt,
        tools=[],  # no built-in tools at all
        allowed_tools=list(spec.allowed_tools),
        mcp_servers=dict(spec.mcp_servers),
        strict_mcp_config=True,
        setting_sources=[],
        permission_mode="dontAsk",
        max_turns=spec.max_turns,
        model=spec.model,
        cwd=str(cwd),
        env=dict(RUN_ENV),
        output_format={"type": "json_schema", "schema": spec.schema},
        extra_args=extra_args,
        stderr=stderr,
        cli_path=spec.cli_path,
    )


def _jsonable(msg: Any) -> dict[str, Any]:
    if dataclasses.is_dataclass(msg) and not isinstance(msg, type):
        d = {"_type": type(msg).__name__}
        for f in dataclasses.fields(msg):
            v = getattr(msg, f.name)
            if f.name == "instance":
                continue
            d[f.name] = _plain(v)
        return d
    return {"_type": type(msg).__name__, "repr": repr(msg)}


def _plain(v: Any) -> Any:
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return _jsonable(v)
    if isinstance(v, Mapping):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [_plain(x) for x in v]
    if isinstance(v, str | int | float | bool) or v is None:
        return v
    return repr(v)


def _result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    out = []
    for c in content:
        if isinstance(c, Mapping) and c.get("type") == "text":
            out.append(str(c.get("text", "")))
    return "\n".join(out)


def check_init(spec: AgentRunSpec, data: Mapping[str, Any]) -> None:
    """Fail unless the run is on the subscription, sees only allowed tools and its gateway is up."""
    source = data.get("apiKeySource")
    if source != "none":
        raise CleanRunError(f"{spec.agent_id}: apiKeySource={source!r} (must be 'none')")
    allowed = set(spec.allowed_tools) | {STRUCTURED_OUTPUT_TOOL}
    extra = sorted(set(data.get("tools") or ()) - allowed)
    if extra:
        raise CleanRunError(f"{spec.agent_id}: unexpected tools offered: {extra}")
    if spec.expect_tools is not None:
        missing = sorted(set(spec.expect_tools) - set(data.get("tools") or ()))
        if missing:
            raise CleanRunError(f"{spec.agent_id}: expected tools not offered: {missing}")
    servers = {s.get("name"): s.get("status") for s in data.get("mcp_servers") or ()}
    unexpected = sorted(set(servers) - set(spec.mcp_servers))
    if unexpected:
        raise CleanRunError(f"{spec.agent_id}: unexpected MCP servers: {unexpected}")
    down = sorted(n for n, st in servers.items() if st != "connected")
    if down:
        raise CleanRunError(f"{spec.agent_id}: MCP server(s) not connected: {down}")


def rate_limit_record(info: Any) -> dict[str, Any]:
    """Status plus per-window utilisation (``five_hour``, ``seven_day``, ...) from a
    ``RateLimitInfo``. The CLI puts the windows in ``raw["unifiedWindows"]``; the top-level
    ``utilization`` is often null."""
    raw = getattr(info, "raw", None) or {}
    windows = raw.get("unifiedWindows") or {}
    util = {str(k): (v or {}).get("utilization") for k, v in windows.items()}
    if not util and getattr(info, "utilization", None) is not None:
        util = {str(info.rate_limit_type or "unknown"): info.utilization}
    return {
        "status": info.status,
        "type": info.rate_limit_type,
        "resets_at": getattr(info, "resets_at", None),
        "utilization": util,
    }


async def run_agent(
    spec: AgentRunSpec,
    query_fn: QueryFn | None = None,
    *,
    should_abort: Callable[[], BaseException | None] | None = None,
    on_tool_result: Callable[[ToolCall], None] | None = None,
) -> AgentRunResult:
    """Run one agent to completion. Raises CleanRunError / UsageLimitError (stop everything);
    an agent that merely fails (max turns, no output) comes back with ``ok == False``."""
    from claude_agent_sdk import (
        AssistantMessage,
        RateLimitEvent,
        ResultMessage,
        SystemMessage,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    )

    if query_fn is None:
        from claude_agent_sdk import query as query_fn  # type: ignore[assignment]
    assert_environment_clean()
    spec.run_dir.mkdir(parents=True, exist_ok=True)
    cwd = Path(tempfile.mkdtemp(prefix="aml-agent-cwd-"))
    stderr_fh = open(spec.run_dir / "stderr.txt", "a", encoding="utf-8")
    transcript = open(spec.run_dir / "transcript.jsonl", "w", encoding="utf-8")
    res = AgentRunResult(spec.role, spec.agent_id, spec.purpose)
    by_id: dict[str, ToolCall] = {}
    saw_init = False
    t0 = time.perf_counter()
    try:
        options = build_options(spec, cwd, stderr=lambda line: stderr_fh.write(line + "\n"))
        (spec.run_dir / "options.json").write_text(
            json.dumps(
                {
                    "model": spec.model,
                    "max_turns": spec.max_turns,
                    "allowed_tools": spec.allowed_tools,
                    "mcp_servers": {
                        k: {kk: vv for kk, vv in v.items() if kk != "instance"}
                        for k, v in spec.mcp_servers.items()
                    },
                    "setting_sources": [],
                    "tools": [],
                    "permission_mode": "dontAsk",
                    "env": RUN_ENV,
                },
                indent=1,
                default=str,
            )
        )
        stream = query_fn(prompt=spec.prompt, options=options)
        async with aclosing(stream):
            async for msg in stream:
                transcript.write(json.dumps(_jsonable(msg), default=str) + "\n")
                transcript.flush()
                if isinstance(msg, SystemMessage) and msg.subtype == "init":
                    saw_init = True
                    data = msg.data or {}
                    res.api_key_source = data.get("apiKeySource")
                    res.model = data.get("model")
                    res.init_tools = list(data.get("tools") or ())
                    res.init_mcp_servers = list(data.get("mcp_servers") or ())
                    check_init(spec, data)
                elif isinstance(msg, AssistantMessage):
                    if not saw_init:
                        raise CleanRunError(
                            f"{spec.agent_id}: no init message before the model ran"
                        )
                    for block in msg.content:
                        if isinstance(block, ToolUseBlock):
                            call = ToolCall(
                                block.name,
                                block.id,
                                t_start_ns=time.time_ns(),
                                args=event_args(block.input),
                            )
                            by_id[block.id] = call
                            res.tool_calls.append(call)
                elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                    for block in msg.content:
                        if isinstance(block, ToolResultBlock) and block.tool_use_id in by_id:
                            call = by_id[block.tool_use_id]
                            call.is_error = bool(block.is_error)
                            call.text = _result_text(block.content)
                            call.denied = call.text.startswith(DENIED_PREFIX)
                            call.t_end_ns = time.time_ns()
                            if on_tool_result is not None:
                                on_tool_result(call)
                elif isinstance(msg, RateLimitEvent):
                    info = msg.rate_limit_info
                    res.rate_limit = rate_limit_record(info)
                    if res.rate_limit_first is None:
                        res.rate_limit_first = res.rate_limit
                    if info.status == "rejected":
                        raise UsageLimitError(f"{spec.agent_id}: subscription usage limit reached")
                elif isinstance(msg, ResultMessage):
                    res.subtype = msg.subtype
                    res.is_error = bool(msg.is_error)
                    res.num_turns = msg.num_turns
                    res.total_cost_usd = msg.total_cost_usd
                    res.duration_ms = msg.duration_ms
                    res.duration_api_ms = msg.duration_api_ms
                    res.usage = msg.usage
                    res.structured_output = msg.structured_output
                    res.permission_denials = list(msg.permission_denials or [])
                    res.errors = list(msg.errors or [])
                if should_abort is not None and (exc := should_abort()) is not None:
                    raise exc
        if not saw_init:
            raise CleanRunError(f"{spec.agent_id}: the run produced no init message")
        if res.subtype is None:
            res.errors.append("no result message")
    finally:
        res.wall_s = round(time.perf_counter() - t0, 2)
        transcript.close()
        stderr_fh.close()
        shutil.rmtree(cwd, ignore_errors=True)
    return res
