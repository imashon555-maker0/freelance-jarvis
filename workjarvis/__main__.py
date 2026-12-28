"""Entry point: `python -m workjarvis` (or `workjarvis` once installed).

Starts the loopback server and opens the WorkJarvis window with pywebview. Without
pywebview (or with `--no-window`) the same page opens in the default browser instead.
When the window closes, the server stops and the bot stops with it.
"""

from __future__ import annotations

import argparse
import secrets
import threading
import time
import webbrowser

from gigloop.config import Settings

from .controller import Controller
from .server import make_server

PORT = 8766
URL_TEMPLATE = "http://{host}:{port}/"


def _bind(host: str, port: int, controller: Controller, token: str):
    last_error: OSError | None = None
    for candidate in range(port, port + 10):
        try:
            return make_server(controller, host, candidate, token)
        except OSError as exc:
            last_error = exc
            if exc.errno not in (98, 48, 10048):
                raise
    raise SystemExit(f"no free port between {port} and {port + 9}: {last_error}")


def _open_window(url: str, title: str = "WorkJarvis") -> bool:
    """Try the native window. False means pywebview is not usable here."""
    try:
        import webview
    except Exception:  # noqa: BLE001 - a missing GUI library is not an error
        return False
    try:
        webview.create_window(
            title,
            url,
            width=1380,
            height=920,
            min_size=(1000, 680),
            background_color="#04060c",
        )
        webview.start()
    except Exception as exc:  # noqa: BLE001 - fall back to the browser
        print(f"Could not open the native window ({exc}); using the browser instead.", flush=True)
        return False
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="workjarvis",
        description="WorkJarvis: the desktop window for gigloop.",
    )
    parser.add_argument("--port", type=int, default=PORT, help=f"local port (default {PORT})")
    parser.add_argument("--host", default="127.0.0.1", help="interface to bind (loopback by default)")
    parser.add_argument("--no-window", action="store_true", help="do not open the desktop window")
    parser.add_argument("--no-browser", action="store_true", help="with --no-window: do not open a browser")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings.from_env()
    controller = Controller(settings)
    token = secrets.token_urlsafe(32)
    server = _bind(args.host, args.port, controller, token)
    actual = server.server_address[1]
    shown = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = URL_TEMPLATE.format(host=shown, port=actual)

    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.3}, name="wj-http", daemon=True
    )
    thread.start()
    print("WorkJarvis", flush=True)
    print(f"  page   {url}", flush=True)
    print("  close the window to stop the app (and the bot it started)", flush=True)

    try:
        if args.no_window:
            if not args.no_browser:
                webbrowser.open(url)
            while True:
                time.sleep(0.5)
        elif not _open_window(url):
            webbrowser.open(url)
            print("  pywebview is missing: the page is open in your browser instead.", flush=True)
            print("  Press Ctrl+C in this window to stop the app.", flush=True)
            while True:
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        controller.shutdown()
        server.shutdown()
        server.server_close()
    print("WorkJarvis stopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
