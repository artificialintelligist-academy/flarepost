"""Per-tool scopes, checked before a tool runs.

The SDK enforces a single list of scopes for the whole server. The spec asks
for more: when a token lacks the scope of one operation, answer HTTP 403 with
error="insufficient_scope" and the scopes it needs, so the client can ask the
user for them (step-up authorization). A tool cannot do that itself, because
its answer travels inside JSON-RPC with a 200, so this layer sits in front.
It runs inside the audit layer, which has already verified the token and read
the body: this layer only decides.
"""

import json
from collections.abc import Mapping
from urllib.parse import urlsplit

from flarepost.audit import MESSAGE_KEY, TOKEN_KEY, respond
from flarepost.oauth import REQUIRED_SCOPES, JwtVerifier, resource_metadata_url


class RequireToolScopes:
    """Refuse a tools/call whose token lacks the scope that tool declares.

    It only decides when the token is valid. Without one, or with a bad one,
    the request goes on and the SDK answers 401 exactly as before, so there is
    still a single place that refuses tokens. Without the audit layer outside it
    would not know the token and would let every call through, so it refuses
    to run instead.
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
        if TOKEN_KEY not in scope or MESSAGE_KEY not in scope:
            raise RuntimeError("RequireToolScopes must run inside AuditLog, which reads the token and the body.")
        token = scope[TOKEN_KEY]
        call = self._tool_call(scope[MESSAGE_KEY]) if token is not None else None
        if call is not None:
            tool, required = call
            missing = [name for name in required if name not in token.scopes]
            if missing:
                await self._challenge(send, tool, required, missing)
                return
        await self.app(scope, receive, send)

    def _is_mcp_post(self, scope) -> bool:
        return scope["type"] == "http" and scope["method"] == "POST" and scope["path"].rstrip("/") == self.path

    def _tool_call(self, message: dict | None) -> tuple[str, list[str]] | None:
        """The tool being called and every scope it needs, base scope first. None if it is not a tool call.

        A body that is not valid JSON, or names a tool Flarepost does not have,
        goes on to the SDK, which refuses it without running anything.
        """
        if message is None or message.get("method") != "tools/call":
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
        await respond(send, 403, body, [(b"www-authenticate", challenge.encode())])