"""The way into Flarepost over HTTP: read each request once, and leave one audit line when it ends.

This layer wraps every other one. It verifies the bearer token and reads the
JSON-RPC body once, and leaves both in the ASGI scope for the layers inside,
so the server never checks a token or parses a body twice. When the request
ends it writes one line: who called what, on which replica, how it ended, and
the trace the client started, taken from _meta (SEP-414). Refused requests
(401, 403, 413) are recorded too. Tokens and tool arguments never go into it.

What was called comes from the JSON-RPC body, which clients of every protocol
version send. Only 2026-07-28 clients repeat it in the Mcp-Method and Mcp-Name
headers, so reading the headers would leave older clients' calls unnamed.
Field names follow the OpenTelemetry semantic conventions for MCP where they exist.
"""

import json
import logging
import time

from mcp.server.auth.provider import AccessToken
from opentelemetry import propagate, trace

from flarepost.oauth import JwtVerifier

logger = logging.getLogger("flarepost.audit")

# Where the verified token and the parsed message wait for the layers inside.
TOKEN_KEY = "flarepost.token"
MESSAGE_KEY = "flarepost.message"
SHARED_TOKEN = "shared-token"
# Flarepost's largest input is a 2000-character note. 1 MiB leaves plenty of
# room and stops a client from making the server hold a huge body in memory.
MAX_BODY = 1024 * 1024
TOO_LARGE = b'{"error": "The request body is larger than 1 MiB."}'
# Values come from the client: cut them short so nobody can make the logs huge.
MAX_VALUE = 200
# The methods that act on a named target, the field that records it, and the param that names it.
TARGETS = {
    "tools/call": ("gen_ai.tool.name", "name"),
    "prompts/get": ("gen_ai.prompt.name", "name"),
    "resources/read": ("mcp.resource.uri", "uri"),
}


class BodyTooLarge(Exception):
    pass


class ClientGone(Exception):
    pass


class AuditLog:
    """Read every HTTP request once, then record it after it ends, whatever the layers inside decided."""

    def __init__(self, app, verifier: JwtVerifier | None = None, shared_token: bool = False):
        self.app = app
        self.verifier = verifier
        self.shared_token = shared_token

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        token, refused = await self._verify(scope)
        body = b""
        if scope["method"] == "POST":
            try:
                body = await _read_body(receive)
            except ClientGone:
                return
            except BodyTooLarge:
                await respond(send, 413, TOO_LARGE)
                self._record(scope, token, refused, None, 413, started)
                return
            receive = _replay(body, receive)
        message = _parse(body)
        scope[MESSAGE_KEY] = message
        status = 500  # what the client gets if the app fails before answering

        async def send_and_record(sent):
            nonlocal status
            if sent["type"] == "http.response.start":
                status = sent["status"]
            await send(sent)

        try:
            await self.app(scope, receive, send_and_record)
        finally:
            self._record(scope, token, refused, message, status, started)

    async def _verify(self, scope) -> tuple[AccessToken | None, str | None]:
        """Check the bearer token once, leave it for the layers inside, and keep why it was refused."""
        if self.verifier is None:
            return None, None
        header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        kind, _, value = header.partition(" ")
        token, refused = None, None
        if kind.lower() == "bearer" and value.strip():
            token, refused = await self.verifier.inspect(value.strip())
        scope[TOKEN_KEY] = token
        return token, refused

    def _record(
        self, scope, token: AccessToken | None, refused: str | None, message: dict | None, status: int, started: float
    ) -> None:
        fields = {
            "http.request.method": scope["method"],
            "url.path": scope["path"],
            "http.response.status_code": status,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        }
        method, target, name = _operation(message)
        if method:
            fields["mcp.method.name"] = method
        if name:
            fields[target] = name
        version = _header(scope, b"mcp-protocol-version")
        if version:
            fields["mcp.protocol.version"] = version
        # Only clients from before 2026-07-28 open a session; it shows which replica holds it.
        session = _header(scope, b"mcp-session-id")
        if session:
            fields["mcp.session.id"] = session
        if token is not None:
            fields["user.id"] = token.subject
            fields["oauth.client_id"] = token.client_id
        elif self.shared_token and status != 401:
            fields["user.id"] = SHARED_TOKEN
        if refused:
            fields["error.type"] = refused
        trace_id = _trace_id(message)
        if trace_id:
            fields["trace_id"] = trace_id
        summary = " ".join(str(part) for part in (scope["method"], scope["path"], method, name, status) if part)
        # Refused requests are security events: they stand out from the normal traffic.
        level = logging.WARNING if status >= 400 else logging.INFO
        logger.log(level, summary, extra=fields)


def _header(scope, name: bytes) -> str:
    return dict(scope["headers"]).get(name, b"").decode("latin-1")[:MAX_VALUE]


def _parse(body: bytes) -> dict | None:
    """The JSON-RPC message, or None if the body is not one. The SDK answers malformed bodies itself."""
    try:
        message = json.loads(body)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def _operation(message: dict | None) -> tuple[str, str, str]:
    """The JSON-RPC method, the field that records its target, and the target, all from the body."""
    method = message.get("method") if message else None
    if not isinstance(method, str):
        return "", "", ""
    method = method[:MAX_VALUE]
    if method not in TARGETS:
        return method, "", ""
    target, param = TARGETS[method]
    params = message.get("params")
    name = params.get(param) if isinstance(params, dict) else None
    return method, target, name[:MAX_VALUE] if isinstance(name, str) else ""


def _trace_id(message: dict | None) -> str | None:
    """The trace the client started, from params._meta, read with the same W3C propagator the SDK uses."""
    params = message.get("params") if message else None
    meta = params.get("_meta") if isinstance(params, dict) else None
    if not isinstance(meta, dict):
        return None
    try:
        span = trace.get_current_span(propagate.extract(meta)).get_span_context()
    except (ValueError, TypeError):
        return None
    return format(span.trace_id, "032x") if span.is_valid else None


async def _read_body(receive) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise ClientGone
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_BODY:
            raise BodyTooLarge
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replay(body: bytes, receive):
    """Hand the layers inside the body this layer already read, then whatever comes next, like a disconnect."""
    delivered = False

    async def replay():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


async def respond(send, status: int, body: bytes, headers: list[tuple[bytes, bytes]] | None = None) -> None:
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"), *(headers or [])],
    })
    await send({"type": "http.response.body", "body": body})