"""Investigation runs: a one-at-a-time worker, per-run event history and live fan-out.

The 8 GB laptop runs one investigation at a time. ``RunManager.submit`` puts a run on an
asyncio queue; a single worker task takes runs in order, calls the injected runner and publishes
its events (cleaned by ``events.clean_payload``) to every subscriber. History is kept in memory
and appended to ``<store>/runs/<run_id>/events.jsonl``; finished case bundles go to
``<store>/cases/<case_id>.json``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from aml_triage.service import events as ev
from aml_triage.service.alert_queue import AlertQueue

OnEvent = Callable[[Mapping[str, Any]], None]
APPROVER_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,64}$")
ACTIVE = ("queued", "running", "awaiting_review")


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(t: datetime | None) -> str | None:
    return t.isoformat().replace("+00:00", "Z") if t else None


def new_id(prefix: str) -> str:
    return f"{prefix}-{_now().strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"


@dataclass
class RunOutcome:
    """What a runner returns: the case id and either a finished bundle or the case folder
    (exported with ``scripts/export_case.py``'s ``build_bundle``)."""

    case_id: str
    bundle: dict[str, Any] | None = None
    case_dir: Path | None = None


@dataclass
class RunContext:
    """Passed to the runner next to ``on_event``."""

    run_id: str
    alert_tx: int
    wait_for_review: Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]]


class Runner(Protocol):
    """``run_investigation(alert_id, on_event, ctx)``. ``alert_id`` is the internal id the
    orchestrator takes (the ``edge_id``); it must not appear in any event (the service masks it
    anyway). ``on_event`` is a plain function and is safe to call from any thread."""

    name: str
    review: str

    async def __call__(self, alert_id: int, on_event: OnEvent, ctx: RunContext) -> RunOutcome: ...


@dataclass
class Run:
    run_id: str
    alert_tx: int
    status: str = "queued"  # queued | running | awaiting_review | case_file_ready | error
    created_at: datetime = field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    case_id: str | None = None
    recommendation: str | None = None
    replay_of: str | None = None
    error: str | None = None
    review_request: dict[str, Any] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    _changed: asyncio.Event | None = field(default=None, repr=False)
    _review: asyncio.Future | None = field(default=None, repr=False)

    @property
    def done(self) -> bool:
        return self.status in ("case_file_ready", "error")

    def public(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "alert_tx": self.alert_tx,
            "status": self.status,
            "case_id": self.case_id,
            "recommendation": self.recommendation,
            "replay_of": self.replay_of,
            "error": self.error,
            "created_at": _iso(self.created_at),
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at),
            "n_events": len(self.events),
            "n_dropped_events": len(self.dropped),
            "review_request": self.review_request,
        }


def _load_export_case() -> Any:
    import importlib.util

    path = Path(__file__).resolve().parents[3] / "scripts" / "export_case.py"
    spec = importlib.util.spec_from_file_location("_mailo_export_case", path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RunManager:
    def __init__(
        self,
        runner: Runner,
        queue: AlertQueue,
        store: Path | str,
        *,
        review_timeout_s: float | None = None,
        tx_parquet: Path | None = None,
    ):
        self.runner = runner
        self.queue = queue
        self.store = Path(store)
        self.review_timeout_s = review_timeout_s
        self.tx_parquet = tx_parquet
        self.runs: dict[str, Run] = {}
        self._pending: asyncio.Queue[Run] | None = None
        self._worker: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: int | None = None
        self._lock = threading.Lock()
        self.busy = False

    @property
    def review(self) -> str:
        return getattr(self.runner, "review", "none") or "none"

    # -- lifecycle -------------------------------------------------------------------------------

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._loop_thread = threading.get_ident()
        self._pending = asyncio.Queue()
        (self.store / "runs").mkdir(parents=True, exist_ok=True)
        (self.store / "cases").mkdir(parents=True, exist_ok=True)
        self._load_history()
        self._worker = asyncio.create_task(self._work(), name="mailo-run-worker")

    async def stop(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._worker
        self._worker = None

    def _load_history(self) -> None:
        """Reload finished runs from disk; runs cut off by a restart become errors."""
        for d in sorted((self.store / "runs").glob("run-*")):
            meta_f = d / "run.json"
            if not meta_f.exists():
                continue
            try:
                meta = json.loads(meta_f.read_text())
                evs = (
                    [
                        json.loads(line)
                        for line in (d / "events.jsonl").read_text().splitlines()
                        if line.strip()
                    ]
                    if (d / "events.jsonl").exists()
                    else []
                )
            except (OSError, json.JSONDecodeError):
                continue
            run = Run(run_id=meta["run_id"], alert_tx=int(meta["alert_tx"]))
            run.status = meta.get("status", "error")
            run.case_id = meta.get("case_id")
            run.recommendation = meta.get("recommendation")
            run.replay_of = meta.get("replay_of")
            run.error = meta.get("error")
            for k in ("created_at", "started_at", "finished_at"):
                if meta.get(k):
                    setattr(run, k, datetime.fromisoformat(meta[k].replace("Z", "+00:00")))
            run.events = evs
            run._changed = asyncio.Event()
            self.runs[run.run_id] = run
            if not run.done:
                self._publish(
                    run,
                    {"type": "run_error", "message": "the service restarted during this run"},
                    service=True,
                )
                run.status, run.error = "error", "the service restarted during this run"
                self._save_meta(run)

    # -- API used by the app ---------------------------------------------------------------------

    def submit(self, alert_tx: int) -> tuple[Run, bool]:
        """Queue an investigation. Returns (run, created); an active run for the same alert is
        returned instead of a second one."""
        if self._pending is None:
            raise RuntimeError("RunManager.start() was not awaited")
        alert_tx = int(alert_tx)
        if self.queue.get(alert_tx) is None or self.queue.internal_alert_id(alert_tx) is None:
            raise KeyError(alert_tx)
        for r in self.runs.values():
            if r.alert_tx == alert_tx and r.status in ACTIVE:
                return r, False
        run = Run(run_id=new_id("run"), alert_tx=alert_tx)
        run._changed = asyncio.Event()
        self.runs[run.run_id] = run
        # runs ahead of this one: the one being worked on plus the queued ones (0 = starts now)
        position = sum(1 for r in self.runs.values() if r.status in ACTIVE) - 1
        self._publish(
            run, {"type": "run_queued", "position": position, "alert_tx": alert_tx}, service=True
        )
        self._save_meta(run)
        self._pending.put_nowait(run)
        return run, True

    def find(self, key: str) -> Run | None:
        """A run by run id or by case id."""
        if key in self.runs:
            return self.runs[key]
        for r in self.runs.values():
            if r.case_id == key:
                return r
        return None

    def status_of(self, alert_tx: int) -> dict[str, Any] | None:
        latest = None
        for r in self.runs.values():
            if r.alert_tx == alert_tx and (latest is None or r.created_at >= latest.created_at):
                latest = r
        if latest is None:
            return None
        return {"status": latest.status, "run_id": latest.run_id, "case_id": latest.case_id}

    def case_bundle(self, case_id: str) -> dict[str, Any] | None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", case_id):
            return None
        f = self.store / "cases" / f"{case_id}.json"
        if not f.exists():
            return None
        return json.loads(f.read_text())

    async def subscribe(
        self, run: Run, after: int = -1, *, keepalive_s: float | None = None
    ) -> AsyncIterator[dict[str, Any] | None]:
        """History after ``after``, then live events; ends after the terminal event. With
        ``keepalive_s``, yields ``None`` when nothing happened for that long."""
        i = max(0, after + 1)
        while True:
            while i < len(run.events):
                e = run.events[i]
                i += 1
                yield e
                if e["type"] in ev.TERMINAL_TYPES:
                    return
            if run.done:
                return
            changed = run._changed
            assert changed is not None
            if keepalive_s is None:
                await changed.wait()
                continue
            try:
                await asyncio.wait_for(changed.wait(), keepalive_s)
            except TimeoutError:
                yield None

    async def submit_review(self, key: str, decision: Mapping[str, Any]) -> Run:
        run = self.find(key)
        if run is None:
            raise KeyError(key)
        if run.status != "awaiting_review" or run._review is None or run._review.done():
            raise RuntimeError("this run is not waiting for a review")
        d = str(decision.get("decision", ""))
        options = (run.review_request or {}).get("options") or []
        if d not in options:
            raise ValueError(f"decision must be one of {options}")
        approver = str(decision.get("approver", ""))
        if not APPROVER_RE.match(approver):
            raise ValueError("approver must match [A-Za-z0-9_.:@-]{1,64}")
        note = str(decision.get("note", ""))[:1000]
        run._review.set_result({"decision": d, "approver": approver, "note": note})
        await asyncio.sleep(0)
        return run

    # -- the worker ------------------------------------------------------------------------------

    async def _work(self) -> None:
        assert self._pending is not None
        while True:
            run = await self._pending.get()
            self.busy = True
            try:
                await self._execute(run)
            finally:
                self.busy = False

    async def _execute(self, run: Run) -> None:
        alert_id = self.queue.internal_alert_id(run.alert_tx)
        run.status, run.started_at = "running", _now()
        self._publish(
            run,
            {
                "type": "run_started",
                "alert_tx": run.alert_tx,
                "review": self.review,
                "runner": getattr(self.runner, "name", "custom"),
                "replay_of": getattr(self.runner, "replay_of_for", lambda _t: None)(run.alert_tx),
            },
            service=True,
        )
        run.replay_of = run.events[-1].get("replay_of")
        self._save_meta(run)

        def on_event(payload: Mapping[str, Any]) -> None:
            if self._loop is not None and threading.get_ident() != self._loop_thread:
                self._loop.call_soon_threadsafe(self._runner_event, run, alert_id, payload)
            else:
                self._runner_event(run, alert_id, payload)

        ctx = RunContext(
            run_id=run.run_id,
            alert_tx=run.alert_tx,
            wait_for_review=lambda req: self._wait_for_review(run, alert_id, req),
        )
        try:
            outcome = await self.runner(int(alert_id), on_event, ctx)
            await asyncio.sleep(0)  # let thread-posted events land first
            bundle = self._bundle_of(outcome, alert_id)
            case_id = str(bundle["case"]["case_id"])
            run.case_id = case_id
            rec = ev.safe_recommendation(bundle["case"].get("recommendation"))
            bundle["case"]["recommendation"] = rec
            (self.store / "cases" / f"{case_id}.json").write_text(json.dumps(bundle))
            run.recommendation = rec
            run.status, run.finished_at = "case_file_ready", _now()
            self._publish(
                run,
                {
                    "type": "run_finished",
                    "status": "case_file_ready",
                    "recommendation": rec,
                    "case_file": f"/api/cases/{case_id}",
                },
                service=True,
            )
        except asyncio.CancelledError:
            run.status, run.error, run.finished_at = "error", "cancelled", _now()
            self._publish(run, {"type": "run_error", "message": "cancelled"}, service=True)
            self._save_meta(run)
            raise
        except Exception as exc:  # noqa: BLE001 - reported to the analyst, not swallowed
            step = next(
                (e.get("step") for e in reversed(run.events) if e["type"] == "step_started"),
                None,
            )
            msg = f"{type(exc).__name__}: {exc}"
            run.status, run.finished_at = "error", _now()
            self._publish(run, {"type": "run_error", "message": msg, "step": step}, service=True)
            run.error = run.events[-1]["message"]
        self._save_meta(run)

    def _bundle_of(self, outcome: RunOutcome, alert_id: int | None) -> dict[str, Any]:
        bundle = outcome.bundle
        if bundle is None:
            if outcome.case_dir is None:
                raise ValueError("the runner returned neither a bundle nor a case folder")
            export = _load_export_case()
            tx = self.tx_parquet if self.tx_parquet and Path(self.tx_parquet).exists() else None
            bundle = export.build_bundle(outcome.case_dir, tx_parquet=tx)
        bad = ev.find_forbidden(bundle)
        if bad:
            raise ValueError(f"case bundle carries forbidden keys at {bad[:3]}")
        if alert_id is not None:
            masked = ev.mask_alert_id(bundle, alert_id)
            if masked != bundle:
                raise ValueError("case bundle mentions the internal alert id")
        if not isinstance(bundle.get("case"), dict) or not bundle["case"].get("case_id"):
            raise ValueError("case bundle has no case.case_id")
        return bundle

    async def _wait_for_review(
        self, run: Run, alert_id: int | None, request: Mapping[str, Any]
    ) -> dict[str, Any]:
        mode = request.get("review_mode") or self.review
        options = ["accept", "escalate", "low_priority"] + (["skip"] if mode == "optional" else [])
        payload = ev.clean_payload(
            {"type": "review_requested", **dict(request), "review_mode": mode, "options": options},
            alert_id=alert_id,
            from_runner=False,
        )
        assert self._loop is not None
        run._review = self._loop.create_future()
        run.review_request = {k: v for k, v in payload.items() if k != "type"}
        run.status = "awaiting_review"
        self._publish(run, payload, service=True)
        self._save_meta(run)
        try:
            if self.review_timeout_s is not None:
                decision = await asyncio.wait_for(run._review, self.review_timeout_s)
            else:
                decision = await run._review
        except TimeoutError:
            # safe default: a missed review escalates, it never lowers priority
            decision = {"decision": "escalate", "approver": "system:review-timeout", "note": ""}
        run.status, run.review_request, run._review = "running", None, None
        self._publish(
            run,
            {
                "type": "review_recorded",
                "decision": decision["decision"],
                "approver": decision["approver"],
                "signed": False,
            },
            service=True,
        )
        self._save_meta(run)
        return dict(decision)

    # -- publishing ------------------------------------------------------------------------------

    def _runner_event(self, run: Run, alert_id: int | None, payload: Mapping[str, Any]) -> None:
        if run.done:
            return
        try:
            clean = ev.clean_payload(payload, alert_id=alert_id, from_runner=True)
        except ev.EventError as exc:
            # a malformed runner event never reaches the stream; it is counted on the run
            run.dropped.append(str(exc)[:200])
            return
        if clean["type"] == "case_opened":
            run.case_id = str(clean["case_id"])
        self._publish(run, clean, service=False)

    def _publish(self, run: Run, payload: Mapping[str, Any], *, service: bool) -> None:
        if service:
            payload = ev.clean_payload(
                payload, alert_id=self.queue.internal_alert_id(run.alert_tx), from_runner=False
            )
        with self._lock:
            t0 = next((e["ts"] for e in run.events if e["type"] == "run_started"), None)
            now = _now()
            t_ms = 0.0
            if t0 is not None:
                t_ms = (now - datetime.fromisoformat(t0.replace("Z", "+00:00"))).total_seconds()
                t_ms = round(t_ms * 1000, 1)
            e = {
                "schema": ev.SCHEMA,
                "seq": len(run.events),
                "run_id": run.run_id,
                "case_id": run.case_id,
                "ts": _iso(now),
                "t_ms": t_ms,
                **payload,
            }
            run.events.append(e)
            d = self.store / "runs" / run.run_id
            d.mkdir(parents=True, exist_ok=True)
            with (d / "events.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(e) + "\n")
        changed = run._changed
        run._changed = asyncio.Event()
        if changed is not None:
            changed.set()

    def _save_meta(self, run: Run) -> None:
        d = self.store / "runs" / run.run_id
        d.mkdir(parents=True, exist_ok=True)
        meta = run.public()
        meta.pop("n_events", None)
        meta.pop("n_dropped_events", None)
        (d / "run.json").write_text(json.dumps(meta, indent=2))
