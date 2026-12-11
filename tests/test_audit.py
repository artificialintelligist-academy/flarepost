"""Every HTTP request is read once and leaves one audit line: who called what, how it ended, and its trace."""

import json
import logging

import pytest
from mcp.server.auth.provider import AccessToken

from flarepost.audit import MAX_BODY, MAX_VALUE, MESSAGE_KEY, TOKEN_KEY, AuditLog
from flarepost.logs import JsonFormatter

GOOD = "a-valid-token"
TOOL_CALL = {"authorization": f"Bearer {GOOD}", "mcp-method": "tools/call", "mcp-name": "resolve_incident"}
# A client from before 2026-07-28: no Mcp-Method or Mcp-Name headers, and a session from its initialize.
LEGACY = {
    "authorization": f"Bearer {GOOD}",
    "mcp-protocol-version": "2025-11-25",
    "mcp-session-id": "b34dda93661040b4943a47b13b788fea",
}
# The example of SEP-414: a W3C traceparent, its trace id is the second part.
TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-00f067aa0ba902b7-01"


class FakeVerifier:
    """Accepts a single token, as Keycloak's signature would, and calls every other one expired."""

    async def inspect(self, token: str) -> tuple[AccessToken | None, str | None]:
        if token != GOOD:
            return None, "ExpiredSignatureError"
        access = AccessToken(token=token, client_id="flarepost-copilot", scopes=["incidents:read"], subject="user-123")
        return access, None


def tool_call(meta: dict | None = None, name: str = "resolve_incident") -> bytes:
    params = {"name": name, "arguments": {"incident_id": 1}}
    if meta is not None:
        params["_meta"] = meta
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}).encode()


def answering(status: int, bodies: list[bytes] | None = None):
    """Stands in for the layers inside: it reads the body, keeps it, and answers with this status."""

    async def app(scope, receive, send):
        if bodies is not None:
            bodies.append((await receive())["body"])
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    return app


async def request(app, headers: dict[str, str], body: bytes = b"") -> dict:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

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
    await request(AuditLog(answering(200), FakeVerifier()), TOOL_CALL, tool_call())

    text, entry = audit()
    assert entry["level"] == "INFO"
    assert entry["mcp.method.name"] == "tools/call"
    assert entry["gen_ai.tool.name"] == "resolve_incident"
    assert entry["user.id"] == "user-123"
    assert entry["oauth.client_id"] == "flarepost-copilot"
    assert entry["http.response.status_code"] == 200
    assert "error.type" not in entry
    assert "trace_id" not in entry
    assert GOOD not in text


@pytest.mark.anyio
async def test_a_client_from_before_2026_07_28_is_recorded_from_its_body(audit):
    await request(AuditLog(answering(200), FakeVerifier()), LEGACY, tool_call())

    _, entry = audit()
    assert entry["mcp.method.name"] == "tools/call"
    assert entry["gen_ai.tool.name"] == "resolve_incident"
    assert entry["mcp.protocol.version"] == "2025-11-25"
    assert entry["mcp.session.id"] == "b34dda93661040b4943a47b13b788fea"
    assert entry["user.id"] == "user-123"


@pytest.mark.anyio
async def test_the_line_names_the_tool_that_runs_not_the_one_the_headers_claim(audit):
    headers = {**TOOL_CALL, "mcp-name": "list_incidents"}
    await request(AuditLog(answering(200), FakeVerifier()), headers, tool_call())

    _, entry = audit()
    assert entry["gen_ai.tool.name"] == "resolve_incident"


@pytest.mark.anyio
async def test_the_audit_line_points_to_the_trace_the_client_started(audit):
    await request(AuditLog(answering(200), FakeVerifier()), TOOL_CALL, tool_call({"traceparent": TRACEPARENT}))

    _, entry = audit()
    assert entry["trace_id"] == "0af7651916cd43dd8448eb211c80319c"


@pytest.mark.anyio
async def test_a_missing_scope_is_a_warning_that_says_who(audit):
    await request(AuditLog(answering(403), FakeVerifier()), TOOL_CALL, tool_call())

    _, entry = audit()
    assert entry["level"] == "WARNING"
    assert entry["http.response.status_code"] == 403
    assert entry["user.id"] == "user-123"


@pytest.mark.anyio
async def test_a_bad_token_is_a_warning_that_says_why_but_not_who(audit):
    headers = {**TOOL_CALL, "authorization": "Bearer forged"}
    await request(AuditLog(answering(401), FakeVerifier()), headers, tool_call())

    text, entry = audit()
    assert entry["level"] == "WARNING"
    assert entry["error.type"] == "ExpiredSignatureError"
    assert "user.id" not in entry
    assert "forged" not in text


@pytest.mark.anyio
async def test_a_huge_body_is_refused_before_anything_inside_runs(audit):
    bodies: list[bytes] = []
    await request(AuditLog(answering(200, bodies), FakeVerifier()), TOOL_CALL, b"x" * (MAX_BODY + 1))

    _, entry = audit()
    assert entry["http.response.status_code"] == 413
    assert bodies == []


@pytest.mark.anyio
async def test_the_layers_inside_get_the_verified_token_and_the_message(audit):
    scope = await request(AuditLog(answering(200), FakeVerifier()), TOOL_CALL, tool_call())

    assert scope[TOKEN_KEY].subject == "user-123"
    assert scope[MESSAGE_KEY]["params"]["name"] == "resolve_incident"


@pytest.mark.anyio
async def test_the_layers_inside_still_read_the_whole_body(audit):
    bodies: list[bytes] = []
    await request(AuditLog(answering(200, bodies), FakeVerifier()), TOOL_CALL, tool_call())

    assert bodies == [tool_call()]


@pytest.mark.anyio
async def test_a_local_server_records_the_shared_token_without_its_value(audit):
    headers = {**TOOL_CALL, "authorization": "Bearer local-secret"}
    await request(AuditLog(answering(200), shared_token=True), headers, tool_call())

    text, entry = audit()
    assert entry["user.id"] == "shared-token"
    assert "local-secret" not in text


@pytest.mark.anyio
async def test_client_values_cannot_forge_lines_or_flood_the_log(audit):
    evil = 'evil\n{"level": "INFO"}' + "x" * 1000
    headers = {**LEGACY, "mcp-protocol-version": evil, "mcp-session-id": evil}
    await request(AuditLog(answering(200), FakeVerifier()), headers, tool_call(name=evil))

    text, entry = audit()
    assert "\n" not in text
    assert len(entry["gen_ai.tool.name"]) == MAX_VALUE
    assert len(entry["mcp.protocol.version"]) == MAX_VALUE
    assert len(entry["mcp.session.id"]) == MAX_VALUE