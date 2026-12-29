"""The workspace Cedar (docs/workspace.md, Integration 2 and 3; applied): the live schema's
``File`` entity and ``policies/workspace.cedar``, decided the way the gateway does it (a Tool
request, then a File request through ``PolicyEngine.evaluate_file``)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from aml_triage.core import policy
from aml_triage.core import workspace as ws

DOC = Path(__file__).resolve().parents[1] / "docs" / "workspace.md"


def _block(info: str) -> str:
    m = re.search(rf"```{info}\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)
    assert m, f"no ```{info} block in docs/workspace.md"
    return m.group(1)


@pytest.fixture(scope="module")
def engine():
    # validates every live policy, workspace.cedar included, against the live schema
    return policy.PolicyEngine()


class P:
    def __init__(self, agent_id, role, case_id="case-1", read_only=False):
        self.agent_id, self.role, self.case_id = agent_id, role, case_id
        self.read_only, self.accounts, self.chain = read_only, None, ["case_lead", agent_id]


def file_decision(engine, principal, action, attrs):
    """The File request the gateway makes (Integration 4a, ``evaluate_file``)."""
    ctx = {"case_accounts": [], "accounts": [], "args_contain_pii": False}
    d = engine.evaluate_file(principal, action, attrs, ctx)
    assert policy.EVALUATION_ERROR not in d.reasons, d.errors
    return d.allow, set(d.reasons)


def test_live_schema_has_the_doc_file_entity():
    schema = (policy.POLICY_DIR / policy.SCHEMA_FILE).read_text(encoding="utf-8")
    entity = re.search(r"entity File \{.*?\};", _block("cedarschema"), re.S).group(0)
    assert entity in schema
    assert "resource: [Tool, File]" in schema
    assert "action read, write_draft appliesTo" in schema
    assert (policy.POLICY_DIR / "workspace.cedar").read_text(encoding="utf-8") == _block("cedar")


def f(rel, area, owner, label="untrusted", case_id="case-1"):
    return {
        "id": f"{case_id}/{rel}",
        "area": area,
        "owner": owner,
        "label": label,
        "case_id": case_id,
    }


ANALYST = P("transaction_analyst", "transaction_analyst")
VERIFIER = P("verifier", "verifier", read_only=True)
LEAD = P("case_lead", "case_lead")
WRITER = P("report_writer", "report_writer", read_only=True)


def test_existing_policies_still_validate_with_the_schema(engine):
    ids = set(engine.policies)
    assert {"ws-scratch-owner", "ws-no-cross-agent-scratch", "ws-results-read"} <= ids
    assert {"case-scope", "draft-only", "read-only-token"} <= ids


def test_tool_level_permits(engine):
    read = policy.ToolSpec("read", ("workspace",)).resource("ws_read")
    write = policy.ToolSpec("write_draft", ("workspace",)).resource("ws_write")
    ctx = {"case_accounts": [], "accounts": [], "args_contain_pii": False}
    assert engine.evaluate(ANALYST, "read", read, ctx).allow
    assert engine.evaluate(ANALYST, "write_draft", write, ctx).allow
    assert engine.evaluate(VERIFIER, "read", read, ctx).allow
    v = engine.evaluate(VERIFIER, "write_draft", write, ctx)
    assert not v.allow and "read-only-token" in v.reasons
    for who in (LEAD, WRITER, P("pattern_specialist", "pattern_specialist")):
        assert not engine.evaluate(who, "read", read, ctx).allow


def test_file_matrix(engine):
    own = f("scratch/transaction_analyst/notes.md", "scratch", "transaction_analyst")
    other = f("scratch/verifier/notes.md", "scratch", "verifier")
    result = f("evidence/results/lt-1.json", "results", "gateway", "trusted")
    handoff = f("handoff/case.json", "handoff", "orchestrator", "trusted")
    cases = [
        (ANALYST, "read", own, True, "ws-scratch-owner"),
        (ANALYST, "write_draft", own, True, "ws-scratch-owner"),
        (ANALYST, "read", other, False, "ws-no-cross-agent-scratch"),
        (ANALYST, "write_draft", other, False, "ws-no-cross-agent-scratch"),
        (ANALYST, "read", result, True, "ws-results-read"),
        (VERIFIER, "read", result, True, "ws-results-read"),
        (LEAD, "read", result, False, None),
        (WRITER, "read", result, False, None),
        (ANALYST, "write_draft", result, False, "ws-write-scratch-only"),
        (ANALYST, "write_draft", handoff, False, "ws-write-scratch-only"),
        (ANALYST, "read", handoff, False, None),
        (VERIFIER, "read", own, False, "ws-no-cross-agent-scratch"),
        (
            VERIFIER,
            "write_draft",
            f("scratch/verifier/n.md", "scratch", "verifier"),
            False,
            "read-only-token",
        ),
        (
            ANALYST,
            "read",
            f(
                "scratch/transaction_analyst/n.md",
                "scratch",
                "transaction_analyst",
                case_id="case-2",
            ),
            False,
            "ws-same-case",
        ),
        (
            ANALYST,
            "read",
            f("evidence/results/x.json", "results", "gateway", "trusted", case_id="case-2"),
            False,
            "ws-same-case",
        ),
    ]
    for who, action, attrs, want, reason in cases:
        allowed, reasons = file_decision(engine, who, action, attrs)
        assert allowed is want, (who.agent_id, action, attrs["id"], reasons)
        if reason:
            assert reason in reasons, (who.agent_id, action, attrs["id"], reasons)


def test_file_resource_feeds_the_matrix(tmp_path, engine):
    """``workspace.file_resource`` (what the gateway would call) gives the attributes above."""
    case_dir = tmp_path / "case-1"
    case_dir.mkdir()
    ws.init_workspace(case_dir, git=False)
    stored = ws.store_result(case_dir, "lt-1", {"transactions": [{"tx_id": 1, "memo": "x"}]})
    a = ws.file_resource(
        case_dir, "case-1", "transaction_analyst", "ws_read", {"handle": stored["handle"]}
    )
    assert a["area"] == "results" and a["label"] == "untrusted" and a["owner"] == "gateway"
    assert file_decision(engine, VERIFIER, "read", a)[0]
    mine = ws.file_resource(
        case_dir, "case-1", "transaction_analyst", "ws_write", {"path": "notes.md"}
    )
    assert mine["id"] == "case-1/scratch/transaction_analyst/notes.md"
    assert file_decision(engine, ANALYST, "write_draft", mine)[0]
    theirs = ws.file_resource(
        case_dir, "case-1", "transaction_analyst", "ws_read", {"path": "scratch/verifier/notes.md"}
    )
    assert theirs["owner"] == "verifier"
    assert not file_decision(engine, ANALYST, "read", theirs)[0]
    with pytest.raises(ws.WorkspaceError):
        ws.file_resource(case_dir, "case-1", "transaction_analyst", "ws_read", {"path": "../x"})
    with pytest.raises(ws.WorkspaceError):
        ws.file_resource(case_dir, "case-1", "transaction_analyst", "ws_read", {})
