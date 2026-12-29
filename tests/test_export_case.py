"""scripts/export_case.py: bundles a case folder for the dashboard (docs/dashboard.md).

The case folder is the synthetic fixture written by ui/fixtures/make_fixture_case.py, with a
real hash-chained audit log (aml_triage.core.audit)."""

import importlib.util
import json
import re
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
            "alert_tx": 5121702,
            "generated_at": b["generated_at"],
        }
    ]
    export_case.main([str(case_dir), "--out", str(out), "--index", str(index), "--default"])
    idx = json.loads(index.read_text())["cases"]
    assert len(idx) == 1 and idx[0]["default"] is True  # replaced, not duplicated
    export_case.main([str(case_dir), "--out", str(out), "--index", str(index)])
    assert json.loads(index.read_text())["cases"][0]["default"] is True  # re-export keeps it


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


def test_every_shipped_bundle_is_clean():
    """All bundles in ui/public/cases (the real runs included): no labels, no server paths, no
    token ids or digests, no alert_id (edge_id) in the case id, and one real default case."""
    cases = ROOT / "ui" / "public" / "cases"
    index = json.loads((cases / "index.json").read_text())["cases"]
    defaults = [e for e in index if e.get("default")]
    assert len(defaults) == 1 and defaults[0]["fixture"] is False
    for entry in index:
        text = (cases / entry["file"]).read_text()
        b = json.loads(text)
        assert set(b) == TOP_KEYS and b["fixture"] is entry["fixture"]
        assert b["case"]["case_id"] == entry["case_id"]
        assert not (_keys(b) & export_case.FORBIDDEN_KEYS)
        assert b["case"]["recommendation"] in export_case.RECOMMENDATIONS
        for bad in (
            "/Users/",
            "/home/",
            "/tmp/",
            ".parquet",
            "hmac-sha256",
            "token_id",
            "token.id",
        ):
            assert bad not in text, (entry["file"], bad)
        # the only 64+ hex strings allowed are the audit head hashes
        hexes = set(re.findall(r"[0-9a-f]{40,}", text))
        assert hexes <= {b["audit"]["head_hash"], b["audit"]["expected_head"]}
        if not b["fixture"]:
            assert b["audit"]["verified"] is True
            assert b["case"]["case_id"].startswith(f"case-tx{b['case']['alert']['tx_id']}-")
            assert b["report"]["verifier"]["n_unchecked"] == 0


def _orchestrator_shape(case_dir):
    """Rewrite the fixture in the orchestrator's real key spellings (outputs/cases/*)."""
    case = json.loads((case_dir / "case.json").read_text())
    alert = case["alert"]
    case["alert_id"] = alert.pop("alert_id")
    case["case_id"] = f"case-{case['alert_id']}-20261214T045821Z-3c35"
    alert["amount_paid"] = alert.pop("amount")
    alert["payment_currency"] = alert.pop("currency")
    alert["amount_received"], alert["receiving_currency"] = alert["amount_paid"], "US Dollar"
    triage = case.pop("triage")
    case.pop("fixture")
    case.pop("note")
    case["tx_view"] = "/abs/data/processed/agent_tx.parquet"
    (case_dir / "case.json").write_text(json.dumps(case))

    rep = json.loads((case_dir / "report.json").read_text())
    rep["alert_id"] = case["alert_id"]
    rep["case_id"] = case["case_id"]
    rep["model"] = "haiku"
    rep["totals"] = {"n_agent_runs": 6, "wall_s": 96.0}
    rep["typology"] = "scatter-gather"
    rep["typology_views"] = {"draft": "scatter-gather", "verifier": "scatter-gather"}
    rep["typology_agreed_by_verifier"] = True
    rep["triage"] = {
        "found": True,
        "alert_id": case["alert_id"],
        "detector_score": triage["detector_score"],
        "reranker_score": triage["reranker_score"],
        "reranker_percentile": 99.0,
    }
    cited = rep["citations"]
    rep.pop("verification")
    rep["checks"] = [{"round": 1, "ok": True, "issues": [], "cited_ids": cited}]
    rep["verifications"] = [
        {
            "round": 1,
            "ok": False,
            "issues": ["[tx:5121548] amount differs from the record"],
            "checked_tx_ids": [t for t in cited if t != 5120103],
        }
    ]
    head = (case_dir / "audit.head").read_text().strip()
    (case_dir / "audit.head").unlink()
    rep["audit"] = {"path": "/abs/audit.jsonl", "head": [22, head]}
    (case_dir / "report.json").write_text(json.dumps(rep))
    return case


def test_orchestrator_key_spellings(case_dir):
    _orchestrator_shape(case_dir)
    # the fixture's ids are raw-shaped and its audit log is hash-chained, so it is exported as a
    # pre-aliasing case; test_raw_account_ids_are_refused covers the default
    b = export_case.build_bundle(case_dir, legacy_raw_accounts=True)
    text = json.dumps(b)
    c = b["case"]
    assert c["case_id"] == "case-tx5121702-20261214T045821Z-3c35"  # alert_id (edge_id) swapped
    assert "987654" not in text and "/abs/" not in text
    assert (c["alert"]["amount"], c["alert"]["currency"]) == (9750.0, "US Dollar")
    assert c["triage"]["percentile"] == 99.0
    assert c["typology"]["name"] == "scatter-gather"
    assert c["typology"]["verifier_agrees"] is True
    assert c["typology"]["views"] == {"verifier": "scatter-gather"}
    assert c["run"] == {"model": "haiku", "n_agent_runs": 6, "wall_s": 96.0, "revised": None}
    checks = {x["tx_id"]: x["status"] for x in b["report"]["checks"]}
    assert checks[5121548] == "fail"  # an issue names it
    assert checks[5120103] == "unchecked"  # the verifier round did not cover it
    assert checks[5121702] == "pass"
    assert b["report"]["verifier"]["checked_by"] == ["deterministic_checker", "verifier"]
    a = b["audit"]
    assert a["verified"] is True and a["expected_head"] == a["head_hash"]  # head from report.json

    path = case_dir / "audit.jsonl"
    path.write_text("\n".join(path.read_text().splitlines()[:-1]) + "\n")
    assert (
        export_case.build_bundle(case_dir, legacy_raw_accounts=True)["audit"]["verified"] is False
    )  # truncation caught


def test_raw_account_ids_are_refused(case_dir):
    """A real (non-fixture) case with raw HI-Small ids predates aliasing: refused by default."""
    _orchestrator_shape(case_dir)
    with pytest.raises(ValueError, match="raw account id"):
        export_case.build_bundle(case_dir)


def test_aliased_accounts_pass_the_alias_check():
    a, b = "40912377:acct3f9a2b4c5d6e", "73406628:acct0b7d19e4c2aa"
    ok = {
        "case": {"alert": {"from": a, "to": b}, "accounts": [a, b]},
        "graph": {"accounts": [{"id": a}, {"id": b}], "transactions": [{"from": a, "to": b}]},
    }
    export_case._check_aliased(ok)
    with pytest.raises(ValueError, match="raw account id"):
        export_case._check_aliased({**ok, "report": {"narrative_md": "paid 0211050:8088DAF40"}})
    with pytest.raises(ValueError, match="not an account alias"):
        export_case._check_aliased({"graph": {"accounts": [{"id": "1:x"}]}})


def test_alert_id_anywhere_is_refused():
    export_case._check_no_alert_id({"report": {"narrative_md": "see [tx:4242]"}}, 4242)
    with pytest.raises(ValueError, match="alert_id 4242"):
        export_case._check_no_alert_id({"case": {"case_id": "case-4242-x"}}, 4242)
    assert export_case.public_case_id("case-4242-2026T-ab", 4242, 77) == "case-tx77-2026T-ab"
    assert export_case.public_case_id("case-fixture-001", 4242, 77) == "case-fixture-001"


def test_real_span_spellings(case_dir):
    """Self-hop chains, `token.hop_signed` as a JSON string, parent only in the chain."""
    path = case_dir / "spans.jsonl"
    spans = [json.loads(x) for x in path.read_text().splitlines()]
    for s in spans:
        a = s["attributes"]
        if a.get("aml.kind") != "agent_run":
            continue
        a["token.hop_signed"] = "[true]"
        a.pop("agent.parent", None)
        if a["agent.id"] == "case_lead":
            a["agent.chain"] = '["case_lead", "case_lead"]'
        a["ok"] = a["agent.id"] != "news_agent"
    path.write_text("".join(json.dumps(s) + "\n" for s in spans))
    b = export_case.build_bundle(case_dir)
    agents = {a["agent_id"]: a for a in b["trace"]["agents"]}
    assert agents["case_lead"]["chain"] == ["case_lead"]
    assert agents["case_lead"]["parent"] is None
    assert agents["verifier"]["parent"] == "case_lead"
    assert all(a["token"]["hop_signed"] is True for a in agents.values())
    assert agents["news_agent"]["status"] == "ERROR" and agents["verifier"]["status"] == "OK"
    lead_calls = [e for e in _calls(b) if e["agent_id"] == "case_lead"]
    assert lead_calls and all(e["chain"] == ["case_lead"] for e in lead_calls)


def test_audit_only_ledger_matched_by_server_seq(case_dir):
    """No spans and no audit_seq: line seq k is the k-th call; a gap is a call that failed."""
    (case_dir / "spans.jsonl").unlink()
    led = case_dir / "ledger" / "transaction_analyst.jsonl"
    lines = [json.loads(x) for x in led.read_text().splitlines()]
    for line in lines:
        line.pop("audit_seq", None)
    dropped = next(x for x in lines if x.get("tool") == "account_summary")
    lines.remove(dropped)  # the server logs nothing for a failed call
    led.write_text("".join(json.dumps(x) + "\n" for x in lines))
    b = export_case.build_bundle(case_dir)
    calls = [e for e in _calls(b) if e["agent_id"] == "transaction_analyst"]
    allowed = sorted((e for e in calls if e["decision"] == "allow"), key=lambda e: e["audit_seq"])
    failed = allowed[dropped["seq"] - 1]
    assert failed["tool"] == "account_summary" and failed["is_error"] is True
    assert failed["args"] == {}
    assert len(b["graph"]["transactions"]) == 11  # every other line still attaches


def test_verifier_run_ledger_and_counterparty_links(case_dir):
    (case_dir / "runs").mkdir()
    (case_dir / "ledger" / "verifier.jsonl").rename(case_dir / "runs" / "verifier_ledger_1.jsonl")
    b = export_case.build_bundle(case_dir)
    txs = {t["tx_id"]: t for t in b["graph"]["transactions"]}
    assert "verifier" in txs[5121540]["retrieved_by"]
    links = b["graph"]["links"]
    assert links and all(lk["kind"] == "counterparty" for lk in links)
    assert {lk["from"] for lk in links} == {"0070:81F4B0D30"}
    assert "0099:8104E7A50" in {lk["to"] for lk in links}
    accts = {a["id"] for a in b["graph"]["accounts"]}
    assert all(lk["to"] in accts for lk in links)
