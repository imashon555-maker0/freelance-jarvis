"""The loopback HTTP server behind the WorkJarvis window.

Binds to 127.0.0.1 and mirrors the setup app's protections: a per-run token baked into
the page, a Host check against DNS rebinding, an Origin check, and JSON-only POSTs.
The page is the only client; another web site cannot read the token or drive the API.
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

from .controller import Controller

STATIC_DIR = Path(__file__).resolve().parent / "static"
TOKEN_PLACEHOLDER = b"__WORKJARVIS_TOKEN__"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _read_index(token: str) -> bytes:
    return (STATIC_DIR / "index.html").read_bytes().replace(
        TOKEN_PLACEHOLDER, token.encode("utf-8")
    )


def _hostname(host_header: str) -> str:
    if host_header.startswith("["):
        return host_header[1:].split("]", 1)[0]
    return host_header.rsplit(":", 1)[0] if ":" in host_header else host_header


def _int_query(query: dict[str, list[str]], key: str) -> int:
    raw = (query.get(key) or ["0"])[0]
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def make_handler(
    controller: Controller,
    token: str,
    allowed_hosts: frozenset[str] | None = LOOPBACK_HOSTS,
) -> type[BaseHTTPRequestHandler]:
    class WorkJarvisHandler(BaseHTTPRequestHandler):
        server_version = "workjarvis/0.2"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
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
            if length <= 0 or length > 1_000_000:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}
            return parsed if isinstance(parsed, dict) else {}

        # --- checks ------------------------------------------------------
        def _host_ok(self) -> bool:
            if allowed_hosts is None:
                return True
            return _hostname(self.headers.get("Host", "")) in allowed_hosts

        def _token_ok(self) -> bool:
            given = self.headers.get("X-Workjarvis-Token", "")
            return hmac.compare_digest(given, token)

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if origin:
                host = self.headers.get("Host", "")
                if origin not in (f"http://{host}", f"https://{host}"):
                    return False
            site = self.headers.get("Sec-Fetch-Site")
            return site is None or site in ("same-origin", "none")

        # --- routes ------------------------------------------------------
        def do_GET(self) -> None:
            if not self._host_ok():
                self._json({"error": "unexpected Host header"}, HTTPStatus.FORBIDDEN)
                return
            parsed = urlparse(self.path)
            route = parsed.path
            if route in ("/", "/index.html"):
                try:
                    self._send(_read_index(token))
                except OSError:
                    self._send(
                        b"WorkJarvis UI is missing (static/index.html)", 500, "text/plain"
                    )
                return
            if route == "/api/state":
                if not self._token_ok():
                    self._json({"error": "missing or wrong app token"}, HTTPStatus.FORBIDDEN)
                    return
                since = _int_query(parse_qs(parsed.query), "since")
                self._json(controller.state(since=since))
                return
            self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._host_ok():
                self._json({"error": "unexpected Host header"}, HTTPStatus.FORBIDDEN)
                return
            if not self._token_ok():
                self._json({"error": "missing or wrong app token"}, HTTPStatus.FORBIDDEN)
                return
            if not self._origin_ok():
                self._json({"error": "cross-origin request refused"}, HTTPStatus.FORBIDDEN)
                return
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._json(
                    {"error": "Content-Type must be application/json"},
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                )
                return
            if urlparse(self.path).path != "/api/action":
                self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
                return
            payload = self._body()
            status, body = _dispatch(controller, payload)
            self._json(body, status)

    return WorkJarvisHandler


def _dispatch(controller: Controller, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
    op = str(payload.get("op") or "").strip()
    try:
        if op == "start_bot":
            ok, message = controller.start_bot()
        elif op == "stop_bot":
            ok, message = controller.stop_bot()
        elif op == "sweep":
            ok, message = controller.start_sweep()
        elif op == "chat":
            ok, message = controller.start_chat()
        elif op == "work":
            ok, message = controller.start_work(payload.get("contract_id"), payload.get("line"))
        elif op == "pause":
            ok, message = controller.set_paused(True)
        elif op == "resume":
            ok, message = controller.set_paused(False)
        elif op == "forget":
            ok, message = controller.forget()
        elif op == "expire":
            ok, message = controller.expire()
        elif op == "approve":
            ok, message = controller.approve(payload.get("id"))
        elif op == "reject":
            ok, message = controller.reject(payload.get("id"))
        elif op == "doctor":
            items = controller.run_doctor()
            return 200, {"ok": True, "message": "Doctor finished.", "doctor": items}
        else:
            return 400, {"ok": False, "message": f"unknown action {op!r}"}
    except Exception as exc:  # noqa: BLE001 - the window shows the real reason
        return 500, {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
    return (200 if ok else 409), {"ok": ok, "message": message}


def make_server(
    controller: Controller,
    host: str = "127.0.0.1",
    port: int = 8766,
    token: str | None = None,
) -> ThreadingHTTPServer:
    if token is None:
        token = secrets.token_urlsafe(32)
    allowed = LOOPBACK_HOSTS if host in LOOPBACK_HOSTS else None
    server = ThreadingHTTPServer((host, port), make_handler(controller, token, allowed))
    server.daemon_threads = True
    return server
