"""Plain-word health checks: Telegram, local model, Upwork sign-in, database, samples.

Used by `/doctor` in Telegram and `gigloop doctor` in the terminal. The Ollama probe is
read-only. The Telegram check reads settings only and never prints the token.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .config import Settings
from .db import Database
from .models import Profile

OK = "ok"
WARN = "warn"
FAIL = "fail"
MARKS = {OK: "OK  ", WARN: "WARN", FAIL: "FAIL"}


@dataclass(frozen=True)
class DoctorItem:
    level: str
    label: str
    text: str


def _probe_ollama(base_url: str, timeout: float = 3.0) -> tuple[bool, list[str], str]:
    root = base_url.rstrip("/").removesuffix("/v1")
    try:
        with urllib.request.urlopen(f"{root}/api/tags", timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, [], str(getattr(exc, "reason", exc))
    except json.JSONDecodeError:
        return False, [], "the server answered, but not like Ollama"
    names = [str(item.get("name", "")) for item in payload.get("models", []) if item]
    return True, [name for name in names if name], ""


def _tag(name: str) -> str:
    name = name.strip()
    return name if ":" in name else f"{name}:latest"


def check_telegram(settings: Settings) -> DoctorItem:
    if not settings.telegram_token:
        return DoctorItem(
            FAIL, "Telegram", "No bot token in .env. Run the setup page, then Write .env."
        )
    if not settings.allowed_user_ids:
        return DoctorItem(
            FAIL,
            "Telegram",
            "The bot token is set, but TELEGRAM_ALLOWED_USER_IDS is empty, so nobody "
            "can use the bot.",
        )
    ids = ", ".join(str(item) for item in sorted(settings.allowed_user_ids))
    return DoctorItem(OK, "Telegram", f"Token is set. Allowed user IDs: {ids}.")


def check_ollama(settings: Settings, timeout: float = 3.0) -> DoctorItem:
    running, models, error = _probe_ollama(settings.ollama_base_url, timeout)
    if not running:
        return DoctorItem(
            WARN,
            "Local model",
            f"Ollama is not answering at {settings.ollama_base_url} ({error}). Start "
            "Ollama, then run /doctor again.",
        )
    if not any(_tag(name) == _tag(settings.model_main) for name in models):
        return DoctorItem(
            WARN,
            "Local model",
            f"Ollama runs, but {settings.model_main} is not pulled. In the black window "
            f"run: ollama pull {settings.model_main}",
        )
    return DoctorItem(OK, "Local model", f"Ollama runs and {settings.model_main} is ready.")


def check_upwork(settings: Settings) -> DoctorItem:
    from .mcp.oauth import TokenStore

    try:
        tokens = TokenStore(settings.upwork_token_path).load()
    except Exception as exc:  # noqa: BLE001 - show the real reason
        return DoctorItem(WARN, "Upwork", f"Could not read the Upwork sign-in: {exc}")
    if tokens is None:
        return DoctorItem(
            WARN, "Upwork", "Not signed in. Run `gigloop upwork login` in the black window."
        )
    expires = float(getattr(tokens, "expires_at", 0) or 0)
    left = int(expires - time.time())
    if left > 0:
        return DoctorItem(
            OK,
            "Upwork",
            f"Signed in. The access token lasts about {left // 60} more minute(s); the "
            "bot renews it by itself.",
        )
    return DoctorItem(
        OK,
        "Upwork",
        "Signed in. The access token has expired, but the refresh token lets the bot "
        "renew it. If you see HTTP 403, run `gigloop upwork login`.",
    )


def check_database(settings: Settings, db: Database) -> DoctorItem:
    try:
        pending = db.pending_count()
    except Exception as exc:  # noqa: BLE001
        return DoctorItem(FAIL, "Database", f"Cannot read {settings.db_path}: {exc}")
    return DoctorItem(
        OK, "Database", f"Writable at {settings.db_path}. Pending approvals: {pending}."
    )


def check_samples(profile: Profile | None) -> DoctorItem:
    if profile is None:
        return DoctorItem(WARN, "Samples", "No profile loaded.")
    if profile.samples:
        return DoctorItem(OK, "Samples", f"{len(profile.samples)} proof link(s) in the profile.")
    return DoctorItem(
        WARN,
        "Samples",
        "No proof links yet. Proposals go out without a link. Add one real sample link "
        "in gigloop/fixtures.py when you have a page to show.",
    )


def run_doctor(
    settings: Settings, db: Database, profile: Profile | None = None
) -> list[DoctorItem]:
    return [
        check_telegram(settings),
        check_ollama(settings),
        check_upwork(settings),
        check_database(settings, db),
        check_samples(profile),
    ]


def format_doctor(items: list[DoctorItem]) -> str:
    lines = ["Doctor"]
    for item in items:
        lines.append(f"{MARKS.get(item.level, item.level)}  {item.label}: {item.text}")
    bad = sum(1 for item in items if item.level != OK)
    lines.append("")
    lines.append("All checks look good." if bad == 0 else f"{bad} item(s) need a look.")
    return "\n".join(lines)
