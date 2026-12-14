"""scripts/export_case.py: bundles a case folder for the dashboard (docs/dashboard.md).

The case folder is the synthetic fixture written by ui/fixtures/make_fixture_case.py, with a
real hash-chained audit log (aml_triage.core.audit)."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


export_case = _load("export_case", ROOT / "scripts" / "export_case.py")
make_fixture = _load("make_fixture_case", ROOT / "ui" / "fixtures" / "make_fixture_case.py")

TOP_KEYS = {
    "schema",
    "generated_at",
    "fixture",
    "case",
    "graph",
    "trace",
    "report",
    "audit",
    "policies",
}


@pytest.fixture()
def case_dir(tmp_path):
    return make_fixture.write_case(tmp_path)


def _keys(obj, out=None):
    out = set() if out is None else out
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.add(k)
            _keys(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _keys(v, out)
    return out


def _calls(bundle):
    return [e for e in bundle["trace"]["events"] if e["kind"] == "tool_call"]


def test_fixture_case_exports_full_bundle(case_dir):
    b = export_case.build_bundle(case_dir)
    assert set(b) == TOP_KEYS
    assert b["schema"] == "mailo-case-bundle/1"
    assert b["fixture"] is True
    c = b["case"]
    assert c["case_id"] == "case-fixture-001"
    assert c["recommendation"] == "escalate_for_review"
    assert c["typology"]["name"] == "scatter-gather"
    assert c["triage"]["reranker_score"] == pytest.approx(0.968)
    assert c["alert"]["tx_id"] == 5121702
    assert len(c["open_issues"]) == 2

    # graph: every retrieved tx has endpoints; cited and alert flags set
    txs = {t["tx_id"]: t for t in b["graph"]["transactions"]}
    assert len(txs) == 11
    assert all(t["from"] and t["to"] for t in txs.values())
    assert txs[5121702]["is_alert"] and txs[5121702]["cited"]
    assert not txs[5118002]["cited"]
    assert txs[5118002]["first_seen_event"] is not None
    accts = {a["id"]: a for a in b["graph"]["accounts"]}
    assert accts["0099:8104E7A50"]["in_case"] is False
    assert accts["0070:81F4B0D30"]["alert_party"] is True

    # trace: three denials with rule ids and reasons, token chain per hop
    denied = [e for e in _calls(b) if e["decision"] == "deny"]
    assert {d["rule"] for e in denied for d in e["denial"]} == {
        "case-scope",
        "no-pii-to-external",
        "default-deny",
    }
    pii = next(e for e in denied if e["denial"][0]["rule"] == "no-pii-to-external")
    assert pii["agent_id"] == "news_agent"
    assert pii["chain"] == ["case_lead", "news_agent"]
    assert "customer data" in pii["denial"][0]["reason"]
    assert all(e["audit_match"] == "ok" for e in _calls(b))
    delegations = [e for e in b["trace"]["events"] if e["kind"] == "delegation"]
    assert {e["target"] for e in delegations} == {
        "transaction_analyst",
        "news_agent",
        "pattern_specialist",
        "report_writer",
        "verifier",
    }
    analyst = next(a for a in b["trace"]["agents"] if a["agent_id"] == "transaction_analyst")
    assert analyst["token"]["read_only"] is True and analyst["token"]["hop_signed"] is True
    t = [e["t_ms"] for e in b["trace"]["events"]]
    assert t == sorted(t) and t[0] == 0

    # report + verifier
    assert "[tx:5121548]" in b["report"]["narrative_md"]
    assert b["report"]["verifier"] == {
        "checked_by": "verifier",
        "n_pass": 7,
        "n_fail": 1,
        "n_unchecked": 0,
    }
    fail = next(x for x in b["report"]["checks"] if x["status"] == "fail")
    assert fail["tx_id"] == 5121548 and fail["mismatches"][0]["field"] == "amount"

    # audit
    a = b["audit"]
    assert a["verified"] is True and a["n_events"] == 22
    assert a["head_hash"] == a["expected_head"] and len(a["head_hash"]) == 64
    assert (a["n_allow"], a["n_deny"]) == (19, 3)


def test_bundle_has_no_labels_paths_or_free_text_args(case_dir):
    case = json.loads((case_dir / "case.json").read_text())
    case["alert"]["is_laundering"] = 1
    case["alert"]["edge_id"] = 42
    case["label"] = "laundering"
    (case_dir / "case.json").write_text(json.dumps(case))
    led = case_dir / "ledger" / "transaction_analyst.jsonl"
    lines = [json.loads(x) for x in led.read_text().splitlines()]
    for line in lines:
        for r in line.get("records", []):
            r["is_laundering"] = 1
    led.write_text("".join(json.dumps(x) + "\n" for x in lines))

    b = export_case.build_bundle(case_dir)
    assert not (_keys(b) & export_case.FORBIDDEN_KEYS)
    text = json.dumps(b)
    assert "987654" not in text  # alert_id (edge_id-like) dropped
    assert "/abs/x" not in text  # ledger start line (server paths) dropped
    assert "fraud" not in text  # free-text web_search query never copied
    assert "payroll structuring" not in text


def test_check_clean_refuses_forbidden_keys():
    with pytest.raises(ValueError, match="is_laundering"):
        export_case._check_clean({"graph": [{"tx_id": 1, "is_laundering": 0}]})


@pytest.mark.parametrize("raw", ["close", "cleared", "closed", "file_report", None])
def test_recommendation_never_cleared_or_closed(case_dir, raw):
    rep = json.loads((case_dir / "report.json").read_text())
    rep["recommendation"] = raw
    (case_dir / "report.json").write_text(json.dumps(rep))
    b = export_case.build_bundle(case_dir)
    assert b["case"]["recommendation"] == "escalate_for_review"
    assert any(i["raised_by"] == "exporter" for i in b["case"]["open_issues"])


def test_low_priority_alias_is_kept(case_dir):
    rep = json.loads((case_dir / "report.json").read_text())
    rep["recommendation"] = "low_priority"
    (case_dir / "report.json").write_text(json.dumps(rep))
    b = export_case.build_bundle(case_dir)
    assert b["case"]["recommendation"] == "low_priority_for_review"
    assert not any(i["raised_by"] == "exporter" for i in b["case"]["open_issues"])


def test_edited_audit_line_fails_verification(case_dir):
    path = case_dir / "audit.jsonl"
    lines = path.read_text().splitlines()
    rec = json.loads(lines[6])
    rec["decision"] = "allow"  # hide a denial
    lines[6] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n")
    a = export_case.build_bundle(case_dir)["audit"]
    assert a["verified"] is False
    assert a["first_bad_seq"] == 7
    assert "hash" in a["reason"]


def test_truncated_audit_fails_against_stored_head(case_dir):
    path = case_dir / "audit.jsonl"
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:-2]) + "\n")
    a = export_case.build_bundle(case_dir)["audit"]
    assert a["verified"] is False and a["n_events"] == 20
    (case_dir / "audit.head").unlink()
    assert export_case.build_bundle(case_dir)["audit"]["verified"] is True  # no head to check


def test_missing_audit_is_reported_not_verified(case_dir):
    (case_dir / "audit.jsonl").unlink()
    a = export_case.build_bundle(case_dir)["audit"]
    assert a["present"] is False and a["verified"] is False


def test_audit_only_without_spans(case_dir):
    (case_dir / "spans.jsonl").unlink()
    b = export_case.build_bundle(case_dir)
    calls = _calls(b)
    assert len(calls) == 22
    assert all(e["audit_match"] == "audit_only" for e in calls)
    assert sum(e["decision"] == "deny" for e in calls) == 3
    agents = {a["agent_id"]: a for a in b["trace"]["agents"]}
    assert agents["verifier"]["parent"] == "case_lead"
    assert agents["verifier"]["chain"] == ["case_lead", "verifier"]
    # ledger lines still attach (by audit_seq), so the graph is unchanged
    assert len(b["graph"]["transactions"]) == 11


def test_ledger_without_records_hydrates_from_agent_view(case_dir, tmp_path):
    import polars as pl

    rows = list(make_fixture.TXS.values())
    for led in (case_dir / "ledger").glob("*.jsonl"):
        lines = [json.loads(x) for x in led.read_text().splitlines()]
        for line in lines:
            line.pop("records", None)
            line.pop("audit_seq", None)  # also exercise matching by (agent, tool) order
        led.write_text("".join(json.dumps(x) + "\n" for x in lines))

    without = export_case.build_bundle(case_dir)
    missing = [t for t in without["graph"]["transactions"] if t["from"] is None]
    assert missing  # retrieved, but no fields to draw

    pq = tmp_path / "agent_tx.parquet"
    pl.DataFrame(rows).write_parquet(pq)
    b = export_case.build_bundle(case_dir, tx_parquet=pq)
    assert all(t["from"] and t["to"] for t in b["graph"]["transactions"])
    assert (
        next(t for t in b["graph"]["transactions"] if t["tx_id"] == 5119870)["receiving_currency"]
        == "US Dollar"
    )

    bad = tmp_path / "labelled.parquet"
    pl.DataFrame([{**r, "is_laundering": 0} for r in rows]).write_parquet(bad)
    with pytest.raises(ValueError, match="label columns"):
        export_case.build_bundle(case_dir, tx_parquet=bad)


def test_cited_but_not_retrieved_raises_issue(case_dir):
    rep = json.loads((case_dir / "report.json").read_text())
    rep["narrative_md"] = (case_dir / "report.md").read_text() + "\nAlso [tx:999001].\n"
    (case_dir / "report.json").write_text(json.dumps(rep))
    b = export_case.build_bundle(case_dir)
    assert 999001 in b["report"]["citations"]
    assert any("[tx:999001]" in i["text"] for i in b["case"]["open_issues"])
    check = next(c for c in b["report"]["checks"] if c["tx_id"] == 999001)
    assert check["status"] == "unchecked"


def test_cli_writes_bundle_and_index(case_dir, tmp_path, capsys):
    out = tmp_path / "public" / "cases" / "case-fixture-001.json"
    index = tmp_path / "public" / "cases" / "index.json"
    assert export_case.main([str(case_dir), "--out", str(out), "--index", str(index)]) == 0
    assert "audit verified" in capsys.readouterr().out
    b = json.loads(out.read_text())
    assert b["case"]["case_id"] == "case-fixture-001"
    idx = json.loads(index.read_text())
    assert idx["cases"] == [
        {
            "case_id": "case-fixture-001",
            "file": "case-fixture-001.json",
            "fixture": True,
            "recommendation": "escalate_for_review",
            "typology": "scatter-gather",
            "generated_at": b["generated_at"],
        }
    ]
    export_case.main([str(case_dir), "--out", str(out), "--index", str(index)])
    assert len(json.loads(index.read_text())["cases"]) == 1  # replaced, not duplicated


def test_shipped_demo_bundle_is_clean():
    shipped = ROOT / "ui" / "public" / "cases" / "case-fixture-001.json"
    b = json.loads(shipped.read_text())
    assert set(b) == TOP_KEYS and b["schema"] == "mailo-case-bundle/1"
    assert b["fixture"] is True
    assert not (_keys(b) & export_case.FORBIDDEN_KEYS)
    assert b["case"]["recommendation"] in export_case.RECOMMENDATIONS
    assert any(e.get("decision") == "deny" for e in b["trace"]["events"])
    assert b["case"]["open_issues"]
    index = json.loads((ROOT / "ui" / "public" / "cases" / "index.json").read_text())
    assert any(e["file"] == shipped.name for e in index["cases"])
