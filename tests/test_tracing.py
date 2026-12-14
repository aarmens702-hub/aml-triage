import json

import pytest

from aml_triage.core import tracing
from aml_triage.core.tracing import init_tracing, shutdown_tracing, span


@pytest.fixture
def trace_path(tmp_path):
    path = tmp_path / "traces" / "spans.jsonl"
    init_tracing("aml-test", path, set_global=False)
    yield path
    shutdown_tracing()


def read(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_spans_written_with_attributes_and_links(trace_path):
    with span("case", case_id="case-7", agent_id="case_lead") as root:
        root.set_attribute("alerts", 1)
        with span("tool_call", tool="account_summary", decision="allow", chain=["lead", "a"]):
            with span("cedar", policy_reasons=("p1", "p2"), args={"account": "B1:A1"}):
                pass
        with span("tool_call", tool="close_alert", decision="deny"):
            pass
    spans = read(trace_path)
    assert [s["name"] for s in spans] == ["cedar", "tool_call", "tool_call", "case"]  # end order
    by = {(s["name"], s["attributes"].get("tool")): s for s in spans}
    case = by[("case", None)]
    t1 = by[("tool_call", "account_summary")]
    t2 = by[("tool_call", "close_alert")]
    cedar = by[("cedar", None)]

    assert case["parent_span_id"] is None
    assert t1["parent_span_id"] == case["span_id"] == t2["parent_span_id"]
    assert cedar["parent_span_id"] == t1["span_id"]
    assert len({s["trace_id"] for s in spans}) == 1 and len(case["trace_id"]) == 32
    assert len({s["span_id"] for s in spans}) == 4 and len(case["span_id"]) == 16

    assert case["attributes"] == {"case_id": "case-7", "agent_id": "case_lead", "alerts": 1}
    assert t1["attributes"]["chain"] == ["lead", "a"]
    assert cedar["attributes"]["policy_reasons"] == ["p1", "p2"]
    assert cedar["attributes"]["args"] == '{"account": "B1:A1"}'  # non-primitive -> JSON string
    assert case["resource"]["service.name"] == "aml-test"
    assert case["start_time_unix_nano"] <= t1["start_time_unix_nano"] <= t1["end_time_unix_nano"]
    assert case["status"]["code"] == "UNSET"


def test_separate_traces_get_separate_ids(trace_path):
    with span("a"):
        pass
    with span("b"):
        pass
    a, b = read(trace_path)
    assert a["trace_id"] != b["trace_id"]


def test_exception_recorded(trace_path):
    with pytest.raises(RuntimeError), span("boom", tool="x"):
        raise RuntimeError("nope")
    (s,) = read(trace_path)
    assert s["status"]["code"] == "ERROR"
    assert any(e["name"] == "exception" for e in s["events"])


def test_reinit_switches_file(tmp_path):
    p1, p2 = tmp_path / "one.jsonl", tmp_path / "two.jsonl"
    init_tracing("svc", p1, set_global=False)
    with span("first"):
        pass
    tracer = init_tracing("svc", p2, set_global=False)
    with span("second"):
        pass
    with tracer.start_as_current_span("third"):
        pass
    shutdown_tracing()
    assert [s["name"] for s in read(p1)] == ["first"]
    assert [s["name"] for s in read(p2)] == ["second", "third"]


def test_batch_mode_flushes_on_shutdown(tmp_path):
    path = tmp_path / "batch.jsonl"
    init_tracing("svc", path, batch=True, set_global=False)
    for i in range(5):
        with span("s", i=i):
            pass
    shutdown_tracing()
    assert sorted(s["attributes"]["i"] for s in read(path)) == [0, 1, 2, 3, 4]


def test_span_without_init_does_not_fail(tmp_path):
    shutdown_tracing()
    assert tracing._tracer is None
    with span("nothing", a=1):  # falls back to OTel's global (no-op unless set) tracer
        pass
    assert list(tmp_path.iterdir()) == []
