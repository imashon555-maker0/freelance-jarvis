"""A dependency-free local web UI for the installer.

Binds to loopback by default because the page accepts a bot token. Every API call must
carry the per-run token that is baked into the page, so a web page you happen to visit
cannot drive the installer. `--host 0.0.0.0` is supported for people running it in a
container, but the default is the safe one.
"""

from __future__ import annotations

import hmac
import json
import secrets
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .installer import SetupError, SetupSession

STATIC_DIR = Path(__file__).resolve().parent / "static"
TOKEN_PLACEHOLDER = b"__SETUP_TOKEN__"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _read_index(token: str) -> bytes:
    return (STATIC_DIR / "index.html").read_bytes().replace(
        TOKEN_PLACEHOLDER, token.encode("utf-8")
    )


def _hostname(host_header: str) -> str:
    """`127.0.0.1:8765` -> `127.0.0.1`; `[::1]:8765` -> `::1`."""
    if host_header.startswith("["):
        return host_header[1:].split("]", 1)[0]
    return host_header.rsplit(":", 1)[0] if ":" in host_header else host_header


def make_handler(
    session: SetupSession,
    token: str,
    allowed_hosts: frozenset[str] | None = LOOPBACK_HOSTS,
) -> type[BaseHTTPRequestHandler]:
    """`allowed_hosts=None` means any Host header is accepted (bound beyond loopback)."""

    class SetupHandler(BaseHTTPRequestHandler):
        server_version = "gigloop-setup/0.1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            """Keep the console for the installer's own output."""
            return

        # --- plumbing ----------------------------------------------------
        def _send(self, body: bytes, status: int = 200, ctype: str = "text/html") -> None:
            self.send_response(status)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: dict[str, object], status: int = 200) -> None:
            self._send(json.dumps(payload).encode("utf-8"), status, "application/json")

        def _body(self) -> dict[str, object]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}
            return parsed if isinstance(parsed, dict) else {}

        def _since(self) -> int:
            query = parse_qs(urlparse(self.path).query)
            raw = (query.get("since") or ["0"])[0]
            try:
                return max(0, int(raw))
            except ValueError:
                return 0

        # --- request checks ----------------------------------------------
        def _host_ok(self) -> bool:
            """Refuse a Host we were not started for: that is what stops DNS rebinding."""
            if allowed_hosts is None:
                return True
            return _hostname(self.headers.get("Host", "")) in allowed_hosts

        def _token_ok(self) -> bool:
            """The page carries a per-run token; a page from another origin cannot read it."""
            given = self.headers.get("X-Setup-Token", "")
            return hmac.compare_digest(given, token)

        def _origin_ok(self) -> bool:
            """Belt and braces: a browser tells us where the request came from."""
            origin = self.headers.get("Origin")
            if origin:
                host = self.headers.get("Host", "")
                if origin not in (f"http://{host}", f"https://{host}"):
                    return False
            site = self.headers.get("Sec-Fetch-Site")
            return site is None or site in ("same-origin", "none")

        def _refuse(self, reason: str, status: int = HTTPStatus.FORBIDDEN) -> None:
            self._json({"error": reason}, status)

        # --- routes ------------------------------------------------------
        def do_GET(self) -> None:
            if not self._host_ok():
                self._refuse("unexpected Host header")
                return

            route = urlparse(self.path).path
            if route in ("/", "/index.html"):
                try:
                    self._send(_read_index(token))
                except OSError:
                    self._send(b"setup UI is missing (static/index.html)", 500, "text/plain")
                return

            if route.startswith("/api/"):
                if not self._token_ok():
                    self._refuse("missing or wrong setup token")
                    return
                if route == "/api/state":
                    self._json(session.state(since=self._since()))
                    return

            self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._host_ok():
                self._refuse("unexpected Host header")
                return
            if not self._token_ok():
                self._refuse("missing or wrong setup token")
                return
            if not self._origin_ok():
                self._refuse("cross-origin request refused")
                return

            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                # A plain-text body is what a cross-site form can send without a preflight.
                self._refuse("Content-Type must be application/json", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                return

            route = urlparse(self.path).path
            payload = self._body()

            if route == "/api/step":
                step_id = str(payload.get("id", "")).strip()
                try:
                    session.start(step_id)
                except SetupError as exc:
                    self._json({"error": str(exc)}, HTTPStatus.CONFLICT)
                    return
                self._json({"started": step_id}, HTTPStatus.ACCEPTED)
                return

            if route == "/api/env":
                try:
                    session.set_values(
                        {
                            key: payload[key]
                            for key in (
                                "telegram_token",
                                "allowed_user_ids",
                                "model_main",
                                "ollama_base_url",
                                "rate_floor_hourly",
                                "rate_floor_fixed",
                                "score_threshold",
                                "upwork_days_posted",
                                "upwork_verified_payment_only",
                                "upwork_search_keywords",
                                "quiet_start",
                                "quiet_end",
                            )
                            if key in payload
                        }
                    )
                except SetupError as exc:
                    self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                self._json({"saved": True, "values": session.public_values()})
                return

            self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    return SetupHandler


def make_server(
    session: SetupSession,
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str | None = None,
) -> ThreadingHTTPServer:
    """Build the server. `token` is the per-run secret the page must send back."""
    if token is None:
        token = secrets.token_urlsafe(32)
    allowed = LOOPBACK_HOSTS if host in LOOPBACK_HOSTS else None
    server = ThreadingHTTPServer((host, port), make_handler(session, token, allowed))
    server.daemon_threads = True
    return server
