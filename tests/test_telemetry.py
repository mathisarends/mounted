import asyncio
import json
import logging

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from mounted import App
from mounted.telemetry import Telemetry, request_id


async def test_correlation_redaction_and_export(caplog):
    spans = InMemorySpanExporter()
    tracer = TracerProvider()
    tracer.add_span_processor(SimpleSpanProcessor(spans))
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader])

    def middleware(app):
        return Telemetry(app, tracer_provider=tracer, meter_provider=meter)

    app = App()
    app.add_middleware(middleware)

    @app.get("/users/{user}")
    async def read(user: str, secret: str = "") -> str:
        await asyncio.sleep(0)
        if user == "broken":
            raise ValueError("private message")
        return request_id()

    caplog.set_level(logging.INFO, logger="mounted.access")
    async with app.test(
        headers={
            "Authorization": "Bearer private",
            "traceparent": "00-0123456789abcdef0123456789abcdef-1234567890abcdef-01",
        }
    ) as client:
        responses = await asyncio.gather(
            *(client.get(f"/users/private{i}?secret=private") for i in range(3))
        )
        assert len({r.headers["x-request-id"] for r in responses}) == 3
        assert all(r.json() == r.headers["x-request-id"] for r in responses)
        assert (await client.get("/private")).status_code == 404
        assert (await client.get("/users/broken")).status_code == 500
    assert request_id() is None
    records = [json.loads(r.message) for r in caplog.records if r.name == "mounted.access"]
    assert len(records) == 5 and "private" not in json.dumps(records)
    assert records[0]["trace_id"] == "0123456789abcdef0123456789abcdef"
    exported = spans.get_finished_spans()
    assert len(exported) == 5 and exported[0].name == "GET /users/{user}"
    assert not exported[-1].status.is_ok and not exported[-1].events
    data = reader.get_metrics_data().resource_metrics[0].scope_metrics[0].metrics
    counts, durations = data
    assert sum(p.value for p in counts.data.data_points) == 5
    assert sum(p.count for p in durations.data.data_points) == 5
    assert "private" not in repr(data)
    meter.shutdown()
    tracer.shutdown()
