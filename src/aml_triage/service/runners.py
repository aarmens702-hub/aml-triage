"""Runners behind ``run_investigation(alert_id, on_event, ctx)``.

- :class:`ReplayRunner` (default until the workflow graph is wired): replays a recorded real case
  bundle from ``ui/public/cases/`` as live events, with the recorded timing compressed. It calls
  no model. If the alert has no recording, it replays the default recording and says so
  (``run_started.replay_of``), so the workspace never pretends a replay is this alert's result.
- :class:`GraphRunner`: wraps ``aml_triage.workflow.GraphEngine``. ``GraphEngine.start`` and
  ``resume`` take an ``on_event`` keyword, and the runner passes the service's ``on_event``
  straight through (steps, agents, tool calls with allow-listed args and ledger records, review,
  report). An engine without that keyword falls back to tailing the case's hash-chained
  ``audit.jsonl`` (``events.from_audit_record``). **Crash resume:** when the alert already has a
  case whose graph stopped part-way (the process died, or the service restarted while it ran or
  waited for review), the run continues that case with ``engine.resume(case_id)`` instead of
  opening a new one.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from aml_triage.service import events as ev
from aml_triage.service.runs import OnEvent, RunContext, RunOutcome, new_id

REPO = Path(__file__).resolve().parents[3]
DEFAULT_CASES = REPO / "ui" / "public" / "cases"

WRITER_ROLES = {
    "report_writer": "draft",
    "verifier": "verify",
    "case_lead:duty-check": "obligations",
    "case_lead:vendor-screen": "vendor_screen",
}
DUTY_CHECK_AGENT = "case_lead:duty-check"


def _role_step(agent_id: str | None) -> str:
    return WRITER_ROLES.get(str(agent_id or ""), "investigate")


def obligations_from_facts(facts: Mapping[str, Any]) -> dict[str, Any]:
    """The live duty-check counts from a case's signed ``case_facts.json`` (written right after
    the duty check): enough for the live view until the case file carries the full block."""
    checked = facts.get("duties_checked") is True
    n_open = facts.get("open_duties")
    n_human = facts.get("needs_human")
    out: dict[str, Any] = {"ran": checked, "duties_checked": checked}
    if isinstance(n_open, int):
        out["open_duties"] = n_open
    if isinstance(n_human, int):
        out["needs_human_count"] = n_human
    if isinstance(facts.get("n_data_warnings"), int):
        out["n_data_warnings"] = facts["n_data_warnings"]
    if not checked:
        out["status"] = "not_checked"
    elif isinstance(n_open, int) and n_open > 0:
        out["status"] = "obligations_found"
    return out


class ReplayRunner:
    """Replays recorded bundles as ``mailo-events/1``. ``speed`` scales the recorded gaps
    (0 = no waiting, for tests); each gap is capped at ``max_gap_s``."""

    name = "replay"

    def __init__(
        self,
        cases_dir: Path | str = DEFAULT_CASES,
        *,
        speed: float = 4.0,
        max_gap_s: float = 1.5,
        review: str = "none",
        include_fixture: bool = False,
    ):
        if review not in ("none", "optional", "required"):
            raise ValueError("review must be none, optional or required")
        self.cases_dir = Path(cases_dir)
        self.speed = speed
        self.max_gap_s = max_gap_s
        self.review = review
        self.bundles: dict[str, dict[str, Any]] = {}
        self.default: str | None = None
        idx_f = self.cases_dir / "index.json"
        entries = json.loads(idx_f.read_text()).get("cases", []) if idx_f.exists() else []
        for e in entries:
            if e.get("fixture") and not include_fixture:
                continue
            f = self.cases_dir / str(e.get("file", ""))
            if not f.is_file():
                continue
            b = json.loads(f.read_text())
            cid = str(e["case_id"])
            self.bundles[cid] = b
            if e.get("default") or self.default is None:
                self.default = cid
        if not self.bundles:
            raise FileNotFoundError(f"no recorded case bundles in {self.cases_dir}")

    def recorded_alerts(self) -> dict[int, str]:
        out: dict[int, str] = {}
        for cid, b in self.bundles.items():
            tx = (b.get("case") or {}).get("alert", {}).get("tx_id")
            if tx is not None:
                out[int(tx)] = cid
        return out

    def _pick(self, alert_tx: int) -> str:
        return self.recorded_alerts().get(int(alert_tx)) or str(self.default)

    def replay_of_for(self, alert_tx: int) -> str:
        return self._pick(alert_tx)

    async def _gap(self, dt_ms: float | None) -> None:
        if self.speed <= 0:
            await asyncio.sleep(0)
            return
        dt = max(0.0, float(dt_ms or 0.0)) / 1000.0 / self.speed
        await asyncio.sleep(min(self.max_gap_s, dt))

    async def __call__(self, alert_id: int, on_event: OnEvent, ctx: RunContext) -> RunOutcome:
        src_id = self._pick(ctx.alert_tx)
        src = self.bundles[src_id]
        bundle = json.loads(json.dumps(src))  # deep copy
        case_id = new_id("case")
        c = bundle["case"]
        c["case_id"] = case_id
        c["created_at"] = None
        report = bundle.get("report") or {}
        trace = bundle.get("trace") or {}
        agents = {a.get("agent_id"): a for a in trace.get("agents") or []}
        txs = {t["tx_id"]: t for t in (bundle.get("graph") or {}).get("transactions") or []}

        def step(name: str, status: str | None = None) -> None:
            if status is None:
                on_event({"type": "step_started", "step": name, "visit": 1, "attempt": 1})
            else:
                on_event(
                    {
                        "type": "step_finished",
                        "step": name,
                        "visit": 1,
                        "attempt": 1,
                        "status": status,
                    }
                )

        step("open_case")
        await self._gap(400)
        on_event(
            {
                "type": "case_opened",
                "case_id": case_id,
                "case": {
                    "alert": c.get("alert"),
                    "accounts": c.get("accounts"),
                    "triage": c.get("triage"),
                },
            }
        )
        step("open_case", "ok")
        step("triage")
        await self._gap(400)
        step("triage", "ok")

        current = "investigate"
        step(current)
        last_t = 0.0
        n_drafts = 0
        for e in sorted(trace.get("events") or [], key=lambda x: (x.get("t_ms") or 0, x["idx"])):
            await self._gap((e.get("t_ms") or 0.0) - last_t)
            last_t = e.get("t_ms") or last_t
            kind = e.get("kind")
            agent = e.get("target") if kind in ("agent_start", "delegation") else e.get("agent_id")
            want = _role_step(agent) if kind in ("agent_start", "delegation") else current
            if kind in ("agent_start", "delegation") and want == "draft":
                want = "revise" if n_drafts else "draft"  # the writer's second run revises
                n_drafts += 1
            if want != current:
                step(current, "ok")
                if current in ("draft", "revise"):
                    step("check")
                    step("check", "ok")
                current = want
                step(current)
            if kind in ("agent_start", "delegation"):
                a = agents.get(e.get("target"), {})
                on_event(
                    {
                        "type": "agent_started",
                        "agent_id": e.get("target"),
                        "role": a.get("role") or e.get("target"),
                        "parent": a.get("parent"),
                        "chain": e.get("chain") or a.get("chain"),
                        "token": e.get("token") or a.get("token"),
                    }
                )
            elif kind == "tool_call":
                records = [
                    {
                        "tx_id": t["tx_id"],
                        "timestamp": t.get("timestamp"),
                        "from_account": t.get("from"),
                        "to_account": t.get("to"),
                        "amount_paid": t.get("amount_paid"),
                        "payment_currency": t.get("payment_currency"),
                        "amount_received": t.get("amount_received"),
                        "receiving_currency": t.get("receiving_currency"),
                        "payment_format": t.get("payment_format"),
                    }
                    for i in e.get("returned_tx_ids") or []
                    if (t := txs.get(i)) is not None
                ]
                on_event(
                    {
                        **{k: e.get(k) for k in ev.FIELDS["tool_call"]},
                        "type": "tool_call",
                        "rule": None,
                        "records": records,
                    }
                )
            elif kind == "agent_end":
                on_event(
                    {
                        "type": "agent_finished",
                        "agent_id": e.get("agent_id"),
                        "chain": e.get("chain"),
                        "status": e.get("status") or "OK",
                    }
                )
                if e.get("agent_id") == DUTY_CHECK_AGENT and c.get("obligations"):
                    on_event({"type": "report_updated", "obligations": c["obligations"]})
                elif e.get("agent_id") == "report_writer":
                    on_event(
                        {
                            "type": "report_updated",
                            "narrative_md": report.get("narrative_md", ""),
                            "citations": report.get("citations", []),
                        }
                    )
                elif e.get("agent_id") == "verifier":
                    on_event(
                        {
                            "type": "report_updated",
                            "checks": report.get("checks", []),
                            "verifier": report.get("verifier"),
                            "typology": c.get("typology"),
                        }
                    )
        step(current, "ok")
        for name in ("failsafe", "recommend"):
            step(name)
            await self._gap(300)
            step(name, "ok")
        on_event(
            {
                "type": "report_updated",
                "narrative_md": report.get("narrative_md", ""),
                "citations": report.get("citations", []),
                "checks": report.get("checks", []),
                "verifier": report.get("verifier"),
                "typology": c.get("typology"),
                "open_issues": c.get("open_issues", []),
                "recommendation": c.get("recommendation"),
            }
        )
        if self.review != "none":
            step("human_review")
            decision = await ctx.wait_for_review(
                {
                    "recommendation": c.get("recommendation"),
                    "recommendation_source": "replay",
                    "n_open_issues": len(c.get("open_issues") or []),
                    "review_mode": self.review,
                }
            )
            step("human_review", "ok")
            c.setdefault("review", None)
            c["review"] = {
                "decision": decision["decision"],
                "approver": decision["approver"],
                "signed": False,
            }
        step("finalize")
        await self._gap(300)
        step("finalize", "ok")
        return RunOutcome(case_id=case_id, bundle=bundle)


class GraphRunner:
    """Adapter for the LangGraph workflow (agent C). Real model runs: opt-in only."""

    name = "graph"

    def __init__(
        self,
        engine: Any,
        cases_root: Path | str,
        *,
        poll_s: float = 0.4,
        policies: Mapping[str, str] | None = None,
        resume_unfinished: bool = True,
    ):
        self.engine = engine
        self.review = getattr(engine, "review", "none")
        self.cases_root = Path(cases_root)
        self.poll_s = poll_s
        self.policies = dict(policies or {})
        self.resume_unfinished = resume_unfinished

    def _cases_of(self, alert_id: int) -> list[str]:
        """Case ids opened for this alert, oldest first, from the orchestrator's private case
        index (the internal alert id never leaves this process)."""
        index = self.cases_root / "case_index.jsonl"
        out: list[str] = []
        if not index.exists():
            return out
        for line in index.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("alert_id") == int(alert_id) and rec.get("case_id") not in out:
                out.append(str(rec["case_id"]))
        return out

    async def unfinished_case(self, alert_id: int) -> str | None:
        """The newest case of this alert whose graph has a pending node (crash or restart)."""
        if not self.resume_unfinished or not hasattr(self.engine, "state"):
            return None
        db = getattr(self.engine, "db_path", None)
        if db is not None and not Path(db).exists():
            return None
        for case_id in reversed(self._cases_of(alert_id)):
            if (self.cases_root / case_id / "report.json").exists():
                continue
            try:
                st = await self.engine.state(case_id)
            except Exception:
                continue
            if getattr(st, "next", ()):
                return case_id
        return None

    def _accepts_on_event(self, fn: Any) -> bool:
        try:
            return "on_event" in inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False

    async def __call__(self, alert_id: int, on_event: OnEvent, ctx: RunContext) -> RunOutcome:
        direct = self._accepts_on_event(self.engine.start)
        before = {p.name for p in self.cases_root.glob("case-*")} if not direct else set()
        on_event = self._with_obligations(on_event)
        kw = {"on_event": on_event} if direct else {}
        pending = await self.unfinished_case(alert_id)
        if pending is not None:  # crash resume: continue the case from its last checkpoint
            case_json = self.cases_root / pending / "case.json"
            try:
                on_event(case_opened_event(json.loads(case_json.read_text()), pending))
            except (OSError, json.JSONDecodeError):
                on_event({"type": "case_opened", "case_id": pending})
            kw = {"on_event": on_event} if self._accepts_on_event(self.engine.resume) else {}
            task = asyncio.create_task(self.engine.resume(pending, None, **kw))
        else:
            task = asyncio.create_task(self.engine.start(alert_id, **kw))
        tail = _AuditTail(self.cases_root, before, on_event, self.policies)
        while True:
            while not task.done():
                if not direct:
                    tail.poll()
                await asyncio.sleep(self.poll_s)
            if not direct:
                tail.poll()
            res = task.result()
            if getattr(res, "status", "finished") == "awaiting_review":
                decision = await ctx.wait_for_review(dict(res.review_request or {}))
                kw2 = {"on_event": on_event} if self._accepts_on_event(self.engine.resume) else {}
                task = asyncio.create_task(self.engine.resume(res.case_id, decision, **kw2))
                continue
            tail.close()
            case_dir = getattr(getattr(res, "result", None), "case_dir", None)
            return RunOutcome(
                case_id=res.case_id,
                case_dir=Path(case_dir) if case_dir else self.cases_root / res.case_id,
            )

    def _with_obligations(self, on_event: OnEvent) -> OnEvent:
        """Pass events through; after the duty check's ``agent_finished``, add a
        ``report_updated`` with its counts from the case's ``case_facts.json`` (the engine's own
        ``report_updated`` comes only at the end)."""
        state: dict[str, Any] = {"case_id": None}

        def emit(e: dict[str, Any]) -> None:
            on_event(e)
            if e.get("type") == "case_opened":
                state["case_id"] = e.get("case_id")
            elif e.get("type") == "agent_finished" and e.get("agent_id") == DUTY_CHECK_AGENT:
                cid = state["case_id"]
                f = self.cases_root / str(cid) / "case_facts.json" if cid else None
                try:
                    facts = json.loads(f.read_text()) if f is not None else None
                except (OSError, json.JSONDecodeError):
                    facts = None
                if isinstance(facts, Mapping):
                    obl = obligations_from_facts(facts)
                    on_event({"type": "report_updated", "obligations": obl})

        return emit


def case_opened_event(case: Mapping[str, Any], case_id: str) -> dict[str, Any]:
    """``case_opened`` from a case.json (the service cleans it: allow-listed fields only)."""
    alert = case.get("alert") or {}
    return {
        "type": "case_opened",
        "case_id": case.get("case_id") or case_id,
        "case": {
            "alert": {
                "tx_id": alert.get("tx_id"),
                "timestamp": alert.get("timestamp"),
                "from_account": alert.get("from_account"),
                "to_account": alert.get("to_account"),
                "amount": alert.get("amount_paid", alert.get("amount")),
                "currency": alert.get("payment_currency", alert.get("currency")),
                "payment_format": alert.get("payment_format"),
            },
            "accounts": case.get("accounts") or case.get("case_accounts") or [],
            "triage": case.get("triage") or {},
        },
    }


class _AuditTail:
    """Follows the new case folder's audit.jsonl and turns records into events."""

    def __init__(
        self, root: Path, before: set[str], on_event: OnEvent, policies: Mapping[str, str]
    ):
        self.root, self.before, self.on_event, self.policies = root, before, on_event, policies
        self.dir: Path | None = None
        self.offset = 0
        self.opened = False
        self.step: dict[str, Any] | None = None

    def poll(self) -> None:
        if self.dir is None:
            new = [p for p in self.root.glob("case-*") if p.name not in self.before and p.is_dir()]
            if not new:
                return
            self.dir = max(new, key=lambda p: p.stat().st_mtime)
        if not self.opened and (self.dir / "case.json").exists():
            try:
                case = json.loads((self.dir / "case.json").read_text())
            except json.JSONDecodeError:
                case = None
            if case is not None:
                self.opened = True
                self.on_event(case_opened_event(case, self.dir.name))
        audit = self.dir / "audit.jsonl"
        if not audit.exists():
            return
        with audit.open("rb") as f:
            f.seek(self.offset)
            chunk = f.read()
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        self.offset += end + 1
        for line in chunk[: end + 1].decode("utf-8", "replace").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            for e in ev.from_audit_record(rec, self.policies):
                if e["type"] == "step_started":
                    self._finish_step()
                    self.step = e
                self.on_event(e)

    def _finish_step(self) -> None:
        if self.step is not None:
            s = self.step
            self.on_event(
                {
                    "type": "step_finished",
                    "step": s["step"],
                    "visit": s.get("visit"),
                    "attempt": s.get("attempt"),
                    "status": "ok",
                }
            )
            self.step = None

    def close(self) -> None:
        self._finish_step()
