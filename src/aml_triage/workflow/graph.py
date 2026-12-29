"""The investigation as a LangGraph ``StateGraph`` (v3 step 2, first half; docs/workflow.md).

    open_case -> triage -> investigate -> [obligations] -> draft -> check -> verify -+-> revise ...
                               ^                                                    |
                               +------------------- writer result ------------------+
    investigate (lead finished) -> [obligations] -> vendor_screen -> failsafe -> recommend
                                                              -> [human_review] -> finalize

``obligations`` is the mandatory duty check (``_CaseRun.check_obligations``): it runs once per
epoch, the first time the lead asks for a draft, or right after the lead if it never does. It
also writes the signed ``case_facts.json`` the gateway's low-priority rules read.
``vendor_screen`` screens the alert's parties with the outside vendor over A2A (orchestrator-run,
one fresh gateway session per party; not configured or unreachable = a data warning, never a
block). ``recommend`` routes a surviving low-priority recommendation through the gateway
(``recommend_low_priority``, holder ``case_lead:low-priority``); a denial escalates.

Every finished node attempt is a git commit of the case workspace (``core.workspace.commit_step``,
docs/workspace.md), followed by a ``workspace_commit`` audit event; a git failure is logged and
never fails the case. Every agent hop is revoked in the case's ``revoked.jsonl`` when its run
ends, and the run's ephemeral keys and root token end after ``recommend``.

Behaviour is the legacy orchestrator's (``Orchestrator.investigate``), step for step: the same
agent runs in the same order with the same prompts, tokens, caps and report. The case lead is
agentic and calls ``delegate(report_writer)`` in the middle of its run, so the lead's SDK query
stays open while the writer loop runs as graph nodes: the lead's ``delegate`` call parks on a
future (``_CaseRun.writer_hook``), the ``investigate`` node returns, ``draft``/``check``/
``verify``/``revise`` run, and the next ``investigate`` visit hands the typed writer result back
to the waiting lead. The open lead session is the only process-local thing; if the process dies
while it is open, a resume restarts ``investigate`` from scratch (a new *epoch*: the whole lead
span re-runs, research option (a), "re-run the node, about 2 min").

Rules kept from docs/research/workflows-durable-workspaces.md:

- State (checkpointed in SQLite, ``thread_id = case_id``, ``durability="sync"``) holds typed
  fields and ``{path, sha256}`` references to ``<case_dir>/handoff/*.json`` only. Free text
  (delegation tasks, drafts, issue texts) lives in those files. No token is ever in state or a
  handoff file: every agent run inside a node mints its own fresh signed hop (``_CaseRun._hop``),
  passed by 0600 file as before.
- Every node attempt appends a ``graph_step`` audit event (node, visit, attempt, epoch,
  checkpoint id) to the case's hash-chained audit log. Retries are recorded, not hidden.
- Side effects after the lead are retry-safe: handoff files are content-addressed rewrites, the
  memory seal is a no-op when sealed, the audit head anchor is keyed by (log, seq, hash), the
  report files are overwritten, and the case index line is written once.
- ``review = none | optional | required`` (default ``none``): ``human_review`` (one
  ``interrupt()``, nothing before it but its audit event) runs only when review is on.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict

from aml_triage.assistant import agents as A
from aml_triage.assistant import handoffs as H
from aml_triage.assistant.orchestrator import (
    DUTY_CHECK_AGENT,
    LOW_PRIORITY_AGENT,
    TRIAGE_READ_AGENT,
    VENDOR_AGENT,
    CaseResult,
    Hop,
    Orchestrator,
    _CaseRun,
    _failed,
    private_files,
    revision_failed,
)
from aml_triage.assistant.sdk_runner import (
    AgentRunResult,
    CleanRunError,
    ToolCall,
    UsageLimitError,
    clean_environment,
)
from aml_triage.core import audit as audit_mod
from aml_triage.core import tracing

NODES = (
    "open_case",
    "triage",
    "investigate",
    "obligations",
    "draft",
    "check",
    "verify",
    "revise",
    "vendor_screen",
    "failsafe",
    "recommend",
    "human_review",
    "finalize",
)
MAX_REVISIONS = 1
DB_FILE = "workflow.sqlite"  # under the cases root, next to case_index.jsonl
WRITER_NODES = ("draft", "check", "verify", "revise")


class CaseState(TypedDict, total=False):
    """Graph state: typed fields and FileRef dicts only (handoffs.FileRef)."""

    case_id: str
    alert_id: int
    review_mode: str
    started_at: str
    epoch: int  # how many times the lead span has started (crash-resume restarts it)
    phase: str
    visits: dict[str, int]  # completed visits per node
    case_ref: dict[str, str]
    triage_source: str
    triage_ref: dict[str, str]  # claims-first: the orchestrator's own triage read
    writer_n: int  # report_writer delegations seen in this epoch
    revisions: int
    task_ref: dict[str, str]
    draft_ref: dict[str, str]
    draft_schema_ok: bool
    check_ref: dict[str, str]
    check_ok: bool
    n_check_issues: int
    verify_ref: dict[str, str]
    issues_ref: dict[str, str]
    n_writer_issues: int
    writer_issue_kinds: list[str]
    writer_result_ref: dict[str, str]
    investigate_ref: dict[str, str]
    obligations_ref: dict[str, str]
    obligations_epoch: int  # the epoch whose lead span the duty check belongs to
    duties_checked: bool
    open_duties: int
    needs_human_count: int
    n_data_warnings: int
    vendor_ref: dict[str, str]
    vendor_epoch: int
    vendor_status: str
    failsafe_ref: dict[str, str]
    n_open_issues: int
    draft_saved: bool
    triage_percentile: float | None
    recommendation: str
    recommendation_source: str
    low_priority_ref: dict[str, str]
    review: dict[str, Any] | None
    report_ref: dict[str, str]


@dataclass
class GraphResult:
    case_id: str
    status: str  # "finished" | "awaiting_review"
    result: CaseResult | None = None
    review_request: dict[str, Any] | None = None


@dataclass
class _Live:
    """The open lead session of one epoch (process-local; never checkpointed)."""

    cr: _CaseRun
    epoch: int
    events: asyncio.Queue
    task: asyncio.Task | None = None
    reply: asyncio.Future | None = None
    writer_task: str = ""
    otel_ctx: Any = None
    scratch: dict[str, Any] = field(default_factory=dict)


class SimulatedCrash(RuntimeError):
    """Raised by a test fault hook to stand in for a process crash."""


@contextmanager
def _otel(ctx: Any) -> Iterator[None]:
    if ctx is None:
        yield
        return
    from opentelemetry import context as otel_context

    tok = otel_context.attach(ctx)
    try:
        yield
    finally:
        otel_context.detach(tok)


# ---- snapshot of a finished lead span (what failsafe/recommend/finalize read) ------------------


def _run_from(d: Mapping[str, Any]) -> AgentRunResult:
    d = dict(d)
    d["tool_calls"] = [ToolCall(**c) for c in d.get("tool_calls") or []]
    return AgentRunResult(**d)


def snapshot(cr: _CaseRun, lead: AgentRunResult) -> dict[str, Any]:
    return {
        "audit_start": cr._audit_start,
        "lead": asdict(lead),
        "runs": [asdict(r) for r in cr.runs],
        "hops": [h.to_dict() for h in cr.hops],
        "delegations": cr.delegations,
        "outputs": cr.outputs,
        "checks": cr.checks,
        "verifications": cr.verifications,
        "final_draft": cr.final_draft,
        "obligations": cr.obligations,
        "direct_calls": dict(cr.direct_calls),
        "taint": cr.taint,
        "triage_seen": cr.triage_seen,
        "triage_read": cr._triage_read,
    }


def restore(cr: _CaseRun, snap: Mapping[str, Any]) -> AgentRunResult:
    cr._audit_start = int(snap["audit_start"])
    cr.runs = [_run_from(r) for r in snap["runs"]]
    cr.hops = [Hop(**h) for h in snap["hops"]]
    cr.delegations = list(snap["delegations"])
    cr.outputs = dict(snap["outputs"])
    cr.checks = list(snap["checks"])
    cr.verifications = list(snap["verifications"])
    cr.final_draft = snap["final_draft"]
    cr.obligations = snap.get("obligations")
    cr.direct_calls = Counter(snap.get("direct_calls") or {})
    cr.taint = [dict(t) for t in snap.get("taint") or []]
    if cr.triage_seen is None:  # a resumed process: the triage result is not read again
        cr.triage_seen = snap.get("triage_seen")
    cr._triage_read = cr._triage_read or bool(snap.get("triage_read"))
    return _run_from(snap["lead"])


def apply_triage(cr: _CaseRun, data: Mapping[str, Any], *, epoch: int) -> None:
    """Put the triage node's own read (claims-first) on a (re)started lead span: the result (so
    ``read_triage`` never reads twice, also in a resumed process) and its hop. In epoch 1 the
    span's audit window reaches back to just before the read, so the hop's delegation and its
    gateway call are this run's; a later epoch keeps the hop in the list but not the call,
    which is in an earlier epoch's window."""
    if cr.triage_seen is None:
        cr.triage_seen = data.get("result")
    cr._triage_read = cr._triage_read or bool(data.get("read"))
    start = data.get("audit_start")
    if not isinstance(start, int):
        start = None
    if epoch == 1 and start is not None:
        cr._audit_start = min(cr._audit_start, start)
    in_window = start is not None and start >= cr._audit_start
    calls = data.get("calls") if in_window else 0
    _apply_hops(cr, list(data.get("hops") or []), TRIAGE_READ_AGENT, calls)


def apply_obligations(cr: _CaseRun, data: Mapping[str, Any]) -> None:
    """Put a stored duty check back on the case run (after ``restore``): the check, its hop and
    its gateway call count. Idempotent: a hop that is already there is not added twice."""
    cr.obligations = data.get("check")
    cr.case_facts = data.get("case_facts", cr.case_facts)
    _apply_hops(cr, [data.get("hop")], DUTY_CHECK_AGENT, data.get("calls"))


def _apply_hops(cr: _CaseRun, hops: list[Any], agent_id: str, calls: Any) -> None:
    for hop in hops:
        if hop and not any((h.seq, h.agent_id) == (hop["seq"], hop["agent_id"]) for h in cr.hops):
            cr.hops.append(Hop(**hop))
    if int(calls or 0):
        cr.direct_calls[agent_id] = int(calls or 0)
    else:
        cr.direct_calls.pop(agent_id, None)


def _direct_hops(cr: _CaseRun, agent_id: str, after: int) -> list[dict[str, Any]]:
    """The hops of ``agent_id`` added after the first ``after`` hops (one node's direct calls)."""
    return [h.to_dict() for h in cr.hops[after:] if h.agent_id == agent_id]


def apply_vendor(cr: _CaseRun, data: Mapping[str, Any]) -> None:
    """Put a stored vendor screening back (after ``restore``): result, hops, call count."""
    cr.vendor = data.get("result")
    _apply_hops(cr, list(data.get("hops") or []), VENDOR_AGENT, data.get("calls"))


def apply_low_priority(cr: _CaseRun, data: Mapping[str, Any]) -> None:
    """Put a stored low-priority gate back (after ``restore``): outcome, facts, hop, calls."""
    cr.low_priority = data.get("gate")
    cr.case_facts = data.get("case_facts", cr.case_facts)
    _apply_hops(cr, list(data.get("hops") or []), LOW_PRIORITY_AGENT, data.get("calls"))


# ---- the engine ---------------------------------------------------------------------------------


class GraphEngine:
    """Runs cases through the graph. One engine per process; the checkpointer is SQLite."""

    def __init__(
        self,
        orchestrator: Orchestrator,
        *,
        review: str = "none",
        db_path: Path | str | None = None,
        load_case: Callable[[str], Any] | None = None,
        fault: Callable[[str], None] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ):
        if review not in H.REVIEW_MODES:
            raise ValueError(f"review must be one of {H.REVIEW_MODES}, got {review!r}")
        self.o = orchestrator
        self.cfg = orchestrator.cfg
        self.review = review
        self.db_path = Path(db_path or Path(self.cfg.cases_root) / DB_FILE)
        self._load_case = load_case or self._default_load_case
        self.fault = fault  # test seam: called with a node name (or "<node>:<point>")
        # Live events for the analyst workspace: the runner block of ``mailo-events/1``
        # (docs/workspace-app.md): case_opened, step_started, step_finished, review_requested,
        # review_recorded, report_updated. The service adds the envelope and the run_* events.
        # Typed fields only, never free text or tokens; a failing callback never stops a case.
        self.on_event = on_event
        self._open_step: dict[str, dict[str, Any]] = {}
        self._runs: dict[str, _CaseRun] = {}
        self._live: dict[str, _Live] = {}

    def _default_load_case(self, case_id: str) -> Any:
        from aml_triage.case import load_case

        return load_case(case_id, root=self.cfg.cases_root)

    # -- public API ------------------------------------------------------------------------------

    async def start(
        self, alert_id: int, *, on_event: Callable[[dict[str, Any]], None] | None = None
    ) -> GraphResult:
        """Open a case for ``alert_id`` and run it. ``on_event`` (default: the engine's) gets
        the runner block of ``mailo-events/1`` (docs/workspace-app.md)."""
        with self._events(on_event), clean_environment(), private_files():
            cr = self._new_run(int(alert_id), self.o._open_case(int(alert_id)))
            inputs: CaseState = {
                "case_id": cr.case.case_id,
                "alert_id": int(alert_id),
                "review_mode": self.review,
                "started_at": datetime.now(UTC).isoformat(),
                "epoch": 0,
                "phase": "start",
                "visits": {},
                "writer_n": 0,
                "revisions": 0,
                "review": None,
            }
            return await self._drive(cr, inputs)

    async def resume(
        self,
        case_id: str,
        decision: Mapping[str, Any] | None = None,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> GraphResult:
        """Continue a case: after a crash (``decision=None``) or with an analyst's decision
        for a pending ``human_review`` interrupt."""
        from langgraph.types import Command

        with self._events(on_event), clean_environment(), private_files():
            cr = self._runs.get(case_id)
            if cr is None:
                case = self._load_case(case_id)
                cr = self._new_run(int(getattr(case, "alert_id", 0)), case)
            if decision is not None:
                H.ReviewDecision.model_validate(decision)
                return await self._drive(cr, Command(resume=dict(decision)))
            return await self._drive(cr, None)

    async def state(self, case_id: str) -> Any:
        async with self._saver() as saver:
            graph = build_graph(self).compile(checkpointer=saver)
            return await graph.aget_state(self._config(case_id))

    def emit(self, type_: str, **fields: Any) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event({"type": type_, **fields})
        except Exception:
            pass

    def _forward(self, payload: Mapping[str, Any]) -> None:
        """The case run's events (agents and tool calls) go out through ``emit``."""
        fields = {k: v for k, v in payload.items() if k != "type"}
        self.emit(str(payload.get("type")), **fields)

    @contextmanager
    def _events(self, on_event: Callable[[dict[str, Any]], None] | None) -> Iterator[None]:
        """Use ``on_event`` for one start/resume call (the service passes its own)."""
        prev = self.on_event
        if on_event is not None:
            self.on_event = on_event
        try:
            yield
        finally:
            self.on_event = prev

    def _finish_step(self, case_id: str, node: str | None, status: str) -> None:
        cur = self._open_step.get(case_id)
        if cur is not None and (node is None or cur["step"] == node):
            self._open_step.pop(case_id)
            commit = self._commit(case_id, cur) if status in ("ok", "interrupted") else None
            self.emit("step_finished", step=cur["step"], visit=cur["visit"],
                      attempt=cur["attempt"], status=status,
                      **({"commit": commit} if commit else {}))  # fmt: skip

    def _commit(self, case_id: str, cur: Mapping[str, Any]) -> str | None:
        """Commit the case workspace after one finished node attempt (docs/workspace.md), then
        audit it (the audit line lands in the next step's commit). A failed attempt is not
        committed on its own: its files land in the retry's commit. A git failure is audited
        and never fails the case."""
        cr = self._runs.get(case_id)
        if cr is None or not cr.cfg.workspace or not cr.workspace.get("ready"):
            return None
        from aml_triage.core import workspace

        rec: dict[str, Any] = {
            "type": "workspace_commit",
            "case_id": case_id,
            "node": cur["step"],
            "visit": cur["visit"],
            "attempt": cur["attempt"],
            "checkpoint_id": cur.get("checkpoint_id"),
        }
        try:
            commit: str | None = workspace.commit_step(
                cr.case_dir, cur["step"], cur["attempt"], cur.get("checkpoint_id"),
                visit=cur["visit"],
            )  # fmt: skip
        except Exception as exc:
            commit = None
            rec["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        try:
            audit_mod.AuditLog(cr.audit_path).append({**rec, "commit": commit})
        except OSError:
            pass
        return commit

    # -- driving ---------------------------------------------------------------------------------

    def _new_run(self, alert_id: int, case: Any) -> _CaseRun:
        import anyio

        cr = _CaseRun(self.o, alert_id)
        cr._lock = anyio.Lock()
        cr.case = case
        cr.on_event = self._forward  # agent_started / agent_finished / tool_call
        cr.attach()
        self._runs[case.case_id] = cr
        return cr

    @staticmethod
    def _config(case_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": case_id}}

    def _saver(self) -> Any:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        return AsyncSqliteSaver.from_conn_string(str(self.db_path))

    async def _drive(self, cr: _CaseRun, inputs: Any) -> GraphResult:
        case_id = cr.case.case_id
        tracing.init_tracing(
            "aml-assistant", cr.case_dir / "traces.jsonl", set_global=self.cfg.tracing_global
        )
        try:
            async with self._saver() as saver:
                graph = build_graph(self).compile(checkpointer=saver)
                config = self._config(case_id)
                with tracing.span(
                    "investigate",
                    case_id=case_id,
                    alert_tx_id=cr.case.alert.get("tx_id"),
                    model=self.cfg.model,
                    engine="langgraph",
                ):
                    try:
                        async for update in graph.astream(inputs, config, durability="sync"):
                            for node in update if isinstance(update, Mapping) else ():
                                if node in NODES:
                                    self._finish_step(case_id, node, "ok")
                    except BaseException:
                        self._finish_step(case_id, None, "error")
                        raise
                snap = await graph.aget_state(config)
        finally:
            await self._drop_live(case_id)
            cr.end_run()  # usually already ended by recommend; idempotent
            tracing.shutdown_tracing()
        if snap.next:
            pending = [i.value for t in snap.tasks for i in (t.interrupts or ())]
            if "human_review" in snap.next and pending:
                self._finish_step(case_id, "human_review", "interrupted")
                req = pending[0]
                self.emit(
                    "review_requested",
                    **{k: req.get(k) for k in ("recommendation", "recommendation_source",
                                               "n_open_issues", "review_mode")},
                    options=["accept", "escalate", "low_priority"]
                    + (["skip"] if req.get("review_mode") == "optional" else []),
                )  # fmt: skip
                return GraphResult(case_id, "awaiting_review", review_request=pending[0])
            raise RuntimeError(f"graph stopped before the end (next: {snap.next})")
        report = json.loads((cr.case_dir / "report.json").read_text())
        self.emit(
            "report_updated",
            recommendation=report["recommendation"],
            citations=report["citations"],
            typology={
                "name": report["typology"],
                "verifier_name": (report.get("typology_views") or {}).get("verifier"),
                "verifier_agrees": report["typology_agreed_by_verifier"],
                "views": report.get("typology_views"),
            },
            open_issues=[
                {"id": i, "severity": "open", "raised_by": "checks", "text": t}
                for i, t in enumerate(report["open_issues"])
            ],
        )
        return GraphResult(
            case_id,
            "finished",
            result=CaseResult(
                case_id,
                cr.alert_id,
                cr.case_dir,
                report,
                cr.case_dir / "report.json",
                cr.case_dir / "report.md",
            ),
        )

    async def _drop_live(self, case_id: str) -> None:
        live = self._live.pop(case_id, None)
        if live is None:
            return
        if live.task is not None and not live.task.done():
            live.task.cancel()
            try:
                await live.task
            except BaseException:
                pass
        if live.cr._tok_dir is not None:
            shutil.rmtree(live.cr._tok_dir, ignore_errors=True)

    # -- node helpers ----------------------------------------------------------------------------

    def cr(self, state: Mapping[str, Any]) -> _CaseRun:
        return self._runs[state["case_id"]]

    def step(self, node: str, state: Mapping[str, Any], runtime: Any, **extra: Any) -> dict:
        """Append the node attempt's ``graph_step`` audit event; return the new visit counts."""
        cr = self.cr(state)
        visits = dict(state.get("visits") or {})
        visit = visits.get(node, 0) + 1
        prior = 0
        if cr.audit_path.exists():
            for line in cr.audit_path.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if e.get("type") == "graph_step" and (e.get("node"), e.get("visit")) == (
                    node,
                    visit,
                ):
                    prior += 1
        info = getattr(runtime, "execution_info", None)
        epoch = int(extra.pop("epoch", state.get("epoch") or 0))
        audit_mod.AuditLog(cr.audit_path).append(
            {
                "type": "graph_step",
                "case_id": cr.case.case_id,
                "engine": "langgraph",
                "node": node,
                "visit": visit,
                "attempt": prior + 1,
                "epoch": epoch,
                "checkpoint_id": getattr(info, "checkpoint_id", None),
                **extra,
            }
        )
        self._open_step[cr.case.case_id] = {
            "step": node,
            "visit": visit,
            "attempt": prior + 1,
            "checkpoint_id": getattr(info, "checkpoint_id", None),
        }
        self.emit("step_started", step=node, visit=visit, attempt=prior + 1, epoch=epoch)
        if self.fault is not None:
            self.fault(node)
        visits[node] = visit
        return visits

    def live(self, state: Mapping[str, Any]) -> _Live | None:
        live = self._live.get(state["case_id"])
        return live if live is not None and live.epoch == state.get("epoch") else None

    def handoff(self, state: Mapping[str, Any], name: str, kind: str, data: Any) -> dict:
        return H.write_handoff(self.cr(state).case_dir, name, kind, data)

    def read(self, state: Mapping[str, Any], ref: Mapping[str, str], kind: str) -> Any:
        return H.read_handoff(self.cr(state).case_dir, ref, kind)

    def finished_lead(self, state: Mapping[str, Any]) -> AgentRunResult:
        cr = self.cr(state)
        lead = restore(cr, self.read(state, state["investigate_ref"], "investigate"))
        epoch = state.get("epoch")
        if state.get("obligations_ref") and state.get("obligations_epoch") == epoch:
            apply_obligations(cr, self.read(state, state["obligations_ref"], "obligations"))
        if state.get("vendor_ref") and state.get("vendor_epoch") == epoch:
            apply_vendor(cr, self.read(state, state["vendor_ref"], "vendor_screening"))
        if state.get("low_priority_ref"):
            apply_low_priority(cr, self.read(state, state["low_priority_ref"], "low_priority"))
        return lead

    # -- the lead session ------------------------------------------------------------------------

    async def start_lead(
        self, cr: _CaseRun, epoch: int, triage: Mapping[str, Any] | None = None
    ) -> _Live:
        """Start (or restart) the lead span: fresh lists, audit window, token dir, root token.
        ``triage`` is the triage node's stored read (claims-first), kept on the span."""
        await self._drop_live(cr.case.case_id)
        cr.runs, cr.hops, cr.delegations, cr.checks, cr.verifications = [], [], [], [], []
        cr.outputs, cr.final_draft, cr._abort, cr._linked_seqs = {}, None, None, set()
        cr.obligations, cr.direct_calls, cr._ledger_pos = None, Counter(), {}
        cr.case_facts, cr.low_priority, cr.vendor = None, None, None
        cr.taint, cr._memo_cited = [], False
        cr._lead_ctx = None
        cr.epoch = epoch
        cr._audit_start = cr._audit_head_seq()
        if triage is not None:
            apply_triage(cr, triage, epoch=epoch)
        cr._tok_dir = Path(tempfile.mkdtemp(prefix="aml-tokens-"))
        os.chmod(cr._tok_dir, 0o700)
        cr._mint_root()
        live = _Live(cr, epoch, asyncio.Queue())
        loop = asyncio.get_running_loop()

        async def writer_hook(task: str) -> dict[str, Any]:
            from opentelemetry import context as otel_context

            fut = loop.create_future()
            live.reply, live.writer_task = fut, task
            live.otel_ctx = otel_context.get_current()  # inside the lead's delegation span
            await live.events.put(("writer", task))
            return await fut

        async def lead_main() -> None:
            try:
                res = await cr._run_lead()
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                await live.events.put(("error", exc))
                return
            if cr._abort is not None:
                await live.events.put(("error", cr._abort))
            else:
                await live.events.put(("done", res))

        cr.writer_hook = writer_hook
        live.task = asyncio.create_task(lead_main())
        self._live[cr.case.case_id] = live
        return live


# ---- nodes --------------------------------------------------------------------------------------


def build_graph(engine: GraphEngine) -> Any:
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import RetryPolicy, interrupt

    det_retry = RetryPolicy(max_attempts=3, retry_on=(OSError,))

    async def open_case(state: CaseState, runtime: Any) -> dict:
        cr = engine.cr(state)
        cr.attach()
        visits = engine.step("open_case", state, runtime)
        ref = engine.handoff(
            state,
            "case",
            "case",
            {
                "case_id": cr.case.case_id,
                "alert": {k: cr.case.alert.get(k) for k in A.ALERT_FIELDS},
                "n_accounts": len(cr.case.accounts),
                "cutoff": str(cr.case.cutoff),
            },
        )
        a = cr.case.alert
        engine.emit(
            "case_opened",
            case_id=cr.case.case_id,
            case={
                "alert": {
                    "tx_id": a.get("tx_id"),
                    "timestamp": str(a.get("timestamp")),
                    "from_account": a.get("from_account"),
                    "to_account": a.get("to_account"),
                    "amount": a.get("amount_paid"),
                    "currency": a.get("payment_currency"),
                    "payment_format": a.get("payment_format"),
                },
                "accounts": sorted(cr.case.accounts),
            },
        )
        return {"visits": visits, "case_ref": ref}

    async def triage(state: CaseState, runtime: Any) -> dict:
        # Legacy drafts: the lead reads triage_score itself inside investigate (its tool result
        # feeds the fail-safe). Claims-first: the orchestrator's own read is this graph step
        # (docs/claims.md, Integration 2), so the writer's triage view and the triage claim
        # check do not depend on when the lead reads it. A failed read leaves it unread.
        visits = engine.step("triage", state, runtime)
        cr = engine.cr(state)
        if cr.cfg.claims_first:
            # the window attach() opened (before this read, also on a retry of this node)
            audit_start = cr._audit_start
            await cr.read_triage()
            ref = engine.handoff(
                state,
                "triage_read",
                "triage_read",
                {
                    "result": cr.triage_seen,
                    "read": cr._triage_read,
                    "audit_start": audit_start,
                    "hops": _direct_hops(cr, TRIAGE_READ_AGENT, 0),
                    "calls": cr.direct_calls.get(TRIAGE_READ_AGENT, 0),
                },
            )
            return {"visits": visits, "triage_source": "orchestrator_read", "triage_ref": ref}
        return {"visits": visits, "triage_source": "case_lead_tool_call"}

    async def investigate(state: CaseState, runtime: Any) -> dict:
        cr = engine.cr(state)
        live = engine.live(state)
        phase = state.get("phase")
        epoch = int(state.get("epoch") or 0)
        if live is None or phase in ("start", "restart"):
            epoch += 1
            visits = engine.step("investigate", state, runtime, epoch=epoch, action="start_lead")
            tri = state.get("triage_ref")
            tri_data = engine.read(state, tri, "triage_read") if tri else None
            live = await engine.start_lead(cr, epoch, tri_data)
            writer_n = 0
        else:
            visits = engine.step("investigate", state, runtime, action="return_writer_result")
            sc = live.scratch
            if phase == "writer_done":
                out = cr.finish_writer(
                    sc["draft"], sc["check"], sc["ver"], sc["revised"], sc["issues"], sc["kinds"]
                )
            elif phase == "writer_failed":
                out = sc["failed"]
            else:  # writer_aborted
                out = {"status": "error", "error": f"investigation stopped: {sc['abort']}"}
            assert live.reply is not None
            live.reply.set_result(out)
            writer_n = int(state.get("writer_n") or 0)
        kind, payload = await live.events.get()
        if kind == "writer":
            writer_n += 1
            ref = engine.handoff(
                state, f"e{epoch}_w{writer_n}_task", "delegation_task", {"task": payload}
            )
            live.scratch = {}
            return {
                "visits": visits,
                "epoch": epoch,
                "phase": "writer",
                "writer_n": writer_n,
                "revisions": 0,
                "task_ref": ref,
            }
        await engine._drop_live(cr.case.case_id)
        if kind == "error":
            raise payload
        ref = engine.handoff(state, f"e{epoch}_investigate", "investigate", snapshot(cr, payload))
        return {"visits": visits, "epoch": epoch, "phase": "done", "investigate_ref": ref}

    async def obligations(state: CaseState, runtime: Any) -> dict:
        live = engine.live(state)
        if state.get("phase") == "writer" and live is None:
            return {"phase": "restart"}  # the open lead session is gone: restart the epoch
        visits = engine.step("obligations", state, runtime)
        cr, epoch = engine.cr(state), int(state.get("epoch") or 0)
        with _otel(live.otel_ctx if live is not None else None):
            check = await cr.check_obligations()
        hop = next((h for h in reversed(cr.hops) if h.agent_id == DUTY_CHECK_AGENT), None)
        ref = engine.handoff(
            state,
            f"e{epoch}_obligations",
            "obligations",
            {
                "check": check,
                "hop": hop.to_dict() if hop is not None else None,
                "calls": cr.direct_calls.get(DUTY_CHECK_AGENT, 0),
                "case_facts": cr.case_facts,
            },
        )
        return {
            "visits": visits,
            "obligations_ref": ref,
            "obligations_epoch": epoch,
            "duties_checked": bool(check.get("duties_checked")),
            "open_duties": int(check.get("open_duties") or 0),
            "needs_human_count": int(check.get("needs_human_count") or 0),
            "n_data_warnings": int(check.get("n_data_warnings") or 0),
        }

    def _abort(live: _Live, exc: BaseException) -> dict:
        live.cr._abort = exc
        live.scratch["abort"] = exc
        return {"phase": "writer_aborted"}

    async def draft(state: CaseState, runtime: Any) -> dict:
        live = engine.live(state)
        if live is None:
            return {"phase": "restart"}
        visits = engine.step("draft", state, runtime)
        cr, rnd = live.cr, int(state.get("revisions") or 0) + 1
        with _otel(live.otel_ctx):
            try:
                res = await cr.writer_draft(live.writer_task)
            except (CleanRunError, UsageLimitError) as exc:
                return {"visits": visits, **_abort(live, exc)}
        name = f"e{state['epoch']}_w{state['writer_n']}"
        if not res.ok:
            live.scratch["failed"] = _failed(res)
            ref = engine.handoff(state, f"{name}_failed", "writer_failed", live.scratch["failed"])
            return {"visits": visits, "phase": "writer_failed", "writer_result_ref": ref}
        d = res.structured_output
        live.scratch.update(draft=d, revised=False)
        return {
            "visits": visits,
            "phase": "drafted",
            "draft_ref": engine.handoff(state, f"{name}_draft_r{rnd}", "writer_draft", d),
            "draft_schema_ok": _valid(H.ClaimsDraft if cr.cfg.claims_first else H.WriterDraft, d),
        }

    async def check(state: CaseState, runtime: Any) -> dict:
        live = engine.live(state)
        if live is None:
            return {"phase": "restart"}
        visits = engine.step("check", state, runtime)
        d = engine.read(state, state["draft_ref"], "writer_draft")
        result = live.cr._check(d)
        live.scratch["check"] = result
        rnd = int(state.get("revisions") or 0) + 1
        name = f"e{state['epoch']}_w{state['writer_n']}_check_r{rnd}"
        return {
            "visits": visits,
            "phase": "checked",
            "check_ref": engine.handoff(state, name, "check", result.to_dict()),
            "check_ok": result.ok,
            "n_check_issues": len(result.issues),
        }

    async def verify(state: CaseState, runtime: Any) -> dict:
        live = engine.live(state)
        if live is None:
            return {"phase": "restart"}
        visits = engine.step("verify", state, runtime)
        cr, sc = live.cr, live.scratch
        d = engine.read(state, state["draft_ref"], "writer_draft")
        with _otel(live.otel_ctx):
            try:
                ver = await cr._verify(sc["check"], len(cr.verifications) + 1)
            except (CleanRunError, UsageLimitError) as exc:
                return {"visits": visits, **_abort(live, exc)}
        revisions = int(state.get("revisions") or 0)
        issues, kinds = cr.record_round(revisions + 1, sc["check"], ver, d)
        sc.update(ver=ver, issues=issues, kinds=kinds)
        name = f"e{state['epoch']}_w{state['writer_n']}"
        return {
            "visits": visits,
            "phase": "needs_revision" if issues and revisions < MAX_REVISIONS else "writer_done",
            "verify_ref": engine.handoff(state, f"{name}_verify_r{revisions + 1}", "verify", ver),
            "issues_ref": engine.handoff(
                state, f"{name}_issues_r{revisions + 1}", "issues", {"texts": issues}
            ),
            "n_writer_issues": len(issues),
            "writer_issue_kinds": sorted(set(kinds)),
        }

    async def revise(state: CaseState, runtime: Any) -> dict:
        live = engine.live(state)
        if live is None:
            return {"phase": "restart"}
        visits = engine.step("revise", state, runtime)
        cr, sc = live.cr, live.scratch
        d = engine.read(state, state["draft_ref"], "writer_draft")
        with _otel(live.otel_ctx):
            try:
                res = await cr.writer_revision(live.writer_task, d, sc["issues"])
            except (CleanRunError, UsageLimitError) as exc:
                return {"visits": visits, **_abort(live, exc)}
        if not res.ok:
            sc["issues"], sc["kinds"] = revision_failed(sc["issues"], sc["kinds"])
            return {"visits": visits, "phase": "writer_done", "revisions": MAX_REVISIONS}
        new = res.structured_output
        sc.update(draft=new, revised=True)
        name = f"e{state['epoch']}_w{state['writer_n']}_draft_r{MAX_REVISIONS + 1}"
        return {
            "visits": visits,
            "phase": "drafted",
            "revisions": MAX_REVISIONS,
            "draft_ref": engine.handoff(state, name, "writer_draft", new),
            "draft_schema_ok": _valid(H.ClaimsDraft if cr.cfg.claims_first else H.WriterDraft, new),
        }

    async def vendor_screen(state: CaseState, runtime: Any) -> dict:
        """Outside screening (docs/a2a.md), once per epoch after the lead span: orchestrator-run,
        one fresh gateway session per party. Never blocks; a hit is an open issue later."""
        visits = engine.step("vendor_screen", state, runtime)
        cr, epoch = engine.cr(state), int(state.get("epoch") or 0)
        engine.finished_lead(state)  # restores the span's hops and audit window
        cr.vendor = None
        n = len(cr.hops)
        result = await cr.screen_vendor()
        ref = engine.handoff(
            state,
            f"e{epoch}_vendor",
            "vendor_screening",
            {
                "result": result,
                "hops": _direct_hops(cr, VENDOR_AGENT, n),
                "calls": cr.direct_calls.get(VENDOR_AGENT, 0),
            },
        )
        return {
            "visits": visits,
            "vendor_ref": ref,
            "vendor_epoch": epoch,
            "vendor_status": str(result.get("status")),
        }

    async def failsafe(state: CaseState, runtime: Any) -> dict:
        visits = engine.step("failsafe", state, runtime)
        cr = engine.cr(state)
        lead = engine.finished_lead(state)
        open_issues, triage_res, draft_saved = cr.failsafe_inputs(lead)
        pct = triage_res.get("reranker_percentile") if isinstance(triage_res, Mapping) else None
        ref = engine.handoff(
            state,
            f"e{state['epoch']}_failsafe",
            "failsafe",
            {"open_issues": open_issues, "triage": triage_res, "draft_saved": draft_saved},
        )
        return {
            "visits": visits,
            "failsafe_ref": ref,
            "n_open_issues": len(open_issues),
            "draft_saved": draft_saved,
            "triage_percentile": float(pct)
            if isinstance(pct, int | float) and not isinstance(pct, bool)
            else None,
        }

    async def recommend(state: CaseState, runtime: Any) -> dict:
        visits = engine.step("recommend", state, runtime)
        cr = engine.cr(state)
        lead = engine.finished_lead(state)
        fs = engine.read(state, state["failsafe_ref"], "failsafe")
        cr.low_priority, n = None, len(cr.hops)
        cr.epoch = int(state.get("epoch") or 0)
        rec, source = await cr.decide(lead, fs["open_issues"], fs["triage"])
        ref = engine.handoff(
            state,
            f"e{state['epoch']}_low_priority",
            "low_priority",
            {
                "gate": cr.low_priority,
                "case_facts": cr.case_facts,
                "hops": _direct_hops(cr, LOW_PRIORITY_AGENT, n),
                "calls": cr.direct_calls.get(LOW_PRIORITY_AGENT, 0),
            },
        )
        cr.end_run()  # no token is used after this step; before finalize anchors the audit head
        return {
            "visits": visits,
            "recommendation": rec,
            "recommendation_source": source,
            "low_priority_ref": ref,
        }

    async def human_review(state: CaseState, runtime: Any) -> dict:
        visits = engine.step("human_review", state, runtime)
        req = H.ReviewRequest(
            case_id=state["case_id"],
            recommendation=state["recommendation"],
            recommendation_source=state["recommendation_source"],
            n_open_issues=int(state.get("n_open_issues") or 0),
            review_mode=state["review_mode"],
        ).model_dump()
        raw = interrupt(req)
        dec = H.ReviewDecision.model_validate(raw)
        if dec.decision == "skip" and state["review_mode"] == "required":
            raise ValueError("review is required: 'skip' is not a decision")
        cr = engine.cr(state)
        note_ref = engine.handoff(state, "review_note", "review_note", {"note": dec.note})
        audit_mod.AuditLog(cr.audit_path).append(
            {
                "type": "review_decision",
                "case_id": cr.case.case_id,
                "decision": dec.decision,
                "approver": dec.approver,
                "system_recommendation": state["recommendation"],
                "signed": False,
            }
        )
        engine.emit("review_recorded", decision=dec.decision, approver=dec.approver, signed=False)
        return {
            "visits": visits,
            "review": {
                "decision": dec.decision,
                "approver": dec.approver,
                "note_ref": note_ref,
                "signed": False,
            },
        }

    async def finalize(state: CaseState, runtime: Any) -> dict:
        visits = engine.step("finalize", state, runtime)
        cr = engine.cr(state)
        lead = engine.finished_lead(state)
        fs = engine.read(state, state["failsafe_ref"], "failsafe")
        cr.memory = cr._seal_memory()  # a sealed case stays sealed: no-op on retry
        report = cr._report(
            lead,
            datetime.fromisoformat(state["started_at"]),
            decided=(
                fs["open_issues"],
                fs["triage"],
                fs["draft_saved"],
                state["recommendation"],
                state["recommendation_source"],
            ),
        )  # anchors the audit head (keyed by log, seq, hash: a retry does not anchor twice)
        report["workflow"] = {
            "engine": "langgraph",
            "thread_id": state["case_id"],
            "checkpointer": str(engine.db_path),
            "review_mode": state["review_mode"],
            "review": state.get("review"),
            "epochs": state.get("epoch"),
            "visits": visits,
        }
        if engine.fault is not None:
            engine.fault("finalize:after_anchor")
        result = cr.write_report(report)
        # memory v2 case close, after report.json (the episode pins its hash); idempotent
        cr.close_case(
            review_mode=state["review_mode"], decision=(state.get("review") or {}).get("decision")
        )
        ref = H.FileRef(
            path="report.json",
            sha256=H._sha256(result.report_path.read_bytes()),
        ).model_dump()
        return {"visits": visits, "phase": "finalized", "report_ref": ref}

    g = StateGraph(CaseState)
    g.add_node("open_case", open_case, retry_policy=det_retry)
    g.add_node("triage", triage, retry_policy=det_retry)
    g.add_node("investigate", investigate)
    g.add_node("obligations", obligations)
    g.add_node("draft", draft)
    g.add_node("check", check, retry_policy=det_retry)
    g.add_node("verify", verify)
    g.add_node("revise", revise)
    g.add_node("vendor_screen", vendor_screen)
    g.add_node("failsafe", failsafe, retry_policy=det_retry)
    g.add_node("recommend", recommend, retry_policy=det_retry)
    g.add_node("human_review", human_review)
    g.add_node("finalize", finalize, retry_policy=det_retry)

    g.add_edge(START, "open_case")
    g.add_edge("open_case", "triage")
    g.add_edge("triage", "investigate")

    def after_investigate(s: Mapping[str, Any]) -> str:
        if s.get("obligations_epoch") != s.get("epoch"):
            return "obligations"  # mandatory, once per epoch, before the first draft
        return "draft" if s.get("phase") == "writer" else "vendor_screen"

    g.add_conditional_edges(
        "investigate", after_investigate, ["obligations", "draft", "vendor_screen"]
    )
    g.add_conditional_edges(
        "obligations",
        lambda s: {"writer": "draft", "restart": "investigate"}.get(
            s.get("phase"), "vendor_screen"
        ),
        ["draft", "investigate", "vendor_screen"],
    )
    g.add_edge("vendor_screen", "failsafe")
    g.add_conditional_edges(
        "draft", lambda s: "check" if s.get("phase") == "drafted" else "investigate",
        ["check", "investigate"],
    )  # fmt: skip
    g.add_conditional_edges(
        "check", lambda s: "verify" if s.get("phase") == "checked" else "investigate",
        ["verify", "investigate"],
    )  # fmt: skip
    g.add_conditional_edges(
        "verify", lambda s: "revise" if s.get("phase") == "needs_revision" else "investigate",
        ["revise", "investigate"],
    )  # fmt: skip
    g.add_conditional_edges(
        "revise", lambda s: "check" if s.get("phase") == "drafted" else "investigate",
        ["check", "investigate"],
    )  # fmt: skip
    g.add_edge("failsafe", "recommend")
    g.add_conditional_edges(
        "recommend",
        lambda s: "finalize" if s.get("review_mode", "none") == "none" else "human_review",
        ["human_review", "finalize"],
    )
    g.add_edge("human_review", "finalize")
    g.add_edge("finalize", END)
    return g


def _valid(model: type[Any], data: Any) -> bool:
    try:
        model.model_validate(data)
    except Exception:
        return False
    return True
