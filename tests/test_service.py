"""Workspace backend (docs/workspace-app.md): queue, runs, SSE ordering, one-at-a-time, hygiene."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import polars as pl
import pytest
from starlette.testclient import TestClient

from aml_triage.service import events as ev
from aml_triage.service.alert_queue import AlertQueue
from aml_triage.service.app import create_app
from aml_triage.service.runners import ReplayRunner, _AuditTail
from aml_triage.service.runs import RunManager, RunOutcome

REPO = Path(__file__).resolve().parents[1]
CASES = REPO / "ui" / "public" / "cases"
# internal alert ids (edge_ids) chosen so a leak is easy to grep for
EDGE = {4890467: 9876501, 4548718: 9876502, 5550001: 9876503, 5550002: 9876504}


def make_queue() -> AlertQueue:
    rows = [
        {
            "alert_tx": 4890467,
            "reranker_score": 0.99,
            "detector_score": 0.9,
            "percentile": 99.9,
            "calibrated_probability": 0.71,
            "reasons": ["u_out_cp_6h = 7", "same_bank = 0"],
        },
        {"alert_tx": 4548718, "reranker_score": 0.95, "detector_score": 0.8, "percentile": 98.0},
        {"alert_tx": 5550001, "reranker_score": 0.97, "detector_score": 0.7, "percentile": 99.0},
        {"alert_tx": 5550002, "reranker_score": 0.50, "detector_score": 0.6, "percentile": 50.0},
    ]
    return AlertQueue.from_rows(rows, edge_of=EDGE)


def parse_sse(text: str) -> list[dict]:
    out = []
    for block in text.split("\n\n"):
        data = [ln[5:].strip() for ln in block.splitlines() if ln.startswith("data:")]
        if data:
            out.append(json.loads("\n".join(data)))
    return out


def stream(client: TestClient, key: str, after: int | None = None) -> list[dict]:
    url = f"/api/runs/{key}/events" + (f"?after={after}" if after is not None else "")
    with client.stream("GET", url) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        return parse_sse("".join(r.iter_text()))


@pytest.fixture
def replay_client(tmp_path):
    mgr = RunManager(ReplayRunner(CASES, speed=0), make_queue(), tmp_path / "store")
    with TestClient(create_app(mgr, recorded=CASES)) as c:
        yield c, mgr


# ---- queue --------------------------------------------------------------------------------------


def test_queue_is_ranked_and_opaque(replay_client):
    c, _ = replay_client
    r = c.get("/api/queue")
    assert r.status_code == 200
    body = r.json()
    txs = [i["alert_tx"] for i in body["items"]]
    assert txs == [4890467, 5550001, 4548718, 5550002]  # reranker score, best first
    assert [i["rank"] for i in body["items"]] == [1, 2, 3, 4]
    assert body["columns"] == {"calibrated_probability": True, "reasons": True}
    assert body["items"][0]["reasons"][0]["text"] == "u_out_cp_6h = 7"
    assert body["items"][0]["recorded"] is True and body["items"][1]["recorded"] is False
    assert all(i["status"] == "new" for i in body["items"])
    assert ev.find_forbidden(body) == []
    for e in EDGE.values():
        assert str(e) not in r.text
    page = c.get("/api/queue?limit=2&offset=1").json()
    assert [i["alert_tx"] for i in page["items"]] == [5550001, 4548718]


def test_queue_load_from_parquet(tmp_path):
    pl.DataFrame(
        {
            "alert_id": [11, 12, 13],
            "detector_score": [0.1, 0.9, 0.5],
            "reranker_score": [0.2, 0.95, 0.6],
            "reranker_percentile": [10.0, 99.0, 60.0],
        }
    ).write_parquet(tmp_path / "s.pq")
    pl.DataFrame({"tx_id": [101, 102, 103, 104], "edge_id": [11, 12, 13, 14]}).write_parquet(
        tmp_path / "m.pq"
    )
    pl.DataFrame(
        {
            "tx_id": [101, 102, 103],
            "timestamp": ["2022-09-01 00:00"] * 3,
            "from_bank": ["001"] * 3,
            "from_account": ["A1", "A2", "A3"],
            "to_bank": ["002"] * 3,
            "to_account": ["B1", "B2", "B3"],
            "amount_paid": [1.0, 2.0, 3.0],
            "payment_currency": ["US Dollar"] * 3,
            "payment_format": ["ACH"] * 3,
        }
    ).write_parquet(tmp_path / "t.pq")
    pl.DataFrame(
        {
            "alert_id": [12, 13],
            "calibrated_probability": [0.4, 0.1],
            "reasons": [
                json.dumps(
                    [
                        {"feature": "self_loop", "value": 1, "contribution": 0.3},
                        {"feature": "from_id", "value": 5},
                    ]
                ),
                None,
            ],
        }
    ).write_parquet(tmp_path / "x.pq")
    q = AlertQueue.load(
        tmp_path / "s.pq", tx_map=tmp_path / "m.pq", tx=tmp_path / "t.pq", explain=tmp_path / "x.pq"
    )
    assert [i["alert_tx"] for i in q.items] == [102, 103, 101]
    top = q.items[0]
    assert top["from_account"] == "001:A2" and top["calibrated_probability"] == 0.4
    assert [r["feature"] for r in top["reasons"]] == ["self_loop"]  # a raw id feature is dropped
    assert q.internal_alert_id(102) == 12
    assert "alert_id" not in json.dumps(q.items) and "edge_id" not in json.dumps(q.items)
    assert q.has_calibrated and q.has_reasons
    # a scores file with labels is refused
    pl.DataFrame({"alert_id": [11], "reranker_score": [0.2], "is_laundering": [1]}).write_parquet(
        tmp_path / "bad.pq"
    )
    with pytest.raises(ValueError, match="label"):
        AlertQueue.load(tmp_path / "bad.pq", tx_map=tmp_path / "m.pq", tx=None, explain=None)


# ---- start + SSE --------------------------------------------------------------------------------


def test_start_validation(replay_client):
    c, _ = replay_client
    assert c.post("/api/investigations", json={"alert_tx": 1}).status_code == 404
    assert c.post("/api/investigations", json={}).status_code == 400
    assert c.post("/api/investigations", content=b"nope").status_code == 400
    assert c.post("/api/investigations", json={"alert_tx": True}).status_code == 400
    assert c.get("/api/runs/run-nope").status_code == 404
    assert c.get("/api/cases/nope").status_code == 404
    assert c.post("/api/runs/x/review", json={}).status_code == 409  # review is off


def test_run_streams_ordered_events_and_case_file(replay_client):
    c, mgr = replay_client
    r = c.post("/api/investigations", json={"alert_tx": 4890467})
    assert r.status_code == 202
    run = r.json()
    assert run["status"] in ("queued", "running")
    events = stream(c, run["run_id"])
    seqs = [e["seq"] for e in events]
    assert seqs == list(range(len(events)))
    types = [e["type"] for e in events]
    assert types[0] == "run_queued" and types[1] == "run_started"
    assert types[-1] == "run_finished" and types.count("run_finished") == 1
    assert "run_error" not in types
    started = events[1]
    assert started["review"] == "none" and started["runner"] == "replay"
    assert started["replay_of"] == "case-20261229T103506Z-e8cd16d9f983"
    assert all(e["schema"] == ev.SCHEMA and e["run_id"] == run["run_id"] for e in events)
    # agent_started before that agent's tool calls; steps open before they close
    seen_agents, open_steps = set(), []
    for e in events:
        if e["type"] == "agent_started":
            seen_agents.add(e["agent_id"])
        elif e["type"] == "tool_call":
            assert e["agent_id"] in seen_agents
            assert e["decision"] in ("allow", "deny")
            assert (e["rule"] is None) == (e["decision"] == "allow")
        elif e["type"] == "step_started":
            open_steps.append(e["step"])
        elif e["type"] == "step_finished":
            assert open_steps and open_steps[-1] == e["step"]
            open_steps.pop()
    assert open_steps == []
    steps = [e["step"] for e in events if e["type"] == "step_started"]
    assert steps[:3] == ["open_case", "triage", "investigate"] and steps[-1] == "finalize"
    assert "human_review" not in steps
    opened = next(e for e in events if e["type"] == "case_opened")
    assert all(e["case_id"] == opened["case_id"] for e in events[events.index(opened) :])
    assert any(e["type"] == "tool_call" and e.get("records") for e in events)
    fin = events[-1]
    assert fin["recommendation"] in ev.RECOMMENDATIONS
    assert fin["case_file"] == f"/api/cases/{opened['case_id']}"
    bundle = c.get(fin["case_file"]).json()
    assert bundle["schema"] == "mailo-case-bundle/1"
    assert bundle["case"]["case_id"] == opened["case_id"]
    # late subscriber with Last-Event-ID / after= gets only the rest
    tail = stream(c, run["run_id"], after=len(events) - 3)
    assert [e["seq"] for e in tail] == seqs[-2:]
    # the case id resolves the stream too, and the run + case are listed
    assert [e["seq"] for e in stream(c, opened["case_id"])] == seqs
    st = c.get("/api/runs/" + run["run_id"]).json()
    assert st["status"] == "case_file_ready" and st["case_id"] == opened["case_id"]
    listed = c.get("/api/cases").json()["cases"]
    assert listed[0]["case_id"] == opened["case_id"] and listed[0]["source"] == "workspace"
    assert {x["source"] for x in listed} >= {"workspace", "recorded"}
    q = c.get("/api/queue").json()["items"]
    assert q[0]["status"] == "case_file_ready" and q[0]["case_id"] == opened["case_id"]
    # persisted
    assert (mgr.store / "cases" / f"{opened['case_id']}.json").exists()
    lines = (mgr.store / "runs" / run["run_id"] / "events.jsonl").read_text().splitlines()
    assert len(lines) == len(events)


def test_unrecorded_alert_says_it_is_a_replay(replay_client):
    c, _ = replay_client
    run = c.post("/api/investigations", json={"alert_tx": 5550002}).json()
    events = stream(c, run["run_id"])
    assert events[1]["replay_of"] == "case-20261229T103506Z-e8cd16d9f983"  # the default
    assert events[-1]["type"] == "run_finished"


def test_recorded_cases_are_served(replay_client):
    c, _ = replay_client
    b = c.get("/api/cases/case-20261229T104410Z-e42dcf51e68e").json()
    assert b["case"]["alert"]["tx_id"] == 4548718
    assert c.get("/api/cases/..%2Fpackage.json").status_code == 404


# ---- one at a time ------------------------------------------------------------------------------


class SlowRunner:
    name = "slow"
    review = "none"

    def __init__(self):
        self.active = 0
        self.max_active = 0
        self.order: list[int] = []

    async def __call__(self, alert_id, on_event, ctx):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.order.append(ctx.alert_tx)
        try:
            cid = f"case-slow-{ctx.alert_tx}"
            on_event({"type": "case_opened", "case_id": cid})
            for step in ("open_case", "triage"):
                on_event({"type": "step_started", "step": step})
                await asyncio.sleep(0.03)
                on_event({"type": "step_finished", "step": step, "status": "ok"})
            return RunOutcome(case_id=cid, bundle=_tiny_bundle(cid))
        finally:
            self.active -= 1


def _tiny_bundle(cid: str, rec: str = "escalate_for_review") -> dict:
    return {
        "schema": "mailo-case-bundle/1",
        "case": {"case_id": cid, "recommendation": rec},
        "graph": {},
        "trace": {},
        "report": {},
        "audit": {},
        "policies": {},
    }


def test_one_investigation_at_a_time(tmp_path):
    runner = SlowRunner()
    mgr = RunManager(runner, make_queue(), tmp_path / "store")
    with TestClient(create_app(mgr, recorded=None)) as c:
        ids = []
        for tx in (4890467, 4548718, 5550001):
            r = c.post("/api/investigations", json={"alert_tx": tx})
            assert r.status_code == 202
            ids.append(r.json()["run_id"])
        # a second start for a queued/running alert returns the same run
        again = c.post("/api/investigations", json={"alert_tx": 5550001})
        assert again.status_code == 200 and again.json()["run_id"] == ids[2]
        last = stream(c, ids[2])
        assert last[0]["type"] == "run_queued" and last[0]["position"] == 2
        assert last[-1]["type"] == "run_finished"
        runs = [c.get(f"/api/runs/{i}").json() for i in ids]
        assert all(r["status"] == "case_file_ready" for r in runs)
        for a, b in zip(runs, runs[1:], strict=False):
            assert a["finished_at"] <= b["started_at"]
        health = c.get("/api/health").json()
        assert health["busy"] is False and health["runner"] == "slow"
    assert runner.max_active == 1
    assert runner.order == [4890467, 4548718, 5550001]


# ---- hygiene ------------------------------------------------------------------------------------


class LeakyRunner:
    """Sends everything a careless runner might: labels, edge ids, odd recommendations."""

    name = "leaky"
    review = "none"

    async def __call__(self, alert_id, on_event, ctx):
        on_event({"type": "run_finished", "status": "case_file_ready"})  # not the runner's
        on_event({"type": "bogus"})
        on_event({"type": "tool_call", "agent_id": "x"})  # missing decision
        on_event(
            {
                "type": "case_opened",
                "case_id": f"case-{alert_id}-x",
                "edge_id": alert_id,
                "is_laundering": 1,
                "case": {
                    "alert": {"tx_id": 1, "edge_id": alert_id, "label": 1},
                    "triage": {"percentile": 99, "ground_truth": "x"},
                    "secret": "s",
                },
            }
        )
        on_event(
            {
                "type": "agent_started",
                "agent_id": "case_lead",
                "token": {"tools": ["a"], "token_id": "deadbeef" * 8},
            }
        )
        on_event(
            {
                "type": "tool_call",
                "agent_id": "case_lead",
                "tool": "web_search",
                "decision": "deny",
                "policy_reasons": ["no-pii-to-external"],
                "args": {"query": "acct 123", "account": "001:A", "alert_id": alert_id},
                "records": [{"tx_id": 5, "is_laundering": 1, "from_id": 3}],
            }
        )
        on_event(
            {
                "type": "report_updated",
                "recommendation": "cleared",
                "narrative_md": f"alert {alert_id} looks fine",
                "open_issues": ["plain string issue"],
                "true_typology": "FAN-OUT",
            }
        )
        on_event({"type": "run_error", "message": "boom"})  # also the service's
        return RunOutcome(case_id="case-leaky", bundle=_tiny_bundle("case-leaky", "close"))


def test_runner_events_are_cleaned(tmp_path):
    mgr = RunManager(LeakyRunner(), make_queue(), tmp_path / "store")
    with TestClient(create_app(mgr, recorded=None)) as c:
        run = c.post("/api/investigations", json={"alert_tx": 5550001}).json()
        events = stream(c, run["run_id"])
        raw = json.dumps(events)
        assert ev.find_forbidden(events) == []
        assert str(EDGE[5550001]) not in raw
        assert "cleared" not in raw.lower() and "closed" not in raw.lower()
        assert "token_id" not in raw and "query" not in raw and "secret" not in raw
        types = [e["type"] for e in events]
        assert types == [
            "run_queued",
            "run_started",
            "case_opened",
            "agent_started",
            "tool_call",
            "report_updated",
            "run_finished",
        ]
        opened = events[2]
        assert opened["case_id"] == "case-[id]-x"
        tc = events[4]
        assert tc["rule"] == "no-pii-to-external" and tc["args"] == {"account": "001:A"}
        assert tc["records"] == [{"tx_id": 5}]
        rep = events[5]
        assert rep["recommendation"] == "escalate_for_review"
        assert rep["narrative_md"] == "alert [id] looks fine"
        assert rep["open_issues"] == [{"text": "plain string issue"}]
        assert events[-1]["recommendation"] == "escalate_for_review"  # "close" coerced
        assert c.get("/api/runs/" + run["run_id"]).json()["n_dropped_events"] == 4
        assert c.get("/api/cases/case-leaky").json()["case"]["recommendation"] == (
            "escalate_for_review"
        )


class BundleLeakRunner:
    name = "bundle-leak"
    review = "none"

    async def __call__(self, alert_id, on_event, ctx):
        b = _tiny_bundle("case-bl")
        b["graph"] = {"transactions": [{"tx_id": 1, "edge_id": alert_id}]}
        return RunOutcome(case_id="case-bl", bundle=b)


class FailingRunner:
    name = "failing"
    review = "none"

    async def __call__(self, alert_id, on_event, ctx):
        on_event({"type": "step_started", "step": "investigate"})
        raise RuntimeError(f"tool server died at /Users/someone/secret/path for {alert_id}")


@pytest.mark.parametrize("runner", [BundleLeakRunner(), FailingRunner()])
def test_bad_runs_end_in_run_error(tmp_path, runner):
    mgr = RunManager(runner, make_queue(), tmp_path / "store")
    with TestClient(create_app(mgr, recorded=None)) as c:
        run = c.post("/api/investigations", json={"alert_tx": 4890467}).json()
        events = stream(c, run["run_id"])
        assert events[-1]["type"] == "run_error"
        assert str(EDGE[4890467]) not in json.dumps(events)
        assert "/Users/" not in events[-1]["message"]
        assert c.get("/api/runs/" + run["run_id"]).json()["status"] == "error"
        assert not (mgr.store / "cases" / "case-bl.json").exists()
        if isinstance(runner, FailingRunner):
            assert events[-1]["step"] == "investigate"


def test_ui_never_says_cleared_or_closed():
    pat = re.compile(r"\b(cleared|closed)\b", re.IGNORECASE)
    hits = []
    for f in (REPO / "ui" / "src").rglob("*.ts*"):
        for i, line in enumerate(f.read_text().splitlines(), 1):
            if pat.search(line) and "never" not in line.lower():
                hits.append(f"{f.name}:{i}: {line.strip()}")
    assert hits == []


# ---- review (only when the runner has it on) ----------------------------------------------------


def _drive_review(tmp_path, decision: dict | None, timeout: float | None = None):
    async def main():
        runner = ReplayRunner(CASES, speed=0, review="optional")
        mgr = RunManager(runner, make_queue(), tmp_path / "store", review_timeout_s=timeout)
        await mgr.start()
        try:
            run, _ = mgr.submit(4548718)
            for _ in range(2000):
                if run.status == "awaiting_review" or run.done:
                    break
                await asyncio.sleep(0.005)
            if decision is not None:
                assert run.status == "awaiting_review"
                assert run.review_request["options"] == [
                    "accept",
                    "escalate",
                    "low_priority",
                    "skip",
                ]
                with pytest.raises(ValueError):
                    await mgr.submit_review(run.run_id, {"decision": "close", "approver": "a"})
                with pytest.raises(ValueError):
                    await mgr.submit_review(run.run_id, {"decision": "accept", "approver": "a b"})
                await mgr.submit_review(run.run_id, decision)
            for _ in range(2000):
                if run.done:
                    break
                await asyncio.sleep(0.005)
            return run
        finally:
            await mgr.stop()

    return asyncio.run(main())


def test_review_flow_when_on(tmp_path):
    run = _drive_review(tmp_path, {"decision": "accept", "approver": "analyst-1", "note": "ok"})
    types = [e["type"] for e in run.events]
    assert types[-1] == "run_finished"
    i = types.index("review_requested")
    assert types[i + 1] == "review_recorded"
    assert run.events[1]["review"] == "optional"
    rec = run.events[i + 1]
    assert rec["decision"] == "accept" and rec["approver"] == "analyst-1"
    assert "human_review" in [e.get("step") for e in run.events if e["type"] == "step_started"]


def test_review_timeout_escalates(tmp_path):
    run = _drive_review(tmp_path, None, timeout=0.05)
    rec = next(e for e in run.events if e["type"] == "review_recorded")
    assert rec["decision"] == "escalate" and rec["approver"] == "system:review-timeout"
    assert run.events[-1]["type"] == "run_finished"


# ---- restart + adapters -------------------------------------------------------------------------


def test_restart_reloads_history_and_fails_cut_runs(tmp_path):
    store = tmp_path / "store"
    mgr = RunManager(SlowRunner(), make_queue(), store)
    with TestClient(create_app(mgr, recorded=None)) as c:
        done = c.post("/api/investigations", json={"alert_tx": 4890467}).json()["run_id"]
        stream(c, done)
    # fake a run that was mid-flight when the process died
    cut = store / "runs" / "run-20261228T000000Z-deadbeef"
    cut.mkdir(parents=True)
    (cut / "run.json").write_text(
        json.dumps({"run_id": cut.name, "alert_tx": 4548718, "status": "running"})
    )
    (cut / "events.jsonl").write_text("")
    mgr2 = RunManager(SlowRunner(), make_queue(), store)
    with TestClient(create_app(mgr2, recorded=None)) as c:
        runs = {r["run_id"]: r for r in c.get("/api/runs").json()["runs"]}
        assert runs[done]["status"] == "case_file_ready"
        assert runs[cut.name]["status"] == "error"
        assert stream(c, cut.name)[-1]["type"] == "run_error"
        assert c.get("/api/cases/case-slow-4890467").status_code == 200


def test_from_audit_record():
    step = ev.from_audit_record(
        {
            "type": "graph_step",
            "node": "triage",
            "visit": 1,
            "attempt": 2,
            "epoch": 0,
            "checkpoint_id": "c",
        }
    )
    assert step == [
        {"type": "step_started", "step": "triage", "visit": 1, "attempt": 2, "epoch": 0}
    ]
    dele = ev.from_audit_record(
        {
            "type": "delegation",
            "from": "case_lead",
            "to": "transaction_analyst",
            "chain": ["case_lead", "transaction_analyst"],
            "tools": ["a"],
            "read_only": False,
            "token_id": "t" * 64,
        }
    )
    assert dele[0]["agent_id"] == "transaction_analyst" and dele[0]["parent"] == "case_lead"
    assert "token_id" not in json.dumps(dele)
    tc = ev.from_audit_record(
        {
            "type": "tool_call",
            "agent_id": "case_lead",
            "chain": ["case_lead", "case_lead"],
            "tool": "get_transaction",
            "decision": "deny",
            "policy_reasons": ["default-deny"],
            "args_digest": "hmac",
            "seq": 9,
        },
        {"default-deny": "nothing permits it"},
    )
    clean = ev.clean_payload(tc[0])
    assert clean["chain"] == ["case_lead"] and clean["rule"] == "default-deny"
    assert clean["denial"] == [{"rule": "default-deny", "reason": "nothing permits it"}]
    assert clean["audit_seq"] == 9 and "args_digest" not in clean
    assert ev.from_audit_record({"type": "review_decision"}) == []


def test_audit_tail_turns_records_into_events(tmp_path):
    root = tmp_path / "cases"
    root.mkdir()
    got: list[dict] = []
    tail = _AuditTail(root, set(), got.append, {})
    tail.poll()
    assert got == []
    d = root / "case-20261228T000000Z-abc"
    d.mkdir()
    (d / "case.json").write_text(
        json.dumps(
            {
                "case_id": d.name,
                "alert_id": 77,
                "alert": {"tx_id": 5, "amount_paid": 9.5},
                "accounts": ["001:A"],
            }
        )
    )
    with (d / "audit.jsonl").open("w") as f:
        f.write(json.dumps({"type": "graph_step", "node": "open_case", "visit": 1}) + "\n")
        f.write(json.dumps({"type": "graph_step", "node": "triage", "visit": 1}) + "\n")
        f.write('{"type": "tool_call", "agent_id": "case_lead", ')  # half-written line waits
    tail.poll()
    assert [e["type"] for e in got] == [
        "case_opened",
        "step_started",
        "step_finished",
        "step_started",
    ]
    assert got[0]["case"]["alert"]["amount"] == 9.5
    with (d / "audit.jsonl").open("a") as f:
        f.write('"tool": "triage_score", "decision": "allow"}\n')
    tail.poll()
    tail.close()
    assert [e["type"] for e in got[4:]] == ["tool_call", "step_finished"]
    assert all(ev.clean_payload(e) for e in got)


@pytest.mark.skipif(
    not (REPO / "outputs" / "triage_scores.parquet").exists()
    or not (REPO / "data" / "processed" / "agent_tx_map.parquet").exists(),
    reason="real triage outputs not present",
)
def test_real_queue_is_opaque():
    q = AlertQueue.load()
    assert q.items and q.items[0]["rank"] == 1
    sample = q.items[:200]
    assert ev.find_forbidden(sample) == []
    for it in sample:
        assert q.internal_alert_id(it["alert_tx"]) is not None
        assert set(it) <= {
            "rank",
            "of",
            "alert_tx",
            "timestamp",
            "from_account",
            "to_account",
            "amount",
            "currency",
            "payment_format",
            "detector_score",
            "reranker_score",
            "percentile",
            "calibrated_probability",
            "reasons",
        }
    scores = [i["reranker_score"] for i in q.items]
    assert scores == sorted(scores, reverse=True)


def test_queue_caps_the_calibrated_probability_like_the_triage_tool():
    from aml_triage.agent.triage_server import P_CAP
    from aml_triage.service import alert_queue as aq

    assert aq.P_CAP == P_CAP
    q = aq.AlertQueue.from_rows(
        [
            {"alert_tx": 1, "reranker_score": 0.99, "calibrated_probability": 1.0},
            {"alert_tx": 2, "reranker_score": 0.5, "calibrated_probability": 0.4},
            {"alert_tx": 3, "reranker_score": 0.1},
        ]
    )
    assert [i["calibrated_probability"] for i in q.items] == [P_CAP, 0.4, None]


# ---- duty check and one-call hops (2026-12-29 real run) -----------------------------------------


def test_replay_closes_the_duty_check_and_sends_obligations(replay_client):
    """The orchestrator's one-call hops end in agent_finished; the duty check's counts arrive in
    a report_updated (live Obligations panel); the step strip shows the obligations step."""
    c, _ = replay_client
    run = c.post("/api/investigations", json={"alert_tx": 4890467}).json()
    events = stream(c, run["run_id"])
    started = {e["agent_id"] for e in events if e["type"] == "agent_started"}
    finished = {e["agent_id"] for e in events if e["type"] == "agent_finished"}
    assert "case_lead:duty-check" in started
    assert started <= finished  # no agent is left active
    steps = [e["step"] for e in events if e["type"] == "step_started"]
    assert "obligations" in steps
    obl = [e["obligations"] for e in events if e["type"] == "report_updated" and "obligations" in e]
    assert obl and obl[0]["duties_checked"] is True and obl[0]["open_duties"] > 0
    assert len(obl[0]["duties"]) <= ev.MAX_DUTIES
    assert all(set(d) <= set(ev.DUTY_KEYS) for d in obl[0]["duties"])
    issues = [e for e in events if e["type"] == "report_updated" and "open_issues" in e][-1]
    texts = [i["text"] for i in issues["open_issues"]]
    assert len(texts) == len(set(texts))


def test_audit_tail_closes_one_call_hops():
    for agent in sorted(ev.ONE_CALL_HOPS):
        out = ev.from_audit_record(
            {
                "type": "tool_call",
                "agent_id": agent,
                "chain": ["case_lead", agent],
                "tool": "reporting_obligations",
                "decision": "allow",
                "seq": 3,
            }
        )
        assert [e["type"] for e in out] == ["tool_call", "agent_finished"]
        assert out[1]["agent_id"] == agent and out[1]["status"] == "OK"
    denied = ev.from_audit_record(
        {"type": "tool_call", "agent_id": "case_lead:low-priority", "decision": "deny"}
    )
    assert denied[1]["status"] == "ERROR"
    lead = ev.from_audit_record({"type": "tool_call", "agent_id": "case_lead", "decision": "allow"})
    assert [e["type"] for e in lead] == ["tool_call"]  # a model agent is closed by its own run
    dele = ev.from_audit_record(
        {"type": "delegation", "from": "case_lead", "to": "case_lead:duty-check", "chain": []}
    )
    assert dele[0]["role"] == "case_lead"


def test_report_updated_obligations_and_issues_are_cleaned():
    duty = {
        "duty": "LCTR",
        "cite": "rule:LCTR:19237:conductor:36265193:acct547893891c48",
        "party": "36265193:acct547893891c48",
        "alert_party": True,
        "transaction_ids": list(range(50)),
        "input_sha256": "f" * 64,
    }
    p = ev.clean_payload(
        {
            "type": "report_updated",
            "obligations": {
                "duties_checked": True,
                "open_duties": 99,
                "duties": [duty] * 60,
                "needs_human": [{"kind": "window_straddle", "reason": "see /Users/x/y/z", "x": 1}],
                "checker_sha256": "a" * 64,
                "label": "untrusted",
            },
            "open_issues": [
                {"id": "OI-1", "text": "verifier: same", "rounds": [1]},
                {"id": "OI-2", "text": "verifier:  same", "rounds": [2]},
            ],
        }
    )
    o = p["obligations"]
    assert "checker_sha256" not in o and "label" not in o
    assert len(o["duties"]) == ev.MAX_DUTIES and "input_sha256" not in o["duties"][0]
    assert len(o["duties"][0]["transaction_ids"]) == 20
    assert o["needs_human"] == [{"kind": "window_straddle", "reason": "see <path>"}]
    assert p["open_issues"] == [{"id": "OI-2", "text": "verifier:  same", "rounds": [1, 2]}]


def test_graph_runner_adds_duty_check_counts(tmp_path):
    from aml_triage.service.runners import GraphRunner, obligations_from_facts

    root = tmp_path / "cases"
    (root / "case-x").mkdir(parents=True)
    (root / "case-x" / "case_facts.json").write_text(
        json.dumps(
            {"duties_checked": True, "open_duties": 5, "needs_human": 2, "n_data_warnings": 1}
        )
    )
    got: list[dict] = []
    emit = GraphRunner(object(), root)._with_obligations(got.append)
    emit({"type": "case_opened", "case_id": "case-x"})
    emit({"type": "agent_finished", "agent_id": "case_lead:duty-check", "status": "OK"})
    assert got[-1] == {
        "type": "report_updated",
        "obligations": {
            "ran": True,
            "duties_checked": True,
            "open_duties": 5,
            "needs_human_count": 2,
            "n_data_warnings": 1,
            "status": "obligations_found",
        },
    }
    assert ev.clean_payload(got[-1])["obligations"]["open_duties"] == 5
    assert obligations_from_facts({})["status"] == "not_checked"


# ---- analyst decisions (always on) --------------------------------------------------------------


def test_analyst_decisions_are_recorded_in_a_hash_chain(replay_client, tmp_path):
    c, mgr = replay_client
    cid = c.get("/api/cases").json()["cases"][0]["case_id"]
    url = f"/api/cases/{cid}/decisions"
    assert c.get(url).json() == {
        "case_id": cid,
        "decision": None,
        "assignee": None,
        "n_records": 0,
        "records": [],
        "log_verified": True,
    }
    assert (
        c.post(url, json={"decision": "assign", "analyst": "ana-1"}).json()["assignee"] == "ana-1"
    )
    r = c.post(url, json={"decision": "escalate", "analyst": "ana-1", "note": "funds pass through"})
    assert r.status_code == 200
    body = r.json()
    assert body["decision"]["decision"] == "escalate" and body["decision"]["analyst"] == "ana-1"
    assert body["decision"]["draft_recommendation"] in (
        "escalate_for_review",
        "low_priority_for_review",
    )
    assert [x["decision"] for x in body["records"]] == ["assign", "escalate"]
    assert body["log_verified"] is True
    # a later call replaces the earlier one; the history stays
    body = c.post(url, json={"decision": "no_further_action", "analyst": "ana-2"}).json()
    assert body["decision"]["decision"] == "no_further_action" and body["n_records"] == 3
    listed = {x["case_id"]: x for x in c.get("/api/cases").json()["cases"]}
    assert listed[cid]["decision"] == "no_further_action" and listed[cid]["assignee"] == "ana-1"
    # the queue row for the case's alert shows it too
    alert = listed[cid]["alert_tx"]
    rows = {i["alert_tx"]: i for i in c.get("/api/queue").json()["items"]}
    if alert in rows:
        assert rows[alert]["decision"] == "no_further_action"
    # the log is a verifiable chain: editing a line breaks it
    log = Path(mgr.store) / "decisions.jsonl"
    lines = log.read_text().splitlines()
    lines[1] = lines[1].replace("escalate", "no_further_action")
    log.write_text("\n".join(lines) + "\n")
    assert c.get(url).json()["log_verified"] is False


def test_analyst_decision_validation(replay_client):
    c, _ = replay_client
    cid = c.get("/api/cases").json()["cases"][0]["case_id"]
    url = f"/api/cases/{cid}/decisions"
    assert c.post(url, json={"decision": "file_str", "analyst": "a"}).status_code == 400
    assert c.post(url, json={"decision": "escalate", "analyst": "a b"}).status_code == 400
    assert c.post(url, json={"decision": "note", "analyst": "a", "note": " "}).status_code == 400
    assert (
        c.post(url, json={"decision": "note", "analyst": "a", "note": "x" * 2001}).status_code
        == 400
    )
    assert c.post(url, content=b"not json").status_code == 400
    assert (
        c.post(
            "/api/cases/no-such-case/decisions", json={"decision": "escalate", "analyst": "a"}
        ).status_code
        == 404
    )
    assert c.get(url).json()["n_records"] == 0
