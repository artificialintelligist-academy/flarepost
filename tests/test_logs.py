"""Logs leave as JSON, one line per event, with the replica that wrote them."""

import json
import logging
import socket
import sys

from flarepost.logs import JsonFormatter


def record(**extra) -> logging.LogRecord:
    return logging.makeLogRecord(
        {"name": "flarepost.test", "levelname": "INFO", "msg": "hello %s", "args": ("world",), **extra}
    )


def test_a_record_becomes_one_json_line_with_its_fields():
    line = JsonFormatter().format(record(**{"user.id": "user-123"}))

    entry = json.loads(line)
    assert entry["message"] == "hello world"
    assert entry["level"] == "INFO"
    assert entry["logger"] == "flarepost.test"
    assert entry["user.id"] == "user-123"
    assert entry["replica"] == socket.gethostname()
    assert entry["time"].endswith("+00:00")


def test_an_error_and_its_traceback_stay_on_one_line():
    try:
        raise RuntimeError("Redis went away")
    except RuntimeError:
        failure = record(exc_info=sys.exc_info())

    line = JsonFormatter().format(failure)

    assert "\n" not in line
    assert "RuntimeError: Redis went away" in json.loads(line)["error"]


def test_the_terminal_colours_of_uvicorn_are_left_out():
    line = JsonFormatter().format(record(color_message="hello \u001b[36mworld\u001b[0m"))

    assert "color_message" not in json.loads(line)