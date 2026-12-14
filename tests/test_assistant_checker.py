"""Deterministic citation checker (assistant/checker.py): no model involved."""

from __future__ import annotations

import json

from test_assistant_fakes import TXS, good_draft, lookup

from aml_triage.assistant.checker import check_draft, ledger_tx_ids, narrative_citations

LEDGER = {1, 2, 3, 4}


def kinds(res):
    return sorted((i.kind, i.tx_id, i.field) for i in res.issues)


def test_a_faithful_draft_passes():
    res = check_draft(good_draft((1, 2, 3)), LEDGER, lookup)
    assert res.ok and res.narrative_ids == [1, 2, 3] and res.n_fields_checked == 6


def test_cited_id_outside_the_ledger_is_caught():
    d = good_draft((1, 5))  # 5 exists but no tool returned it
    res = check_draft(d, LEDGER, lookup)
    assert kinds(res) == [("not_in_ledger", 5, None)]


def test_invented_id_is_caught_even_if_in_the_ledger():
    d = {
        "typology": "fan-out",
        "narrative": "Money moved [tx:77].",
        "cited_evidence": [{"tx_id": 77}],
    }
    assert kinds(check_draft(d, LEDGER | {77}, lookup)) == [("not_found", 77, None)]


def test_field_mismatch_is_caught_with_numeric_tolerance():
    d = good_draft((1,))
    d["cited_evidence"][0]["amount_paid"] = 9500.004  # within 0.01: fine
    assert check_draft(d, LEDGER, lookup).ok
    d["cited_evidence"][0]["amount_paid"] = 9600.0
    d["cited_evidence"][0]["to_account"] = "999:WRONG"
    res = check_draft(d, LEDGER, lookup)
    assert kinds(res) == [("field_mismatch", 1, "amount_paid"), ("field_mismatch", 1, "to_account")]
    assert "9600.0" in res.messages()[0] and "9500.0" in res.messages()[0]


def test_every_field_is_compared():
    t = TXS[4]
    d = {
        "typology": "fan-in",
        "narrative": "[tx:4]",
        "cited_evidence": [{**t, "payment_format": "Wire"}],
    }
    assert kinds(check_draft(d, LEDGER, lookup)) == [("field_mismatch", 4, "payment_format")]


def test_malformed_and_missing_citations():
    d = {
        "typology": "fan-out",
        "narrative": "See [tx: 1] and [TX:abc] and [tx:2].",
        "cited_evidence": [],
    }
    res = check_draft(d, LEDGER, lookup)
    got = kinds(res)
    assert ("cited_without_fields", 2, None) in got
    assert sum(1 for k in got if k[0] == "malformed_citation") == 2
    assert not check_draft(
        {"typology": "x", "narrative": "", "cited_evidence": []}, LEDGER, lookup
    ).ok


def test_unknown_field_and_bad_typology():
    d = good_draft((1,))
    d["cited_evidence"][0]["is_laundering"] = 1
    d["typology"] = "smurfing"
    got = kinds(check_draft(d, LEDGER, lookup))
    assert ("unknown_field", 1, "is_laundering") in got and ("bad_typology", None, None) in got


def test_narrative_citations_order_and_dedup():
    ids, bad = narrative_citations("[tx:3] then [tx:1] and [tx:3] again")
    assert ids == [3, 1] and bad == []


def test_ledger_ids_from_tool_server_ledgers(tmp_path):
    p = tmp_path / "ledger.jsonl"
    p.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {"seq": 0, "event": "start"},
                {"seq": 1, "tool": "list_transactions", "returned_tx_ids": [1, 2]},
                {"seq": 2, "tool": "get_transaction", "returned_tx_ids": [9]},
            ]
        )
        + "\nnot json\n"
    )
    assert ledger_tx_ids(p, tmp_path / "missing.jsonl", extra=[42]) == {1, 2, 9, 42}
