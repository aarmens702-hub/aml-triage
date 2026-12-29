"""Memory server v2 tools (docs/memory-v2.md, "Integration"): facts, entity graph, episodes,
reference corpus; scope fixed at launch, taint on read from untrusted_count, --graph-candidates."""

from __future__ import annotations

import json
import shutil

import anyio
import pytest
from mcp import Client
from test_memory_v2_episodes import make_case

from aml_triage.agent.memory_server import (
    ALL_TOOL_NAMES,
    V2_TOOL_NAMES,
    build_server,
    parse_args,
)
from aml_triage.core import reference_store as rs
from aml_triage.core.entity_graph import EntityGraph
from aml_triage.core.episodes import EpisodeStore
from aml_triage.core.memory import MEMORY_V2_TOOLS, TRUSTED, UNTRUSTED, MemoryStore, Scope

# aliased account keys, as the agent view now shows them (agent/store.py)
A, B, C, D = (f"{10000000 + i}:acct{i:012x}" for i in range(1, 5))
OUT = "99999999:acct0000000000ff"
CASE = "case-new"


def tx(i, src, dst, ts, amt=100.0, cur="US Dollar"):
    return {
        "tx_id": i,
        "timestamp": ts,
        "from_account": src,
        "to_account": dst,
        "amount_paid": amt,
        "payment_currency": cur,
        "payment_format": "ACH",
    }


RECORDS = [
    tx(11, A, B, "2022-09-01 10:00", 500.0),
    tx(12, B, C, "2022-09-02 10:00", 450.0),
    tx(13, C, A, "2022-09-03 10:00", 400.0),  # cycle A -> B -> C -> A
    tx(14, B, OUT, "2022-09-04 10:00", 90.0),  # out of case
    tx(15, C, D, "2022-09-05 10:00", 0.00012345, "Bitcoin"),
]


def _scope(case_id=CASE, role="case_lead", accounts=(A, B, C, D), label=TRUSTED) -> Scope:
    return Scope(case_id, frozenset(accounts), f"{role}:{case_id}", None, label)


@pytest.fixture()
def mem(tmp_path):
    root = tmp_path / "memory"
    store = MemoryStore(root)
    with EntityGraph(root) as g:
        g.ingest_records(RECORDS, "case-old", case_accounts=(A, B, C, D, OUT))
    yield store
    store.close()


def _run(server, calls):
    async def go():
        async with Client(server) as c:
            return await calls(c)

    return anyio.run(go)


def _sc(res):
    assert json.loads(res.content[0].text) == res.structured_content
    return res.structured_content


def test_v2_tools_listed_and_match_the_gateway_groups(mem):
    async def calls(c):
        return {t.name: t for t in (await c.list_tools()).tools}

    tools = _run(build_server(mem, _scope()), calls)
    assert set(tools) == set(ALL_TOOL_NAMES)
    assert set(V2_TOOL_NAMES) == set(MEMORY_V2_TOOLS)
    for name, (action, _group, _accts) in MEMORY_V2_TOOLS.items():
        assert tools[name].annotations.read_only_hint is (action == "read"), name
        assert "Example:" in tools[name].description
    # without --graph-candidates the model cannot even ask for candidates
    assert "include_candidates" not in tools["graph_neighbours"].input_schema["properties"]
    with_c = _run(build_server(mem, _scope(), graph_candidates=True), calls)
    assert "include_candidates" in with_c["graph_neighbours"].input_schema["properties"]


def test_memory_facts_taints_the_session_on_an_untrusted_fact(mem):
    mem.write(_scope(role="transaction_analyst"), "customer", "memo says payroll", "untrusted_text",
              [], A)  # fmt: skip

    async def calls(c):
        f = await c.call_tool("memory_facts", {"account": A})
        w = await c.call_tool(
            "memory_write",
            {"layer": "case", "text": "Next step: trace B.", "source": "agent_inference"},
        )
        bad = await c.call_tool("memory_facts", {"account": OUT})
        return f, w, bad

    f, w, bad = _run(build_server(mem, _scope()), calls)
    out = _sc(f)
    assert out["untrusted_count"] == 1 and out["facts"][0]["label"] == UNTRUSTED
    assert _sc(w)["label"] == UNTRUSTED  # tainted by reading the untrusted fact
    assert bad.is_error and bad.structured_content["error"] == "not_in_case"


def test_graph_neighbours_and_paths_stay_in_case(mem):
    async def calls(c):
        n = await c.call_tool("graph_neighbours", {"account": A, "hops": 2, "direction": "out"})
        p = await c.call_tool("graph_paths", {"src": A, "dst": A, "max_hops": 3})
        bad = await c.call_tool("graph_neighbours", {"account": OUT})
        w = await c.call_tool(
            "memory_write", {"layer": "case", "text": "Cycle found.", "source": "tool_result",
                             "derived_from": ["tx:11"]},
        )  # fmt: skip
        return n, p, bad, w

    n, p, bad, w = _run(build_server(mem, _scope()), calls)
    nb = _sc(n)
    assert [x["account"] for x in nb["nodes"]] == [B, C]
    assert nb["withheld_out_of_case"] == 1 and nb["untrusted_count"] == 0
    assert OUT not in json.dumps(nb)
    paths = _sc(p)
    assert paths["paths"] and paths["paths"][0]["accounts"] == [A, B, C, A]
    assert bad.is_error and bad.structured_content["error"] == "not_in_case"
    assert _sc(w)["label"] == TRUSTED  # paid edges are trusted: no taint


def test_bitcoin_amounts_keep_satoshi_precision_in_the_graph(mem):
    async def calls(c):
        return await c.call_tool("graph_neighbours", {"account": C, "direction": "out"})

    nb = _sc(_run(build_server(mem, _scope()), calls))
    edge = next(e for x in nb["nodes"] if x["account"] == D for e in x["edges"])
    assert edge["totals"] == {"Bitcoin": 0.00012345}


def test_candidates_only_with_the_flag_and_reading_one_taints(mem):
    analyst = _scope(role="transaction_analyst")

    async def propose(c):
        return await c.call_tool(
            "graph_propose_edge",
            {"src": A, "dst": D, "kind": "same_owner", "rationale": "Same payees.",
             "derived_from": ["tx:11"]},
        )  # fmt: skip

    prop = _sc(_run(build_server(mem, analyst), propose))
    assert prop["label"] == UNTRUSTED and prop["status"] == "candidate"

    async def lead_calls(c):
        n = await c.call_tool("graph_neighbours", {"account": A, "include_candidates": True})
        w = await c.call_tool(
            "memory_write", {"layer": "case", "text": "A and D may be one owner.",
                             "source": "agent_inference"},
        )  # fmt: skip
        return n, w

    n, w = _run(build_server(mem, _scope(), graph_candidates=True), lead_calls)
    nb = _sc(n)
    assert nb["untrusted_count"] >= 1 and D in [x["account"] for x in nb["nodes"]]
    assert _sc(w)["label"] == UNTRUSTED  # taint on read from untrusted_count

    async def verifier_calls(c):
        n = await c.call_tool("graph_neighbours", {"account": A})
        w = await c.call_tool(
            "memory_write", {"layer": "case", "text": "Checked A.", "source": "agent_inference"}
        )
        return n, w

    n, w = _run(build_server(mem, _scope(role="verifier")), verifier_calls)
    nb = _sc(n)
    assert nb["untrusted_count"] == 0 and D not in [x["account"] for x in nb["nodes"]]
    assert _sc(w)["label"] == TRUSTED


def test_propose_edge_refuses_out_of_case_and_unknown_refs(mem):
    async def calls(c):
        out = await c.call_tool(
            "graph_propose_edge",
            {"src": A, "dst": OUT, "kind": "controls", "rationale": "x", "derived_from": []},
        )
        fake = await c.call_tool(
            "graph_propose_edge",
            {"src": A, "dst": B, "kind": "controls", "rationale": "x", "derived_from": ["tx:999"]},
        )
        return out, fake

    out, fake = _run(build_server(mem, _scope(role="transaction_analyst")), calls)
    assert out.is_error and out.structured_content["error"] == "not_in_case"
    assert fake.is_error


def test_episodes_crosscase_and_reflection(mem, tmp_path):
    cases = tmp_path / "cases"
    with EpisodeStore(mem.root) as eps:
        eps.seal_and_record(mem, make_case(cases, "case-old", accounts=(A, B)))

    async def lead(c):
        s = await c.call_tool("episode_search", {"typology": "fan-out"})
        x = await c.call_tool("graph_crosscase", {"account": A})
        r = await c.call_tool("episode_reflect", {"text": "Map counterparties first."})
        return s, x, r

    s, x, r = _run(build_server(mem, _scope()), lead)
    found = _sc(s)
    assert found["returned"] == 1 and found["untrusted_count"] == 0
    blob = json.dumps(found)
    assert "case-old" not in blob and A not in blob  # redacted episode view
    assert _sc(x)["other_sealed_cases"] == 1
    # this case has no sealed episode yet
    assert r.is_error and r.structured_content["error"] == "refused"

    async def own(c):
        return await c.call_tool(
            "episode_reflect", {"text": "Map counterparties first.", "derived_from": ["tx:11"]}
        )

    refl = _sc(_run(build_server(mem, _scope(case_id="case-old", accounts=(A, B))), own))
    assert refl["label"] == UNTRUSTED and refl["status"] == "candidate"


def test_reference_tools(mem, tmp_path):
    corpus = tmp_path / "reference"
    shutil.copytree(rs.DEFAULT_REF_DIR, corpus)
    rs.build_index(corpus, tmp_path / "ref.sqlite")

    async def calls(c):
        s = await c.call_tool("reference_search", {"query": "smurfing", "limit": 3})
        ref = _sc(s)["results"][0]["ref"]
        g = await c.call_tool("reference_get", {"ref": ref})
        bad = await c.call_tool("reference_get", {"ref": "ref:nope#nope"})
        return s, g, bad, ref

    s, g, bad, ref = _run(build_server(mem, _scope(), reference_index=tmp_path / "ref.sqlite"),
                          calls)  # fmt: skip
    assert _sc(s)["returned"] >= 1 and _sc(g)["ref"] == ref and _sc(g)["label"] == TRUSTED
    assert bad.is_error and bad.structured_content["error"] == "invalid_argument"

    async def missing(c):
        return await c.call_tool("reference_search", {"query": "lctr"})

    res = _run(build_server(mem, _scope(), reference_index=tmp_path / "none.sqlite"), missing)
    assert res.is_error and res.structured_content["error"] == "refused"


def test_cli_flags(tmp_path):
    base = ["--case-id", CASE, "--case-accounts", A, "--agent-id", "verifier:" + CASE]
    ns = parse_args(base)
    assert ns.graph_candidates is False and ns.reference_index is None
    ns = parse_args([*base, "--graph-candidates", "--reference-index", str(tmp_path / "r")])
    assert ns.graph_candidates is True and ns.reference_index == tmp_path / "r"
