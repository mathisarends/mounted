"""HTTP telemetry with request-local correlation and bounded metric dimensions."""

import asyncio
import json
import logging
from contextvars import ContextVar
from time import perf_counter
from uuid import uuid4

from opentelemetry import metrics, trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from starlette.datastructures import Headers, MutableHeaders

_id = ContextVar[str | None]("mounted_request_id", default=None)
logger = logging.getLogger("mounted.access")
_methods = {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"}


def request_id() -> str | None:
    return _id.get()


class Telemetry:
    """ASGI middleware. Configure providers once in the host or pass them explicitly."""

    def __init__(self, app, *, tracer_provider=None, meter_provider=None):
        self.app = app
        self.tracer = trace.get_tracer("mounted.http", tracer_provider=tracer_provider)
        meter = metrics.get_meter("mounted.http", meter_provider=meter_provider)
        self.count = meter.create_counter("mounted.http.requests", unit="{request}")
        self.duration = meter.create_histogram("http.server.request.duration", unit="s")
        self.propagator = TraceContextTextMapPropagator()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        method = scope["method"] if scope["method"] in _methods else "_OTHER"
        correlation = uuid4().hex
        status = 500
        started = perf_counter()

        async def respond(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["x-request-id"] = correlation
            await send(message)

        token = _id.set(correlation)
        try:
            context = self.propagator.extract(Headers(scope=scope))
            with self.tracer.start_as_current_span(
                method,
                context=context,
                kind=trace.SpanKind.SERVER,
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                try:
                    await self.app(scope, receive, respond)
                except asyncio.CancelledError:
                    status = 499
                    raise
                except Exception:
                    status = 500
                    raise
                finally:
                    route = getattr(scope.get("route"), "path", "<unmatched>")
                    elapsed = perf_counter() - started
                    attrs = {
                        "http.request.method": method,
                        "http.route": route,
                        "http.response.status_code": status,
                    }
                    span.update_name(f"{method} {route}")
                    span.set_attributes(attrs)
                    span.set_attribute("mounted.request_id", correlation)
                    if status >= 500:
                        span.set_status(trace.StatusCode.ERROR)
                    try:
                        self.count.add(1, attrs)
                        self.duration.record(elapsed, attrs)
                        record = {
                            "event": "http.request",
                            "request_id": correlation,
                            "method": method,
                            "route": route,
                            "status": status,
                            "duration_ms": round(elapsed * 1000, 3),
                        }
                        if span.get_span_context().is_valid:
                            record["trace_id"] = format(span.get_span_context().trace_id, "032x")
                        logger.info(json.dumps(record, separators=(",", ":")))
                    except Exception:
                        # A faulty exporter must not turn a committed response into a retry.
                        logging.getLogger("mounted").warning("HTTP telemetry export failed")
        finally:
            _id.reset(token)
