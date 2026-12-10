"""Flarepost's logs as JSON, one line per event, so a log platform can search them by field.

They go to stderr: over stdio, stdout carries the MCP messages themselves.
"""

import json
import logging
import os
import socket
import sys
from datetime import UTC, datetime

from opentelemetry import trace

LEVEL_ENV = "FLAREPOST_LOG_LEVEL"
# In Kubernetes the host name is the pod's name, so each line says which replica wrote it.
REPLICA = socket.gethostname()
# Attributes every LogRecord has; anything else arrived through extra= and becomes a field.
# uvicorn also adds color_message, a copy of the message with terminal colours.
SKIPPED_FIELDS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "color_message"}


class JsonFormatter(logging.Formatter):
    """One JSON object per record. Newlines inside values are escaped, so one event is always one line."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "replica": REPLICA,
            "message": record.getMessage(),
        }
        # A line written inside a span points to it, so it can be found in its trace.
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            entry["trace_id"] = format(span.trace_id, "032x")
            entry["span_id"] = format(span.span_id, "016x")
        entry.update({key: value for key, value in vars(record).items() if key not in SKIPPED_FIELDS})
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure() -> None:
    """Send every log, ours, the SDK's and uvicorn's, through the JSON formatter.

    Only the server process calls it, from its entry point. Creating MCPServer
    has already given the root logger the SDK's Rich handler, so force=True
    replaces it instead of adding a second one.
    """
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=os.environ.get(LEVEL_ENV, "INFO").upper(), handlers=[handler], force=True)