from __future__ import annotations

import os
import stat
import time
from pathlib import Path

import httpx
import pytest

from gigloop.mcp.fake_server import FakeMcpServer
from gigloop.mcp.oauth import (
    OAuthTokenProvider,
    TokenSet,
    TokenStore,
    discover_auth_server,
    discover_resource_metadata,
    login,
    pkce_pair,
)


def _browser(url: str) -> None:
    """Stand in for the user's browser: follow the authorize redirect."""
    httpx.get(url, follow_redirects=True, timeout=10.0)


def test_pkce_pair_is_s256() -> None:
    import base64
    import hashlib

    verifier, challenge = pkce_pair()
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    assert challenge == expected
    assert 43 <= len(verifier) <= 128


def test_discovery(server_and_urls) -> None:
    fake, mcp_url = server_and_urls
    prm = discover_resource_metadata(mcp_url)
    assert prm["authorization_servers"] == [fake.base_url]
    meta = discover_auth_server(prm["authorization_servers"][0])
    assert meta["token_endpoint"].endswith("/token")
    assert "S256" in meta["code_challenge_methods_supported"]


def test_full_login_persists_tokens(server_and_urls, tmp_path: Path) -> None:
    _fake, mcp_url = server_and_urls
    store = TokenStore(tmp_path / "tokens" / "upwork.json")

    tokens = login(mcp_url, store, browser=_browser, open_browser=False)

    assert tokens.access_token == "fake-access-token"
    assert tokens.refresh_token == "fake-refresh-token"
    assert tokens.expires_in > 3000

    saved = store.load()
    assert saved is not None and saved.access_token == "fake-access-token"

    if os.name == "posix":
        mode = stat.S_IMODE(store.path.stat().st_mode)
        assert mode == 0o600, f"token file mode {oct(mode)}"


def test_provider_refreshes_expiring_token(server_and_urls, tmp_path: Path) -> None:
    fake, mcp_url = server_and_urls
    store = TokenStore(tmp_path / "upwork.json")
    store.save(
        TokenSet(
            access_token="expiring-token",
            refresh_token="r",
            expires_at=time.time() + 5,  # inside the leeway
            client_id="fake-client",
            token_endpoint=f"{fake.base_url}/token",
            resource=mcp_url,
        )
    )
    provider = OAuthTokenProvider(store, refresh_leeway=60)
    assert provider() == "refreshed-token"
    saved = store.load()
    assert saved is not None and saved.access_token == "refreshed-token"


def test_provider_returns_none_without_tokens(tmp_path: Path) -> None:
    provider = OAuthTokenProvider(TokenStore(tmp_path / "absent.json"))
    assert provider() is None


@pytest.fixture()
def server_and_urls():
    with FakeMcpServer() as fake:
        yield fake, fake.mcp_url
