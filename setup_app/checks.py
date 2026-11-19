"""Environment probes. Stdlib only, no project imports: this runs pre-install."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

MIN_PYTHON = (3, 12)
MIN_PYTHON_TEXT = "Python 3.12 or newer"
TELEGRAM_API = "https://api.telegram.org"
OLLAMA_DOWNLOAD = "https://ollama.com/download"


def python_ok(version_info: object) -> bool:
    """True when an interpreter is new enough for the package."""
    try:
        major, minor = int(version_info[0]), int(version_info[1])  # type: ignore[index]
    except (TypeError, IndexError, ValueError):
        return False
    return (major, minor) >= MIN_PYTHON


VERSION_PROBE = "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)"

# Ordered by preference. `py -3.13` is the Windows launcher; the rest are plain names.
PYTHON_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("py", "-3.13"),
    ("py", "-3.12"),
    ("python3.13",),
    ("python3.12",),
    ("python3",),
    ("python",),
)


def _runs_python(argv: list[str]) -> bool:
    """True when this command exists and reports Python 3.12 or newer."""
    try:
        done = subprocess.run(
            [*argv, "-c", VERSION_PROBE],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def find_system_python() -> list[str] | None:
    """A real interpreter on this machine, new enough to build a virtual environment.

    A frozen installer cannot use `sys.executable`: that is the .exe itself. So the
    installer looks for the machine's own Python instead of pretending to have one.
    """
    for candidate in PYTHON_CANDIDATES:
        if shutil.which(candidate[0]) and _runs_python(list(candidate)):
            return list(candidate)
    return None


def venv_python(venv_dir: Path | str) -> Path:
    """Path of the interpreter inside a virtual environment, on either platform."""
    base = Path(venv_dir)
    if os.name == "nt":
        return base / "Scripts" / "python.exe"
    return base / "bin" / "python"


def parse_user_ids(raw: str) -> frozenset[int]:
    """Numeric Telegram IDs. Anything else is an error, not silently dropped."""
    ids: list[int] = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            raise ValueError(
                f"TELEGRAM_ALLOWED_USER_IDS must be numeric Telegram user IDs, got {part!r}. "
                "Send /start to @userinfobot to get yours."
            )
        ids.append(int(part))
    return frozenset(ids)


def looks_like_token(token: str) -> bool:
    """A Telegram bot token is `<digits>:<secret>`. Shape only; the API is the judge."""
    head, _, tail = token.strip().partition(":")
    return bool(head) and head.isdigit() and len(tail) >= 20 and " " not in token.strip()


def normalise_tag(model: str) -> str:
    name = model.strip()
    if not name:
        return name
    return name if ":" in name else f"{name}:latest"


def model_present(models: list[str], wanted: str) -> bool:
    target = normalise_tag(wanted)
    return any(normalise_tag(item) == target for item in models)


@dataclass(frozen=True)
class TelegramCheck:
    ok: bool
    username: str | None = None
    error: str | None = None


def verify_telegram(token: str, timeout: float = 15.0) -> TelegramCheck:
    """Call getMe. This is the only way to know a token works before you need it."""
    url = f"{TELEGRAM_API}/bot{token.strip()}/getMe"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 404):
            return TelegramCheck(False, error="Telegram rejected this token (401).")
        return TelegramCheck(False, error=f"Telegram answered HTTP {exc.code}.")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return TelegramCheck(False, error=f"could not reach Telegram: {reason}")
    except json.JSONDecodeError:
        return TelegramCheck(False, error="Telegram sent something that was not JSON.")

    if not payload.get("ok"):
        detail = payload.get("description") or "unknown error"
        return TelegramCheck(False, error=f"Telegram said: {detail}")
    result = payload.get("result") or {}
    return TelegramCheck(True, username=str(result.get("username") or "unknown"))


@dataclass(frozen=True)
class OllamaState:
    running: bool
    models: list[str] = field(default_factory=list)
    error: str | None = None


def probe_ollama(base_url: str, timeout: float = 3.0) -> OllamaState:
    """Ask the local server what it has. Read-only and cheap, so it is safe to re-run."""
    root = base_url.rstrip("/").removesuffix("/v1")
    try:
        with urllib.request.urlopen(f"{root}/api/tags", timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return OllamaState(False, error=str(reason))
    except json.JSONDecodeError:
        return OllamaState(False, error="the server answered, but not like Ollama")

    names = [str(item.get("name", "")) for item in payload.get("models", []) if item]
    return OllamaState(True, models=[name for name in names if name])


def find_ollama() -> str | None:
    return shutil.which("ollama")
