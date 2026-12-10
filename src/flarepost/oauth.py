"""OAuth for the HTTP server: Flarepost is a resource server that checks Keycloak's signed tokens."""

import os
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx2
import jwt
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Extension
from pydantic import AnyHttpUrl

from flarepost.scopes import INCIDENTS_READ

ISSUER_ENV = "FLAREPOST_OAUTH_ISSUER"
RESOURCE_ENV = "FLAREPOST_OAUTH_RESOURCE"
JWKS_URL_ENV = "FLAREPOST_OAUTH_JWKS_URL"
SETTINGS = (ISSUER_ENV, RESOURCE_ENV, JWKS_URL_ENV)
# Flarepost's own scopes are part of its contract, not deployment settings.
# Every token needs the base scope; the SDK publishes it as scopes_supported,
# so clients ask for exactly this instead of guessing. Each tool may need one
# more, which clients ask for when they first call it (see authz.py).
REQUIRED_SCOPES = [INCIDENTS_READ]
TIMEOUT = httpx2.Timeout(10, connect=5)
# Keycloak signs with RS256. The algorithm is fixed here and never read from
# the token, or a forged token could ask for "none" or HS256.
ALGORITHMS = ["RS256"]
# An unknown kid may mean Keycloak rotated its keys, so they are downloaded
# again, but at most once a minute: made-up kids must not flood Keycloak.
REFRESH_AFTER = 60
CLIENT_CREDENTIALS = "io.modelcontextprotocol/oauth-client-credentials"


@dataclass(frozen=True)
class OAuthConfig:
    issuer: str
    resource: str
    jwks_url: str


class ClientCredentials(Extension):
    """Tell clients in server/discover that machines may connect with the OAuth client credentials grant.

    Flarepost has nothing extra to do for them: a machine's token is checked
    like a person's, its signature, audience and expiry, and the scope of each
    tool. Advertising it lets a service know before it tries.
    """

    identifier = CLIENT_CREDENTIALS


def oauth_config() -> OAuthConfig | None:
    """Read the OAuth settings from the environment: all of them, or none."""
    values = {name: os.environ.get(name, "") for name in SETTINGS}
    if not any(values.values()):
        return None
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise RuntimeError("OAuth needs every setting. Missing: " + ", ".join(missing))
    return OAuthConfig(issuer=values[ISSUER_ENV], resource=values[RESOURCE_ENV], jwks_url=values[JWKS_URL_ENV])


def auth_settings(config: OAuthConfig) -> AuthSettings:
    """What the SDK publishes as Protected Resource Metadata, and what it enforces on every token."""
    return AuthSettings(
        issuer_url=AnyHttpUrl(config.issuer),
        resource_server_url=AnyHttpUrl(config.resource),
        required_scopes=REQUIRED_SCOPES,
        validate_token_resource=True,
    )


def resource_metadata_url(config: OAuthConfig) -> str:
    """Where the metadata is published: the well-known path goes before the resource's own path (RFC 9728)."""
    url = urlsplit(config.resource)
    return f"{url.scheme}://{url.netloc}/.well-known/oauth-protected-resource{url.path}"


class JwtVerifier:
    """Check each token's signature with Keycloak's public keys (JWKS), then its issuer, audience and expiry.

    The SDK checks the audience and the expiry again: if one of the two
    checks is ever misconfigured, the other one still holds.
    """

    def __init__(self, config: OAuthConfig, transport: httpx2.AsyncBaseTransport | None = None):
        self.config = config
        self.transport = transport
        self.keys: jwt.PyJWKSet | None = None
        self.fetched_at = float("-inf")

    async def verify_token(self, token: str) -> AccessToken | None:
        """What the SDK asks for: the token if it is valid, None if not."""
        access, _ = await self.inspect(token)
        return access

    async def inspect(self, token: str) -> tuple[AccessToken | None, str | None]:
        """The token if it is valid, or why it was refused.

        It writes nothing: the audit layer records the reason once, in the line
        of the request, and never the token itself.
        """
        try:
            key = await self._signing_key(jwt.get_unverified_header(token).get("kid"))
            claims = jwt.decode(
                token,
                key.key,
                algorithms=ALGORITHMS,
                issuer=self.config.issuer,
                audience=self.config.resource,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except (jwt.PyJWTError, httpx2.HTTPError, ValueError) as error:
            return None, type(error).__name__
        access = AccessToken(
            token=token,
            client_id=claims.get("azp") or claims.get("client_id") or "",
            scopes=claims.get("scope", "").split(),
            expires_at=int(claims["exp"]),
            resource=self.config.resource,
            subject=claims["sub"],
            claims=claims,
        )
        return access, None

    async def _signing_key(self, kid: str | None) -> jwt.PyJWK:
        key = self._find(kid)
        if key is None and time.monotonic() - self.fetched_at >= REFRESH_AFTER:
            self.keys = await self._fetch()
            self.fetched_at = time.monotonic()
            key = self._find(kid)
        if key is None:
            raise jwt.InvalidKeyError(f"No signing key with kid {kid!r}")
        return key

    def _find(self, kid: str | None) -> jwt.PyJWK | None:
        """A signing key with this kid. Keycloak also publishes an encryption key, which never verifies."""
        if self.keys is None:
            return None
        return next((key for key in self.keys.keys if key.key_id == kid and key.public_key_use in ("sig", None)), None)

    async def _fetch(self) -> jwt.PyJWKSet:
        async with httpx2.AsyncClient(timeout=TIMEOUT, transport=self.transport) as http:
            response = await http.get(self.config.jwks_url)
            response.raise_for_status()
        return jwt.PyJWKSet.from_dict(response.json())