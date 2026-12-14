"""OpenTelemetry tracing to a local JSONL file (no collector, no external service).

`init_tracing(service_name, path)` builds an SDK `TracerProvider` whose spans are written, one
JSON object per line, by `JsonlSpanExporter`. `span(name, **attrs)` opens a child of the current
span with those attributes.

Each line: {"name", "trace_id", "span_id", "parent_span_id", "kind", "start_time_unix_nano",
"end_time_unix_nano", "status": {"code", "description"}, "attributes", "events", "links",
"resource", "scope"}. IDs are lowercase hex (32 chars for traces, 16 for spans), as in OTLP JSON.

Spans are exported synchronously by default (SimpleSpanProcessor), so a span is on disk when it
ends; pass `batch=True` for a BatchSpanProcessor when throughput matters more.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import Span, Tracer

__all__ = [
    "JsonlSpanExporter",
    "get_tracer",
    "init_tracing",
    "shutdown_tracing",
    "span",
    "span_to_dict",
]

_state_lock = threading.Lock()
_provider: TracerProvider | None = None
_tracer: Tracer | None = None


def _attr_value(v: Any) -> Any:
    """OTel attributes must be str/bool/int/float or homogeneous sequences of them."""
    if isinstance(v, str | bool | int | float):
        return v
    if isinstance(v, Sequence) and not isinstance(v, bytes | bytearray):
        items = list(v)
        if all(isinstance(i, str) for i in items):
            return items
        if all(isinstance(i, bool) for i in items) or all(
            isinstance(i, int | float) and not isinstance(i, bool) for i in items
        ):
            return items
    if v is None:
        return "null"
    return json.dumps(v, sort_keys=True, default=str)


def _attrs(attrs: Mapping[str, Any] | None) -> dict[str, Any]:
    return {str(k): _attr_value(v) for k, v in (attrs or {}).items()}


def _json_attrs(attrs: Mapping[str, Any] | None) -> dict[str, Any]:
    return {k: list(v) if isinstance(v, tuple) else v for k, v in (attrs or {}).items()}


def span_to_dict(s: ReadableSpan) -> dict[str, Any]:
    ctx = s.context
    parent = s.parent
    return {
        "name": s.name,
        "trace_id": format(ctx.trace_id, "032x"),
        "span_id": format(ctx.span_id, "016x"),
        "parent_span_id": format(parent.span_id, "016x") if parent is not None else None,
        "kind": s.kind.name,
        "start_time_unix_nano": s.start_time,
        "end_time_unix_nano": s.end_time,
        "status": {"code": s.status.status_code.name, "description": s.status.description},
        "attributes": _json_attrs(s.attributes),
        "events": [
            {"name": e.name, "time_unix_nano": e.timestamp, "attributes": _json_attrs(e.attributes)}
            for e in s.events
        ],
        "links": [
            {
                "trace_id": format(link.context.trace_id, "032x"),
                "span_id": format(link.context.span_id, "016x"),
                "attributes": _json_attrs(link.attributes),
            }
            for link in s.links
        ],
        "resource": _json_attrs(s.resource.attributes),
        "scope": s.instrumentation_scope.name if s.instrumentation_scope else None,
    }


class JsonlSpanExporter(SpanExporter):
    """Appends finished spans to a JSONL file (one line per span, flock-serialised)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._stopped = False

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        if self._stopped:
            return SpanExportResult.FAILURE
        try:
            data = "".join(json.dumps(span_to_dict(s), default=str) + "\n" for s in spans)
            with self._lock, open(self.path, "a", encoding="utf-8") as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                try:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self._stopped = True

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def init_tracing(
    service_name: str,
    path: Path | str,
    *,
    batch: bool = False,
    set_global: bool = True,
    resource_attributes: Mapping[str, Any] | None = None,
) -> Tracer:
    """Set up tracing to `path` and return a Tracer. The module's `span()` helper uses the
    tracer from the latest call. With `set_global=True` the provider also becomes OTel's global
    provider (OTel allows that only once per process; later calls keep the first global)."""
    global _provider, _tracer
    exporter = JsonlSpanExporter(path)
    resource = Resource.create({SERVICE_NAME: service_name, **_attrs(resource_attributes)})
    provider = TracerProvider(resource=resource)
    processor = BatchSpanProcessor(exporter) if batch else SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)
    tracer = provider.get_tracer("aml_triage")
    with _state_lock:
        old = _provider
        _provider, _tracer = provider, tracer
    if old is not None:
        # The first provider may be OTel's global one (settable once); keep it alive.
        old.force_flush()
        if old is not trace.get_tracer_provider():
            old.shutdown()
    if set_global and not isinstance(trace.get_tracer_provider(), TracerProvider):
        trace.set_tracer_provider(provider)
    return tracer


def get_tracer() -> Tracer:
    """The tracer from the latest `init_tracing`, else OTel's global (possibly no-op) tracer."""
    return _tracer if _tracer is not None else trace.get_tracer("aml_triage")


def shutdown_tracing() -> None:
    """Flush (and, unless it is OTel's global provider, shut down) the provider from the latest
    `init_tracing`. After this, `span()` uses OTel's global tracer."""
    global _provider, _tracer
    with _state_lock:
        provider, _provider, _tracer = _provider, None, None
    if provider is not None:
        provider.force_flush()
        if provider is not trace.get_tracer_provider():
            provider.shutdown()


@contextmanager
def span(name: str, **attrs: Any) -> Iterator[Span]:
    """Start a span (child of the current one) with `attrs` as attributes. Non-primitive values
    are stored as JSON strings. Exceptions are recorded and set the span's status to ERROR."""
    with get_tracer().start_as_current_span(name, attributes=_attrs(attrs)) as s:
        yield s
