"""Analytics tools (aml_triage.analytics) on a small hand-built case with known answers."""

from __future__ import annotations

from datetime import datetime

import polars as pl
import pytest

from aml_triage.analytics import tools as T
from aml_triage.analytics.entities import entity_owner, load_owner_groups
from aml_triage.analytics.entity_leakage import _auc
from aml_triage.analytics.scope import NOT_FOUND, CaseScope
from aml_triage.rules.mapping import RateTable

A, B, C, D, E = "001:A0001", "002:B0002", "003:C0003", "004:D0004", "005:E0005"
X = "009:X0009"  # outside the case
CASE = frozenset({A, B, C, D, E})
CUTOFF = datetime(2022, 9, 5, 12, 0)

# (time, from, to, amount, currency, format)
ROWS = [
    ("2022-09-01 08:00", C, D, 500.0, "US Dollar", "ACH"),  # before A->B: breaks time order
    ("2022-09-01 09:00", A, B, 20000.0, "US Dollar", "Wire"),
    ("2022-09-01 10:00", B, C, 19000.0, "US Dollar", "Wire"),
    ("2022-09-01 11:00", C, A, 18000.0, "US Dollar", "Wire"),  # closes the cycle A->B->C->A
    ("2022-09-02 09:00", A, D, 100.0, "US Dollar", "ACH"),
    ("2022-09-02 09:05", A, E, 100.0, "US Dollar", "ACH"),
    ("2022-09-02 09:10", A, X, 100.0, "US Dollar", "ACH"),  # out of case
    # structuring into E: CAD 9,500 each (US Dollar * 1.3193), 23:00 and 01:00 straddle midnight
    ("2022-09-03 23:00", B, E, 7200.79, "US Dollar", "Cash"),
    ("2022-09-04 01:00", C, E, 7200.79, "US Dollar", "Cash"),
    ("2022-09-04 02:00", X, E, 7200.79, "US Dollar", "Cash"),  # out of case: never shown
    ("2022-09-04 03:00", D, E, 1000.0, "Euro", "Cash"),  # not near the threshold
    ("2022-09-04 04:00", E, E, 7200.79, "US Dollar", "Reinvestment"),  # self transfer
    ("2022-09-05 12:00", D, A, 50.0, "US Dollar", "Cheque"),  # same minute as the cutoff
    ("2022-09-06 10:00", B, E, 7200.79, "US Dollar", "Cash"),  # after the cutoff
]
REGISTRY = """Bank Name,Bank ID,Account Number,Entity ID,Entity Name
First Bank #1,1,A0001,800AAA111,Corporation #42
Second Bank #2,2,B0002,800AAA111,Corporation #42
Third Bank #3,3,C0003,800BBB222,Individual #7
Ninth Bank #9,9,X0009,800AAA111,Corporation #42
Fourth Bank #4,4,D0004,800CCC333,Partnership #5
"""


@pytest.fixture(scope="module")
def view(tmp_path_factory):
    d = tmp_path_factory.mktemp("analytics")
    recs = []
    for i, (ts, f, t, amt, cur, fmt) in enumerate(ROWS, start=1):
        fb, fa = f.split(":")
        tb, ta = t.split(":")
        recs.append(
            {
                "tx_id": i,
                "timestamp": datetime.fromisoformat(ts),
                "from_bank": fb,
                "from_account": fa,
                "to_bank": tb,
                "to_account": ta,
                "amount_paid": amt,
                "payment_currency": cur,
                "amount_received": amt,
                "receiving_currency": cur,
                "payment_format": fmt,
            }
        )
    p = d / "agent_tx.parquet"
    pl.DataFrame(recs).write_parquet(p)
    reg = d / "HI-Small_accounts.csv"
    reg.write_text(REGISTRY)
    return {"view": p, "registry": reg}


@pytest.fixture(scope="module")
def scope(view):
    s = CaseScope(
        view["view"],
        CASE,
        CUTOFF,
        alert={"from_account": A, "to_account": B},
        memory_limit="256MB",
        threads=1,
    )
    yield s
    s.close()


def ids(txs):
    return {t.tx_id for t in txs}


def test_scope_is_in_case_and_past_only(scope):
    got = ids(scope.txs)
    assert got == {1, 2, 3, 4, 5, 6, 8, 9, 11, 12, 13}  # no X rows (7, 10), nothing after (14)
    assert all(t.src in CASE and t.dst in CASE for t in scope.txs)
    assert scope.out_of_case_counts() == {A: 1, E: 1}


def test_scope_requires_cutoff(view):
    with pytest.raises(ValueError, match="past-only"):
        CaseScope(view["view"], CASE, None)


def test_cad_cents_match_rule_table(scope):
    rt = RateTable.load()
    t = scope.tx(8)
    assert t.received_cents == rt.to_cad_cents(7200.79, "US Dollar") == 950000
    assert scope.tx(11).paid_cents == rt.to_cad_cents(1000.0, "Euro")


def test_timeline_buckets_and_out_of_case_count(scope):
    out = T.case_timeline(scope, bucket="day")
    assert out["n_tx"] == 11 and out["first"] == "2022-09-01 08:00"
    assert [b["start"] for b in out["buckets"]][:2] == ["2022-09-01 00:00", "2022-09-02 00:00"]
    assert out["buckets"][0]["n_tx"] == 4
    assert out["out_of_case_tx"] == 2
    one = T.case_timeline(scope, account=E, bucket="hour")
    assert sum(b["n_in"] for b in one["buckets"]) == 4 and one["out_of_case_tx"] == 1
    assert one["longest_gaps"][0]["hours"] > 0
    recent = T.case_timeline(scope, window_days=1)
    assert recent["n_tx"] == 1  # only the cutoff-minute cheque


def test_timeline_too_large_suggests_fix(scope, monkeypatch):
    monkeypatch.setattr(T, "MAX_BUCKETS", 2)
    with pytest.raises(T.TooLarge, match="bucket='hour'"):
        T.case_timeline(scope, bucket="15min")


def test_flow_paths_respect_time_and_find_cycle(scope):
    out = T.flow_summary(scope, A, "out", depth=3)
    paths = [p["accounts"] for p in out["paths"]]
    assert [A, B, C, E] in paths
    # B->C->D is not time-respecting (C->D happened before A->B), so no A,B,C,D path
    assert [A, B, C, D] not in paths
    assert [c["accounts"] for c in out["cycles"]] == [[A, B, C, A], [A, D, A]]  # by amount
    cyc = out["cycles"][0]
    assert cyc["hops"][1]["retained_vs_previous"] == 0.95
    assert out["shape"] in {"simple", "pass-through", "fan-out", "hub"}
    assert out["n_receivers"] == 3 and out["out_of_case_tx"] == 1
    back = T.flow_summary(scope, C, "in", depth=2)
    assert [A, B, C] in [p["accounts"] for p in back["paths"]]


def test_flow_shape_fan_out(scope, monkeypatch):
    monkeypatch.setattr(T, "FAN_MIN", 3)
    monkeypatch.setattr(T, "FAN_RATIO", 1)
    assert T.flow_summary(scope, A, "out", depth=1)["shape"] == "fan-out"


def test_flow_bad_args(scope):
    with pytest.raises(ValueError, match="depth"):
        T.flow_summary(scope, A, depth=4)
    with pytest.raises(ValueError, match="direction"):
        T.flow_summary(scope, A, direction="sideways")
    assert T.flow_summary(scope, X) == NOT_FOUND


def test_counterparty_risk_flags(scope, monkeypatch):
    out = T.counterparty_risk(scope, A)
    accts = [c["account"] for c in out["counterparties"]]
    assert set(accts) == {B, C, D, E} and X not in accts
    assert not any("new_relationship" in c["flags"] for c in out["counterparties"])
    monkeypatch.setattr(T, "NEW_RELATIONSHIP_HOURS", 48)
    e = next(c for c in T.counterparty_risk(scope, D)["counterparties"] if c["account"] == E)
    assert "new_relationship" in e["flags"]  # D->E first contact 33h before the alert
    monkeypatch.setattr(T, "HIGH_VELOCITY_PER_HOUR", 2)
    a_out = T.counterparty_risk(scope, B)
    assert any("high_velocity" in c["flags"] for c in a_out["counterparties"] if c["account"] == A)


def test_normalise_amounts(scope):
    out = T.normalise_amounts(scope, [8, 7, 14, 99999])
    assert [t["tx_id"] for t in out["transactions"]] == [8]
    assert out["transactions"][0]["received_cad_cents"] == 950000
    assert out["not_found"] == [7, 14, 99999]  # out of case, after cutoff, unknown: same
    assert out["rate_table"]["sha256"] == RateTable.load().sha256
    with pytest.raises(ValueError):
        T.normalise_amounts(scope, [8], to="USD")


def test_structuring_straddle(scope):
    out = T.structuring_scan(scope, E)
    assert out["n_near_threshold"] == 2  # X's deposit and the self transfer are excluded
    (c,) = out["clusters"]
    assert c["total_cad"] == 19000.0 and c["reaches_threshold"]
    assert c["fixed_windows"] == 2 and c["straddles_fixed_window"]
    assert X not in c["counterparties"]
    # with the fixed window starting at 22:00 both deposits fall in one window
    same = T.structuring_scan(scope, E, window_start_minute=22 * 60)
    assert not same["clusters"][0]["straddles_fixed_window"]
    assert T.structuring_scan(scope, E, payment_format="Wire")["n_near_threshold"] == 0
    assert T.structuring_scan(scope, E, window_hours=1)["n_clusters"] == 0


def test_entity_owner_opaque_and_in_case(scope, view):
    g = load_owner_groups(view["registry"], CASE)
    out = entity_owner(g, scope.in_case)
    (grp,) = out["groups"]
    assert grp["accounts"] == [A, B] and grp["owner_group"] == "owner-1"
    assert grp["owner_type"] == "Corporation"
    text = repr(out) + repr(entity_owner(g, scope.in_case, A)) + repr(g)
    for secret in ("800AAA111", "800BBB222", "#42", "X0009", "First Bank"):
        assert secret not in text
    assert out["not_in_registry"] == [E]
    assert entity_owner(g, scope.in_case, X) == NOT_FOUND
    assert entity_owner(g, scope.in_case, E)["in_registry"] is False


def test_entity_registry_missing(tmp_path):
    with pytest.raises(FileNotFoundError, match="download.sh --accounts"):
        load_owner_groups(tmp_path / "nope.csv", CASE)


def test_auc_helper():
    assert _auc([1, 2, 3, 4], [0, 0, 1, 1]) == 1.0
    assert _auc([1, 1, 1, 1], [0, 1, 0, 1]) == 0.5
