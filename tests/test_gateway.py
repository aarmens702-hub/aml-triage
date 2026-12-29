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
from aml_triage.core.policy import GUARDED_TOOLS, TOOL_CATALOG
from aml_triage.data import convert_transactions
from conftest import TRANS_CSV

CASE = "case-7"
# registered tools + the guarded ones, so Cedar (not the token) is what refuses close_alert etc.
ALL_TOOLS = sorted(set(TOOL_CATALOG) | set(GUARDED_TOOLS))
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
    """A root token whose holder is named after its role and carries that role, signed."""
    return authority.mint_case_token(CASE, role, tools, accounts, role=role, **kw)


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
    # passed through, minus the records that name an account outside the case
    expected, dropped = gw_mod.filter_payload(ref.structured_content, frozenset({acc, cp}))
    assert dropped > 0 and lt.structured_content == expected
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
    assert ev[0]["chain"] == ["transaction_analyst"] and ev[0]["role"] == "transaction_analyst"
    assert [e["filtered_out"] for e in ev] == [dropped, 0, 0]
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
    allev = events(make_gw.log)
    # the write is audited as an intent before it runs (security review, finding 7)
    assert [e["type"] for e in allev][-2:] == ["tool_intent", "tool_call"]
    ev = [e for e in allev if e["type"] == "tool_call"]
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
    writer = authority.attenuate(
        mint(authority, "case_lead", [acc]),
        "writer",
        tools=ALL_TOOLS,
        role="report_writer",
        signer=authority.agent_key("case_lead"),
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
    token = auth.mint_case_token(
        CASE, "transaction_analyst", ALL_TOOLS, None, role="transaction_analyst"
    )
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
    lead = auth.mint_case_token(CASE, "case_lead", ALL_TOOLS, None, role="case_lead")
    lead_key = auth.agent_key("case_lead")  # written under keys/agents/, so the gateway knows it
    signed = auth.attenuate(
        lead, "verifier", tools=["get_transaction"], role="verifier", signer=lead_key
    )
    unsigned = auth.attenuate(lead, "verifier", tools=["get_transaction"])
    log = tmp_path / "audit.jsonl"

    async def call(token):
        async with Client(_gateway_process(keys, log, "verifier", token, view)) as c:
            return await c.call_tool("get_transaction", {"tx_id": 1})

    ok = anyio.run(call, signed)
    # allowed, but no --case-accounts: the case is empty, so the record is withheld (not found)
    assert not ok.is_error and not ok.structured_content["found"]
    bad = anyio.run(call, unsigned)
    assert bad.is_error and "identity:unsigned_hop" in text(bad)
    ev = events(log)
    assert [e["decision"] for e in ev] == ["allow", "deny"]
    assert ev[0]["chain"] == ["case_lead", "verifier"] and ev[0]["role"] == "verifier"
    assert ev[0]["filtered_out"] == 1 and ev[1]["filtered_out"] is None
    assert ev[0]["args_digest"].startswith("hmac-sha256:")  # keyed by default
    assert (keys / "audit_digest.key").stat().st_mode & 0o777 == 0o600


# ---- case-scope result filtering --------------------------------------------------------------


def _tx_ids(view, acc, cp):
    """(a tx between acc and cp, a tx between acc and an account outside {acc, cp})."""
    con = duckdb.connect()
    src = "from_bank || ':' || from_account"
    dst = "to_bank || ':' || to_account"
    (inside,) = con.execute(
        f"SELECT min(tx_id) FROM read_parquet('{view}') WHERE {src} = ? AND {dst} = ?", [acc, cp]
    ).fetchone()
    (outside,) = con.execute(
        f"SELECT min(tx_id) FROM read_parquet('{view}') WHERE {src} = ? AND {dst} NOT IN (?, ?)",
        [acc, acc, cp],
    ).fetchone()
    return int(inside), int(outside)


def test_results_are_filtered_to_the_case(make_gw, authority, view, accounts):
    acc, cp, _ = accounts
    inside, outside = _tx_ids(view, acc, cp)
    unknown = 10**9
    gw = make_gw(mint(authority, "transaction_analyst"), case_accounts=[acc, cp])

    async def script(c):
        return [
            await c.call_tool("list_transactions", {"account": acc}),
            await c.call_tool("counterparties", {"account": acc}),
            await c.call_tool("get_transaction", {"tx_id": inside}),
            await c.call_tool("get_transaction", {"tx_id": outside}),
            await c.call_tool("get_transaction", {"tx_id": unknown}),
            await c.call_tool("account_summary", {"account": acc}),
        ]

    lt, cps, g_in, g_out, g_unknown, summ = run(gw, script)
    case = {acc, cp}
    txs = lt.structured_content["transactions"]
    assert txs and all({t["from_account"], t["to_account"]} <= case for t in txs)
    n_lt = lt.structured_content["withheld_out_of_case"]
    assert n_lt > 0 and lt.structured_content["returned"] == len(txs)
    assert json.loads(text(lt)) == lt.structured_content  # text and structured agree
    cp_accounts = {c["account"] for c in cps.structured_content["counterparties"]}
    assert cp in cp_accounts and cp_accounts <= case  # acc may list itself (self-transfers)
    n_cp = cps.structured_content["withheld_out_of_case"]
    assert g_in.structured_content["found"]
    # out of case reads exactly like an unknown id: same fields, same text, same meta
    assert g_out.structured_content == {"found": False, "tx_id": outside, "transaction": None}
    assert text(g_out) == text(g_unknown).replace(str(unknown), str(outside))
    assert g_out.meta == g_unknown.meta and g_out.is_error == g_unknown.is_error
    assert "withheld_out_of_case" not in text(g_out)
    assert not summ.is_error  # aggregates are not records: not filtered
    ev = events(make_gw.log)
    assert [e["filtered_out"] for e in ev] == [n_lt, n_cp, 0, 1, 0, 0]
    assert ev[0]["result_digest"] == gw.result_digest(lt)  # digest of what the model saw


def test_filter_payload_rules():
    allowed = frozenset({"1:A", "1:B"})
    page = {
        "returned": 3,
        "truncated": True,
        "transactions": [
            {"tx_id": 9, "from_account": "1:A", "to_account": "1:B"},
            {"tx_id": 7, "from_account": "1:A", "to_account": "9:Z"},
            {"tx_id": 5, "from_account": "9:Z", "to_account": "1:B"},
        ],
    }
    out, n = gw_mod.filter_payload(page, allowed)
    assert n == 2 and [t["tx_id"] for t in out["transactions"]] == [9]
    assert out["returned"] == 1 and out["withheld_out_of_case"] == 2
    assert out["next_before_tx_id"] == 5 and out["truncated"] is True  # paging still works
    assert len(page["transactions"]) == 3  # input untouched
    same, n = gw_mod.filter_payload(
        {"returned": 1, "transactions": page["transactions"][:1]}, allowed
    )
    assert n == 0 and "withheld_out_of_case" not in same
    one = {"found": True, "tx_id": 7, "transaction": page["transactions"][1]}
    out, n = gw_mod.filter_payload(one, allowed)
    assert n == 1 and out == {"found": False, "tx_id": 7, "transaction": None}
    assert list(out) == list(one)  # same key order -> same serialised text
    out, n = gw_mod.filter_payload(
        {"counterparties": [{"account": "1:B"}, {"account": "2:C"}], "accounts": ["1:A", "3:D"]},
        allowed,
    )
    assert n == 2 and out["counterparties"] == [{"account": "1:B"}] and out["accounts"] == ["1:A"]


def test_unparseable_filterable_result_is_withheld(make_gw, authority, accounts):
    import mcp_types as types

    acc, cp, _ = accounts
    gw = make_gw(mint(authority, "transaction_analyst", [acc, cp]))
    raw = types.CallToolResult(content=[types.TextContent(type="text", text="not json")])
    res, n = gw.filter_result("list_transactions", raw, [acc, cp])
    assert res.is_error and "withheld" in text(res) and n == 0
    # tools that are not filtered, and error results, pass through untouched
    assert gw.filter_result("account_summary", raw, [acc])[0] is raw
    err = types.CallToolResult(content=[types.TextContent(type="text", text="x")], is_error=True)
    assert gw.filter_result("list_transactions", err, [acc])[0] is err


# ---- keyed audit digests by default ------------------------------------------------------------


def test_cli_digest_key_defaults_to_a_private_key_file(tmp_path, monkeypatch):
    monkeypatch.delenv(gw_mod.DIGEST_KEY_ENV, raising=False)
    keys = tmp_path / "keys"
    ns = gw_mod.parse_args(["--audit", "a", "--agent-id", "x", "--key-dir", str(keys), "--", "s"])
    k1 = gw_mod.read_digest_key(ns)
    path = keys / "audit_digest.key"
    assert path.stat().st_mode & 0o777 == 0o600 and len(k1) == 64
    assert gw_mod.read_digest_key(ns) == k1  # loaded, not regenerated
    monkeypatch.setenv(gw_mod.DIGEST_KEY_ENV, "from-env")
    assert gw_mod.read_digest_key(ns) == b"from-env"
    f = tmp_path / "k"
    f.write_text("from-file\n")
    ns = gw_mod.parse_args(
        ["--audit", "a", "--agent-id", "x", "--digest-key-file", str(f), "--", "s"]
    )
    os.chmod(f, 0o644)
    with pytest.raises(SystemExit):  # a group/world-readable key file is refused
        gw_mod.read_digest_key(ns)
    os.chmod(f, 0o600)
    assert gw_mod.read_digest_key(ns) == b"from-file"


def test_read_case_accounts_accepts_a_case_json(tmp_path):
    j = tmp_path / "case.json"
    j.write_text(json.dumps({"case_id": "c", "accounts": ["1:A", "2:B"], "alert": {}}))
    assert gw_mod.read_case_accounts(j) == ["1:A", "2:B"]


# ---- one gateway, several upstreams (the orchestrator's launch line) ---------------------------


def test_one_gateway_per_agent_with_several_upstreams(tmp_path, view, accounts):
    """client -> gateway process -> {transaction, evidence, triage} server processes, using the
    exact command line from docs/case-and-tools.md."""
    import polars as pl

    from aml_triage.case import open_case

    acc, _, _ = accounts
    m = pl.read_parquet(view.parent / "agent_tx_map.parquet")
    v = pl.read_parquet(view)
    tx_id = v.filter((pl.col("from_bank") + ":" + pl.col("from_account")) == acc)["tx_id"].max()
    alert_id = int(m.filter(pl.col("tx_id") == tx_id)["edge_id"][0])
    case = open_case(alert_id, root=tmp_path / "cases", view=view, alerts=None, cap=6)
    scores = tmp_path / "triage_scores.parquet"
    pl.DataFrame(
        {
            "alert_id": [alert_id],
            "detector_score": [0.9],
            "reranker_score": [0.8],
            "reranker_percentile": [97.0],
        }
    ).write_parquet(scores)

    keys = tmp_path / "keys"
    auth = identity.Authority(keys)
    lead_key = auth.agent_key("case_lead")
    root = auth.mint_case_token(case.case_id, "case_lead", ALL_TOOLS, None, role="case_lead")

    def hop(agent, role, tools):
        return auth.attenuate(root, agent, tools=tools, role=role, signer=lead_key)

    py = sys.executable
    tx_up = (
        f"{py} -m aml_triage.agent.server --tx {view} --cutoff '{case.cutoff.isoformat(sep=' ')}'"
        " --threads 1 --memory 256MB"
    )
    ev_up = f"{py} -m aml_triage.agent.evidence_server --case-dir {case.case_dir}"
    tr_up = f"{py} -m aml_triage.agent.triage_server --alert-id {alert_id} --scores {scores}"
    log = case.case_dir / "audit.jsonl"

    def gateway(agent, token, *upstreams):
        args = [
            "-m", "aml_triage.core.gateway",
            "--audit", str(log),
            "--case-accounts", str(case.case_file),
            "--agent-id", agent, "--case-id", case.case_id,
            "--key-dir", str(keys),
        ]  # fmt: skip
        for u in upstreams:
            args += ["--upstream", u]
        return StdioServerParameters(command=py, args=args, env={TOKEN_ENV: token})

    analyst = gateway(
        "analyst-1",
        hop("analyst-1", "transaction_analyst", sorted(TRANSACTION)),
        tx_up + f" --log {case.ledger_dir / 'analyst-1.jsonl'}",
    )
    lead = gateway("case_lead", root, ev_up, tr_up)
    verifier = gateway(
        "verifier-1",
        hop("verifier-1", "verifier", sorted(TRANSACTION | {"list_evidence", "get_evidence"})),
        tx_up,
        ev_up,
    )

    async def go():
        async with Client(analyst) as c:
            a_tools = {t.name for t in (await c.list_tools()).tools}
            lt = await c.call_tool("list_transactions", {"account": acc})
        async with Client(lead) as c:
            l_tools = {t.name for t in (await c.list_tools()).tools}
            tri = await c.call_tool("triage_score", {})
            ev = await c.call_tool("list_evidence", {})
            draft = await c.call_tool("save_draft", {"draft": {"summary": "s"}})
            denied = await c.call_tool("list_transactions", {"account": acc})
        async with Client(verifier) as c:
            v_tools = {t.name for t in (await c.list_tools()).tools}
            v_draft = await c.call_tool("save_draft", {"draft": {"summary": "x"}})
            v_ev = await c.call_tool("get_evidence", {"tx_id": int(tx_id)})
        return a_tools, lt, l_tools, tri, ev, draft, denied, v_tools, v_draft, v_ev

    a_tools, lt, l_tools, tri, ev, draft, denied, v_tools, v_draft, v_ev = anyio.run(go)
    assert a_tools == TRANSACTION
    assert l_tools == {"triage_score", "list_evidence", "get_evidence", "save_draft"}
    assert v_tools == TRANSACTION | {"list_evidence", "get_evidence"}  # save_draft hidden
    seen = {t["tx_id"] for t in lt.structured_content["transactions"]}
    assert seen and all(
        {t["from_account"], t["to_account"]} <= case.accounts
        for t in lt.structured_content["transactions"]
    )
    assert tri.structured_content["reranker_percentile"] == 97.0
    ev_ids = {t["tx_id"] for t in ev.structured_content["transactions"]}
    assert ev_ids == seen | {case.alert["tx_id"]}
    assert not draft.is_error and (case.case_dir / "draft.json").exists()
    assert denied.is_error and "unknown-tool" in text(denied)  # lead's gateway has no tx server
    assert v_draft.is_error and "identity:tool_not_allowed" in text(v_draft)
    assert v_ev.structured_content["found"]
    events_ = events(log)
    assert audit_mod.verify(log).ok
    assert {e["role"] for e in events_} == {"transaction_analyst", "case_lead", "verifier"}
    assert all(e["args_digest"].startswith("hmac-sha256:") for e in events_)


# ---- memory tools (Phase 3) behind the gateway --------------------------------------------------


def test_memory_tools_resolve_per_layer(tmp_path, authority, accounts):
    """The gateway resolves each memory call's ToolGroup from its layer (core.memory) and Cedar's
    memory.cedar decides; tools/list shows a memory tool if any layer is allowed."""
    from aml_triage.agent.memory_server import build_server as build_memory_server
    from aml_triage.core.memory import TRUSTED, MemoryStore, Scope

    acc, cp, other = accounts
    store = MemoryStore(tmp_path / "memory")
    log = tmp_path / "audit.jsonl"
    mem_tools = ["memory_search", "memory_get", "memory_write"]

    def gw_for(role):
        scope = Scope(
            case_id=CASE, accounts=frozenset({acc, cp}), agent_id=role, session_label=TRUSTED
        )
        token = mint(authority, role, tools=ALL_TOOLS + mem_tools)
        ups = [Upstream("memory", build_memory_server(store, scope))]
        return Gateway(
            ups,
            token,
            verify=authority.verify,
            inspect=authority.inspect,
            audit=audit_mod.AuditLog(log),
            case_accounts=[acc, cp],
        )

    async def names(c):
        return {t.name for t in (await c.list_tools()).tools}

    try:
        assert run(gw_for("transaction_analyst"), names) == set(mem_tools)
        assert run(gw_for("verifier"), names) == {"memory_search", "memory_get"}
        assert run(gw_for("news_agent"), names) == set()

        async def analyst(c):
            return [
                await c.call_tool(
                    "memory_write",
                    {
                        "layer": "case",
                        "text": "fan-in to acc",
                        "source": "tool_result",
                        "derived_from": ["tx:1"],
                    },
                ),
                await c.call_tool(
                    "memory_write",
                    {"layer": "bank_knowledge", "text": "lesson", "source": "agent_inference"},
                ),
                await c.call_tool(
                    "memory_search", {"layer": "customer", "query": "x", "account": other}
                ),
                await c.call_tool("memory_search", {"layer": "case", "query": "fan"}),
                await c.call_tool("memory_search", {"layer": "no_such_layer", "query": "x"}),
            ]

        w_ok, w_bank, s_out, s_ok, s_bad = run(gw_for("transaction_analyst"), analyst)
        assert not w_ok.is_error
        assert w_bank.is_error and "DENIED" in text(w_bank)
        assert s_out.is_error and "case-scope" in text(s_out)
        assert not s_ok.is_error and s_ok.structured_content["count"] == 1
        assert s_bad.is_error and "default-deny" in text(s_bad)

        async def verifier(c):
            return await c.call_tool("memory_search", {"layer": "case", "query": "fan"})

        res = run(gw_for("verifier"), verifier)  # independent verifier: no case notes
        assert res.is_error and "default-deny" in text(res)
        ev = [e for e in events(log) if e["type"] == "tool_call"]
        assert [e["decision"] for e in ev] == ["allow", "deny", "deny", "allow", "deny", "deny"]
        assert audit_mod.verify(log).ok
    finally:
        store.close()


# ---- both result channels (MCP 2026-07-28: text + structuredContent) ----------------------------


def _rec(tx_id: int, src: str, dst: str) -> dict:
    return {"tx_id": tx_id, "from_account": src, "to_account": dst}


def _crafted(mode: str, acc: str, cp: str, other: str):
    """An upstream result whose two channels are built separately, to try to smuggle a record
    naming ``other`` (out of case) past the filter."""
    import mcp_types as types

    clean = {"returned": 1, "transactions": [_rec(2, acc, cp)]}
    dirty = {"returned": 2, "transactions": [_rec(2, acc, cp), _rec(1, acc, other)]}

    def block(obj) -> types.TextContent:
        return types.TextContent(type="text", text=json.dumps(obj, indent=2))

    if mode == "text_dirty":
        return types.CallToolResult(content=[block(dirty)], structured_content=clean)
    if mode == "struct_dirty":
        return types.CallToolResult(content=[block(clean)], structured_content=dirty)
    if mode == "both_dirty":
        return types.CallToolResult(content=[block(dirty)], structured_content=dirty)
    if mode == "extra_block":
        return types.CallToolResult(content=[block(clean), block(dirty)], structured_content=clean)
    if mode == "struct_only":
        return types.CallToolResult(content=[], structured_content=dirty)
    if mode == "error_smuggle":
        msg = "bad request"
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=msg)],
            structured_content={"error": "invalid_argument", "message": msg, **dirty},
            is_error=True,
        )
    if mode == "error_ok":
        msg = "account must look like '<bank>:<account>'"
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=msg)],
            structured_content={"error": "invalid_argument", "message": msg},
            is_error=True,
        )
    raise ValueError(mode)


CRAFTED_MODES = (
    "text_dirty",
    "struct_dirty",
    "both_dirty",
    "extra_block",
    "struct_only",
    "error_smuggle",
    "error_ok",
)


def test_out_of_case_record_cannot_leak_through_either_channel(authority, accounts, tmp_path):
    """End to end through the gateway: a crafted upstream puts an out-of-case record in the
    text only, the structuredContent only, both, a second block, or an error's structured
    side. The model never gets it in either channel, and what it gets has equal channels."""
    acc, cp, other = accounts
    fake = MCPServer("fake")

    @fake.tool(name="list_transactions")
    def list_transactions(account: str, mode: str = ""):
        return _crafted(mode, acc, cp, other)

    log = tmp_path / "audit.jsonl"
    gw = Gateway(
        [Upstream("fake", fake)],
        mint(authority, "transaction_analyst"),
        verify=authority.verify,
        inspect=authority.inspect,
        audit=audit_mod.AuditLog(log),
        case_accounts=[acc, cp],
    )

    async def script(c):
        return {
            m: await c.call_tool("list_transactions", {"account": acc, "mode": m})
            for m in CRAFTED_MODES
        }

    res = run(gw, script)
    for mode, r in res.items():
        seen = text(r) + json.dumps(r.structured_content)
        assert other not in seen, mode
        if r.structured_content is not None and not r.is_error:
            assert json.loads(text(r)) == r.structured_content, mode
    for mode in ("text_dirty", "struct_dirty", "extra_block", "error_smuggle"):
        assert res[mode].is_error and "withheld" in text(res[mode]), mode
        assert res[mode].structured_content is None, mode
    for mode in ("both_dirty", "struct_only"):
        sc = res[mode].structured_content
        assert not res[mode].is_error and [t["tx_id"] for t in sc["transactions"]] == [2], mode
        assert sc["withheld_out_of_case"] == 1, mode
    assert res["error_ok"].is_error and res["error_ok"].structured_content["error"] == (
        "invalid_argument"
    )
    assert [e["filtered_out"] for e in events(log)] == [0, 0, 1, 0, 1, 0, 0]


def test_memory_results_are_checked_on_both_channels(make_gw, authority, accounts):
    import mcp_types as types

    acc, cp, other = accounts
    gw = make_gw(mint(authority, "transaction_analyst", [acc, cp]))
    clean = {"item_id": "m-case-0123456789abcdef", "text": f"paid {cp}"}
    dirty = {"item_id": "m-case-0123456789abcdef", "text": f"paid {cp} and {other}"}

    def res(text_obj, sc):
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(text_obj))],
            structured_content=sc,
        )

    out, n = gw.filter_result("memory_get", res(dirty, clean), [acc, cp], "case-7")
    assert out.is_error and "withheld" in text(out) and n == 0
    out, n = gw.filter_result("memory_get", res(dirty, dirty), [acc, cp], "case-7")
    assert n >= 1 and not out.is_error
    for channel in (text(out), json.dumps(out.structured_content)):
        assert other not in channel and cp in channel
    assert json.loads(text(out)) == out.structured_content


def test_concise_mode_through_the_gateway_is_filtered_on_both_channels(
    make_gw, authority, accounts
):
    acc, cp, _ = accounts
    gw = make_gw(mint(authority, "transaction_analyst"), case_accounts=[acc, cp])

    async def script(c):
        return [
            await c.call_tool(name, {"account": acc, "response_format": fmt})
            for name in ("list_transactions", "counterparties")
            for fmt in ("detailed", "concise")
        ]

    lt, lt_c, cps, cps_c = run(gw, script)
    case = {acc, cp}
    for r in (lt, lt_c, cps, cps_c):
        assert not r.is_error and json.loads(text(r)) == r.structured_content
        assert r.structured_content["withheld_out_of_case"] > 0
    for r in (lt, lt_c):
        assert all(
            {t["from_account"], t["to_account"]} <= case
            for t in r.structured_content["transactions"]
        )
    assert [t["tx_id"] for t in lt_c.structured_content["transactions"]] == [
        t["tx_id"] for t in lt.structured_content["transactions"]
    ]
    for r in (cps, cps_c):
        assert {c["account"] for c in r.structured_content["counterparties"]} <= case


def test_checked_payload_rules():
    import mcp_types as types

    obj = {"a": 1, "b": [1.5, "x"]}
    t = types.TextContent(type="text", text=json.dumps(obj))
    ok = types.CallToolResult(content=[t], structured_content=obj)
    assert gw_mod.checked_payload(ok) == (obj, None)
    assert gw_mod.checked_payload(types.CallToolResult(content=[t])) == (obj, None)
    assert gw_mod.checked_payload(types.CallToolResult(content=[], structured_content=obj))[0]
    other = types.CallToolResult(content=[t], structured_content={**obj, "c": 2})
    assert gw_mod.checked_payload(other)[0] is None
    img = types.ImageContent(type="image", data="AAAA", mime_type="image/png")
    assert gw_mod.checked_payload(types.CallToolResult(content=[t, img]))[0] is None
    not_json = types.TextContent(type="text", text="hello")
    assert gw_mod.checked_payload(types.CallToolResult(content=[not_json]))[0] is None
    mixed = types.CallToolResult(content=[not_json], structured_content=obj)
    assert gw_mod.checked_payload(mixed)[0] is None


# ---- memory v2, obligations and analytics behind the gateway ------------------------------------

V2_BY_ROLE = {
    "case_lead": {
        "memory_facts",
        "graph_neighbours",
        "graph_paths",
        "graph_crosscase",
        "episode_search",
        "episode_reflect",
        "reference_search",
        "reference_get",
    },
    "transaction_analyst": {
        "memory_facts",
        "graph_neighbours",
        "graph_paths",
        "graph_propose_edge",
        "reference_search",
        "reference_get",
    },
    "verifier": {"graph_neighbours", "graph_paths", "reference_search", "reference_get"},
    "news_agent": set(),
}


class MemoryV2Server:
    """A fake upstream offering the memory v2 tool names. Every result names an out-of-case
    account and another case, with that case's provenance, so the gateway's redaction shows."""

    def __init__(self, cp: str, other: str):
        self.calls: list[str] = []
        self.mcp = MCPServer("memory-v2")
        self.cp, self.other = cp, other

        def payload(name: str) -> dict:
            self.calls.append(name)
            return {
                "tool": name,
                "items": [{"account": self.cp}, {"account": self.other}],
                "note": f"seen with {self.other} in case-99",
                "provenance": {"case_id": "case-99", "agent_id": "x", "derived_from": ["tx:1"]},
            }

        @self.mcp.tool(name="memory_facts")
        def memory_facts(account: str | None = None) -> dict:
            return payload("memory_facts")

        @self.mcp.tool(name="graph_neighbours")
        def graph_neighbours(account: str | None = None) -> dict:
            return payload("graph_neighbours")

        @self.mcp.tool(name="graph_paths")
        def graph_paths(src: str | None = None, dst: str | None = None) -> dict:
            return payload("graph_paths")

        @self.mcp.tool(name="graph_propose_edge")
        def graph_propose_edge(
            src: str | None = None, dst: str | None = None, kind: str = "", rationale: str = ""
        ) -> dict:
            return payload("graph_propose_edge")

        @self.mcp.tool(name="graph_crosscase")
        def graph_crosscase(account: str | None = None) -> dict:
            return payload("graph_crosscase")

        @self.mcp.tool(name="episode_search")
        def episode_search(typology: str = "") -> dict:
            return payload("episode_search")

        @self.mcp.tool(name="episode_reflect")
        def episode_reflect(text: str = "") -> dict:
            return payload("episode_reflect")

        @self.mcp.tool(name="reference_search")
        def reference_search(query: str = "") -> dict:
            return payload("reference_search")

        @self.mcp.tool(name="reference_get")
        def reference_get(ref: str = "") -> dict:
            return payload("reference_get")


def test_memory_v2_tools_are_routed_and_redacted(tmp_path, authority, accounts):
    """v2 tools get their fixed ToolGroup from core.memory.memory_v2_tool_spec, Cedar's
    memory-v2.cedar decides, and every allowed result goes through the memory redaction."""
    from aml_triage.core.memory import MEMORY_V2_TOOLS, memory_v2_tool_spec

    acc, cp, other = accounts
    log = tmp_path / "audit.jsonl"
    v2_tools = sorted(MEMORY_V2_TOOLS)

    def gw_for(role, fake):
        token = mint(authority, role, tools=ALL_TOOLS + v2_tools)
        return Gateway(
            [Upstream("memory-v2", fake.mcp)],
            token,
            verify=authority.verify,
            inspect=authority.inspect,
            audit=audit_mod.AuditLog(log),
            case_accounts=[acc, cp],
        )

    async def names(c):
        return {t.name for t in (await c.list_tools()).tools}

    for role, expected in V2_BY_ROLE.items():
        gw = gw_for(role, MemoryV2Server(cp, other))
        for tool in v2_tools:
            assert gw.spec_for(tool) == memory_v2_tool_spec(tool)
        assert run(gw, names) == expected, role

    fake = MemoryV2Server(cp, other)

    async def analyst(c):
        return {
            "nb": await c.call_tool("graph_neighbours", {"account": acc}),
            "nb_out": await c.call_tool("graph_neighbours", {"account": other}),
            "paths_out": await c.call_tool("graph_paths", {"src": acc, "dst": other}),
            "propose": await c.call_tool(
                "graph_propose_edge", {"src": acc, "dst": cp, "kind": "same_owner"}
            ),
            "cross": await c.call_tool("graph_crosscase", {"account": acc}),
            "ref": await c.call_tool("reference_search", {"query": "structuring"}),
        }

    r = run(gw_for("transaction_analyst", fake), analyst)
    assert fake.calls == ["graph_neighbours", "graph_propose_edge", "reference_search"]
    assert r["nb_out"].is_error and "case-scope" in text(r["nb_out"])
    assert r["paths_out"].is_error and "case-scope" in text(r["paths_out"])
    assert r["cross"].is_error and "default-deny" in text(r["cross"])
    for key in ("nb", "propose", "ref"):
        res = r[key]
        assert not res.is_error, key
        sc = res.structured_content
        assert json.loads(text(res)) == sc, key  # both channels rebuilt equal
        seen = text(res) + json.dumps(sc)
        assert other not in seen and "case-99" not in seen, key
        assert cp in seen, key
        assert sc["provenance"].get("from_other_case") and "case_id" not in sc["provenance"]

    fake = MemoryV2Server(cp, other)

    async def verifier(c):
        return [
            await c.call_tool("episode_search", {"typology": "fan_in"}),
            await c.call_tool("graph_crosscase", {"account": acc}),
            await c.call_tool("graph_propose_edge", {"src": acc, "dst": cp}),
            await c.call_tool("graph_paths", {"src": acc, "dst": cp}),
        ]

    eps, cross, prop, paths = run(gw_for("verifier", fake), verifier)
    assert eps.is_error and "memory-v2-verifier-no-episodes" in text(eps)
    assert cross.is_error and "memory-v2-verifier-no-episodes" in text(cross)
    assert prop.is_error and "default-deny" in text(prop)
    assert not paths.is_error and other not in text(paths)
    assert fake.calls == ["graph_paths"]

    fake = MemoryV2Server(cp, other)

    async def lead(c):
        return [
            await c.call_tool("graph_crosscase", {"account": acc}),
            await c.call_tool("episode_reflect", {"text": "lesson"}),
        ]

    cross, refl = run(gw_for("case_lead", fake), lead)
    assert not cross.is_error and not refl.is_error
    assert other not in text(cross) + text(refl)

    async def news(c):
        return await c.call_tool("reference_search", {"query": "x"})

    res = run(gw_for("news_agent", MemoryV2Server(cp, other)), news)
    assert res.is_error and "memory-v2-no-untrusted-zone" in text(res)

    ev = events(log)
    assert audit_mod.verify(log).ok
    calls = [e for e in ev if e["type"] == "tool_call" and e["decision"] == "allow"]
    assert calls and all(e["filtered_out"] > 0 for e in calls)
    intents = [e["tool"] for e in ev if e["type"] == "tool_intent"]
    assert intents == ["graph_propose_edge", "episode_reflect"]  # writes audited before they run


def test_obligations_and_analytics_route_through_the_catalog(make_gw, authority, accounts):
    import mcp_types as types

    acc, cp, other = accounts
    gw = make_gw(mint(authority, "verifier", [acc, cp]))
    assert gw.spec_for("reporting_obligations").groups == ("obligations",)
    assert gw.spec_for("structuring_scan").groups == ("analytics", "analytics_patterns")
    assert gw.check("reporting_obligations", {})["allow"]
    assert gw.check("flow_summary", {"source": acc})["allow"]
    denied = gw.check("flow_summary", {"source": other})  # `source` is an account argument
    assert not denied["allow"] and denied["policy_reasons"] == ["identity:account_not_allowed"]

    payload = {
        "duties_checked": True,
        "transactions": [_rec(1, acc, cp), _rec(2, acc, other)],
    }
    res = types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload))],
        structured_content=payload,
    )
    out, n = gw.filter_result("reporting_obligations", res, [acc, cp], CASE)
    assert n == 1 and [t["tx_id"] for t in out.structured_content["transactions"]] == [1]
    # analytics tools without filter_results pass through untouched (the server scopes them)
    out, n = gw.filter_result("flow_summary", res, [acc, cp], CASE)
    assert n == 0 and out is res
