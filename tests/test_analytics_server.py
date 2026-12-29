"""Analytics MCP server (agent/analytics_server.py): tool contract, case scope and leakage.

Every tool in both modes: text + structuredContent (equal), an example in the description, no
label / edge id / numeric id key, no account outside the case, no tx_id outside the case or
after the cutoff; out-of-case replies byte-identical to unknown ones; actionable errors."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any

import anyio
import polars as pl
import pytest
from mcp import Client
from test_analytics import CASE, CUTOFF, A, E, X, view  # noqa: F401  (view is a fixture)

from aml_triage.agent import analytics_server as srv
from aml_triage.agent.contract import ERROR_CODES
from aml_triage.agent.store import FORBIDDEN_COLUMNS, build_agent_view
from aml_triage.analytics.scope import CaseScope
from aml_triage.case import open_case
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV

LEAK_KEYS = set(FORBIDDEN_COLUMNS) | {"alert_id", "entity_id", "entity_name", "bank_name"}
ACCOUNT_RE = re.compile(r"^[0-9A-Za-z]+:[0-9A-Za-z]+$")
IN_CASE_TX = {1, 2, 3, 4, 5, 6, 8, 9, 11, 12, 13}


@pytest.fixture(scope="module")
def server(view):  # noqa: F811
    s = CaseScope(
        view["view"], CASE, CUTOFF, alert={"from_account": A}, memory_limit="256MB", threads=1
    )
    yield srv.build_server(s, view["registry"])
    s.close()


def run(server, script):
    async def go():
        async with Client(server) as c:
            return await script(c)

    return anyio.run(go)


def call(server, name, args):
    return run(server, lambda c: c.call_tool(name, args))


def text(res) -> str:
    assert len(res.content) == 1 and res.content[0].type == "text", res
    return res.content[0].text


def walk(obj: Any, key: str | None = None):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield ("key", k, None)
            yield from walk(v, k)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v, key)
    else:
        yield ("value", obj, key)


def assert_clean(payload: dict, case=CASE, tx_ok=IN_CASE_TX):
    for kind, v, parent in walk(payload):
        if kind == "key":
            assert v not in LEAK_KEYS, v
        elif isinstance(v, str) and ACCOUNT_RE.match(v):
            assert v in case, f"out-of-case account {v!r}"
        elif parent in ("tx_id", "tx_ids") and tx_ok is not None:
            assert v in tx_ok, f"tx_id {v} not an in-case, past transaction"


CALLS = [
    ("case_timeline", {}),
    ("case_timeline", {"account": E, "bucket": "hour"}),
    ("flow_summary", {"depth": 3}),
    ("flow_summary", {"source": E, "direction": "in", "depth": 2}),
    ("counterparty_risk", {"account": A}),
    ("normalise_amounts", {"tx_ids": [8, 7, 14, 99999]}),
    ("structuring_scan", {"account": E}),
    ("entity_owner", {}),
    ("entity_owner", {"account": A}),
]


def test_tools_list_order_and_examples(server):
    tools = run(server, lambda c: c.list_tools()).tools
    assert tuple(t.name for t in tools) == srv.TOOL_NAMES
    for t in tools:
        assert "Example: " + t.name + "(" in t.description
        assert t.annotations.read_only_hint is True
        assert "response_format" in t.input_schema["properties"]


@pytest.mark.parametrize("fmt", ["detailed", "concise"])
@pytest.mark.parametrize("name,args", CALLS)
def test_contract_and_no_leak(server, name, args, fmt):
    res = call(server, name, {**args, "response_format": fmt})
    assert not res.is_error, text(res)
    sc = res.structured_content
    assert json.loads(text(res)) == sc
    assert_clean(sc)
    for secret in ("X0009", "800AAA111", "Corporation #42", "First Bank"):
        assert secret not in text(res)
    if fmt == "concise":
        assert sc.get("response_format") == "concise"
        assert len(text(res)) <= len(text(call(server, name, args)))
    else:
        assert "response_format" not in sc


def test_concise_keeps_ids(server):
    full = call(server, "structuring_scan", {"account": E}).structured_content
    short = call(
        server, "structuring_scan", {"account": E, "response_format": "concise"}
    ).structured_content
    assert "transactions" not in short
    assert short["clusters"][0]["tx_ids"] == full["clusters"][0]["tx_ids"] == [8, 9]


@pytest.mark.parametrize(
    "name,arg",
    [
        ("case_timeline", "account"),
        ("flow_summary", "source"),
        ("counterparty_risk", "account"),
        ("structuring_scan", "account"),
        ("entity_owner", "account"),
    ],
)
def test_out_of_case_is_byte_identical_to_unknown(server, name, arg):
    real_outside = call(server, name, {arg: X})
    unknown = call(server, name, {arg: "777:NOSUCH001"})
    assert not real_outside.is_error
    assert text(real_outside) == text(unknown)
    assert set(real_outside.structured_content) == {"found", "message"}
    assert real_outside.structured_content["found"] is False
    assert "X0009" not in text(real_outside)


def test_errors_are_actionable(server):
    bad = call(server, "flow_summary", {"source": "nocolon"})
    assert bad.is_error and bad.structured_content["error"] == "invalid_argument"
    assert "Example call: flow_summary(" in text(bad)
    deep = call(server, "flow_summary", {"depth": 9})
    assert deep.is_error and deep.structured_content["error"] == "invalid_argument"
    many = call(server, "normalise_amounts", {"tx_ids": list(range(60))})
    assert many.is_error and many.structured_content["error"] == "invalid_argument"
    for res in (bad, deep, many):
        assert set(res.structured_content) == {"error", "message"}
        assert res.structured_content["error"] in ERROR_CODES
        assert res.structured_content["message"] == text(res)


def test_too_large(server, monkeypatch):
    from aml_triage.analytics import tools as T

    monkeypatch.setattr(T, "MAX_BUCKETS", 1)
    res = call(server, "case_timeline", {"bucket": "15min"})
    assert res.is_error and res.structured_content["error"] == "too_large"
    assert "bucket=" in text(res)


def test_entity_owner_refused_without_registry(view, tmp_path):  # noqa: F811
    s = CaseScope(view["view"], CASE, CUTOFF, memory_limit="256MB", threads=1)
    try:
        for server in (
            srv.build_server(s, tmp_path / "missing.csv"),
            srv.build_server(s, view["registry"], entity_owner_enabled=False),
        ):
            res = call(server, "entity_owner", {})
            assert res.is_error and res.structured_content["error"] == "refused"
            assert "download.sh --accounts" in text(res) or "--no-entity-owner" in text(res)
    finally:
        s.close()


def test_server_never_imports_label_reader():
    code = (
        "import sys, aml_triage.agent.analytics_server as s; "
        "print('aml_triage.analytics.entity_leakage' in sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_real_pipeline_case(tmp_path):
    """open_case on the fixture data, then every tool through the server: all in case."""
    tx = tmp_path / "transactions.parquet"
    convert_transactions(TRANS_CSV, tx)
    v, m = build_agent_view(tx)
    df = pl.read_parquet(v)
    alert_tx = int(df.sort("timestamp")["tx_id"][df.height // 2])
    alert_id = int(pl.read_parquet(m).filter(pl.col("tx_id") == alert_tx)["edge_id"][0])
    case = open_case(alert_id, root=tmp_path / "cases", view=v, alerts=None, cap=8)
    scope = CaseScope.from_case(case, memory_limit="256MB", threads=1)
    try:
        server = srv.build_server(scope, tmp_path / "no_registry.csv")
        past = set(df.filter(pl.col("timestamp") <= case.cutoff)["tx_id"].to_list())
        src = case.alert["from_account"]
        for name, args in [
            ("case_timeline", {}),
            ("flow_summary", {"depth": 3}),
            ("flow_summary", {"source": case.alert["to_account"], "direction": "in"}),
            ("counterparty_risk", {"account": src}),
            ("structuring_scan", {"account": case.alert["to_account"], "direction": "both"}),
            ("normalise_amounts", {"tx_ids": sorted(past)[-50:]}),
        ]:
            for fmt in ("detailed", "concise"):
                res = call(server, name, {**args, "response_format": fmt})
                assert not res.is_error, text(res)
                assert_clean(res.structured_content, case=case.accounts, tx_ok=past)
    finally:
        scope.close()


def test_parse_args_defaults(tmp_path):
    ns = srv.parse_args(["--case-dir", str(tmp_path)])
    # tool servers read the aliased entity view, never the raw registry CSV (agent/store.py)
    assert ns.registry.name == "agent_entities.parquet" and ns.rates.name == "rates_cad.json"
    assert not ns.no_entity_owner


def test_stdio_cli(view, tmp_path):  # noqa: F811
    """The real CLI entry point over stdio, as the orchestrator will launch it."""
    from mcp import StdioServerParameters

    from aml_triage.case import Case

    case = Case(
        case_id="case-test",
        alert_id=0,
        alert={"tx_id": 13, "from_account": A, "to_account": "001:A0001"},
        accounts=CASE,
        cutoff=CUTOFF,
        tx_view=str(view["view"]),
    )
    (tmp_path / "case.json").write_text(json.dumps(case.to_json()))
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m", "aml_triage.agent.analytics_server",
            "--case-dir", str(tmp_path),
            "--registry", str(view["registry"]),
            "--memory", "256MB", "--threads", "1",
        ],
    )  # fmt: skip

    async def go():
        async with Client(params) as c:
            names = [t.name for t in (await c.list_tools()).tools]
            res = await c.call_tool("entity_owner", {"response_format": "concise"})
            return names, res

    names, res = anyio.run(go)
    assert tuple(names) == srv.TOOL_NAMES
    assert res.structured_content["groups"] == [
        {"owner_group": "owner-1", "accounts": [A, "002:B0002"]}
    ]
