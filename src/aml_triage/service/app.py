"""The workspace backend: a Starlette app (docs/workspace-app.md).

``create_app(manager)`` serves the JSON API under ``/api`` and, when ``ui_dist`` is given and
built, the UI at ``/``. Bind it to 127.0.0.1 only (scripts/serve.py does).
"""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from aml_triage.service import events as ev
from aml_triage.service.decisions import DecisionLog
from aml_triage.service.runs import RunManager

REPO = Path(__file__).resolve().parents[3]
DEFAULT_RECORDED = REPO / "ui" / "public" / "cases"
MAX_PAGE = 500
KEEPALIVE_S = 15.0
_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")


def _err(status: int, msg: str) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=status)


def _int(v: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _recorded_index(recorded: Path | None) -> list[dict[str, Any]]:
    if recorded is None or not (recorded / "index.json").exists():
        return []
    try:
        entries = json.loads((recorded / "index.json").read_text()).get("cases", [])
    except (OSError, json.JSONDecodeError):
        return []
    return [e for e in entries if isinstance(e, dict) and _ID_RE.match(str(e.get("case_id", "")))]


def create_app(
    manager: RunManager,
    *,
    ui_dist: Path | str | None = None,
    recorded: Path | str | None = DEFAULT_RECORDED,
) -> Starlette:
    recorded_dir = Path(recorded) if recorded else None
    decisions = DecisionLog(Path(manager.store) / "decisions.jsonl")

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        await manager.start()
        try:
            yield
        finally:
            await manager.stop()

    async def health(request: Request) -> Response:
        return JSONResponse(
            {
                "ok": True,
                "service": "mailo-workspace",
                "events_schema": ev.SCHEMA,
                "runner": getattr(manager.runner, "name", "custom"),
                "review": manager.review,
                "busy": manager.busy,
                "queued": sum(1 for r in manager.runs.values() if r.status == "queued"),
                "n_alerts": len(manager.queue.items),
            }
        )

    async def queue(request: Request) -> Response:
        q = manager.queue
        limit = _int(request.query_params.get("limit"), 50, 1, MAX_PAGE)
        offset = _int(request.query_params.get("offset"), 0, 0, max(0, len(q.items)))
        items = []
        recorded_for = getattr(manager.runner, "recorded_alerts", lambda: {})()
        states = decisions.states()
        by_alert = decisions.states_by_alert()
        for it in q.items[offset : offset + limit]:
            st = manager.status_of(int(it["alert_tx"])) or {}
            dec = states.get(str(st.get("case_id"))) or by_alert.get(int(it["alert_tx"])) or {}
            items.append(
                {
                    **it,
                    "status": st.get("status", "new"),
                    "run_id": st.get("run_id"),
                    "case_id": st.get("case_id"),
                    "recorded": int(it["alert_tx"]) in recorded_for,
                    "decision": (dec.get("decision") or {}).get("decision"),
                    "assignee": dec.get("assignee"),
                }
            )
        return JSONResponse(
            {
                "items": items,
                "total": len(q.items),
                "offset": offset,
                "limit": limit,
                "columns": {"calibrated_probability": q.has_calibrated, "reasons": q.has_reasons},
            }
        )

    async def start_investigation(request: Request) -> Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _err(400, 'body must be JSON: {"alert_tx": <int>}')
        raw = body.get("alert_tx") if isinstance(body, dict) else None
        if isinstance(raw, bool) or not isinstance(raw, int | str):
            return _err(400, "alert_tx (the alert's opaque tx id) is required")
        try:
            alert_tx = int(raw)
        except ValueError:
            return _err(400, "alert_tx must be an integer")
        try:
            run, created = manager.submit(alert_tx)
        except KeyError:
            return _err(404, f"alert tx {alert_tx} is not in the triage queue")
        return JSONResponse(run.public(), status_code=202 if created else 200)

    async def list_runs(request: Request) -> Response:
        runs = sorted(manager.runs.values(), key=lambda r: r.created_at, reverse=True)
        return JSONResponse({"runs": [r.public() for r in runs]})

    async def get_run(request: Request) -> Response:
        run = manager.find(request.path_params["key"])
        if run is None:
            return _err(404, "no such run")
        return JSONResponse(run.public())

    async def run_events(request: Request) -> Response:
        run = manager.find(request.path_params["key"])
        if run is None:
            return _err(404, "no such run or case")
        after = request.headers.get("last-event-id", request.query_params.get("after", "-1"))
        after_n = _int(after, -1, -1, 10**9)

        async def stream():
            yield "retry: 2000\n\n"
            async for e in manager.subscribe(run, after_n, keepalive_s=KEEPALIVE_S):
                if e is None:
                    yield ": keepalive\n\n"
                    continue
                yield f"id: {e['seq']}\ndata: {json.dumps(e, separators=(',', ':'))}\n\n"

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def list_cases(request: Request) -> Response:
        cases: list[dict[str, Any]] = []
        for r in sorted(manager.runs.values(), key=lambda r: r.created_at, reverse=True):
            if r.status == "case_file_ready" and r.case_id:
                cases.append(
                    {
                        "case_id": r.case_id,
                        "source": "workspace",
                        "run_id": r.run_id,
                        "alert_tx": r.alert_tx,
                        "recommendation": r.recommendation,
                        "replay_of": r.replay_of,
                        "finished_at": r.public()["finished_at"],
                    }
                )
        for e in _recorded_index(recorded_dir):
            cases.append(
                {
                    "case_id": e["case_id"],
                    "source": "fixture" if e.get("fixture") else "recorded",
                    "run_id": None,
                    "alert_tx": e.get("alert_tx"),
                    "recommendation": ev.safe_recommendation(e.get("recommendation")),
                    "typology": e.get("typology"),
                    "replay_of": None,
                    "finished_at": e.get("generated_at"),
                }
            )
        states = decisions.states()
        for c in cases:
            st = states.get(c["case_id"]) or {}
            c["decision"] = (st.get("decision") or {}).get("decision")
            c["assignee"] = st.get("assignee")
        return JSONResponse({"cases": cases})

    def find_bundle(cid: str) -> dict[str, Any] | None:
        bundle = manager.case_bundle(cid)
        if bundle is None:
            for e in _recorded_index(recorded_dir):
                if e["case_id"] == cid and recorded_dir is not None:
                    f = (recorded_dir / str(e.get("file", ""))).resolve()
                    if f.parent == recorded_dir.resolve() and f.is_file():
                        bundle = json.loads(f.read_text())
                    break
        return bundle

    async def get_case(request: Request) -> Response:
        cid = request.path_params["case_id"]
        if not _ID_RE.match(cid):
            return _err(404, "no such case")
        bundle = find_bundle(cid)
        if bundle is None:
            run = manager.find(cid)
            if run is not None and not run.done:
                return _err(409, f"case {cid} is still {run.status}; follow its events")
            return _err(404, "no such case")
        if ev.find_forbidden(bundle):
            return _err(500, "case bundle failed the label check; not served")
        return JSONResponse(bundle)

    async def case_decisions(request: Request) -> Response:
        """GET: the analyst's decisions on a case file; POST: record one (docs/workspace-app.md)."""
        cid = request.path_params["case_id"]
        if not _ID_RE.match(cid):
            return _err(404, "no such case")
        bundle = find_bundle(cid)
        if bundle is None:
            return _err(404, "no such case file")
        if request.method == "POST":
            try:
                body = await request.json()
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _err(400, "body must be JSON")
            if not isinstance(body, dict):
                return _err(400, "body must be a JSON object")
            case = bundle.get("case") or {}
            try:
                decisions.record(
                    cid,
                    decision=body.get("decision"),
                    analyst=body.get("analyst"),
                    note=body.get("note", ""),
                    alert_tx=(case.get("alert") or {}).get("tx_id"),
                    draft_recommendation=ev.safe_recommendation(case.get("recommendation")),
                )
            except ValueError as exc:
                return _err(400, str(exc))
        records = decisions.records(cid)
        return JSONResponse(
            {
                "case_id": cid,
                **decisions.state(cid),
                "records": [
                    {k: r.get(k) for k in ("seq", "ts", "decision", "analyst", "note")}
                    for r in records
                ],
                "log_verified": decisions.verified(),
            }
        )

    async def review(request: Request) -> Response:
        if manager.review == "none":
            return _err(409, "review is off (review = none)")
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _err(400, "body must be JSON")
        if not isinstance(body, dict):
            return _err(400, "body must be a JSON object")
        try:
            run = await manager.submit_review(request.path_params["key"], body)
        except KeyError:
            return _err(404, "no such run")
        except RuntimeError as exc:
            return _err(409, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))
        return JSONResponse(run.public())

    routes: list[Any] = [
        Route("/api/health", health),
        Route("/api/queue", queue),
        Route("/api/investigations", start_investigation, methods=["POST"]),
        Route("/api/runs", list_runs),
        Route("/api/runs/{key}", get_run),
        Route("/api/runs/{key}/events", run_events),
        Route("/api/runs/{key}/review", review, methods=["POST"]),
        Route("/api/cases", list_cases),
        Route("/api/cases/{case_id}", get_case),
        Route("/api/cases/{case_id}/decisions", case_decisions, methods=["GET", "POST"]),
        Route("/api/cases/{key}/events", run_events),
    ]
    if ui_dist is not None and Path(ui_dist).is_dir():
        routes.append(Mount("/", StaticFiles(directory=str(ui_dist), html=True), name="ui"))
    return Starlette(routes=routes, lifespan=lifespan)
