"""Traces leave only when an OTLP endpoint is set, and logs written inside a span point to it."""

import json
import logging

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

from flarepost import telemetry
from flarepost.logs import JsonFormatter


def test_without_an_endpoint_nothing_is_exported(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    before = trace.get_tracer_provider()

    assert telemetry.configure("flarepost") is False
    assert trace.get_tracer_provider() is before


def test_a_log_written_inside_a_span_carries_its_trace_and_span_ids():
    tracer = TracerProvider().get_tracer("test")
    with tracer.start_as_current_span("tools/call resolve_incident") as span:
        line = JsonFormatter().format(logging.makeLogRecord({"msg": "inside"}))

    context = span.get_span_context()
    entry = json.loads(line)
    assert entry["trace_id"] == format(context.trace_id, "032x")
    assert entry["span_id"] == format(context.span_id, "016x")


def test_a_log_outside_any_span_has_no_trace_id():
    entry = json.loads(JsonFormatter().format(logging.makeLogRecord({"msg": "outside"})))

    assert "trace_id" not in entry