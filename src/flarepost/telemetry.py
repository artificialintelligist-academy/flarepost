"""Send OpenTelemetry traces to a backend, when one is configured.

The MCP SDK already creates a span for every message and carries the trace
context in _meta (SEP-414), on the client and on the server. With only
opentelemetry-api installed those spans go nowhere. This module installs the
OpenTelemetry SDK with an OTLP/HTTP exporter, but only when
OTEL_EXPORTER_OTLP_ENDPOINT is set: without it nothing changes. The exporter
reads every other standard OTEL_* variable by itself.
"""

import os

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"
SERVICE_NAME_ENV = "OTEL_SERVICE_NAME"


def configure(service: str) -> bool:
    """Export this process's spans as `service`, if an endpoint is set. Returns whether it did."""
    if not os.environ.get(ENDPOINT_ENV):
        return False
    resource = Resource.create({SERVICE_NAME: os.environ.get(SERVICE_NAME_ENV, service)})
    provider = TracerProvider(resource=resource)
    # Spans leave in batches, off the request path. The provider sends the last
    # batch when the process exits, so a short copilot run is not lost.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return True