"""reporting_obligations: field mapping, CAD conversion, case scope, past-only, the checker
interface (round trip with a fake executable, missing binary, bad output) and the MCP tool.

The fake checker is the pure-Python reference (``test_obligations_reference.py``) run as an
executable, so these tests exercise the JSON interface end to end without Lean."""

from __future__ import annotations

import json
import os
import stat
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import anyio
import polars as pl
import pytest
from mcp import Client

from aml_triage.agent import obligations_server as osrv
from aml_triage.agent.contract import ERROR_CODES
from aml_triage.agent.store import ALLOWED_COLUMNS, FORBIDDEN_COLUMNS, TxStore
from aml_triage.case import Case, load_case_dir
from aml_triage.rules import checker as ck
from aml_triage.rules.mapping import (
    CASH,
    EFT,
    OTHER,
    VIRTUAL_CURRENCY,
    Calendar,
    RateTable,
    UnknownCurrency,
    cents_to_cad,
    kind_of,
    map_record,
    ts_minutes,
)
from aml_triage.rules.obligations import load_case_transactions, reporting_obligations

TESTS = Path(__file__).resolve().parent
A, B, C, X = "0011:AAA", "0011:BBB", "0022:CCC", "0099:XXX"  # X is outside the case
CUTOFF = datetime(2022, 9, 5, 12, 0)

# (tx_id, timestamp, from, to, amount, currency, format)
ROWS = [
    (1, "2022-09-01 10:00", A, B, 6000.0, "US Dollar", "Cash"),
    (2, "2022-09-01 15:00", A, B, 5000.0, "US Dollar", "Cash"),  # with 1: LCTR (CAD 14,512.30)
    (3, "2022-09-01 16:00", X, B, 20000.0, "US Dollar", "Cash"),  # one side out of case
    (4, "2022-09-02 09:00", C, A, 1.0, "Bitcoin", "Bitcoin"),  # LVCTR single (CAD 15,676.09)
    (5, "2022-09-02 23:59", B, C, 7000.0, "Canadian Dollar", "Cash"),  # straddle with 6
    (6, "2022-09-03 00:01", B, C, 4000.0, "Canadian Dollar", "Cash"),
    (7, "2022-09-03 10:00", A, C, 50000.0, "US Dollar", "Wire"),  # EFT, international unknown
    (8, "2022-09-03 11:00", A, C, 90000.0, "Euro", "Cheque"),  # other: never a duty
    (9, "2022-09-04 08:00", C, B, 0.00123, "Bitcoin", "Bitcoin"),  # tiny: raw amount matters
    (10, "2022-09-05 12:00", A, C, 3000.0, "US Dollar", "Cash"),  # at the cutoff: included
    (11, "2022-09-05 12:01", A, C, 9000.0, "US Dollar", "Cash"),  # after the cutoff: never seen
    (12, "2022-09-01 09:00", X, X, 99999.0, "US Dollar", "Cash"),  # fully outside the case
]


def _write_view(path: Path, rows=ROWS) -> Path:
    recs = []
    for tx_id, ts, fr, to, amt, cur, fmt in rows:
        fb, fa = fr.split(":")
        tb, ta = to.split(":")
        recs.append(
            {
                "tx_id": tx_id,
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
    pl.DataFrame(recs).select(ALLOWED_COLUMNS).write_parquet(path)
    return path


@pytest.fixture()
def case(tmp_path) -> Case:
    view = _write_view(tmp_path / "agent_tx.parquet")
    d = tmp_path / "cases" / "case-test-0001"
    (d / "ledger").mkdir(parents=True)
    c = Case(
        case_id="case-test-0001",
        alert_id=10,
        alert={"tx_id": 10},
        accounts=frozenset({A, B, C}),
        cutoff=CUTOFF,
        case_dir=d,
        tx_view=str(view),
    )
    (d / "case.json").write_text(json.dumps(c.to_json(), default=str))
    return load_case_dir(d)


@pytest.fixture()
def store(case):
    s = TxStore(Path(case.tx_view), case.cutoff, memory_limit="256MB", threads=1)
    yield s
    s.close()


@pytest.fixture(scope="module")
def fake_checker(tmp_path_factory) -> Path:
    """The reference implementation as an executable speaking the checker's JSON interface."""
    d = tmp_path_factory.mktemp("fake_checker")
    exe = d / "amlrules"
    exe.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"sys.path.insert(0, {str(TESTS)!r})\n"
        "from test_obligations_reference import _main\n"
        "_main()\n"
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


def _canned_checker(tmp_path: Path, stdout: str, code: int = 0) -> Path:
    exe = tmp_path / "canned"
    exe.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdin.read()\n"
        f"sys.stdout.write({stdout!r})\nsys.exit({code})\n"
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


@pytest.fixture(scope="module")
def rates() -> RateTable:
    return RateTable.load()


@pytest.fixture(scope="module")
def calendar() -> Calendar:
    return Calendar.load()


# ---- mapping -------------------------------------------------------------------------------


def test_payment_format_mapping():
    assert kind_of("Cash") == CASH
    assert kind_of("Bitcoin") == VIRTUAL_CURRENCY
    assert kind_of("Wire") == EFT
    for f in ("ACH", "Cheque", "Credit Card", "Reinvestment", None, "cash"):
        assert kind_of(f) == OTHER


def test_map_record_roles_and_unavailable_flags(rates):
    rec = {
        "tx_id": 7,
        "timestamp": "2022-09-03 10:00",
        "from_account": A,
        "to_account": C,
        "amount_received": 50000.0,
        "receiving_currency": "US Dollar",
        "payment_format": "Wire",
    }
    t = map_record(rec, rates)
    assert (t.id, t.conductor, t.beneficiary, t.on_behalf_of) == (7, A, C, None)
    assert t.kind == EFT and t.dir == "received"
    assert not t.international and not t.iran_linked and not t.exempt_beneficiary
    assert t.ts == ts_minutes(datetime(2022, 9, 3, 10, 0))
    assert t.ts == int((datetime(2022, 9, 3, 10) - datetime(1970, 1, 1)).total_seconds() // 60)
    row = ck.txn_to_input(t)
    assert row["id"] == "7" and row["ts_minute"] >= 1440 and row["directive_country"] is None
    assert row["kind"] == "eft" and row["international"] is False


# ---- conversion ----------------------------------------------------------------------------


def test_rate_table_is_pinned_and_marked_illustrative(rates):
    raw = json.loads(Path(rates.path).read_text())
    assert "ILLUSTRATIVE" in raw["status"] and "synthetic" in raw["status"]
    assert rates.id == "hi-small-implied-2022-09"
    assert rates.units_per_usd["Canadian Dollar"] == Decimal("1.3193")
    assert len(rates.sha256) == 64
    # all 15 HI-Small currencies are covered
    assert len(rates.units_per_usd) == 15


def test_cad_conversion_exact_decimal(rates):
    assert rates.to_cad_cents(6000.0, "US Dollar") == 791_580  # 6000 * 1.3193
    assert rates.to_cad_cents(7000, "Canadian Dollar") == 700_000
    assert rates.to_cad_cents(0.1, "Canadian Dollar") == 10  # repr, not binary expansion
    assert rates.to_cad_cents(100, "Euro") == 15_459  # 100 / 0.8534 * 1.3193 = 154.593...
    assert rates.to_cad_cents(1, "Bitcoin") == 1_567_609  # 1.3193 / 0.00008416
    assert rates.to_cad_cents(0.00123, "Bitcoin") == 1_928
    # the boundary: USD 7579.98 is CAD 10,000.27; USD 7579.77 is CAD 9,999.99
    assert rates.to_cad_cents(7579.98, "US Dollar") == 1_000_027
    assert rates.to_cad_cents(7579.77, "US Dollar") == 999_999
    # ROUND_HALF_UP on an exact half cent
    assert rates.to_cad_cents("0.005", "Canadian Dollar") == 1
    assert rates.to_cad_cents("0.004", "Canadian Dollar") == 0


def test_cad_conversion_errors(rates):
    with pytest.raises(UnknownCurrency, match="not in rate table"):
        rates.to_cad_cents(1, "Dogecoin")
    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            rates.to_cad_cents(bad, "US Dollar")
    assert cents_to_cad(1_451_230) == "14512.30" and cents_to_cad(5) == "0.05"


def test_calendar_is_illustrative(calendar):
    raw = json.loads(Path(calendar.path).read_text())
    assert "ILLUSTRATIVE" in raw["status"]
    assert date(2022, 9, 5) in calendar.holidays  # Labour Day
    assert not calendar.is_working_day(date(2022, 9, 5))
    assert not calendar.is_working_day(date(2022, 9, 3))  # Saturday
    assert calendar.is_working_day(date(2022, 9, 6))


# ---- scope and past-only -------------------------------------------------------------------


def test_scope_is_both_accounts_in_case_and_past_only(case, store):
    ct = load_case_transactions(store, case.accounts)
    ids = [r["tx_id"] for r in ct.records]
    assert ids == [1, 2, 4, 5, 6, 7, 8, 9, 10]  # 3, 12 out of case; 11 after the cutoff
    assert ct.excluded_cash_vc == 1  # tx 3 only (12 has no in-case side)
    btc = next(r for r in ct.records if r["tx_id"] == 9)
    assert btc["amount_received"] == pytest.approx(0.00123)  # raw, not rounded to 0.0


def test_store_must_be_past_only(case, rates, calendar, fake_checker, tmp_path):
    full = TxStore(Path(case.tx_view), None, memory_limit="256MB", threads=1)
    try:
        with pytest.raises(ValueError, match="past-only"):
            reporting_obligations(case, full, rates, calendar, checker=fake_checker)
        with pytest.raises(ValueError, match="past-only"):
            osrv.build_server(case, full, checker=fake_checker)
    finally:
        full.close()


# ---- interface round trip (fake checker) ---------------------------------------------------


def test_round_trip_with_fake_checker(case, store, rates, calendar, fake_checker):
    out = reporting_obligations(case, store, rates, calendar, checker=fake_checker)
    assert out["duties_checked"] and out["status"] == "obligations_found"
    by_duty = {(d["duty"], tuple(d["transaction_ids"])): d for d in out["duties"]}
    assert set(by_duty) == {("LCTR", (1, 2)), ("LVCTR", (4,))}
    lctr = by_duty[("LCTR", (1, 2))]
    assert lctr["total_cents"] == 791_580 + 659_650 and lctr["total_cad"] == "14512.30"
    assert lctr["aggregation"] == [f"beneficiary:{B}", f"conductor:{A}"]
    assert lctr["window"]["start"] == "2022-09-01 00:00"
    assert lctr["window"]["end_exclusive"] == "2022-09-02 00:00"
    assert lctr["receipt_date"] == "2022-09-01" and lctr["deadline"] == "2022-09-16"
    assert lctr["cite"] == f"rule:{lctr['id']}" and lctr["rule_refs"]
    lv = by_duty[("LVCTR", (4,))]
    assert lv["single_transaction"] and lv["total_cents"] == 1_567_609
    # Fri 2 Sep + 5 working days, skipping the weekend and Labour Day (Mon 5 Sep): Tue 6 to
    # Fri 9 are days 1-4, Mon 12 Sep is day 5
    assert lv["deadline"] == "2022-09-12"

    # decision 1: judgement items block (needs_human); missing-data items never do
    kinds = {n["kind"]: n for n in out["needs_human"]}
    assert set(kinds) == {"window_straddle"}
    assert kinds["window_straddle"]["transaction_ids"] == [5, 6]
    warns = {n["kind"]: n for n in out["data_warnings"]}
    assert set(warns) == {"eftr_international_unknown", "scope_incomplete"}
    assert warns["eftr_international_unknown"]["reason"] == "data_unavailable"
    assert warns["eftr_international_unknown"]["transaction_ids"] == [7]
    assert warns["scope_incomplete"]["n_transactions"] == 1
    assert warns["scope_incomplete"]["transaction_ids"] == []
    assert {x["duty"] for x in out["not_evaluated"]} == {"IRAN_DIRECTIVE", "STR"}

    assert out["open_duties"] == 2 and out["needs_human_count"] == 1
    assert out["data_warnings_count"] == 2
    assert out["scope"]["transactions_checked"] == 9
    assert out["scope"]["by_kind"] == {CASH: 5, VIRTUAL_CURRENCY: 2, EFT: 1, OTHER: 1}
    assert out["scope"]["sent_to_checker"] == 8  # the Cheque (other) is not sent
    # every cited transaction is returned with both accounts, all in the case
    cited = {r["tx_id"] for r in out["transactions"]}
    assert cited == {1, 2, 4, 5, 6, 7}
    for r in out["transactions"]:
        assert r["from_account"] in case.accounts and r["to_account"] in case.accounts
    prov = out["provenance"]
    assert prov["rate_table"]["illustrative"] and len(prov["input_sha256"]) == 64
    assert prov["checker_sha256"] == ck.file_sha256(fake_checker)
    assert "synthetic" in out["disclaimer"]


def test_input_hash_is_order_free(rates):
    recs = [
        {
            "tx_id": i,
            "timestamp": ts,
            "from_account": f,
            "to_account": t,
            "amount_received": a,
            "receiving_currency": c,
            "payment_format": fmt,
        }
        for i, ts, f, t, a, c, fmt in ROWS
    ]
    txns = [map_record(r, rates) for r in recs]
    cfg = ck.CheckerConfig()
    h1 = ck.input_sha256(ck.build_input(txns, cfg))
    h2 = ck.input_sha256(ck.build_input(list(reversed(txns)), cfg))
    assert h1 == h2
    h3 = ck.input_sha256(ck.build_input(txns, ck.CheckerConfig(window_start_minute=540)))
    assert h3 != h1


def test_window_start_policy_changes_the_answer(case, store, rates, calendar, fake_checker):
    # 9:00 windows: tx 5 (23:59) and 6 (00:01) now share a window -> an LCTR on B -> C
    out = reporting_obligations(
        case, store, rates, calendar, checker=fake_checker, window_start_minute=540
    )
    sets = {tuple(d["transaction_ids"]) for d in out["duties"] if d["duty"] == "LCTR"}
    assert (5, 6) in sets
    assert out["provenance"]["window_start_minute"] == 540


# ---- checker failures ----------------------------------------------------------------------


def test_missing_checker_is_a_clear_error(case, store, rates, calendar, tmp_path):
    with pytest.raises(ck.CheckerNotBuilt, match="lake build"):
        reporting_obligations(case, store, rates, calendar, checker=tmp_path / "nope")


def test_checker_env_var(monkeypatch, tmp_path):
    monkeypatch.setenv(ck.CHECKER_ENV, str(tmp_path / "x"))
    assert ck.default_checker_path() == tmp_path / "x"
    monkeypatch.delenv(ck.CHECKER_ENV)
    assert ck.default_checker_path() == ck.DEFAULT_CHECKER


@pytest.mark.parametrize(
    ("stdout", "code", "match"),
    [
        ('{"error": "bad kind"}', 1, "rejected the input"),
        ("not json", 0, "without JSON"),
        ('{"obligations": []}', 0, "lacks"),
        (
            '{"obligations": [{"id": "x", "duty": "LCTR", "transaction_ids": ["1", "2"], '
            '"total_cents": 9, "window": null}], "needs_human": []}',
            0,
            "re-added",
        ),
        (
            '{"obligations": [{"id": "x", "duty": "LCTR", "transaction_ids": ["999"], '
            '"total_cents": 0}], "needs_human": []}',
            0,
            "not in the input",
        ),
        (
            '{"obligations": [{"id": "x", "duty": "LVCTR", "transaction_ids": ["1", "2"], '
            '"total_cents": 1451230, "window": {"index": 1, "start_minute": 27699840, '
            '"end_minute": 27701280}}], "needs_human": []}',
            0,
            "over kinds",
        ),
    ],
)
def test_bad_checker_output_is_rejected(
    case, store, rates, calendar, tmp_path, stdout, code, match
):
    exe = _canned_checker(tmp_path, stdout, code)
    with pytest.raises(ck.CheckerError, match=match):
        reporting_obligations(case, store, rates, calendar, checker=exe)


def test_certificate_window_and_threshold_checks():
    payload = {
        "config": {"window_start_minute": 0},
        "transactions": [
            {"id": "1", "ts_minute": 1440 * 10 + 5, "amount_cents": 600_000, "kind": "cash"},
            {"id": "2", "ts_minute": 1440 * 11 + 5, "amount_cents": 600_000, "kind": "cash"},
        ],
    }

    def ob(start, ids=("1", "2"), total=1_200_000):
        return {
            "obligations": [
                {
                    "id": "o",
                    "duty": "LCTR",
                    "transaction_ids": list(ids),
                    "total_cents": total,
                    "window": {"start_minute": start, "end_minute": start + 1440},
                }
            ],
            "needs_human": [],
        }

    with pytest.raises(ck.CheckerError, match="outside its window"):
        ck.verify_certificates(payload, ob(1440 * 10))
    with pytest.raises(ck.CheckerError, match="policy minute"):
        ck.verify_certificates(payload, ob(1440 * 10 + 1))
    with pytest.raises(ck.CheckerError, match="below"):
        ck.verify_certificates(payload, ob(1440 * 10, ids=("1",), total=600_000))


# ---- MCP tool ------------------------------------------------------------------------------


def _call(server, args):
    async def go():
        async with Client(server) as c:
            tools = (await c.list_tools()).tools
            res = await c.call_tool(osrv.TOOL_NAME, args)
            return tools, res

    return anyio.run(go)


def test_mcp_tool_contract_and_ledger(case, store, fake_checker, tmp_path):
    from aml_triage.agent.server import EvidenceLedger

    log = tmp_path / "ob.jsonl"
    server = osrv.build_server(case, store, checker=fake_checker, ledger=EvidenceLedger(log))
    tools, res = _call(server, {})
    assert [t.name for t in tools] == [osrv.TOOL_NAME]
    t = tools[0]
    assert t.annotations.read_only_hint and "Example:" in t.description
    props = set((t.input_schema or {}).get("properties", {}))
    assert props == {"response_format"}  # no case, account or id argument
    assert not res.is_error
    sc = res.structured_content
    assert json.loads(res.content[0].text) == sc  # text and structuredContent agree
    assert sc["open_duties"] == 2 and sc["duties_checked"]
    leak = set(FORBIDDEN_COLUMNS) | {"alert_id"}
    blob = json.dumps(sc)
    for k in leak:
        assert f'"{k}"' not in blob, k
    line = json.loads(log.read_text().splitlines()[-1])
    assert line["tool"] == osrv.TOOL_NAME and line["duties_checked"]
    assert line["returned_tx_ids"] == [1, 2, 4, 5, 6, 7]
    assert line["input_sha256"] == sc["provenance"]["input_sha256"]
    assert line["needs_human"] == 1 and line["needs_human_kinds"] == ["window_straddle"]
    assert line["data_warnings"] == 2
    assert set(line["data_warning_kinds"]) == {"eftr_international_unknown", "scope_incomplete"}


def test_mcp_concise_keeps_ids_and_accounts(case, store, fake_checker):
    server = osrv.build_server(case, store, checker=fake_checker)
    _, res = _call(server, {"response_format": "concise"})
    sc = res.structured_content
    assert sc["response_format"] == "concise"
    for d in sc["duties"]:
        assert {"id", "cite", "duty", "transaction_ids", "deadline"} <= set(d)
    for r in sc["transactions"]:
        assert {"tx_id", "from_account", "to_account"} <= set(r)
    assert [n["kind"] for n in sc["needs_human"]] == ["window_straddle"]
    assert {n["kind"] for n in sc["data_warnings"]} == {
        "eftr_international_unknown",
        "scope_incomplete",
    }
    assert sc["needs_human_count"] == 1 and sc["data_warnings_count"] == 2


def test_data_warnings_alone_never_count_as_needs_human(tmp_path, rates, calendar, fake_checker):
    """Decision 1: a case whose only items are missing data (EFTR unknown, scope incomplete)
    has needs_human_count 0, so it does not block low_priority_for_review."""
    rows = [
        (1, "2022-09-01 10:00", A, C, 50000.0, "US Dollar", "Wire"),  # EFTR unknown
        (2, "2022-09-01 11:00", X, B, 20000.0, "US Dollar", "Cash"),  # one side out of case
        (3, "2022-09-01 12:00", A, B, 100.0, "US Dollar", "Cash"),  # small: no duty
    ]
    view = _write_view(tmp_path / "agent_tx.parquet", rows)
    c = Case(
        case_id="case-test-0002",
        alert_id=3,
        alert={"tx_id": 3},
        accounts=frozenset({A, B, C}),
        cutoff=CUTOFF,
        tx_view=str(view),
    )
    st = TxStore(view, CUTOFF, memory_limit="256MB", threads=1)
    try:
        out = reporting_obligations(c, st, rates, calendar, checker=fake_checker)
    finally:
        st.close()
    assert out["status"] == "no_obligation_found" and out["open_duties"] == 0
    assert out["needs_human"] == [] and out["needs_human_count"] == 0
    assert {w["kind"] for w in out["data_warnings"]} == {
        "eftr_international_unknown",
        "scope_incomplete",
    }
    assert out["data_warnings_count"] == 2
    assert {r["tx_id"] for r in out["transactions"]} == {1}  # listed EFT ids are returned


def test_mcp_missing_checker_says_duties_not_checked(case, store, tmp_path):
    from aml_triage.agent.server import EvidenceLedger

    log = tmp_path / "ob.jsonl"
    server = osrv.build_server(
        case, store, checker=tmp_path / "missing", ledger=EvidenceLedger(log)
    )
    _, res = _call(server, {})
    assert res.is_error
    assert res.structured_content["error"] in ERROR_CODES
    msg = res.structured_content["message"]
    assert "NOT checked" in msg and "lake build" in msg
    assert res.content[0].text == msg
    assert json.loads(log.read_text().splitlines()[-1])["duties_checked"] is False


def test_mcp_rejects_extra_arguments(case, store, fake_checker):
    server = osrv.build_server(case, store, checker=fake_checker)
    _, res = _call(server, {"response_format": "verbose"})
    assert res.is_error and res.structured_content["error"] == "invalid_argument"


def test_server_main_parses_case_dir(case, monkeypatch, fake_checker):
    args = osrv.parse_args(["--case-dir", str(case.case_dir), "--checker", str(fake_checker)])
    assert args.case_dir == case.case_dir and args.window_start_minute == 0
    assert os.access(args.checker, os.X_OK)


_LEAN = ck.default_checker_path()


@pytest.mark.skipif(
    not (_LEAN.is_file() and os.access(_LEAN, os.X_OK)),
    reason=f"AmlRules checker not built at {_LEAN}",
)
def test_real_lean_checker_on_the_fixture_case(case, store, rates, calendar, fake_checker):
    """End to end with the compiled checker: same duties and needs_human as the reference."""
    lean = reporting_obligations(case, store, rates, calendar, checker=_LEAN)
    ref = reporting_obligations(case, store, rates, calendar, checker=fake_checker)

    def norm(out):
        duties = {
            (d["duty"], tuple(d["transaction_ids"]), d["total_cents"], d["deadline"])
            for d in out["duties"]
        }
        needs = {(n["kind"], tuple(n["transaction_ids"])) for n in out["needs_human"]}
        return duties, needs

    assert norm(lean) == norm(ref)
    assert lean["provenance"]["amlrules_version"] and lean["provenance"]["theorems"]
    assert lean["provenance"]["input_sha256"] == ref["provenance"]["input_sha256"]


def test_case_too_large_is_refused_not_answered(case, store, rates, calendar, fake_checker):
    from aml_triage.rules.obligations import CaseTooLarge

    with pytest.raises(CaseTooLarge, match="checker limit of 3"):
        reporting_obligations(
            case, store, rates, calendar, checker=fake_checker, max_checker_transactions=3
        )
    server = osrv.build_server(case, store, checker=fake_checker, max_transactions=3)
    _, res = _call(server, {})
    assert res.is_error and res.structured_content["error"] == "too_large"
    assert "NOT checked" in res.structured_content["message"]


# ---- relevance, grouping and bounded presentation (2026-12-29) ------------------------------

D_, E_ = "0033:DDD", "0044:EEE"
REL_ROWS = [
    (1, "2022-09-01 10:00", A, B, 6000.0, "US Dollar", "Cash"),
    (2, "2022-09-01 15:00", A, B, 5000.0, "US Dollar", "Cash"),  # alert party A: LCTR
    (3, "2022-09-02 10:00", D_, E_, 20000.0, "US Dollar", "Cash"),  # case set: LCTR D -> E
    (4, "2022-09-03 09:00", A, E_, 3000.0, "US Dollar", "Cash"),  # with 5: LCTR on E (case)
    (5, "2022-09-03 10:00", D_, E_, 6000.0, "US Dollar", "Cash"),
    (6, "2022-09-03 23:00", A, B, 4000.0, "Canadian Dollar", "Cash"),  # A straddles midnight
    (7, "2022-09-03 23:30", A, C, 4000.0, "Canadian Dollar", "Cash"),
    (8, "2022-09-04 00:30", A, B, 4000.0, "Canadian Dollar", "Cash"),
    (9, "2022-09-04 22:00", D_, E_, 7000.0, "Canadian Dollar", "Cash"),  # case-set straddle
    (10, "2022-09-05 00:30", D_, E_, 4000.0, "Canadian Dollar", "Cash"),
    (11, "2022-09-05 12:00", A, C, 100.0, "US Dollar", "Cheque"),  # the alert (A -> C)
]


@pytest.fixture()
def rel_case(tmp_path):
    view = _write_view(tmp_path / "rel_tx.parquet", REL_ROWS)
    c = Case(
        case_id="case-test-rel",
        alert_id=11,
        alert={"tx_id": 11, "from_account": A, "to_account": C},
        accounts=frozenset({A, B, C, D_, E_}),
        cutoff=CUTOFF,
        tx_view=str(view),
    )
    st = TxStore(view, CUTOFF, memory_limit="256MB", threads=1)
    yield c, st
    st.close()


def test_relevance_splits_alert_party_from_case_set(rel_case, rates, calendar, fake_checker):
    case, st = rel_case
    out = reporting_obligations(case, st, rates, calendar, checker=fake_checker)
    rel = {tuple(d["transaction_ids"]): d["relevance"] for d in out["duties"]}
    assert rel == {
        (1, 2): "alert_party",  # aggregated on conductor A
        (4, 6, 7): "alert_party",  # A's own 24-hour aggregate
        (3,): "case",  # D -> E: another case account's routine report
        (4, 5): "case",  # aggregated on beneficiary E, although A sent one of them
    }
    # the Cedar facts count the alert parties only; the true totals are kept beside them
    assert out["open_duties"] == 2 and out["case_set_open_duties"] == 2
    assert out["total_open_duties"] == 4
    assert out["duty_summary"]["alert_party"]["by_duty"]["LCTR"]["count"] == 2
    case_sum = out["duty_summary"]["case"]
    assert case_sum["count"] == 2 and case_sum["by_duty"]["LCTR"]["count"] == 2
    assert [d["transaction_ids"] for d in case_sum["top"]] == [[3], [4, 5]]  # largest first
    assert out["case_set_duty_ids"] == sorted(
        d["id"] for d in out["duties"] if d["relevance"] == "case"
    )
    # straddles: grouped per party; any transaction with an alert party makes it alert_party
    groups = {(g["relevance"], json.dumps(g["party"], sort_keys=True)) for g in out["needs_human"]}
    assert ("case", json.dumps({"basis": "pair", "beneficiary": E_, "conductor": D_},
                                sort_keys=True)) in groups  # fmt: skip
    assert out["needs_human_count"] == sum(
        g["relevance"] == "alert_party" for g in out["needs_human"]
    )
    assert out["case_set_needs_human"] == 1
    assert out["needs_human_items"] >= len(out["needs_human"])
    a_group = next(g for g in out["needs_human"] if (g["party"] or {}).get("account") == A)
    assert a_group["n_items"] == 2 and a_group["n_transactions"] == 4
    assert a_group["window"] == {"first": "2022-09-03 09:00", "last": "2022-09-04 00:30"}
    assert a_group["total_cad"] == cents_to_cad(395_790 + 1_200_000)
    assert out["needs_human"][0]["relevance"] == "alert_party"  # alert-party groups first
    assert out["alert_parties"] == sorted([A, C]) and out["alert_tx_id"] == 11


def test_unknown_alert_parties_make_everything_alert_party(
    case, store, rates, calendar, fake_checker
):
    """Fail-safe: without the alert's accounts nothing can be ruled out as case-set."""
    out = reporting_obligations(case, store, rates, calendar, checker=fake_checker)
    assert {d["relevance"] for d in out["duties"]} == {"alert_party"}
    assert {n["relevance"] for n in out["needs_human"]} == {"alert_party"}
    assert out["case_set_open_duties"] == 0 and out["case_set_needs_human"] == 0
    assert out["alert_parties"] is None


def test_overlapping_straddle_items_become_one_bounded_group():
    from aml_triage.rules.mapping import RulesTxn
    from aml_triage.rules.obligations import GROUP_EXAMPLE_IDS, group_needs_human

    def t(i, cents, to):
        return RulesTxn(i, 1000 + i, cents, CASH, "received", False, A, None, to, False, False)

    txns = {i: t(i, 100_000 * i, B if i % 2 else C) for i in range(1, 41)}
    # Lean: one straddle item per counted transaction's 24-hour interval, heavily overlapping
    items = [
        {"kind": "window_straddle", "reason": "r", "transaction_ids": list(range(k, k + 20)),
         "rule_refs": [], "source": "amlrules"}
        for k in range(1, 21)
    ]  # fmt: skip
    (g,) = group_needs_human(items, txns, frozenset({X}))
    assert g["party"] == {"basis": "conductor", "account": A} and g["n_items"] == 20
    assert g["n_transactions"] == 39 and g["relevance"] == "case"
    assert g["total_cents"] == sum(100_000 * i for i in range(1, 40))
    assert len(g["transaction_ids"]) == GROUP_EXAMPLE_IDS and g["truncated"]
    assert g["transaction_ids"] == list(range(39, 39 - GROUP_EXAMPLE_IDS, -1))  # largest first
    (g2,) = group_needs_human(items, txns, frozenset({B}))
    assert g2["relevance"] == "alert_party"


def test_concise_lists_alert_duties_and_summarises_the_rest(rel_case, fake_checker, tmp_path):
    from aml_triage.agent.server import EvidenceLedger

    case, st = rel_case
    log = tmp_path / "ob.jsonl"
    server = osrv.build_server(case, st, checker=fake_checker, ledger=EvidenceLedger(log))
    _, res = _call(server, {"response_format": "concise"})
    sc = res.structured_content
    assert {d["relevance"] for d in sc["duties"]} == {"alert_party"} and len(sc["duties"]) == 2
    assert sc["duties_omitted"] == 2 and sc["case_set_duty_ids"] is None
    assert sc["duty_summary"]["case"]["count"] == 2 and sc["duty_summary"]["case"]["top"]
    assert all("reason" not in n for n in sc["needs_human"])
    assert sc["needs_human_reasons"]["window_straddle"]
    cited = {i for x in sc["duties"] + sc["needs_human"] + sc["duty_summary"]["case"]["top"]
             for i in x["transaction_ids"]}  # fmt: skip
    assert {t["tx_id"] for t in sc["transactions"]} <= cited
    assert sc["open_duties"] == 2 and sc["case_set_open_duties"] == 2
    line = json.loads(log.read_text().splitlines()[-1])
    assert line["open_duties"] == 2 and line["case_set_open_duties"] == 2
    assert line["needs_human_items"] == sc["needs_human_items"]
    assert line["returned_tx_ids"] == [t["tx_id"] for t in sc["transactions"]]
    assert line["needs_human_kinds"] == ["window_straddle"]


def test_detailed_and_concise_stay_bounded(rel_case, rates, calendar, fake_checker, monkeypatch):
    from aml_triage.rules import obligations as ob

    monkeypatch.setattr(ob, "DETAILED_MAX_CASE_DUTIES", 1)
    monkeypatch.setattr(ob, "DETAILED_MAX_GROUPS", 1)
    monkeypatch.setattr(ob, "DETAILED_MAX_TX", 2)
    monkeypatch.setattr(osrv, "CONCISE_MAX_TX", 1)
    case, st = rel_case
    out = reporting_obligations(case, st, rates, calendar, checker=fake_checker)
    assert out["duties_listed"] == 3 and out["duties_omitted"] == 1  # 2 alert + 1 case
    assert out["total_open_duties"] == 4 and out["case_set_open_duties"] == 2  # true counts
    assert len(out["needs_human"]) == 1 and out["needs_human_omitted"] >= 1
    assert len(out["transactions"]) == 2 and out["transactions_omitted"] > 0
    assert len(out["case_set_duty_ids"]) == 2  # every case-set id, so a cited one is known
    c = osrv.shape(out, "concise")
    assert len(c["transactions"]) == 1 and c["transactions_omitted"] > 0
