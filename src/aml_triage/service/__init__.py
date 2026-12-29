"""The analyst workspace backend (v3 piece #3; docs/workspace-app.md).

``create_app(RunManager(runner, AlertQueue.load(), store))`` gives a Starlette app with the
ML-ranked queue, one-at-a-time investigation runs and an AG-UI-shaped SSE event stream per run
(``mailo-events/1``, schema in ``events.py``).
"""

from aml_triage.service.alert_queue import AlertQueue
from aml_triage.service.app import create_app
from aml_triage.service.runners import GraphRunner, ReplayRunner
from aml_triage.service.runs import RunContext, RunManager, RunOutcome

__all__ = [
    "AlertQueue",
    "GraphRunner",
    "ReplayRunner",
    "RunContext",
    "RunManager",
    "RunOutcome",
    "create_app",
]
