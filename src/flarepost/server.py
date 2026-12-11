"""Flarepost MCP server: creates the server and plugs in every tool, resource and prompt."""

import argparse
import hmac
import os
from contextlib import asynccontextmanager
from importlib.metadata import version as package_version

import anyio
import uvicorn
from mcp.server import CacheHint, MCPServer
from mcp.server.mcpserver import RequestStateSecurity

from flarepost import completions, logs, ratelimit, telemetry
from flarepost.apps import board
from flarepost.audit import AuditLog
from flarepost.authz import RequireToolScopes
from flarepost.events import RedisSubscriptionBus
from flarepost.oauth import ClientCredentials, JwtVerifier, auth_settings, oauth_config
from flarepost.prompts import postmortem
from flarepost.resources import incidents as incident_resources
from flarepost.resources import runbooks
from flarepost.tools import incidents as incident_tools
from flarepost.tools import notify, timeline

REQUEST_STATE_KEY_ENV = "FLAREPOST_REQUEST_STATE_KEY"
REDIS_URL_ENV = "FLAREPOST_REDIS_URL"
TOKEN_ENV = "FLAREPOST_TOKEN"
UNAUTHORIZED = b'{"error": "This server needs an Authorization: Bearer <token> header."}'
# Each module lists its tools with their hints and the scope a token needs to call them.
TOOL_MODULES = (incident_tools, timeline, notify)


def request_state_security() -> RequestStateSecurity | None:
    """Seal MRTR requestState with a key every instance shares, if one is set.

    Without it each process makes up its own key, so a retry that reaches a
    different instance fails with "Invalid or expired requestState".
    """
    key = os.environ.get(REQUEST_STATE_KEY_ENV)
    return RequestStateSecurity(keys=[key]) if key else None


def subscription_bus() -> RedisSubscriptionBus | None:
    """Share subscription events through Redis, if a URL is set.

    Without it the SDK keeps them in memory, which only reaches the listen
    streams open in the same process.
    """
    url = os.environ.get(REDIS_URL_ENV)
    return RedisSubscriptionBus(url) if url else None


def oauth_options(verifier: JwtVerifier | None) -> dict:
    """With OAuth settings, the SDK requires a token on every HTTP request and publishes its metadata."""
    if verifier is None:
        return {}
    return {"auth": auth_settings(verifier.config), "token_verifier": verifier}


def extensions(verifier: JwtVerifier | None) -> list:
    """The extensions the server advertises: the incident board always, client credentials with OAuth.

    With OAuth the server also tells clients that machines may connect with
    client credentials.
    """
    return [board.apps, ClientCredentials()] if verifier is not None else [board.apps]


def with_tool_scopes(app, verifier: JwtVerifier | None):
    """With OAuth, every tools/call also needs the scope of its tool. The same verifier checks both."""
    return app if verifier is None else RequireToolScopes(app, verifier, TOOL_SCOPES)


def with_rate_limit(app):
    """With OAuth and Redis, each user's client has its own pace for tools/call, shared by every replica.

    It needs both: the token says whose bucket it is, and Redis keeps one
    bucket for all the replicas. A local server, over stdio or with the shared
    token, has a single user and no limit.
    """
    url = os.environ.get(REDIS_URL_ENV)
    if VERIFIER is None or not url:
        return app
    return ratelimit.RateLimit(app, ratelimit.from_environment(url))


def observe() -> None:
    """JSON logs, and spans sent to a backend if one is configured, for this server process.

    It runs from the entry points, never on import: the copilot and the Game
    Day import this package too, and they set up their own telemetry.
    """
    logs.configure()
    telemetry.configure("flarepost")


BUS = subscription_bus()
OAUTH = oauth_config()
VERIFIER = JwtVerifier(OAUTH) if OAUTH is not None else None


@asynccontextmanager
async def lifespan(server: MCPServer):
    """While the server runs, relay events from Redis to this instance's listeners."""
    if BUS is None:
        yield
        return
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(BUS.relay)
        yield
        tasks.cancel_scope.cancel()


mcp = MCPServer(
    "Flarepost",
    # Clients see it in serverInfo. It comes from the installed package, so
    # pyproject.toml stays the only place the version is written.
    version=package_version("flarepost"),
    cache_hints={
        # These lists only change when we deploy and are the same for every
        # user, so clients may reuse them for five minutes. Every user sees
        # every tool: a token without a tool's scope gets a 403 when it calls
        # it, which is how the client learns to ask for that scope.
        # resources/read is left uncached on purpose: incidents change all the time.
        "tools/list": CacheHint(ttl_ms=300_000, scope="public"),
        "resources/list": CacheHint(ttl_ms=300_000, scope="public"),
        "resources/templates/list": CacheHint(ttl_ms=300_000, scope="public"),
        "prompts/list": CacheHint(ttl_ms=300_000, scope="public"),
    },
    request_state_security=request_state_security(),
    subscriptions=BUS,
    lifespan=lifespan,
    extensions=extensions(VERIFIER),
    **oauth_options(VERIFIER),
)

for module in TOOL_MODULES:
    module.register(mcp)
runbooks.register(mcp)
incident_resources.register(mcp)
postmortem.register(mcp)
completions.register(mcp)

# The board's tools are registered by its extension, but they need their scope like every other tool.
TOOL_SCOPES = {tool.__name__: scope for module in (*TOOL_MODULES, board) for tool, _, scope in module.TOOLS}


class RequireToken:
    """Refuse every HTTP request without the shared token, before MCP sees it.

    Over stdio only the process that started the server can talk to it. Over
    HTTP any process on the machine can, so a local server needs a token.
    """

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            # compare_digest takes the same time whatever part of the token is
            # wrong, so timing the answers reveals nothing about it.
            if not hmac.compare_digest(given, self.expected):
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")],
                })
                await send({"type": "http.response.body", "body": UNAUTHORIZED})
                return
        await self.app(scope, receive, send)


def http_app():
    """The Streamable HTTP app. With several workers, uvicorn builds one in each process.

    That makes it the entry point of every server process over HTTP, so this is
    where logs and traces are set up. With OAuth, the SDK checks every token
    Keycloak signed, each user's client keeps to its pace, and each tool call
    needs its tool's scope. Without it, the shared FLAREPOST_TOKEN of a local
    server, which allows every tool, or nothing. Never both: a server that
    accepted a shared secret next to OAuth would have a back door. The audit
    layer wraps them all, so refused requests are recorded too.
    """
    observe()
    token = os.environ.get(TOKEN_ENV)
    if token and VERIFIER is not None:
        raise RuntimeError(f"Use OAuth or {TOKEN_ENV}, not both. Unset {TOKEN_ENV} to use OAuth.")
    app = mcp.streamable_http_app()
    inner = RequireToken(app, token) if token else with_rate_limit(with_tool_scopes(app, VERIFIER))
    return AuditLog(inner, VERIFIER, shared_token=bool(token))


def main() -> None:
    """Start the server over stdio, or over Streamable HTTP with --http."""
    parser = argparse.ArgumentParser(description="The Flarepost MCP server.")
    parser.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1", help="address for --http to listen on (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="port for --http (default: 8000)")
    parser.add_argument("--workers", type=int, default=1, help="processes for --http (default: 1)")
    args = parser.parse_args()
    if args.http:
        # --host only changes where uvicorn listens; in a container it must be
        # 0.0.0.0 so Docker can forward the port. The app still accepts only
        # localhost Host and Origin headers, which protects it from DNS rebinding.
        # uvicorn needs the app's import path, not the app, to start workers.
        # Its own log setup is off: its messages reach our JSON handler, and the
        # audit layer replaces its access log with one that says who did what.
        uvicorn.run(
            "flarepost.server:http_app",
            factory=True,
            host=args.host,
            port=args.port,
            workers=args.workers,
            log_config=None,
            access_log=False,
        )
    else:
        observe()
        mcp.run()


if __name__ == "__main__":
    main()