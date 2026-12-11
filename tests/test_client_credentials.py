"""Machines connect without a browser: the monitor signs its own assertion, and the server advertises that it may."""

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client
from mcp.client.auth.extensions.client_credentials import PrivateKeyJWTOAuthProvider
from mcp.server import MCPServer

from flarepost import server
from flarepost.oauth import CLIENT_CREDENTIALS, JwtVerifier, OAuthConfig
from flarepost.remote import monitor_options

URL = "http://127.0.0.1:8000/mcp"
CONFIG = OAuthConfig(
    issuer="http://127.0.0.1:8080/realms/flarepost",
    resource=URL,
    jwks_url="http://keycloak:8080/realms/flarepost/protocol/openid-connect/certs",
)


@pytest.fixture
def monitor_key(tmp_path, monkeypatch):
    """A private key where the monitor looks for it, and no shared token in the way."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "monitor-key.pem"
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    monkeypatch.setenv("FLAREPOST_MONITOR_KEY", str(path))
    monkeypatch.delenv("FLAREPOST_TOKEN", raising=False)
    return path


def test_the_monitor_logs_in_with_client_credentials(monitor_key):
    assert isinstance(monitor_options(URL)["auth"], PrivateKeyJWTOAuthProvider)


def test_without_its_key_the_monitor_says_where_it_looked(tmp_path, monkeypatch):
    missing = tmp_path / "nowhere.pem"
    monkeypatch.setenv("FLAREPOST_MONITOR_KEY", str(missing))
    monkeypatch.delenv("FLAREPOST_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match=str(missing)):
        monitor_options(URL)


def test_with_the_shared_token_the_monitor_uses_it(monitor_key, monkeypatch):
    monkeypatch.setenv("FLAREPOST_TOKEN", "a" * 64)

    assert monitor_options(URL) == {"headers": {"Authorization": "Bearer " + "a" * 64}}


@pytest.mark.anyio
async def test_with_oauth_the_server_advertises_client_credentials():
    verifier = JwtVerifier(CONFIG)
    flarepost = MCPServer("Flarepost", extensions=server.extensions(verifier), **server.oauth_options(verifier))

    async with Client(flarepost) as client:
        assert CLIENT_CREDENTIALS in (client.server_capabilities.extensions or {})


@pytest.mark.anyio
async def test_without_oauth_the_server_does_not_advertise_it(client: Client):
    assert CLIENT_CREDENTIALS not in (client.server_capabilities.extensions or {})