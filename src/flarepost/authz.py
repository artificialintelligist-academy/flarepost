"""Per-tool scopes, checked before a tool runs.

The SDK enforces a single list of scopes for the whole server. The spec asks
for more: when a token lacks the scope of one operation, answer HTTP 403 with
error="insufficient_scope" and the scopes it needs, so the client can ask the
user for them (step-up authorization). A tool cannot do that itself, because
its answer travels inside JSON-RPC with a 200, so this layer sits in front.
"""

import json
from collections.abc import Mapping
from urllib.parse import urlsplit

from mcp.server.auth.provider import AccessToken

from flarepost.audit import TOKEN_KEY
from flarepost.oauth import REQUIRED_SCOPES, JwtVerifier, resource_metadata_url

# Flarepost's largest input is a 2000-character note. 1 MiB leaves plenty of
# room and stops a client from making the server hold a huge body in memory.
MAX_BODY = 1024 * 1024
TOO_LARGE = b'{"error": "The request body is larger than 1 MiB."}'


class BodyTooLarge(Exception):
    pass


class ClientGone(Exception):
    pass


class RequireToolScopes:
    """Refuse a tools/call whose token lacks the scope that tool declares.

    It only decides when the token is valid. Without one, or with a bad one,
    the request goes on and the SDK answers 401 exactly as before, so there is
    still a single place that refuses tokens. When the audit layer outside has
    already verified the token, this layer uses that result.
    """

    def __init__(self, app, verifier: JwtVerifier, tool_scopes: Mapping[str, str]):
        self.app = app
        self.verifier = verifier
        self.tool_scopes = tool_scopes
        self.path = urlsplit(verifier.config.resource).path.rstrip("/")
        self.metadata_url = resource_metadata_url(verifier.config)

    async def __call__(self, scope, receive, send):
        if not self._is_mcp_post(scope):
            await self.app(scope, receive, send)
            return
        token = await self._token(scope)
        if token is None:
            await self.app(scope, receive, send)
            return
        try:
            body = await _read_body(receive)
        except BodyTooLarge:
            await _respond(send, 413, TOO_LARGE)
            return
        except ClientGone:
            return
        call = self._tool_call(body)
        if call is not None:
            tool, required = call
            missing = [name for name in required if name not in token.scopes]
            if missing:
                await self._challenge(send, tool, required, missing)
                return
        await self.app(scope, _replay(body, receive), send)

    def _is_mcp_post(self, scope) -> bool:
        return scope["type"] == "http" and scope["method"] == "POST" and scope["path"].rstrip("/") == self.path

    async def _token(self, scope) -> AccessToken | None:
        # Verified once by the audit layer: checking again would log a bad token twice.
        if TOKEN_KEY in scope:
            return scope[TOKEN_KEY]
        header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        kind, _, token = header.partition(" ")
        if kind.lower() != "bearer" or not token.strip():
            return None
        return await self.verifier.verify_token(token.strip())

    def _tool_call(self, body: bytes) -> tuple[str, list[str]] | None:
        """The tool being called and every scope it needs, base scope first. None if it is not a tool call.

        A body that is not valid JSON, or names a tool Flarepost does not have,
        goes on to the SDK, which refuses it without running anything.
        """
        try:
            message = json.loads(body)
        except ValueError:
            return None
        if not isinstance(message, dict) or message.get("method") != "tools/call":
            return None
        params = message.get("params")
        tool = params.get("name") if isinstance(params, dict) else None
        scope = self.tool_scopes.get(tool) if isinstance(tool, str) else None
        if scope is None:
            return None
        return tool, list(dict.fromkeys([*REQUIRED_SCOPES, scope]))

    async def _challenge(self, send, tool: str, required: list[str], missing: list[str]) -> None:
        """One 403 with every scope the operation needs, so the client asks the user only once."""
        description = f"{tool} needs the {' and '.join(missing)} scope"
        challenge = (
            f'Bearer error="insufficient_scope", scope="{" ".join(required)}", '
            f'resource_metadata="{self.metadata_url}", error_description="{description}"'
        )
        body = json.dumps({"error": "insufficient_scope", "error_description": description}).encode()
        await _respond(send, 403, body, [(b"www-authenticate", challenge.encode())])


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
    """Hand the SDK the body this layer already read, then whatever comes next, like a disconnect."""
    delivered = False

    async def replay():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


async def _respond(send, status: int, body: bytes, headers: list[tuple[bytes, bytes]] | None = None) -> None:
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"), *(headers or [])],
    })
    await send({"type": "http.response.body", "body": body})