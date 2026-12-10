"""Every HTTP request leaves one audit line: who called what, and how it ended."""

import json
import logging

import pytest
from mcp.server.auth.provider import AccessToken

from flarepost.audit import MAX_VALUE, TOKEN_KEY, AuditLog
from flarepost.logs import JsonFormatter

GOOD = "a-valid-token"
TOOL_CALL = {"authorization": f"Bearer {GOOD}", "mcp-method": "tools/call", "mcp-name": "resolve_incident"}


class FakeVerifier:
    """Accepts a single token, as Keycloak's signature would, and calls every other one expired."""

    async def inspect(self, token: str) -> tuple[AccessToken | None, str | None]:
        if token != GOOD:
            return None, "ExpiredSignatureError"
        access = AccessToken(token=token, client_id="flarepost-copilot", scopes=["incidents:read"], subject="user-123")
        return access, None


def answering(status: int):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    return app


async def request(app, headers: dict[str, str]) -> dict:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        pass

    await app(scope, receive, send)
    return scope


@pytest.fixture
def audit(caplog):
    caplog.set_level(logging.INFO, logger="flarepost.audit")

    def line() -> tuple[str, dict]:
        [record] = [record for record in caplog.records if record.name == "flarepost.audit"]
        text = JsonFormatter().format(record)
        return text, json.loads(text)

    return line


@pytest.mark.anyio
async def test_a_tool_call_records_who_called_which_tool(audit):
    await request(AuditLog(answering(200), FakeVerifier()), TOOL_CALL)

    text, entry = audit()
    assert entry["level"] == "INFO"
    assert entry["mcp.method.name"] == "tools/call"
    assert entry["gen_ai.tool.name"] == "resolve_incident"
    assert entry["user.id"] == "user-123"
    assert entry["oauth.client_id"] == "flarepost-copilot"
    assert entry["http.response.status_code"] == 200
    assert "error.type" not in entry
    assert GOOD not in text


@pytest.mark.anyio
async def test_a_missing_scope_is_a_warning_that_says_who(audit):
    await request(AuditLog(answering(403), FakeVerifier()), TOOL_CALL)

    _, entry = audit()
    assert entry["level"] == "WARNING"
    assert entry["http.response.status_code"] == 403
    assert entry["user.id"] == "user-123"


@pytest.mark.anyio
async def test_a_bad_token_is_a_warning_that_says_why_but_not_who(audit):
    await request(AuditLog(answering(401), FakeVerifier()), {**TOOL_CALL, "authorization": "Bearer forged"})

    text, entry = audit()
    assert entry["level"] == "WARNING"
    assert entry["error.type"] == "ExpiredSignatureError"
    assert "user.id" not in entry
    assert "forged" not in text


@pytest.mark.anyio
async def test_the_layers_inside_get_the_verified_token(audit):
    scope = await request(AuditLog(answering(200), FakeVerifier()), TOOL_CALL)

    assert scope[TOKEN_KEY].subject == "user-123"


@pytest.mark.anyio
async def test_a_local_server_records_the_shared_token_without_its_value(audit):
    headers = {**TOOL_CALL, "authorization": "Bearer local-secret"}
    await request(AuditLog(answering(200), shared_token=True), headers)

    text, entry = audit()
    assert entry["user.id"] == "shared-token"
    assert "local-secret" not in text


@pytest.mark.anyio
async def test_client_headers_cannot_forge_lines_or_flood_the_log(audit):
    headers = {**TOOL_CALL, "mcp-name": 'evil\n{"level": "INFO"}' + "x" * 1000}
    await request(AuditLog(answering(200), FakeVerifier()), headers)

    text, entry = audit()
    assert "\n" not in text
    assert len(entry["gen_ai.tool.name"]) == MAX_VALUE