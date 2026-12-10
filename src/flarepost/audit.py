"""One audit line per HTTP request: who called what, on which replica, and how it ended.

This layer wraps every other one, so the requests the server refuses (401, 403,
413) are recorded too. Tokens and tool arguments never go into the line.
Field names follow the OpenTelemetry semantic conventions for MCP where they exist.
"""

import logging
import time

from mcp.server.auth.provider import AccessToken

from flarepost.oauth import JwtVerifier

logger = logging.getLogger("flarepost.audit")

# Where the verified token waits for the layers inside, so it is checked only once.
TOKEN_KEY = "flarepost.token"
SHARED_TOKEN = "shared-token"
# Headers come from the client: cut them short so nobody can make the logs huge.
MAX_VALUE = 200
# The Mcp-Name header names the target of these methods (spec 2026-07-28).
TARGETS = {
    "tools/call": "gen_ai.tool.name",
    "prompts/get": "gen_ai.prompt.name",
    "resources/read": "mcp.resource.uri",
}


class AuditLog:
    """Record every HTTP request after it ends, whatever the layers inside decided."""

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
        status = 500  # what the client gets if the app fails before answering

        async def send_and_record(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_record)
        finally:
            self._record(scope, token, refused, status, started)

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

    def _record(self, scope, token: AccessToken | None, refused: str | None, status: int, started: float) -> None:
        fields = {
            "http.request.method": scope["method"],
            "url.path": scope["path"],
            "http.response.status_code": status,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        }
        method = _header(scope, b"mcp-method")
        target = TARGETS.get(method)
        name = _header(scope, b"mcp-name") if target else ""
        if method:
            fields["mcp.method.name"] = method
        if name:
            fields[target] = name
        if token is not None:
            fields["user.id"] = token.subject
            fields["oauth.client_id"] = token.client_id
        elif self.shared_token and status != 401:
            fields["user.id"] = SHARED_TOKEN
        if refused:
            fields["error.type"] = refused
        summary = " ".join(str(part) for part in (scope["method"], scope["path"], method, name, status) if part)
        # Refused requests are security events: they stand out from the normal traffic.
        level = logging.WARNING if status >= 400 else logging.INFO
        logger.log(level, summary, extra=fields)


def _header(scope, name: bytes) -> str:
    return dict(scope["headers"]).get(name, b"").decode("latin-1")[:MAX_VALUE]