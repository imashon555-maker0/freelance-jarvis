"""A dependency-free local web UI for the installer.

Binds to loopback by default because the page accepts a bot token. `--host 0.0.0.0` is
supported for people running it in a container, but the default is the safe one.
"""

from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .installer import SetupError, SetupSession

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _read_index() -> bytes:
    return (STATIC_DIR / "index.html").read_bytes()


def make_handler(session: SetupSession) -> type[BaseHTTPRequestHandler]:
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

        # --- routes ------------------------------------------------------
        def do_GET(self) -> None:
            route = urlparse(self.path).path
            if route in ("/", "/index.html"):
                try:
                    self._send(_read_index())
                except OSError:
                    self._send(b"setup UI is missing (static/index.html)", 500, "text/plain")
                return
            if route == "/api/state":
                self._json(session.state(since=self._since()))
                return
            if route == "/api/health":
                self._json({"ok": True})
                return
            self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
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
    session: SetupSession, host: str = "127.0.0.1", port: int = 8765
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(session))
    server.daemon_threads = True
    return server


def serve_in_background(server: ThreadingHTTPServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread
