"""Shared fixtures: every test gets its own database and an in-memory client.

The tests use a fresh SQLite file each. With FLAREPOST_TEST_POSTGRES set to a
PostgreSQL URL they all run against that database instead, from empty tables,
so both engines pass the same suite.
"""

import os
from contextlib import closing

import pytest
from mcp import Client
from mcp.types import ElicitResult

from flarepost import storage
from flarepost.server import mcp

POSTGRES_ENV = "FLAREPOST_TEST_POSTGRES"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    postgres = os.environ.get(POSTGRES_ENV)
    monkeypatch.setenv("FLAREPOST_DB", postgres or str(tmp_path / "flarepost.db"))
    monkeypatch.delenv("FLAREPOST_SLACK_WEBHOOK_URL", raising=False)
    if postgres:
        with closing(storage.connect()) as conn, conn.transaction():
            conn.execute("TRUNCATE drafts, timeline, incidents RESTART IDENTITY")


@pytest.fixture
async def client():
    async with Client(mcp, raise_exceptions=True) as connected:
        yield connected


async def say_yes(context, params):
    """A user who agrees to every question: confirms, and keeps any text written in for them."""
    fields = params.requested_schema["properties"]
    content = {name: field.get("default", True) for name, field in fields.items()}
    return ElicitResult(action="accept", content=content)


@pytest.fixture
async def confirming_client():
    async with Client(mcp, raise_exceptions=True, elicitation_callback=say_yes) as connected:
        yield connected