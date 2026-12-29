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


# ---- rule ids, duty counts and case-set duties (real case case-20261229T103951Z-5261cb4d24a0) ---

from aml_triage.assistant import duties as D  # noqa: E402
from aml_triage.assistant.checker import claim_issues  # noqa: E402

ORIG, BEN = "29449287:acct257d04a6f431", "29560175:acct53aa76a052bf"
REAL = {
    t["tx_id"]: t
    for t in (
        {"tx_id": 13969, "timestamp": "2022-09-01 00:01", "from_account": ORIG,
         "to_account": "00752376:acct333e58bb9bdb", "amount_paid": 19009.42,
         "payment_currency": "Euro", "amount_received": 19009.42, "receiving_currency": "Euro",
         "payment_format": "Cash"},
        {"tx_id": 14012, "timestamp": "2022-09-01 00:01", "from_account": ORIG,
         "to_account": "77531081:acct64ecfe99fe2d", "amount_paid": 0.91,
         "payment_currency": "Euro", "amount_received": 0.91, "receiving_currency": "Euro",
         "payment_format": "Cash"},
        {"tx_id": 4549180, "timestamp": "2022-09-09 11:59", "from_account": ORIG,
         "to_account": BEN, "amount_paid": 14163.31, "payment_currency": "Euro",
         "amount_received": 14163.31, "receiving_currency": "Euro", "payment_format": "Cash"},
    )
}  # fmt: skip
ALERT_DUTY = f"LCTR:19245:conductor:{ORIG}"
CASE_DUTY = "LCTR:19237:beneficiary:00752376:acct333e58bb9bdb"


def _real_check(alert_duties=11, case_duties=523, groups=74):
    """A duty check shaped like that case's (new tool format: true counts, capped lists)."""
    duty = {"id": ALERT_DUTY, "cite": f"rule:{ALERT_DUTY}", "duty": "LCTR",
            "relevance": "alert_party", "transaction_ids": [4549180], "n_transactions": 172,
            "total_cad": "65788654.15", "deadline": "2022-09-16"}  # fmt: skip
    top = {"id": CASE_DUTY, "cite": f"rule:{CASE_DUTY}", "duty": "LCTR", "relevance": "case",
           "transaction_ids": [13969, 531259], "n_transactions": 2, "total_cad": "30586.91",
           "deadline": "2022-09-16"}  # fmt: skip
    group = {"kind": "window_straddle", "reason": "r", "relevance": "alert_party",
             "party": {"basis": "conductor", "account": ORIG}, "n_items": 1384,
             "n_transactions": 1680, "transaction_ids": [13969]}  # fmt: skip
    return D.summarise(
        {
            "status": "obligations_found",
            "duties_checked": True,
            "open_duties": alert_duties,
            "needs_human_count": groups,
            "case_set_open_duties": case_duties,
            "case_set_needs_human": 0,
            "needs_human_items": 1688 if groups else 0,
            "duty_summary": {
                "alert_party": {"by_duty": {"LCTR": {"count": alert_duties}}},
                "case": {"by_duty": {"LCTR": {"count": case_duties}}, "top": [top]},
            },
            "duties": [duty] if alert_duties else [],
            "case_set_duty_ids": [CASE_DUTY],
            "needs_human": [group] if groups else [],
            "data_warnings": [],
            "provenance": {"input_sha256": "ab" * 32},
        }
    )


class _Refs:
    def check_citations(self, text):
        return {"unknown": []}


REFS = _Refs()
BASE = "Alert: [tx:4549180] (2022-09-09 11:59) moved EUR 14,163.31 in Cash."


def _real(narrative, duties=None, refs=REFS):
    narrative = f"{BASE} {narrative}"
    ids = sorted({int(i) for i in narrative_citations(narrative)[0]})
    d = {
        "typology": "unsure",
        "narrative": narrative,
        "cited_evidence": [{"tx_id": i, "amount_paid": REAL[i]["amount_paid"]} for i in ids],
    }
    return check_draft(d, set(REAL), REAL.get, duties=duties or _real_check(), references=refs)


def _kinds(res):
    return sorted(i.kind for i in res.issues)


def test_rule_ids_are_not_read_as_accounts_or_amounts():
    """The case's draft sentence: '19237:beneficiary' inside the rule id was flagged as an
    account. Inside rule:/ref:/[tx:] tokens nothing is a stated fact."""
    s = (
        "Reporting: the duty check ran and found 534 LCTR duties, all due 2022-09-16, for "
        f"example rule:{CASE_DUTY} (covers [tx:13969])."
    )
    assert _real(s).ok, _real(s).messages()
    s2 = (
        "The 24-hour rule aggregates cash [tx:13969] within a window "
        "(ref:fintrac-lctr#aggregation-24-hour-rule)."
    )
    assert "narrative_mismatch" not in _kinds(_real(s2))
    # the same sentence shape the writer actually wrote states 50 duties: a count error only
    bad = s.replace("534 LCTR", "50 LCTR")
    assert _kinds(_real(bad)) == ["duty_count_mismatch"]
    assert "[11, 523, 534]" in _real(bad).messages()[0]
    assert "50 LCTR duties" in _real(bad).messages()[0]


def test_real_account_and_amount_checks_still_fire_beside_rule_ids():
    s = (
        f"Per rule:{CASE_DUTY} the originator sent EUR 19,000.00 [tx:13969] to "
        "11111111:acctdeadbeef01."
    )
    res = _real(s)
    got = sorted((i.kind, i.field, i.stated) for i in res.issues)
    assert got == [
        ("narrative_mismatch", "account", "11111111:acctdeadbeef01"),
        ("narrative_mismatch", "amount", "19,000.00"),
    ]
    ok = (
        "Originator scale: on 2022-09-01 the originator sent Cash to many different payees, for "
        "example [tx:13969] (EUR 19,009.42 to 00752376:acct333e58bb9bdb) and [tx:14012] "
        "(EUR 0.91 to 77531081:acct64ecfe99fe2d)."
    )
    assert _real(ok).ok, _real(ok).messages()


def test_duty_claim_without_rule_keeps_its_prose_text():
    res = _real("Whether the alert's cash transactions are reportable is therefore unresolved.")
    assert _kinds(res) == ["duty_claim_without_rule"]
    assert res.messages()[0].startswith("the narrative says 'are reportable' without a rule:<id>")
    assert "duty claim -" not in res.messages()[0]


def test_a_summary_sentence_with_a_rule_id_and_true_counts_passes():
    s = (
        "534 LCTR duties on case accounts; for the alert parties: 11 LCTR duties, for example "
        f"rule:{ALERT_DUTY}, and 523 on other case accounts, routine reporting."
    )
    assert _real(s).ok, _real(s).messages()
    assert _real(D.summary_sentence(_real_check())).ok
    assert "523 LCTR duties" in D.summary_sentence(_real_check())
    # a positive count states an obligation: it needs a rule id
    assert _kinds(_real("534 LCTR duties on case accounts.")) == ["duty_claim_without_rule"]
    assert _real("74 window_straddle groups need a person's decision.").ok
    assert _kinds(_real("Needs human: about 100 window_straddle groups (not tallied).")) == [
        "duty_count_mismatch"
    ]
    # an amount is not a count
    assert _real("The CAD 10,000 duty threshold is per 24 hours.").ok


def test_no_duty_for_the_alert_must_say_so_when_other_accounts_have_duties():
    only_case = _real_check(alert_duties=0, groups=0)
    assert D.blocking(only_case) is None and only_case["case_set_open_duties"] == 523
    assert _kinds(_real("The duty check found no reporting duty.", only_case)) == [
        "no_duty_ignores_case_set"
    ]
    assert _real("There is no reporting duty for the alert parties.", only_case).ok
    # with an alert-party duty, no-duty wording fails as before
    assert _kinds(_real("There is no reporting duty for the alert parties.")) == [
        "unsupported_no_duty_claim"
    ]
    # and only the alert parties' duties count as known-and-required; case-set ids are known
    assert D.alert_duty_ids(_real_check()) == {ALERT_DUTY}
    assert CASE_DUTY in D.duty_ids(_real_check())
    assert not claim_issues(f"See rule:{CASE_DUTY} and rule:{ALERT_DUTY}.", _real_check())


# ---- false positives seen in the 2026-12-29 health check (haiku-base, sample-s30) -----------


def test_a_bank_id_before_a_group_noun_is_not_a_count():
    """Alert 2387747: 'the 91812370 window-straddle items' names the bank of an account in the
    case; it was read as a count of 91,812,370 groups."""
    s = (
        "[tx:13969] went to 00752376:acct333e58bb9bdb. "
        "The 00752376 window-straddle items need a person's decision."
    )
    assert _real(s).ok, _real(s).messages()
    # a number that is not the bank of an account in the narrative is still a count
    assert _kinds(_real("The 00752399 window-straddle items need a decision.")) == [
        "duty_count_mismatch"
    ]


def test_a_count_before_a_currency_and_a_payment_noun_is_not_an_amount():
    """Alert 2830849: 'made 16 SAR ACH transfers ... totalling ...' read 16 as SAR 16."""
    s = "The originator made 2 EUR Cash payments [tx:13969] [tx:14012] totalling EUR 19,010.33."
    assert _real(s).ok, _real(s).messages()
    bad = "The originator sent 500 EUR [tx:13969]."
    assert [(i.kind, i.stated) for i in _real(bad).issues] == [("narrative_mismatch", "500")]


def test_a_duty_total_in_a_sentence_citing_that_rule_is_checked_against_the_duty():
    """Alert 4043823: 'rule:LCTR:... covering [tx:..], CAD 111199.60 per the check' states the
    duty's total, which the cited transactions alone do not sum to."""
    s = f"For the alert parties: rule:{ALERT_DUTY} covers [tx:4549180], CAD 65788654.15 in all."
    assert _real(s).ok, _real(s).messages()
    assert _real(s.replace("65788654.15", "65,788,654.15")).ok
    bad = s.replace("65788654.15", "65700000.00")
    assert [(i.kind, i.stated) for i in _real(bad).issues] == [
        ("narrative_mismatch", "65700000.00")
    ]
    # without the rule id in the sentence the total is not one of the cited records'
    assert "narrative_mismatch" in _kinds(_real("[tx:4549180] is part of CAD 65788654.15."))


def test_amounts_in_a_semicolon_list_may_sum_their_own_clause():
    """Alert 3444541: 'X received 1141.92 EUR [tx:a] [tx:b]; Y received 982.75 EUR [tx:c]
    [tx:d]' - each total is its clause's, not the whole list's."""
    s = (
        "Payees: the originator sent 19,010.33 EUR in two payments [tx:13969] [tx:14012]; "
        "and 14,163.31 EUR to the beneficiary [tx:4549180]."
    )
    assert _real(s).ok, _real(s).messages()
    bad = s.replace("19,010.33", "19,011.33")
    assert _kinds(_real(bad)) == ["narrative_mismatch"]


def test_a_count_of_the_other_accounts_duties_needs_no_rule_id():
    """Sonnet health run: 'There are 523 LCTR duties on other case accounts, which is routine
    reporting.' The count is checked against the duty check; only the alert parties' duties
    must be cited by rule id."""
    assert _real("There are 523 LCTR duties on other case accounts, which is routine.").ok
    # the alert parties' count (or the total) still needs a rule id, and a wrong count fails
    assert _kinds(_real("The alert parties have 11 LCTR duties.")) == ["duty_claim_without_rule"]
    assert _kinds(_real("534 LCTR duties on case accounts.")) == ["duty_claim_without_rule"]
    assert _kinds(_real("There are 520 LCTR duties on other case accounts.")) == [
        "duty_claim_without_rule",
        "duty_count_mismatch",
    ]


def test_a_bank_id_before_a_currency_is_not_an_amount():
    """Sonnet health run: '..., paid 14097756 CAD 3760.71 at 04:18 [tx:..]' read the bank of
    14097756:accteaa4e9fb32bc (named elsewhere in the narrative) as CAD 14,097,756."""
    s = (
        "[tx:13969] went to 00752376:acct333e58bb9bdb. "
        "The originator paid 00752376 EUR 19,009.42 [tx:13969]."
    )
    assert _real(s).ok, _real(s).messages()
    assert "narrative_mismatch" in _kinds(_real("The originator paid 00752399 EUR [tx:13969]."))


def test_a_list_of_ids_in_one_bracket_is_split_into_citations():
    from aml_triage.assistant.checker import split_citation_lists

    assert split_citation_lists("a [tx:1, tx:22] b [tx:3; 4; 5]") == (
        "a [tx:1] [tx:22] b [tx:3] [tx:4] [tx:5]"
    )
    assert split_citation_lists("[TX: 7 ,tx:8]") == "[tx:7] [tx:8]"
    for bad in ("[tx:1]", "[tx:1, see below]", "[tx:abc, 2]", "[tx:1 2]", "[rule:1, 2]"):
        assert split_citation_lists(bad) == bad
    ids, malformed = narrative_citations(split_citation_lists("x [tx:1; tx:2] y [tx:1, see]"))
    assert ids == [1, 2] and malformed == ["[tx:1, see]"]


def test_the_orchestrator_splits_citation_lists_before_the_check():
    from aml_triage.assistant.orchestrator import _split_citation_lists

    d = {"narrative": "sent [tx:1, tx:2].", "typology": "fan-out"}
    assert _split_citation_lists(d) == {"narrative": "sent [tx:1] [tx:2].", "typology": "fan-out"}
    assert d["narrative"] == "sent [tx:1, tx:2]."
    assert _split_citation_lists(None) is None


def test_a_duty_check_or_duty_id_is_not_a_no_duty_claim():
    from aml_triage.assistant.checker import NO_DUTY_RE

    for ok in (
        "The analyst note said no duty check was run.",
        "One item needs human review and has no duty id.",
        "There is no duty-check status for it.",
    ):
        assert NO_DUTY_RE.search(ok) is None, ok
    for claim in ("No duty is listed for either alert party.", "There are no duties."):
        assert NO_DUTY_RE.search(claim), claim
