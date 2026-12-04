"""With OAuth, Flarepost trusts a token only if Keycloak signed it, for this server, with its scope, and unexpired."""

import json
import time

import httpx
import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from mcp.server import MCPServer

from flarepost import oauth, server
from flarepost.oauth import JwtVerifier, OAuthConfig, oauth_config

pytestmark = pytest.mark.anyio

CONFIG = OAuthConfig(
    issuer="http://127.0.0.1:8080/realms/flarepost",
    resource="http://127.0.0.1:8000/mcp",
    jwks_url="http://keycloak:8080/realms/flarepost/protocol/openid-connect/certs",
)
COPILOT = "https://artificialintelligist-academy.github.io/flarepost/oauth/flarepost-copilot.json"
KEYCLOAK_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ATTACKER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = "keycloak-signing-key"


def public_jwk(private_key, kid: str) -> dict:
    """How Keycloak publishes a signing key in its JWKS."""
    return {**json.loads(RSAAlgorithm.to_jwk(private_key.public_key())), "kid": kid, "use": "sig", "alg": "RS256"}


def claims(**overrides) -> dict:
    """A token Keycloak would issue to the copilot for Flarepost, with any claim changed."""
    now = int(time.time())
    return {
        "iss": CONFIG.issuer,
        "aud": CONFIG.resource,
        "azp": COPILOT,
        "sub": "oncall-id",
        "scope": "incidents:read offline_access",
        "iat": now,
        "exp": now + 300,
        **overrides,
    }


def sign(payload: dict, private_key=KEYCLOAK_KEY, kid: str = KID) -> str:
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid})


def keycloak_publishes(published: list[dict]) -> tuple[httpx2.MockTransport, list[httpx2.Request]]:
    """A JWKS endpoint that serves whatever keys are in the list, and remembers each download."""
    downloads: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        downloads.append(request)
        return httpx2.Response(200, json={"keys": published})

    return httpx2.MockTransport(handle), downloads


async def verify(token: str):
    transport, _ = keycloak_publishes([public_jwk(KEYCLOAK_KEY, KID)])
    return await JwtVerifier(CONFIG, transport).verify_token(token)


async def call(token: str | None, method: str = "POST", path: str = "/mcp") -> httpx.Response:
    """Talk to a Flarepost app that checks tokens with Keycloak's published key."""
    transport, _ = keycloak_publishes([public_jwk(KEYCLOAK_KEY, KID)])
    app = MCPServer("Flarepost", **server.oauth_options(CONFIG, transport)).streamable_http_app()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    asgi = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=asgi, base_url="http://127.0.0.1:8000") as http:
        return await http.request(method, path, headers=headers)


async def test_a_token_keycloak_signed_for_flarepost_is_accepted():
    token = await verify(sign(claims()))

    assert token.resource == CONFIG.resource
    assert token.client_id == COPILOT
    assert token.subject == "oncall-id"
    assert token.scopes == ["incidents:read", "offline_access"]


async def test_a_token_signed_with_another_key_is_refused():
    assert await verify(sign(claims(), private_key=ATTACKER_KEY)) is None


async def test_a_token_from_another_issuer_is_refused():
    assert await verify(sign(claims(iss="http://127.0.0.1:8080/realms/someone-else"))) is None


async def test_a_token_for_another_server_is_refused():
    assert await verify(sign(claims(aud="http://127.0.0.1:9000/mcp"))) is None


async def test_an_expired_token_is_refused():
    assert await verify(sign(claims(exp=int(time.time()) - 10))) is None


async def test_a_token_that_picks_its_own_algorithm_is_refused():
    forged = jwt.encode(claims(), "a-guessed-shared-secret-of-32-bytes", algorithm="HS256", headers={"kid": KID})

    assert await verify(forged) is None


async def test_rotated_keys_are_downloaded_again(monkeypatch):
    monkeypatch.setattr(oauth, "REFRESH_AFTER", 0)
    published = [public_jwk(KEYCLOAK_KEY, KID)]
    transport, _ = keycloak_publishes(published)
    verifier = JwtVerifier(CONFIG, transport)
    assert await verifier.verify_token(sign(claims())) is not None

    new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    published[:] = [public_jwk(new_key, "rotated-key")]

    assert await verifier.verify_token(sign(claims(), private_key=new_key, kid="rotated-key")) is not None


async def test_made_up_kids_download_the_keys_at_most_once_a_minute():
    transport, downloads = keycloak_publishes([public_jwk(KEYCLOAK_KEY, KID)])
    verifier = JwtVerifier(CONFIG, transport)

    for _ in range(3):
        assert await verifier.verify_token(sign(claims(), kid="made-up")) is None

    assert len(downloads) == 1


async def test_when_keycloak_cannot_be_reached_nothing_is_trusted():
    def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("keycloak is down", request=request)

    verifier = JwtVerifier(CONFIG, httpx2.MockTransport(unreachable))

    assert await verifier.verify_token(sign(claims())) is None


async def test_without_a_token_the_answer_points_to_the_metadata():
    response = await call(None)

    assert response.status_code == 401
    assert 'resource_metadata="http://127.0.0.1:8000/.well-known/oauth-protected-resource/mcp"' in (
        response.headers["www-authenticate"]
    )


async def test_the_metadata_names_flarepost_its_authorization_server_and_its_scope():
    response = await call(None, "GET", "/.well-known/oauth-protected-resource/mcp")

    assert response.status_code == 200
    assert response.json()["resource"] == CONFIG.resource
    assert response.json()["authorization_servers"] == [CONFIG.issuer]
    assert response.json()["scopes_supported"] == ["incidents:read"]


async def test_the_server_refuses_a_token_for_another_server():
    response = await call(sign(claims(aud="http://127.0.0.1:9000/mcp")))

    assert response.status_code == 401


async def test_a_valid_token_without_the_base_scope_is_forbidden():
    response = await call(sign(claims(scope="offline_access")))

    assert response.status_code == 403
    assert "insufficient_scope" in response.headers["www-authenticate"]


async def test_a_token_with_the_base_scope_gets_past_authorization():
    response = await call(sign(claims()))

    assert response.status_code not in (401, 403)


def test_oauth_and_the_shared_token_never_run_together(monkeypatch):
    monkeypatch.setattr(server, "OAUTH", CONFIG)
    monkeypatch.setenv("FLAREPOST_TOKEN", "a" * 64)

    with pytest.raises(RuntimeError, match="not both"):
        server.http_app()


def test_oauth_needs_every_setting(monkeypatch):
    monkeypatch.setenv("FLAREPOST_OAUTH_ISSUER", CONFIG.issuer)

    with pytest.raises(RuntimeError, match="FLAREPOST_OAUTH_JWKS_URL"):
        oauth_config()