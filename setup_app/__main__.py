"""Entry point: `python -m setup_app` (or `gigloop-setup` once installed)."""

from __future__ import annotations

import argparse
import secrets
import sys
import webbrowser
from pathlib import Path

from . import payload
from .installer import STEPS, SetupError, SetupSession
from .server import make_server

URL_TEMPLATE = "http://{host}:{port}/"


def _bind(host: str, port: int, session: SetupSession, token: str):
    """Try a few neighbouring ports: a stale installer on 8765 must not block setup."""
    last_error: OSError | None = None
    for candidate in range(port, port + 10):
        try:
            return make_server(session, host, candidate, token)
        except OSError as exc:
            last_error = exc
            if exc.errno not in (98, 48, 10048):
                raise
    raise SystemExit(f"no free port between {port} and {port + 9}: {last_error}")


def run_web(session: SetupSession, host: str, port: int, open_browser: bool) -> int:
    # One secret per run, baked into the page: another web page cannot read it, so it
    # cannot drive this API even though it can reach 127.0.0.1.
    token = secrets.token_urlsafe(32)
    server = _bind(host, port, session, token)
    actual = server.server_address[1]
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = URL_TEMPLATE.format(host=shown, port=actual)

    # flush=True: people run this redirected to a log as often as in a terminal.
    print("gigloop setup", flush=True)
    print(f"  project   {session.root}", flush=True)
    print(f"  python    {sys.version.split()[0]} ({sys.executable})", flush=True)
    print(f"  open      {url}", flush=True)
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("  warning   bound beyond loopback: anyone who can reach this port can set", flush=True)
        print("            your bot token through the page. Stop it when you are done.", flush=True)
    print(
        "  Ctrl+C to stop the setup app. It changes nothing until you press a button.",
        flush=True,
    )

    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001 - a browser that refuses is not an error
            print("  could not open a browser; open the URL above yourself")
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
    return 0


def _ask_settings(session: SetupSession) -> None:
    values = session.values
    if not values["TELEGRAM_BOT_TOKEN"]:
        token = input("\nTelegram bot token from @BotFather (blank to skip): ").strip()
        if token:
            session.set_values({"telegram_token": token})
    if not values["TELEGRAM_ALLOWED_USER_IDS"]:
        ids = input("Your Telegram user ID from @userinfobot (blank to skip): ").strip()
        if ids:
            session.set_values({"allowed_user_ids": ids})


def run_cli(session: SetupSession, interactive: bool) -> int:
    print("gigloop setup -- terminal mode")
    print(f"  project   {session.root}")
    print(f"  python    {sys.version.split()[0]} ({sys.executable})")

    asked = False
    for step in STEPS:
        if interactive and not asked and step.id == "env":
            _ask_settings(session)
            asked = True
        print(f"\n== {step.title}")
        try:
            status, message = session.run_step(step.id)
        except SetupError as exc:
            print(f"[fail] {exc}")
            return 1
        print(f"[{status}] {message}")

    state = session.state()
    if state["ready"]:
        print("\nSetup complete. Start the agent with:\n")
        print(f"  {session.next_command()}\n")
        print("Then open Telegram, message your bot, and approve your first proposal.")
        return 0

    blocking = [s for s in state["steps"] if s["required"] and s["status"] != "ok"]
    print("\nNot finished yet. These required steps are open:")
    for step in blocking:
        print(f"  - {step['title']}: {step['message'] or step['status']}")
    return 1


def default_root() -> Path:
    """~/gigloop for a shared .exe; this checkout when run from source."""
    if payload.frozen():
        return payload.default_root()
    return Path(__file__).resolve().parent.parent


def unpack_bundled(root: Path) -> int | None:
    """Write the source carried inside the .exe into the install directory."""
    source = payload.bundled_payload()
    if source is None:
        return None
    try:
        return payload.materialize(source, root)
    except OSError as exc:
        raise SystemExit(f"could not unpack the installer into {root}: {exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gigloop-setup",
        description="Install and configure gigloop on this machine.",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="install directory (default: ~/gigloop from the .exe, this repo from source)",
    )
    parser.add_argument("--port", type=int, default=8765, help="port for the setup page")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="interface to bind (loopback by default; the page accepts a secret)",
    )
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser")
    parser.add_argument(
        "--cli",
        action="store_true",
        help="run every step in this terminal instead of serving a page",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="with --cli: do not prompt for the token or user ID",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.root).resolve() if args.root else default_root()
    unpacked = unpack_bundled(root)
    if unpacked:
        print(f"unpacked gigloop into {root} ({unpacked} files)")
    session = SetupSession(root)

    if args.cli:
        return run_cli(session, interactive=not args.yes)
    return run_web(session, args.host, args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    raise SystemExit(main())
