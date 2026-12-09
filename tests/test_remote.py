"""How the copilot reaches a running Flarepost: its shared token, or an OAuth login with safe token storage."""

import stat
import threading
import urllib.request

import pytest
from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import OAuthToken

from flarepost import remote
from flarepost.remote import BrowserLogin, FileTokenStorage, check_authorization_url, http_options

pytestmark = pytest.mark.anyio

URL = "http://127.0.0.1:8000/mcp"


async def test_tokens_are_kept_where_only_this_user_can_read_them(tmp_path):
    storage = FileTokenStorage(URL, directory=tmp_path / "oauth")

    await storage.set_tokens(OAuthToken(access_token="access", token_type="Bearer", refresh_token="refresh"))

    assert (await storage.get_tokens()).refresh_token == "refresh"
    assert stat.S_IMODE(storage.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(storage.path.parent.stat().st_mode) == 0o700


async def test_each_server_gets_its_own_tokens(tmp_path):
    ours = FileTokenStorage(URL, directory=tmp_path)
    another = FileTokenStorage("http://127.0.0.1:9000/mcp", directory=tmp_path)

    await ours.set_tokens(OAuthToken(access_token="ours", token_type="Bearer"))

    assert await another.get_tokens() is None


def test_only_https_or_this_machine_can_be_a_login_page():
    check_authorization_url("https://login.example.com/authorize")
    check_authorization_url("http://127.0.0.1:8080/realms/flarepost/protocol/openid-connect/auth")
    for url in ("http://login.example.com/authorize", "javascript:alert(1)", "file:///etc/passwd"):
        with pytest.raises(RuntimeError, match="not https"):
            check_authorization_url(url)


def test_with_the_shared_token_there_is_no_login(monkeypatch):
    monkeypatch.setenv("FLAREPOST_TOKEN", "a" * 64)

    assert http_options(URL) == {"headers": {"Authorization": "Bearer " + "a" * 64}}


def test_without_the_shared_token_the_copilot_logs_in_with_oauth(monkeypatch):
    monkeypatch.delenv("FLAREPOST_TOKEN", raising=False)

    assert isinstance(http_options(URL)["auth"], OAuthClientProvider)


def browser_that_returns(query: str, monkeypatch, login: BrowserLogin) -> None:
    """Instead of a real browser, request the callback the way Keycloak's redirect would."""

    def visit(url: str) -> None:
        port = login.server.server_address[1]
        threading.Thread(
            target=urllib.request.urlopen, args=(f"http://127.0.0.1:{port}/callback?{query}",), daemon=True
        ).start()

    monkeypatch.setattr(remote.webbrowser, "open", visit)


async def test_the_redirect_gives_the_code_state_and_issuer(monkeypatch):
    login = BrowserLogin(port=0)
    browser_that_returns("code=c0de&state=s7ate&iss=http%3A%2F%2F127.0.0.1%3A8080%2Frealms%2Fflarepost", monkeypatch, login)

    await login.open("http://127.0.0.1:8080/realms/flarepost/protocol/openid-connect/auth")
    result = await login.wait()

    assert (result.code, result.state, result.iss) == ("c0de", "s7ate", "http://127.0.0.1:8080/realms/flarepost")


async def test_a_redirect_without_a_code_fails_without_showing_its_error(monkeypatch):
    login = BrowserLogin(port=0)
    browser_that_returns("error=access_denied&error_description=Something%20an%20attacker%20wrote", monkeypatch, login)

    await login.open("http://127.0.0.1:8080/realms/flarepost/protocol/openid-connect/auth")
    with pytest.raises(RuntimeError) as failure:
        await login.wait()

    assert "did not complete" in str(failure.value)
    assert "attacker" not in str(failure.value)