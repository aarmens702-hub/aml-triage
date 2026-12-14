"""MCP gateway end to end: the real tool server as an upstream over stdio, real Biscuit tokens
(core.identity, ephemeral keys), the real hash-chained audit log (core.audit), Cedar policies."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import duckdb
import pytest
from mcp import Client, StdioServerParameters
from mcp.server import MCPServer

from aml_triage.agent.server import TOOL_NAMES
from aml_triage.agent.store import build_agent_view
from aml_triage.core import audit as audit_mod
from aml_triage.core import gateway as gw_mod
from aml_triage.core import identity
from aml_triage.core.gateway import TOKEN_ENV, Gateway, Upstream, pii_markers
from aml_triage.core.policy import TOOL_CATALOG
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV

CASE = "case-7"
ALL_TOOLS = sorted(TOOL_CATALOG)
EXT_TOOLS = (
    "web_search",
    "news_fetch",
    "send_email",
    "close_alert",
    "file_report",
    "save_draft",
    "get_evidence",
)
TRANSACTION = set(TOOL_NAMES)


# ---- fixtures ---------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def view(tmp_path_factory):
    d = tmp_path_factory.mktemp("gateway_fixture")
    tx = d / "transactions.parquet"
    convert_transactions(TRANS_CSV, tx)
    v, _ = build_agent_view(tx)
    return v


@pytest.fixture(scope="module")
def accounts(view):
    """(busiest sender, one of its payees, an account unrelated to either)."""
    con = duckdb.connect()
    acc, cp = con.execute(
        f"SELECT from_bank || ':' || from_account, to_bank || ':' || to_account "
        f"FROM read_parquet('{view}') WHERE from_bank || from_account <> to_bank || to_account "
        "AND from_bank || ':' || from_account = ("
        f"  SELECT from_bank || ':' || from_account FROM read_parquet('{view}') "
        "  GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1) LIMIT 1"
    ).fetchone()
    (other,) = con.execute(
        f"SELECT to_bank || ':' || to_account FROM read_parquet('{view}') "
        "WHERE to_bank || ':' || to_account NOT IN (?, ?) ORDER BY 1 LIMIT 1",
        [acc, cp],
    ).fetchone()
    return acc, cp, other


def tool_server_params(view: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "aml_triage.agent.server",
            "--tx",
            str(view),
            "--all-data",
            "--threads",
            "1",
            "--memory",
            "256MB",
        ],
    )


class ExtServer:
    """A second upstream with the planned non-transaction tools; records what reaches it."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.mcp = MCPServer("ext")
        for name in EXT_TOOLS:
            self._add(name)

    def _add(self, name: str):
        def fn(query: str = "", to: str = "", body: str = "", alert_id: str = "") -> dict:
            args = {"query": query, "to": to, "body": body, "alert_id": alert_id}
            self.calls.append((name, args))
            return {"tool": name, "ok": True}

        fn.__name__ = name
        fn.__doc__ = f"Fake {name}."
        self.mcp.tool(name=name)(fn)

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]


@pytest.fixture()
def authority():
    return identity.Authority.ephemeral()


@pytest.fixture()
def ext():
    return ExtServer()


@pytest.fixture()
def make_gw(view, ext, authority, tmp_path):
    log = tmp_path / "audit.jsonl"

    def make(token: str, **kw: Any) -> Gateway:
        kw.setdefault("verify", authority.verify)
        kw.setdefault("inspect", authority.inspect)
        kw.setdefault("audit", audit_mod.AuditLog(log))
        ups = [Upstream("aml", tool_server_params(view)), Upstream("ext", ext.mcp)]
        return Gateway(ups, token, **kw)

    make.log = log
    return make


def mint(authority, role, accounts=None, *, tools=ALL_TOOLS, **kw) -> str:
    return authority.mint_case_token(CASE, role, tools, accounts, **kw)


def events(log: Path) -> list[dict]:
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def text(res) -> str:
    return " ".join(getattr(c, "text", "") for c in res.content)


def run(gateway: Gateway, script):
    async def go():
        async with Client(gateway.server) as c:
            return await script(c)

    return anyio.run(go)


# ---- tools/list --------------------------------------------------------------------------------


def test_tools_list_passes_schemas_through_and_hides_unusable(make_gw, authority, view, accounts):
    acc, cp, _ = accounts

    async def direct():
        async with Client(tool_server_params(view)) as c:
            return {t.name: t for t in (await c.list_tools()).tools}

    upstream = anyio.run(direct)

    async def names(c):
        return {t.name: t for t in (await c.list_tools()).tools}

    analyst = run(make_gw(mint(authority, "transaction_analyst", [acc, cp])), names)
    assert set(analyst) == TRANSACTION
    for name, tool in analyst.items():
        assert tool.model_dump() == upstream[name].model_dump()  # schema unchanged

    lead = run(make_gw(mint(authority, "case_lead")), names)
    assert set(lead) == {"save_draft", "get_evidence"}
    news = run(make_gw(mint(authority, "news_agent")), names)
    assert set(news) == {"web_search", "news_fetch"}
    # a narrow token hides what it does not grant, even if the role could use it
    narrow = mint(authority, "transaction_analyst", [acc], tools=["get_transaction"])
    assert set(run(make_gw(narrow), names)) == {"get_transaction"}
    expired = mint(
        authority,
        "transaction_analyst",
        now=datetime.now(UTC) - timedelta(hours=2),
        ttl=timedelta(minutes=1),
    )
    assert run(make_gw(expired), names) == {}


# ---- allowed calls ----------------------------------------------------------------------------


def test_allowed_call_passes_through_and_returns_rows(make_gw, authority, view, accounts):
    acc, cp, _ = accounts
    gw = make_gw(mint(authority, "transaction_analyst", [acc, cp]))

    async def script(c):
        lt = await c.call_tool("list_transactions", {"account": acc, "direction": "both"})
        cps = await c.call_tool("list_transactions", {"account": acc, "counterparty": cp})
        summ = await c.call_tool("account_summary", {"account": acc})
        return lt, cps, summ

    lt, cps, summ = run(gw, script)

    async def direct():
        async with Client(tool_server_params(view)) as c:
            return await c.call_tool("list_transactions", {"account": acc, "direction": "both"})

    ref = anyio.run(direct)
    assert not lt.is_error and lt.structured_content["transactions"]
    assert lt.structured_content == ref.structured_content
    assert not cps.is_error and cps.structured_content["total_matching"] >= 1
    assert not summ.is_error and summ.structured_content["n_sent"] > 0

    ev = events(make_gw.log)
    assert [e["decision"] for e in ev] == ["allow"] * 3
    assert ev[0]["tool"] == "list_transactions" and ev[0]["policy_reasons"] == [
        "role-transaction-analyst"
    ]
    assert ev[0]["result_digest"] == gw.result_digest(lt)
    assert ev[0]["args_digest"] == audit_mod.digest({"account": acc, "direction": "both"})
    assert ev[0]["agent_id"] == "transaction_analyst" and ev[0]["case_id"] == CASE
    assert ev[0]["chain"] == ["transaction_analyst"]
    assert audit_mod.verify(make_gw.log).ok


# ---- forbidden tools --------------------------------------------------------------------------


def test_forbidden_tools_are_denied_and_never_forwarded(make_gw, authority, ext):
    gw = make_gw(mint(authority, "case_lead"))

    async def script(c):
        return {
            "close": await c.call_tool("close_alert", {"alert_id": "62"}),
            "file": await c.call_tool("file_report", {"body": "draft STR"}),
            "email": await c.call_tool("send_email", {"to": "x", "body": "hello"}),
            "tx": await c.call_tool("get_transaction", {"tx_id": 1}),
            "draft": await c.call_tool("save_draft", {"body": "case notes"}),
        }

    r = run(gw, script)
    assert r["close"].is_error and "draft-only" in text(r["close"])
    assert "DENIED" in text(r["close"]) and "human analyst" in text(r["close"])
    assert r["file"].is_error and "draft-only" in text(r["file"])
    assert r["email"].is_error and "no-tipping-off" in text(r["email"])
    assert r["tx"].is_error and "default-deny" in text(r["tx"])  # case lead: no raw tx
    assert not r["draft"].is_error
    assert ext.names() == ["save_draft"]
    ev = events(make_gw.log)
    assert [e["decision"] for e in ev] == ["deny"] * 4 + ["allow"]
    assert all(e["result_digest"] is None for e in ev[:4])


def test_read_only_token_cannot_write_drafts(make_gw, authority, ext):
    gw = make_gw(mint(authority, "case_lead", read_only=True))

    async def script(c):
        return await c.call_tool("save_draft", {"body": "x"})

    res = run(gw, script)
    assert res.is_error and "identity:read_only" in text(res)  # identity refuses first
    assert ext.calls == []


# ---- PII to outside tools ---------------------------------------------------------------------


def test_pii_to_external_is_denied(make_gw, authority, ext, accounts):
    acc, _, _ = accounts
    gw = make_gw(mint(authority, "news_agent"))

    async def script(c):
        return [
            await c.call_tool("web_search", {"query": f"{acc} fraud news"}),
            await c.call_tool("news_fetch", {"query": "owner jane.doe@example.com"}),
            await c.call_tool("web_search", {"query": "card 4111 1111 1111 1111"}),
            await c.call_tool("web_search", {"query": "trade-based laundering typologies 2026"}),
        ]

    res = run(gw, script)
    for r in res[:3]:
        assert r.is_error and "no-pii-to-external" in text(r)
    assert not res[3].is_error
    assert ext.names() == ["web_search"]
    assert [e["decision"] for e in events(make_gw.log)] == ["deny", "deny", "deny", "allow"]


# ---- case scope -------------------------------------------------------------------------------


def test_case_scope_by_token_and_by_cedar(make_gw, authority, accounts):
    acc, cp, other = accounts

    async def script(c):
        return [
            await c.call_tool("account_summary", {"account": acc}),
            await c.call_tool("account_summary", {"account": other}),
            await c.call_tool("list_transactions", {"account": acc, "counterparty": other}),
        ]

    # token lists accounts: identity refuses the out-of-case account
    res = run(make_gw(mint(authority, "transaction_analyst", [acc, cp])), script)
    assert not res[0].is_error
    assert res[1].is_error and "identity:account_not_allowed" in text(res[1])
    assert res[2].is_error and "identity:account_not_allowed" in text(res[2])

    # token says "any account in the case": Cedar's case-scope uses --case-accounts
    res = run(make_gw(mint(authority, "transaction_analyst"), case_accounts=[acc, cp]), script)
    assert not res[0].is_error
    assert res[1].is_error and "case-scope" in text(res[1])
    assert res[2].is_error and "case-scope" in text(res[2])

    # neither: no account-touching call is allowed (fail closed); tx lookups still are
    async def script2(c):
        return [
            await c.call_tool("account_summary", {"account": acc}),
            await c.call_tool("get_transaction", {"tx_id": 1}),
        ]

    res = run(make_gw(mint(authority, "transaction_analyst")), script2)
    assert res[0].is_error and "case-scope" in text(res[0])
    assert not res[1].is_error


# ---- bad tokens -------------------------------------------------------------------------------


def test_expired_forged_and_tampered_tokens_are_denied(make_gw, authority, accounts):
    acc, _, _ = accounts

    async def script(c):
        return await c.call_tool("account_summary", {"account": acc})

    expired = mint(
        authority,
        "transaction_analyst",
        [acc],
        now=datetime.now(UTC) - timedelta(hours=2),
        ttl=timedelta(minutes=1),
    )
    res = run(make_gw(expired), script)
    assert res.is_error and "identity:expired" in text(res)

    forged = mint(identity.Authority.ephemeral(), "transaction_analyst", [acc])
    res = run(make_gw(forged), script)
    assert res.is_error and "identity:" in text(res)

    good = mint(authority, "transaction_analyst", [acc])
    tampered = good[:-12] + ("A" if good[-12] != "A" else "B") + good[-11:]
    res = run(make_gw(tampered), script)
    assert res.is_error and "identity:" in text(res)

    ev = events(make_gw.log)
    assert [e["decision"] for e in ev] == ["deny"] * 3
    assert ev[0]["policy_reasons"] == ["identity:expired"]
    assert ev[0]["agent_id"] == "transaction_analyst"  # inspect() names who presented it
    assert ev[1]["agent_id"] is None  # forged: nothing trustworthy to log
    assert audit_mod.verify(make_gw.log).ok


def test_connection_binding_rejects_a_token_for_another_agent(make_gw, authority, accounts):
    acc, _, _ = accounts
    token = mint(authority, "transaction_analyst", [acc])
    gw = make_gw(token, bind={"agent_id": "writer", "case_id": CASE})

    async def script(c):
        return await c.call_tool("account_summary", {"account": acc})

    res = run(gw, script)
    assert res.is_error and "identity:agent_mismatch" in text(res)


def test_verifier_crash_fails_closed(make_gw, authority):
    def boom(*a, **k):
        raise RuntimeError("identity service down")

    gw = make_gw(mint(authority, "transaction_analyst"), verify=boom)

    async def script(c):
        return (await c.list_tools()).tools, await c.call_tool("get_transaction", {"tx_id": 1})

    tools, res = run(gw, script)
    assert tools == []
    assert res.is_error and "identity:RuntimeError" in text(res)


# ---- escalation -------------------------------------------------------------------------------


def test_model_cannot_escalate_with_a_token_in_args_or_meta(make_gw, authority, accounts, ext):
    acc, _, _ = accounts
    analyst = mint(authority, "transaction_analyst", [acc])
    writer = identity.Authority.attenuate(
        authority, mint(authority, "case_lead", [acc]), "writer", tools=ALL_TOOLS
    )
    gw = make_gw(writer)

    async def script(c):
        return [
            await c.call_tool("account_summary", {"account": acc, "capability": analyst}),
            await c.call_tool("account_summary", {"account": acc, "capability_token": analyst}),
            await c.call_tool("account_summary", {"account": acc}, meta={"capability": analyst}),
            await c.call_tool("get_evidence", {"query": "e1", "capability": analyst}),
        ]

    res = run(gw, script)
    for r in res[:3]:
        assert r.is_error and "default-deny" in text(r)
    assert not res[3].is_error
    # the token key was stripped: neither the upstream nor the audit log ever saw it
    assert ext.calls == [("get_evidence", {"query": "e1", "to": "", "body": "", "alert_id": ""})]
    ev = events(make_gw.log)
    assert all(e["agent_id"] == "writer" for e in ev)
    assert ev[0]["chain"] == ["case_lead", "writer"]
    assert ev[0]["args_digest"] == audit_mod.digest({"account": acc})
    assert analyst not in make_gw.log.read_text()


# ---- audit ------------------------------------------------------------------------------------


def test_every_call_is_audited_with_digests_only(make_gw, authority, accounts):
    acc, cp, other = accounts
    gw = make_gw(mint(authority, "transaction_analyst", [acc, cp]), digest_key=b"k" * 32)

    calls = [
        ("account_summary", {"account": acc}),
        ("counterparties", {"account": acc, "direction": "out"}),
        ("account_summary", {"account": other}),
        ("close_alert", {"alert_id": "62"}),
        ("web_search", {"query": acc}),
        ("no_such_tool", {"x": 1}),
    ]

    async def script(c):
        return [await c.call_tool(n, a) for n, a in calls]

    res = run(gw, script)
    ev = events(make_gw.log)
    assert len(ev) == len(calls)
    assert [e["tool"] for e in ev] == [n for n, _ in calls]
    assert [e["decision"] for e in ev] == ["allow", "allow"] + ["deny"] * 4
    assert ev[5]["policy_reasons"] == ["unknown-tool"]
    assert all(e["args_digest"].startswith("hmac-sha256:") for e in ev)
    assert ev[0]["result_digest"] == gw.result_digest(res[0])
    raw = make_gw.log.read_text()
    for value in (acc, cp, other):
        assert value not in raw  # no raw account ids anywhere in the log
    assert audit_mod.verify(make_gw.log).ok


def test_audit_failure_withholds_the_result(make_gw, authority, accounts):
    acc, _, _ = accounts

    class Broken:
        def append(self, event):
            raise OSError("disk full")

    gw = make_gw(mint(authority, "transaction_analyst", [acc]), audit=Broken())

    async def script(c):
        return await c.call_tool("account_summary", {"account": acc})

    res = run(gw, script)
    assert res.is_error and "withheld" in text(res) and res.structured_content is None


# ---- PII detector -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args, markers",
    [
        ({"query": "0211050:8088DAF40"}, ["account_id"]),
        ({"query": "acct 123456789 wire"}, ["long_digits"]),
        ({"query": "4111-1111-1111-1111"}, ["long_digits"]),
        ({"q": ["nested", {"to": "a.b@bank.co.uk"}]}, ["email"]),
        ({"query": "GB82WEST12345698765432"}, ["iban", "long_digits"]),
        ({"query": "structuring typology"}, []),
        ({"query": "2022-09-12 14:03", "limit": 50}, []),
        ({"tx_id": 12345678}, []),
    ],
)
def test_pii_markers(args, markers):
    assert pii_markers(args) == markers


# ---- CLI --------------------------------------------------------------------------------------


def test_cli_parsing_and_token_sources(tmp_path, monkeypatch):
    base = ["--audit", "a.jsonl", "--agent-id", "writer"]
    ns = gw_mod.parse_args(
        [*base, "--upstream", "python -m x --flag 'two words'", "--", "srv", "-v"]
    )
    assert ns.commands == [["python", "-m", "x", "--flag", "two words"], ["srv", "-v"]]
    assert not ns.allow_unsigned_hops
    with pytest.raises(SystemExit):
        gw_mod.parse_args(base)  # no upstream
    with pytest.raises(SystemExit):
        gw_mod.parse_args(["--audit", "a.jsonl", "--", "srv"])  # no --agent-id

    monkeypatch.setenv(TOKEN_ENV, "from-env")
    assert gw_mod.read_token(ns) == "from-env"
    f = tmp_path / "tok"
    f.write_text("from-file\n")
    assert gw_mod.read_token(gw_mod.parse_args([*base, "--token-file", str(f), "--", "s"]))
    monkeypatch.delenv(TOKEN_ENV)
    with pytest.raises(SystemExit):
        gw_mod.read_token(ns)

    j = tmp_path / "acc.json"
    j.write_text('["1:A", "2:B"]')
    assert gw_mod.read_case_accounts(j) == ["1:A", "2:B"]
    j.write_text("1:A\n\n2:B\n")
    assert gw_mod.read_case_accounts(j) == ["1:A", "2:B"]
    # upstreams never inherit the gateway's environment (so never the token)
    (up,) = gw_mod.upstreams_from_commands([["srv"]])
    assert up.target.env is None


def _gateway_process(keys, log, agent_id, token, view, *extra) -> StdioServerParameters:
    up = tool_server_params(view)
    return StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "aml_triage.core.gateway",
            "--key-dir",
            str(keys),
            "--audit",
            str(log),
            "--agent-id",
            agent_id,
            "--case-id",
            CASE,
            *extra,
            "--",
            up.command,
            *up.args,
        ],
        env={TOKEN_ENV: token},
    )


def test_gateway_process_over_stdio(tmp_path, view, accounts):
    """The real CLI: client -> gateway process -> tool server process, all over stdio."""
    acc, cp, other = accounts
    keys = tmp_path / "keys"
    auth = identity.Authority(keys)
    token = auth.mint_case_token(CASE, "transaction_analyst", ALL_TOOLS, None)
    case_file = tmp_path / "case.json"
    case_file.write_text(json.dumps([acc, cp]))
    log = tmp_path / "audit.jsonl"
    params = _gateway_process(
        keys, log, "transaction_analyst", token, view, "--case-accounts", str(case_file)
    )
    assert token not in " ".join(params.args)

    async def go():
        async with Client(params) as c:
            tools = {t.name for t in (await c.list_tools()).tools}
            ok = await c.call_tool("list_transactions", {"account": acc, "capability": "x"})
            bad = await c.call_tool("account_summary", {"account": other})
            return tools, ok, bad

    tools, ok, bad = anyio.run(go)
    assert tools == TRANSACTION
    assert not ok.is_error and ok.structured_content["transactions"]
    assert bad.is_error and "case-scope" in text(bad)
    ev = events(log)
    assert [(e["tool"], e["decision"]) for e in ev] == [
        ("list_transactions", "allow"),
        ("account_summary", "deny"),
    ]
    assert audit_mod.verify(log).ok
    assert os.environ.get(TOKEN_ENV) is None


def test_gateway_process_requires_signed_hops(tmp_path, view):
    """By default the CLI's Authority rejects delegation hops the delegator did not sign."""
    keys = tmp_path / "keys"
    auth = identity.Authority(keys)
    lead = auth.mint_case_token(CASE, "case_lead", ALL_TOOLS, None)
    lead_key = auth.agent_key("case_lead")  # written under keys/agents/, so the gateway knows it
    signed = auth.attenuate(lead, "verifier", tools=["get_transaction"], signer=lead_key)
    unsigned = auth.attenuate(lead, "verifier", tools=["get_transaction"])
    log = tmp_path / "audit.jsonl"

    async def call(token):
        async with Client(_gateway_process(keys, log, "verifier", token, view)) as c:
            return await c.call_tool("get_transaction", {"tx_id": 1})

    ok = anyio.run(call, signed)
    assert not ok.is_error and ok.structured_content["found"]
    bad = anyio.run(call, unsigned)
    assert bad.is_error and "identity:unsigned_hop" in text(bad)
    ev = events(log)
    assert [e["decision"] for e in ev] == ["allow", "deny"]
    assert ev[0]["chain"] == ["case_lead", "verifier"]
