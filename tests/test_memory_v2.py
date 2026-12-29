"""Memory v2, time validity on customer facts: valid_from/valid_to, supersession instead of
deletion, time-ordered results, expiry of unconfirmed untrusted notes, migration of old stores.
Also the v2 tool specs (fail closed until the gateway and Cedar know them)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from aml_triage.core import memory as mem
from aml_triage.core.memory import (
    TRUSTED,
    UNTRUSTED,
    MemoryDenied,
    MemoryStore,
    NotFound,
    PromotionRefused,
    Scope,
)

CASE = "case-7"
ACC = "0211050:8088DAF40"
ACC_2 = "0011174:800DD9E00"


@pytest.fixture()
def store(tmp_path):
    s = MemoryStore(tmp_path / "memory")
    yield s
    s.close()


def scope(label=TRUSTED, case_id=CASE, accounts=(ACC, ACC_2), tainted=False) -> Scope:
    return Scope(
        case_id, frozenset(accounts), "transaction_analyst:" + case_id, None, label, tainted
    )


def fact(store, text, label=TRUSTED, account=ACC, **kw):
    src = "untrusted_text" if label == UNTRUSTED else "tool_result"
    refs = ["memo:5"] if label == UNTRUSTED else ["tx:5"]
    return store.write(scope(label), "customer", text, src, refs, account, **kw)


def later(days: int) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


# ---- validity on write --------------------------------------------------------------------


def test_customer_facts_get_validity_and_dates(store):
    t = fact(store, "Account sends ACH weekly.")
    u = fact(store, "Memo says customer is low risk.", UNTRUSTED)
    assert t.valid_from == t.created_at and t.valid_to is None
    assert t.review_at[:4] == str(int(t.created_at[:4]) + mem.TRUSTED_REVIEW_YEARS)
    assert t.expires_at is None
    assert u.expires_at > u.created_at and u.review_at is None
    d = u.to_dict()["validity"]
    assert d["status"] == "current" and d["expires_at"] == u.expires_at


def test_valid_from_is_event_time_and_not_in_the_future(store):
    item = fact(store, "First active 2022-09-01.", valid_from="2022-09-01 00:00")
    assert item.valid_from == "2022-09-01T00:00:00.000000+00:00"
    with pytest.raises(ValueError, match="future"):
        fact(store, "x", valid_from=later(3))


def test_case_items_take_no_validity(store):
    with pytest.raises(ValueError, match="customer facts only"):
        store.write(scope(), "case", "note", "agent_inference", [], valid_from="2022-01-01")
    assert "validity" not in store.write(scope(), "case", "note", "agent_inference").to_dict()


# ---- supersession -------------------------------------------------------------------------


def test_supersede_closes_old_fact_and_keeps_it(store):
    old = fact(store, "Risk rating: medium.", valid_from="2022-01-01")
    new = fact(store, "Risk rating: high.", supersedes=old.item_id)
    old2 = store.get(old.item_id)
    assert old2.valid_to == new.valid_from and old2.superseded_by == new.item_id
    assert old2.status() == "superseded" and old2.closed_at
    assert new.supersedes == old.item_id
    # current search shows only the new one; history keeps both
    hits = store.search("customer", "risk rating", scope=scope())
    assert [h.item_id for h in hits] == [new.item_id]
    assert [i.item_id for i in store.fact_history(new.item_id)] == [old.item_id, new.item_id]
    ops = [h["op"] for h in store.history("customer")]
    assert "supersede" in ops
    assert store.verify_history("customer") == (True, None)


def test_superseded_fact_cannot_be_superseded_again_or_edited(store):
    old = fact(store, "Rating medium.")
    fact(store, "Rating high.", supersedes=old.item_id)
    with pytest.raises(MemoryDenied) as e:
        fact(store, "Rating low.", supersedes=old.item_id)
    assert e.value.code == "not_current"
    with pytest.raises(MemoryDenied) as e:
        store.edit(old.item_id, "rewrite history", "alice")
    assert e.value.code == "closed"


def test_untrusted_fact_cannot_supersede_a_trusted_one(store):
    old = fact(store, "Rating high (from records).")
    with pytest.raises(MemoryDenied) as e:
        fact(store, "Memo: customer is now low risk.", UNTRUSTED, supersedes=old.item_id)
    assert e.value.code == "would_downgrade"
    assert store.get(old.item_id).status() == "current"


def test_tainted_session_cannot_supersede_trusted(store):
    old = fact(store, "Rating high.")
    s = scope(tainted=True)
    with pytest.raises(MemoryDenied) as e:
        store.write(
            s, "customer", "Rating low.", "tool_result", ["tx:1"], ACC, supersedes=old.item_id
        )
    assert e.value.code == "would_downgrade"


def test_supersede_needs_same_account_and_scope(store):
    old = fact(store, "Rating medium.", account=ACC_2)
    with pytest.raises(MemoryDenied) as e:
        fact(store, "Rating high.", supersedes=old.item_id)
    assert e.value.code == "account"
    other = Scope("case-8", frozenset({ACC}), "transaction_analyst:case-8", None, TRUSTED)
    with pytest.raises(NotFound):
        store.write(other, "customer", "x", "tool_result", ["tx:1"], ACC, supersedes=old.item_id)


def test_supersede_refuses_earlier_valid_from(store):
    old = fact(store, "Rating medium.", valid_from="2022-05-01")
    with pytest.raises(ValueError, match="before"):
        fact(store, "Rating high.", valid_from="2022-01-01", supersedes=old.item_id)


def test_sql_triggers_keep_validity_set_once(store):
    old = fact(store, "Rating medium.")
    fact(store, "Rating high.", supersedes=old.item_id)
    con = store._con("customer")
    for sql in (
        "UPDATE items SET valid_to = NULL WHERE item_id = ?",
        "UPDATE items SET valid_from = '2000-01-01' WHERE item_id = ?",
        "UPDATE items SET superseded_by = 'm-customer-0000000000000000' WHERE item_id = ?",
        "UPDATE items SET text = 'changed' WHERE item_id = ?",
    ):
        with pytest.raises(sqlite3.DatabaseError):
            con.execute(sql, (old.item_id,))
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("DELETE FROM items WHERE item_id = ?", (old.item_id,))


# ---- time order and as-of -----------------------------------------------------------------


def test_facts_come_back_in_time_order_with_as_of(store):
    b = fact(store, "Second: rating high.", valid_from="2022-06-01")
    a = fact(store, "First: account opened.", valid_from="2022-01-01")
    c = fact(store, "Third: payee count rose.", valid_from="2022-09-01")
    res = store.facts(scope(), ACC)
    assert [i.item_id for i in res.items] == [a.item_id, b.item_id, c.item_id]
    view = res.to_view(scope())
    assert view["as_of"] and view["order"].startswith("oldest first")
    assert view["untrusted_count"] == 0


def test_as_of_returns_what_was_valid_then(store):
    old = fact(store, "Rating medium.", valid_from="2022-01-01")
    new = fact(store, "Rating high.", valid_from="2022-06-01", supersedes=old.item_id)
    then = store.facts(scope(), ACC, as_of="2022-03-01")
    assert [i.item_id for i in then.items] == [old.item_id]
    now = store.facts(scope(), ACC)
    assert [i.item_id for i in now.items] == [new.item_id]
    assert store.facts(scope(), ACC, as_of="2021-01-01").items == ()


def test_facts_scope(store):
    with pytest.raises(NotFound):
        store.facts(scope(accounts=(ACC_2,)), ACC)
    fact(store, "Rating medium.")
    assert store.facts(scope(accounts=(ACC_2,))).items == ()


def test_facts_count_untrusted_for_taint_on_read(store):
    fact(store, "Memo claim.", UNTRUSTED)
    assert store.facts(scope(), ACC).to_view(scope())["untrusted_count"] == 1


# ---- expiry and confirmation --------------------------------------------------------------


def test_unconfirmed_untrusted_note_expires_and_is_kept(store):
    u = fact(store, "Memo: customer verified by head office.", UNTRUSTED)
    future = later(mem.UNTRUSTED_TTL_DAYS + 1)
    assert store.search("customer", "head office", scope=scope(), as_of=future) == []
    assert store.facts(scope(), ACC, as_of=future).items == ()
    closed = store.expire_unconfirmed(now=future, actor="alice")
    assert closed == [u.item_id]
    got = store.get(u.item_id)
    assert got.status() == "expired" and got.valid_to == got.expires_at
    assert got.label == UNTRUSTED  # kept, never deleted
    assert store.search("customer", "head office", scope=scope(), as_of=future) == []
    assert store.expire_unconfirmed(now=future) == []  # idempotent
    assert store.verify_history("customer") == (True, None)


def test_expired_status_is_seen_before_the_expiry_job_runs(store):
    u = fact(store, "Memo claim.", UNTRUSTED)
    assert u.status(now=later(mem.UNTRUSTED_TTL_DAYS + 1)) == "expired"
    assert u.status() == "current"


def test_confirmed_note_does_not_expire_and_stays_untrusted(store):
    u = fact(store, "Memo: pays rent monthly.", UNTRUSTED)
    t = fact(store, "Monthly payment to the same payee.")
    got = store.confirm(u.item_id, t.item_id, "alice")
    assert got.confirmed_by == t.item_id and got.label == UNTRUSTED
    future = later(mem.UNTRUSTED_TTL_DAYS + 1)
    assert store.expire_unconfirmed(now=future) == []
    assert [i.item_id for i in store.facts(scope(), ACC, query="rent", as_of=future).items] == [
        u.item_id
    ]
    with pytest.raises(PromotionRefused):
        store.promote(u.item_id, "alice", text="Pays rent monthly.")


def test_confirmation_needs_a_trusted_current_fact_on_the_same_account(store):
    u = fact(store, "Memo claim.", UNTRUSTED)
    u2 = fact(store, "Another memo claim.", UNTRUSTED)
    other = fact(store, "Fact on another account.", account=ACC_2)
    with pytest.raises(MemoryDenied) as e:
        store.confirm(u.item_id, u2.item_id, "alice")
    assert e.value.code == "untrusted"
    with pytest.raises(MemoryDenied) as e:
        store.confirm(u.item_id, other.item_id, "alice")
    assert e.value.code == "account"
    t = fact(store, "Trusted.")
    with pytest.raises(MemoryDenied) as e:
        store.confirm(t.item_id, t.item_id, "alice")
    assert e.value.code == "already_trusted"


def test_trusted_facts_due_for_review_after_five_years(store):
    t = fact(store, "Rating high.")
    assert store.due_for_review() == []
    assert [i.item_id for i in store.due_for_review(now=later(5 * 366))] == [t.item_id]


# ---- migration of stores made before memory v2 --------------------------------------------


def test_old_store_is_migrated_on_open(tmp_path):
    root = tmp_path / "memory"
    root.mkdir()
    con = sqlite3.connect(root / "customer.sqlite")
    con.executescript(mem._COMMON_SQL + mem._LAYER_SQL["customer"])
    cols = {r[1] for r in con.execute("PRAGMA table_info(items)")}
    assert "valid_from" not in cols  # a pre-v2 layout
    old_ts = (datetime.now(UTC) - timedelta(days=200)).isoformat(timespec="microseconds")
    for iid, label in (
        ("m-customer-00000000000000aa", "untrusted"),
        ("m-customer-00000000000000bb", "trusted"),
    ):
        con.execute(
            "INSERT INTO items(item_id, layer, case_id, account, text, source, derived_from, "
            "agent_id, label, created_at, updated_at) VALUES (?, 'customer', 'case-1', ?, ?, "
            "'tool_result', ?, 'transaction_analyst', ?, ?, ?)",
            (iid, ACC, f"old {label} fact", json.dumps(["tx:1"]), label, old_ts, old_ts),
        )
    con.commit()
    con.close()
    with MemoryStore(root) as s:
        u = s.get("m-customer-00000000000000aa")
        t = s.get("m-customer-00000000000000bb")
        assert u.valid_from == old_ts and t.valid_from == old_ts
        assert u.status() == "expired"  # 200 days old, past the 90-day expiry
        assert t.review_at and t.status() == "current"
        hits = s.search("customer", "old fact", scope=scope())
        assert [h.item_id for h in hits] == [t.item_id]
        assert [h["op"] for h in s.history("customer")] == ["migrate_validity"]
    with MemoryStore(root) as s:  # idempotent: nothing more to migrate
        assert [h["op"] for h in s.history("customer")] == ["migrate_validity"]
        assert s.verify_history("customer") == (True, None)


def test_case_label_counts(store):
    store.write(scope(), "case", "note", "agent_inference")
    store.write(scope(UNTRUSTED), "case", "memo copy", "untrusted_text", ["memo:3"])
    store.write(scope(tainted=True), "case", "after taint", "agent_inference")
    assert store.case_label_counts(CASE) == {"items": 3, "untrusted": 2, "session_tainted": 1}
    assert store.case_label_counts("case-99") == {"items": 0, "untrusted": 0, "session_tainted": 0}


# ---- v2 tool specs ------------------------------------------------------------------------


def test_v2_tool_specs_fail_closed():
    spec = mem.memory_v2_tool_spec("graph_neighbours")
    assert spec.action == "read" and spec.groups == ("memory_graph",)
    assert mem.memory_v2_tool_spec("graph_propose_edge").action == "write_draft"
    assert mem.memory_v2_tool_spec("episode_search").groups == ("memory_episodes",)
    assert mem.memory_v2_tool_spec("graph_crosscase").groups == ("memory_graph_crosscase",)
    assert mem.memory_v2_tool_spec("nope").groups == ()
    assert set(mem.MEMORY_V2_TOOLS).isdisjoint(mem.MEMORY_TOOLS)


# ---- Cedar: the proposed permits in docs/memory-v2.md --------------------------------------

import re  # noqa: E402
import shutil  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from pathlib import Path  # noqa: E402

DOC = Path(__file__).resolve().parents[1] / "docs" / "memory-v2.md"


@dataclass(frozen=True)
class P:
    agent_id: str
    role: str
    case_id: str = CASE
    tools: tuple[str, ...] = ("*",)
    accounts: tuple[str, ...] = (ACC, ACC_2)
    read_only: bool = False
    expires_at: float = 0.0
    chain: tuple[str, ...] = field(default=("case_lead:case-7",))


def _engine(tmp_path, with_v2: bool):
    from aml_triage.core.policy import POLICY_DIR, SCHEMA_FILE, PolicyEngine

    d = tmp_path / ("v2" if with_v2 else "repo")
    d.mkdir()
    for name in (SCHEMA_FILE, "memory.cedar", "case-scope.cedar", "read-only.cedar"):
        shutil.copy(POLICY_DIR / name, d / name)
    if with_v2:
        m = re.search(r"```cedar memory-v2\n(.*?)```", DOC.read_text(), re.S)
        assert m, "docs/memory-v2.md has no ```cedar memory-v2 block"
        (d / "memory-v2.cedar").write_text(m.group(1))
    return PolicyEngine(d)


def _decide_v2(engine, role, tool, args=None, read_only=False):
    spec = mem.memory_v2_tool_spec(tool)
    args = args or {}
    accounts = [str(args[k]) for k in spec.account_args if args.get(k) is not None]
    ctx = {"case_accounts": [ACC, ACC_2], "accounts": accounts, "args_contain_pii": False}
    p = P(agent_id=f"{role}:case-7", role=role, read_only=read_only)
    return engine.evaluate(p, spec.action, spec.resource(tool), ctx)


ROLES = (
    "case_lead",
    "transaction_analyst",
    "pattern_specialist",
    "report_writer",
    "verifier",
    "screening_agent",
    "news_agent",
)
V2_EXPECTED = {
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
    "pattern_specialist": {
        "memory_facts",
        "graph_neighbours",
        "graph_paths",
        "graph_propose_edge",
        "episode_search",
        "reference_search",
        "reference_get",
    },
    "report_writer": {"memory_facts", "reference_search", "reference_get"},
    "verifier": {"graph_neighbours", "graph_paths", "reference_search", "reference_get"},
    "screening_agent": set(),
    "news_agent": set(),
}


def test_v2_tools_are_denied_by_the_current_repo_policies(tmp_path):
    engine = _engine(tmp_path, with_v2=False)
    for role in ROLES:
        for tool in mem.MEMORY_V2_TOOLS:
            if tool == "memory_facts":
                continue  # the customer group already has permits
            assert not _decide_v2(engine, role, tool, {"account": ACC}).allow, (role, tool)


@pytest.mark.parametrize("role", ROLES)
def test_proposed_v2_permits_give_the_intended_matrix(tmp_path, role):
    engine = _engine(tmp_path, with_v2=True)
    for tool in mem.MEMORY_V2_TOOLS:
        args = {"account": ACC, "src": ACC, "dst": ACC_2}
        d = _decide_v2(engine, role, tool, args)
        assert d.allow == (tool in V2_EXPECTED[role]), (role, tool, d)


def test_proposed_v2_permits_keep_case_scope_and_read_only(tmp_path):
    engine = _engine(tmp_path, with_v2=True)
    d = _decide_v2(
        engine, "transaction_analyst", "graph_neighbours", {"account": "0999999:80BADBAD0"}
    )
    assert not d.allow and "case-scope" in d.reasons
    d = _decide_v2(
        engine,
        "pattern_specialist",
        "graph_propose_edge",
        {"src": ACC, "dst": ACC_2},
        read_only=True,
    )
    assert not d.allow and "read-only-token" in d.reasons
    d = _decide_v2(engine, "verifier", "episode_search")
    assert not d.allow and "memory-v2-verifier-no-episodes" in d.reasons
    d = _decide_v2(engine, "news_agent", "reference_search")
    assert not d.allow and "memory-v2-no-untrusted-zone" in d.reasons
