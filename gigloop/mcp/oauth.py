"""OAuth 2.1 for MCP, implemented for a local CLI.

Flow (MCP authorization spec):
  1. discover protected resource metadata (from the 401 challenge, or the well-known path)
  2. discover the authorization server metadata
  3. get a client id — dynamic client registration (we are a local CLI, so no hosted
     metadata document to act as a CIMD)
  4. authorise with PKCE S256, `resource` = the MCP endpoint
  5. catch the code on a loopback redirect
  6. exchange it for tokens, store them owner-only, refresh before expiry

Nothing here prints or logs a token.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import secrets
import subprocess
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str | None
    expires_at: float
    token_type: str = "Bearer"
    scope: str | None = None
    resource: str | None = None
    client_id: str | None = None
    token_endpoint: str | None = None

    @property
    def expires_in(self) -> float:
        return self.expires_at - time.time()

    def redacted(self) -> dict[str, object]:
        return {**asdict(self), "access_token": "***", "refresh_token": "***"}


def _parse_whoami_sid(output: str) -> str | None:
    """SID from `whoami /user /fo csv /nh`, e.g. "PC\\alice","S-1-5-21-..."."""
    try:
        row = next(csv.reader(io.StringIO(output)))
    except (StopIteration, csv.Error):
        return None
    sid = row[-1].strip() if row else ""
    return sid if sid.startswith("S-") else None


def _current_user_sid() -> str | None:
    """The current Windows user's security ID, or None if it cannot be read."""
    try:
        done = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return _parse_whoami_sid(done.stdout)


def _lock_argv(path: Path, sid: str) -> list[str]:
    """The icacls call that replaces a file's permissions with one entry for `sid`."""
    return ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"]


def lock_to_owner(path: Path | str) -> None:
    """Make `path` readable and writable only by the current user.

    POSIX uses chmod 0600. A Windows file inherits permissions that let every account
    on the PC read it, so `os.chmod` is not enough there: remove the inherited entries
    and grant the file only to the current user's security ID. Raises OSError when the
    lock cannot be applied.
    """
    file = Path(path)
    if os.name != "nt":
        file.chmod(0o600)
        return
    sid = _current_user_sid()
    if sid is None:
        raise OSError(f"could not find your Windows user ID to lock {file}")
    try:
        done = subprocess.run(
            _lock_argv(file, sid),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError(f"could not lock {file} to your Windows user: {exc}") from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip() or f"exit code {done.returncode}"
        raise OSError(f"could not lock {file} to your Windows user: {detail}")


class TokenStore:
    """Token file, readable only by its owner, never inside the repo's tracked files."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def load(self) -> TokenSet | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        try:
            return TokenSet(**data)
        except TypeError:
            return None

    def save(self, tokens: TokenSet) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(asdict(tokens), indent=2), encoding="utf-8")
        lock_to_owner(self.path)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    return verifier, challenge


def _get_json(url: str) -> dict:
    import httpx

    response = httpx.get(url, timeout=30.0, headers={"Accept": "application/json"})
    response.raise_for_status()
    return response.json()


def discover_resource_metadata(
    mcp_url: str, *, resource_metadata_url: str | None = None
) -> dict:
    """RFC 9728 discovery, preferring the URL named in the 401 challenge."""
    candidates: list[str] = []
    if resource_metadata_url:
        candidates.append(resource_metadata_url)
    parsed = urllib.parse.urlparse(mcp_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    candidates.append(f"{base}/.well-known/oauth-protected-resource{parsed.path}")
    candidates.append(f"{base}/.well-known/oauth-protected-resource")

    errors: list[str] = []
    for candidate in candidates:
        try:
            data = _get_json(candidate)
            if data.get("authorization_servers"):
                return data
            errors.append(f"{candidate}: no authorization_servers")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{candidate}: {exc}")
    raise RuntimeError("could not discover protected resource metadata: " + "; ".join(errors))


def discover_auth_server(issuer: str) -> dict:
    """RFC 8414 then OIDC discovery, with the issuer cross-check the spec requires."""
    parsed = urllib.parse.urlparse(issuer)
    base = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    candidates = [
        f"{base}/.well-known/oauth-authorization-server{path}",
        f"{base}/.well-known/openid-configuration{path}",
        f"{issuer.rstrip('/')}/.well-known/openid-configuration",
    ]
    errors: list[str] = []
    for candidate in candidates:
        try:
            data = _get_json(candidate)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{candidate}: {exc}")
            continue
        if data.get("issuer") and data["issuer"].rstrip("/") != issuer.rstrip("/"):
            errors.append(f"{candidate}: issuer mismatch ({data['issuer']})")
            continue
        methods = data.get("code_challenge_methods_supported")
        if methods is not None and "S256" not in methods:
            raise RuntimeError(
                f"{issuer} does not support PKCE S256; refusing to continue"
            )
        return data
    raise RuntimeError("could not discover authorization server metadata: " + "; ".join(errors))


def register_client(as_meta: dict, redirect_uri: str) -> str:
    """Dynamic client registration, the only option available to a local CLI."""
    endpoint = as_meta.get("registration_endpoint")
    if not endpoint:
        raise RuntimeError(
            "the authorization server advertises no registration_endpoint. MCP prefers a "
            "Client ID Metadata Document, which needs an HTTPS URL this local CLI cannot host. "
            "Ask the provider for a pre-registered client_id, or sign in through a client that "
            "does the flow (e.g. `claude mcp add --transport http upwork mcp.upwork.com/mcp`)."
        )
    import httpx

    response = httpx.post(
        endpoint,
        json={
            "client_name": "gigloop",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "application_type": "native",
        },
        timeout=30.0,
        headers={"Accept": "application/json"},
    )
    response.raise_for_status()
    client_id = response.json().get("client_id")
    if not client_id:
        raise RuntimeError("registration succeeded but returned no client_id")
    return str(client_id)


class _CallbackHandler(BaseHTTPRequestHandler):
    code: str | None = None
    state: str | None = None
    error: str | None = None

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        type(self).code = (params.get("code") or [None])[0]
        type(self).state = (params.get("state") or [None])[0]
        type(self).error = (params.get("error") or [None])[0]

        body = (
            b"<html><body><p>Authorised. You can close this tab and return to the terminal.</p>"
            b"</body></html>"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        pass  # keep the terminal quiet


class LoopbackReceiver:
    """Catches the redirect on 127.0.0.1:<random port>."""

    def __init__(self) -> None:
        self.server: HTTPServer | None = None
        self.thread: threading.Thread | None = None

    def __enter__(self) -> LoopbackReceiver:
        _CallbackHandler.code = None
        _CallbackHandler.state = None
        _CallbackHandler.error = None
        self.server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def redirect_uri(self) -> str:
        assert self.server is not None
        return f"http://127.0.0.1:{self.server.server_port}/callback"

    def wait(self, timeout: float = 300.0) -> tuple[str | None, str | None, str | None]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if _CallbackHandler.code or _CallbackHandler.error:
                return _CallbackHandler.code, _CallbackHandler.state, _CallbackHandler.error
            time.sleep(0.15)
        return None, None, "timeout waiting for the browser redirect"

    def __exit__(self, *_exc: object) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


def login(
    mcp_url: str,
    store: TokenStore,
    *,
    browser: Callable[[str], None] | None = None,
    open_browser: bool = True,
    timeout: float = 300.0,
    resource_metadata_url: str | None = None,
) -> TokenSet:
    """Run the whole flow and persist the tokens."""
    prm = discover_resource_metadata(mcp_url, resource_metadata_url=resource_metadata_url)
    issuer = prm["authorization_servers"][0]
    as_meta = discover_auth_server(issuer)

    scopes = " ".join(prm.get("scopes_supported") or [])
    verifier, challenge = pkce_pair()

    with LoopbackReceiver() as receiver:
        client_id = register_client(as_meta, receiver.redirect_uri)

        query = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": receiver.redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": secrets.token_urlsafe(16),
            "resource": mcp_url,
        }
        if scopes:
            query["scope"] = scopes
        authorize_url = f"{as_meta['authorization_endpoint']}?{urllib.parse.urlencode(query)}"

        if browser is not None:
            browser(authorize_url)
        elif open_browser:
            import webbrowser

            webbrowser.open(authorize_url)
        else:
            print(f"Open this URL to authorise:\n\n{authorize_url}\n")

        code, state, error = receiver.wait(timeout=timeout)

    if error:
        raise RuntimeError(f"authorization failed: {error}")
    if not code:
        raise RuntimeError("no authorization code received")
    if state != query["state"]:
        raise RuntimeError("state mismatch on the redirect — refusing the code")

    tokens = exchange_code(
        as_meta["token_endpoint"],
        client_id=client_id,
        code=code,
        verifier=verifier,
        redirect_uri=receiver.redirect_uri,
        resource=mcp_url,
    )
    store.save(tokens)
    return tokens


def exchange_code(
    token_endpoint: str,
    *,
    client_id: str,
    code: str,
    verifier: str,
    redirect_uri: str,
    resource: str | None = None,
) -> TokenSet:
    import httpx

    payload = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": redirect_uri,
    }
    if resource:
        payload["resource"] = resource
    response = httpx.post(
        token_endpoint, data=payload, timeout=30.0, headers={"Accept": "application/json"}
    )
    response.raise_for_status()
    data = response.json()
    return TokenSet(
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token"),
        expires_at=time.time() + float(data.get("expires_in", 3600)),
        token_type=data.get("token_type", "Bearer"),
        scope=data.get("scope"),
        resource=resource,
        client_id=client_id,
        token_endpoint=token_endpoint,
    )


def refresh(tokens: TokenSet) -> TokenSet:
    if not (tokens.refresh_token and tokens.token_endpoint and tokens.client_id):
        raise RuntimeError("no refresh_token; run `gigloop upwork login` again")
    import httpx

    response = httpx.post(
        tokens.token_endpoint,
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens.refresh_token,
            "client_id": tokens.client_id,
            **({"resource": tokens.resource} if tokens.resource else {}),
        },
        timeout=30.0,
        headers={"Accept": "application/json"},
    )
    response.raise_for_status()
    data = response.json()
    return TokenSet(
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token", tokens.refresh_token),
        expires_at=time.time() + float(data.get("expires_in", 3600)),
        token_type=data.get("token_type", tokens.token_type),
        scope=data.get("scope", tokens.scope),
        resource=tokens.resource,
        client_id=tokens.client_id,
        token_endpoint=tokens.token_endpoint,
    )


class OAuthTokenProvider:
    """Callable for the transport: returns a valid access token, refreshing when close."""

    def __init__(self, store: TokenStore, *, refresh_leeway: float = 60.0) -> None:
        self.store = store
        self.refresh_leeway = refresh_leeway
        self._tokens = store.load()
        self._lock = threading.Lock()

    def __call__(self) -> str | None:
        # The poll thread and a button handler can ask at the same time; refresh once.
        with self._lock:
            if self._tokens is None:
                return None
            if self._tokens.expires_in <= self.refresh_leeway:
                self._tokens = refresh(self._tokens)
                self.store.save(self._tokens)
            return self._tokens.access_token
