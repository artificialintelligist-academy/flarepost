"""Reach a running Flarepost over Streamable HTTP: with its shared token, by logging in with OAuth, or as a machine."""

import hashlib
import json
import logging
import os
import time
import webbrowser
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import anyio
import httpx2
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
from mcp.client.auth.extensions.client_credentials import PrivateKeyJWTOAuthProvider, SignedJWTParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

logger = logging.getLogger(__name__)

TOKEN_ENV = "FLAREPOST_TOKEN"
# Connecting, sending or waiting for a free connection should never take more
# than 30 seconds. A response can stay open much longer while a tool runs and
# reports progress, so reading may take up to 5 minutes.
TIMEOUT = httpx2.Timeout(30, read=300)
# When Flarepost answers 429, wait as long as it asks and try once more, but only
# for a short wait: a longer one means stop, and the error reaches the caller.
MAX_RETRY_AFTER = 10

# The copilot's Client ID Metadata Document. Its URL is the copilot's client_id.
CLIENT_METADATA_URL = "https://artificialintelligist-academy.github.io/flarepost/oauth/flarepost-copilot.json"
# The redirect must match the document exactly, so the port is fixed.
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT = 33418
REDIRECT_URI = f"http://{CALLBACK_HOST}:{CALLBACK_PORT}/callback"
# The same metadata the document publishes, which the SDK also needs locally.
CLIENT_METADATA = OAuthClientMetadata(
    client_name="Flarepost copilot",
    redirect_uris=[REDIRECT_URI],
    grant_types=["authorization_code", "refresh_token"],
    response_types=["code"],
    token_endpoint_auth_method="none",
)
LOGIN_TIMEOUT = 300
TOKENS_DIR = Path.home() / ".flarepost" / "oauth"
LOOPBACK = ("127.0.0.1", "localhost", "::1")

# The monitoring system logs in as itself, a client registered in Keycloak,
# by signing an assertion with its private key (OAuth client credentials).
MONITOR_CLIENT_ID = "flarepost-monitor"
MONITOR_KEY_ENV = "FLAREPOST_MONITOR_KEY"
MONITOR_ISSUER_ENV = "FLAREPOST_MONITOR_ISSUER"
DEFAULT_MONITOR_KEY = Path.home() / ".flarepost" / "monitor-key.pem"
DEFAULT_MONITOR_ISSUER = "http://127.0.0.1:8080/realms/flarepost"


@asynccontextmanager
async def remote(url: str, options: dict | None = None) -> AsyncIterator[tuple]:
    """A transport for Client that reaches Flarepost at url, as a person unless options say otherwise.

    We create the HTTP client, so we close it: the SDK only closes the clients it creates.
    Its transport waits and tries once more when the server answers 429.
    """
    options = http_options(url) if options is None else options
    transport = RespectRetryAfter(httpx2.AsyncHTTPTransport())
    async with httpx2.AsyncClient(timeout=TIMEOUT, transport=transport, **options) as http:
        async with streamable_http_client(url, http_client=http) as streams:
            yield streams


def http_options(url: str) -> dict:
    """The shared FLAREPOST_TOKEN of a local server, or an OAuth login. Never both, like the server.

    The OAuth provider only acts when the server answers 401 with its
    metadata: then it finds Keycloak, logs in through the browser and retries.
    """
    token = os.environ.get(TOKEN_ENV)
    if token:
        return _shared_token(token)
    login = BrowserLogin()
    provider = OAuthClientProvider(
        server_url=url,
        client_metadata=CLIENT_METADATA,
        storage=FileTokenStorage(url),
        redirect_handler=login.open,
        callback_handler=login.wait,
        client_metadata_url=CLIENT_METADATA_URL,
    )
    return {"auth": provider}


def monitor_options(url: str) -> dict:
    """How the monitoring system reaches Flarepost: as itself, with nobody there to log in.

    It proves who it is by signing a short-lived assertion with its private
    key, which never leaves this machine, and gets a token from the client
    credentials grant. The token names the monitor, not a person.

    It asks for the scopes the server challenges for, like every MCP client:
    the base scope first, then incidents:write the first time a tool needs it,
    with no browser in between. What it may ever get is decided in Keycloak,
    where flarepost-monitor can only have the two incidents scopes. With the
    shared FLAREPOST_TOKEN of a local server it uses that, like every other client.
    """
    token = os.environ.get(TOKEN_ENV)
    if token:
        return _shared_token(token)
    path = Path(os.environ.get(MONITOR_KEY_ENV, DEFAULT_MONITOR_KEY)).expanduser()
    try:
        key = path.read_text()
    except FileNotFoundError:
        raise RuntimeError(
            f"The monitor's private key is not at {path}. Create it as .env.example shows, "
            f"or set {MONITOR_KEY_ENV} to where it is."
        ) from None
    assertion = SignedJWTParameters(issuer=MONITOR_CLIENT_ID, subject=MONITOR_CLIENT_ID, signing_key=key)
    provider = PrivateKeyJWTOAuthProvider(
        server_url=url,
        storage=MemoryTokenStorage(),
        client_id=MONITOR_CLIENT_ID,
        assertion_provider=assertion.create_assertion_provider(),
        # Only Keycloak may receive the monitor's assertions, wherever the server points.
        issuer=os.environ.get(MONITOR_ISSUER_ENV, DEFAULT_MONITOR_ISSUER),
    )
    return {"auth": provider}


def _shared_token(token: str) -> dict:
    return {"headers": {"Authorization": f"Bearer {token}"}}


class MemoryTokenStorage:
    """Keep a machine's tokens only while it runs.

    The client credentials grant gives no refresh token: when the access token
    expires, the monitor signs a new assertion. Nothing is worth writing to disk.
    """

    def __init__(self):
        self.tokens: OAuthToken | None = None
        self.client_info: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client_info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client_info = client_info


class FileTokenStorage:
    """Keep the tokens for one server in a file that only this user can read.

    The refresh token in it gets new access tokens without asking the user,
    so it is a secret: the file is 0600 from the moment it exists, in a 0700
    directory. Each server gets its own file, so tokens never reach another one.
    """

    def __init__(self, server_url: str, directory: Path = TOKENS_DIR):
        self.path = directory / (hashlib.sha256(server_url.encode()).hexdigest()[:16] + ".json")

    async def get_tokens(self) -> OAuthToken | None:
        return self._read("tokens", OAuthToken)

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self._write("tokens", tokens)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self._read("client_info", OAuthClientInformationFull)

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self._write("client_info", client_info)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def _read(self, key: str, model):
        data = self._load().get(key)
        return model.model_validate(data) if data else None

    def _write(self, key: str, value) -> None:
        data = self._load()
        data[key] = value.model_dump(mode="json", exclude_none=True)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as file:
            json.dump(data, file)


class _CallbackServer(HTTPServer):
    query: dict | None = None


class _Callback(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return
        self.server.query = parse_qs(parsed.query)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Flarepost: you can close this tab and go back to the terminal.")

    def log_message(self, *args):
        pass


class BrowserLogin:
    """Open the login page in the browser and catch the redirect on the loopback address."""

    def __init__(self, port: int = CALLBACK_PORT):
        self.port = port
        self.server: _CallbackServer | None = None

    async def open(self, authorization_url: str) -> None:
        check_authorization_url(authorization_url)
        try:
            # Listen before the browser opens, or a quick redirect would find nobody.
            self.server = _CallbackServer((CALLBACK_HOST, self.port), _Callback)
        except OSError:
            raise RuntimeError(
                f"Port {self.port} is busy, so the login cannot finish. "
                "Close any other copilot that is logging in and try again."
            ) from None
        print("Opening your browser to log in to Flarepost...")
        webbrowser.open(authorization_url)

    async def wait(self) -> AuthorizationCodeResult:
        server = self.server
        try:
            await anyio.to_thread.run_sync(_serve_until_callback, server)
        finally:
            server.server_close()
        query = server.query
        if query is None:
            raise RuntimeError(f"Nobody logged in within {LOGIN_TIMEOUT // 60} minutes.")
        if "code" not in query:
            # The error in the URL is not shown: its issuer has not been checked yet.
            raise RuntimeError("The login did not complete. Try again.")
        return AuthorizationCodeResult(
            code=query["code"][0],
            state=query.get("state", [None])[0],
            iss=query.get("iss", [None])[0],
        )


def _serve_until_callback(server: _CallbackServer) -> None:
    """Answer requests until the redirect arrives or time runs out; other paths do not count."""
    deadline = time.monotonic() + LOGIN_TIMEOUT
    while server.query is None and (left := deadline - time.monotonic()) > 0:
        server.timeout = left
        server.handle_request()


def check_authorization_url(url: str) -> None:
    """Only https, or http on this machine: the spec forbids opening anything else as a login page."""
    parsed = urlparse(url)
    if parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in LOOPBACK):
        return
    raise RuntimeError(f"Refusing to open a login page that is not https: {parsed.scheme}://{parsed.hostname}")


class RespectRetryAfter(httpx2.AsyncBaseTransport):
    """Wait as long as the server asks and try once more when it answers 429 Too Many Requests.

    A 429 means the request was not run, so sending it again is safe, even for a
    tool that changes something. It sits below authentication, so the retry
    carries the same token. Only one retry and only a short wait: beyond that,
    or without Retry-After, the 429 reaches the caller as it is.
    """

    def __init__(self, transport: httpx2.AsyncBaseTransport, max_wait: float = MAX_RETRY_AFTER):
        self.transport = transport
        self.max_wait = max_wait

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        # Keep the body in memory, so it can be sent a second time.
        await request.aread()
        response = await self.transport.handle_async_request(request)
        if response.status_code != 429:
            return response
        wait = retry_after(response.headers.get("retry-after"))
        if wait is None or wait > self.max_wait:
            return response
        await response.aclose()
        logger.warning("Flarepost asked to slow down, trying again in %.0f s", wait)
        await anyio.sleep(wait)
        return await self.transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self.transport.aclose()


def retry_after(value: str | None) -> float | None:
    """Seconds to wait from a Retry-After header: a number of seconds or an HTTP date (RFC 9110)."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    return max(0.0, (when - datetime.now(UTC)).total_seconds())