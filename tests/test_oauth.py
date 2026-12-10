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

from flarepost import audit, authz, oauth, server
from flarepost.audit import AuditLog
from flarepost.oauth import JwtVerifier, OAuthConfig, oauth_config, resource_metadata_url

pytestmark = pytest.mark.anyio

CONFIG = OAuthConfig(
    issuer="http://127.0.0.1:8080/realms/flarepost",
    resource="http://127.0.0.1:8000/mcp",
    jwks_url="http://keycloak:8080/realms/flarepost/protocol/openid-connect/certs",
)
METADATA = "http://127.0.0.1:8000/.well-known/oauth-protected-resource/mcp"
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


def tool_call(name: str) -> dict:
    """The JSON-RPC message a client sends to call a tool."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": {"incident_id": 1}},
    }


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


async def call(
    token: str | None, method: str = "POST", path: str = "/mcp", body: dict | bytes | None = None
) -> httpx.Response:
    """Talk to a Flarepost app with all its tools, its layers in the same order as in production."""
    transport, _ = keycloak_publishes([public_jwk(KEYCLOAK_KEY, KID)])
    verifier = JwtVerifier(CONFIG, transport)
    flarepost = MCPServer("Flarepost", **server.oauth_options(verifier))
    for module in server.TOOL_MODULES:
        module.register(flarepost)
    app = AuditLog(server.with_tool_scopes(flarepost.streamable_http_app(), verifier), verifier)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    content = json.dumps(body).encode() if isinstance(body, dict) else body
    if content is not None:
        headers |= {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    asgi = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=asgi, base_url="http://127.0.0.1:8000") as http:
        return await http.request(method, path, headers=headers, content=content)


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
    assert f'resource_metadata="{METADATA}"' in response.headers["www-authenticate"]


async def test_our_metadata_url_is_the_one_the_sdk_publishes():
    assert resource_metadata_url(CONFIG) == METADATA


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


async def test_a_reading_tool_needs_only_the_base_scope():
    response = await call(sign(claims()), body=tool_call("get_incident"))

    assert response.status_code not in (401, 403)


async def test_changing_an_incident_asks_for_incidents_write():
    response = await call(sign(claims()), body=tool_call("resolve_incident"))

    challenge = response.headers["www-authenticate"]
    assert response.status_code == 403
    assert 'error="insufficient_scope"' in challenge
    assert 'scope="incidents:read incidents:write"' in challenge
    assert f'resource_metadata="{METADATA}"' in challenge
    assert response.json()["error_description"] == "resolve_incident needs the incidents:write scope"


async def test_with_incidents_write_the_call_reaches_the_server():
    response = await call(sign(claims(scope="incidents:read incidents:write")), body=tool_call("resolve_incident"))

    assert response.status_code not in (401, 403)


async def test_posting_to_slack_needs_slack_post_even_with_incidents_write():
    response = await call(sign(claims(scope="incidents:read incidents:write")), body=tool_call("post_to_slack"))

    assert response.status_code == 403
    assert 'scope="incidents:read slack:post"' in response.headers["www-authenticate"]


async def test_one_challenge_names_every_scope_the_call_is_missing():
    response = await call(sign(claims(scope="offline_access")), body=tool_call("resolve_incident"))

    assert response.status_code == 403
    assert 'scope="incidents:read incidents:write"' in response.headers["www-authenticate"]
    assert "incidents:read and incidents:write" in response.json()["error_description"]


async def test_a_tool_call_without_a_token_still_gets_the_sdk_401():
    response = await call(None, body=tool_call("resolve_incident"))

    assert response.status_code == 401


async def test_a_forged_token_never_reaches_the_scope_check():
    forged = sign(claims(scope="incidents:read incidents:write"), private_key=ATTACKER_KEY)

    response = await call(forged, body=tool_call("resolve_incident"))

    assert response.status_code == 401


async def test_a_huge_body_is_refused():
    response = await call(sign(claims()), body=b"x" * (audit.MAX_BODY + 1))

    assert response.status_code == 413


async def test_the_scope_check_refuses_to_run_without_the_audit_layer():
    async def never_reached(scope, receive, send):
        raise AssertionError("the request got past the scope check")

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        pass

    layer = authz.RequireToolScopes(never_reached, JwtVerifier(CONFIG), server.TOOL_SCOPES)
    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": []}

    with pytest.raises(RuntimeError, match="inside AuditLog"):
        await layer(scope, receive, send)


def test_oauth_and_the_shared_token_never_run_together(monkeypatch):
    monkeypatch.setattr(server, "VERIFIER", JwtVerifier(CONFIG))
    monkeypatch.setenv("FLAREPOST_TOKEN", "a" * 64)

    with pytest.raises(RuntimeError, match="not both"):
        server.http_app()


def test_oauth_needs_every_setting(monkeypatch):
    monkeypatch.setenv("FLAREPOST_OAUTH_ISSUER", CONFIG.issuer)

    with pytest.raises(RuntimeError, match="FLAREPOST_OAUTH_JWKS_URL"):
        oauth_config()