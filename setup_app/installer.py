"""The installer: idempotent steps, run one at a time, each reporting what it observed.

Rules this file follows:

- Every step is safe to run twice. Re-running is how people fix a half-finished install.
- A step that cannot verify something says "skipped" or "warning", never "ok".
- The bot token lives in memory and in `.env`; it is never written to the log and never
  appears in the state the browser reads back.
- Commands run in a worker thread with the interpreter this app was started with, except
  where a virtual environment already exists, in which case its interpreter is used.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import checks, payload
from .envfile import read_env, write_env

OK = "ok"
WARN = "warn"
FAIL = "fail"
SKIP = "skip"
PENDING = "pending"
RUNNING = "running"


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    detail: str
    required: bool


STEPS: tuple[Step, ...] = (
    Step(
        "python",
        "Check Python",
        "gigloop needs Python 3.12 or newer. This step only reads your version.",
        True,
    ),
    Step(
        "venv",
        "Install gigloop",
        "Creates .venv here and installs the package with its dev tools.",
        True,
    ),
    Step(
        "env",
        "Write .env",
        "Saves your Telegram and model settings. .env is gitignored and owner-readable.",
        True,
    ),
    Step(
        "telegram",
        "Verify the bot",
        "Calls getMe with your token, then checks your user ID. Needs internet.",
        False,
    ),
    Step(
        "ollama",
        "Local model",
        "Finds Ollama, checks its server, pulls the model. Slow on a cold machine.",
        False,
    ),
    Step(
        "db",
        "Create the database",
        "Creates gigloop.db with the real schema, using the installed package.",
        True,
    ),
    Step(
        "smoke",
        "Offline smoke test",
        "Runs gigloop demo: scoring, linting, approval gate and evals, with no network.",
        True,
    ),
)

ENV_KEYS = {
    "telegram_token": "TELEGRAM_BOT_TOKEN",
    "allowed_user_ids": "TELEGRAM_ALLOWED_USER_IDS",
    "model_main": "MODEL_MAIN",
    "ollama_base_url": "OLLAMA_BASE_URL",
    "rate_floor_hourly": "RATE_FLOOR_HOURLY",
    "rate_floor_fixed": "RATE_FLOOR_FIXED",
    "score_threshold": "SCORE_THRESHOLD",
    "upwork_days_posted": "UPWORK_DAYS_POSTED",
    "upwork_verified_payment_only": "UPWORK_VERIFIED_PAYMENT_ONLY",
    "upwork_search_keywords": "UPWORK_SEARCH_KEYWORDS",
    "quiet_start": "QUIET_START",
    "quiet_end": "QUIET_END",
}

NUMERIC_SETTINGS = {
    "rate_floor_hourly",
    "rate_floor_fixed",
    "score_threshold",
    "upwork_days_posted",
}

DEFAULTS = {
    "TELEGRAM_BOT_TOKEN": "",
    "TELEGRAM_ALLOWED_USER_IDS": "",
    "MODEL_MAIN": "qwen3.5:9b",
    "OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
    "RATE_FLOOR_HOURLY": "30",
    "RATE_FLOOR_FIXED": "150",
    "SCORE_THRESHOLD": "4.0",
    "UPWORK_DAYS_POSTED": "1",
    "UPWORK_VERIFIED_PAYMENT_ONLY": "1",
    "UPWORK_SEARCH_KEYWORDS": "",
    "QUIET_START": "23:00",
    "QUIET_END": "07:00",
}

DB_SNIPPET = (
    "from gigloop.config import Settings; from gigloop.db import Database; "
    "s = Settings.from_env(); db = Database(s.db_path); "
    "print('database ready at', s.db_path, '| pending actions:', db.pending_count()); "
    "db.close()"
)


class SetupError(RuntimeError):
    """A step could not be started, or the caller asked for something impossible."""


@dataclass(frozen=True)
class LogLine:
    n: int
    level: str
    text: str


class SetupSession:
    """One install attempt against one project directory."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self._lock = threading.RLock()
        self._status = {step.id: PENDING for step in STEPS}
        self._messages: dict[str, str] = {}
        self._seconds: dict[str, float] = {}
        self._log: list[LogLine] = []
        self._busy = False
        self._running: str | None = None
        self._base_argv: list[str] | None = None
        self._base_probed = False

        stored = read_env(self.root / ".env")
        self._env = {key: stored.get(key, default) or default for key, default in DEFAULTS.items()}

    # --- settings ----------------------------------------------------------
    def set_values(self, patch: dict[str, object]) -> None:
        with self._lock:
            for name, raw in patch.items():
                key = ENV_KEYS.get(name)
                if key is None:
                    raise SetupError(f"unknown setting {name!r}")
                text = str(raw).strip()
                if name in NUMERIC_SETTINGS and text:
                    try:
                        float(text)
                    except ValueError as exc:
                        raise SetupError(f"{key} must be a number, got {text!r}") from exc
                self._env[key] = text

    def public_values(self) -> dict[str, object]:
        """What the browser may see. The token is reported as a boolean, never echoed."""
        with self._lock:
            return {
                "telegram_token_set": bool(self._env["TELEGRAM_BOT_TOKEN"]),
                "allowed_user_ids": self._env["TELEGRAM_ALLOWED_USER_IDS"],
                "model_main": self._env["MODEL_MAIN"],
                "ollama_base_url": self._env["OLLAMA_BASE_URL"],
                "rate_floor_hourly": self._env["RATE_FLOOR_HOURLY"],
                "rate_floor_fixed": self._env["RATE_FLOOR_FIXED"],
                "score_threshold": self._env["SCORE_THRESHOLD"],
                "upwork_days_posted": self._env["UPWORK_DAYS_POSTED"],
                "upwork_verified_payment_only": self._env["UPWORK_VERIFIED_PAYMENT_ONLY"],
                "upwork_search_keywords": self._env["UPWORK_SEARCH_KEYWORDS"],
                "quiet_start": self._env["QUIET_START"],
                "quiet_end": self._env["QUIET_END"],
            }

    def save_env(self) -> Path:
        path = self.root / ".env"
        with self._lock:
            values = {key: value for key, value in self._env.items() if value}
        write_env(path, values)
        return path

    # --- log ---------------------------------------------------------------
    def _write_log(self, text: str, level: str = "info") -> None:
        with self._lock:
            self._log.append(LogLine(n=len(self._log) + 1, level=level, text=text))

    def log_count(self) -> int:
        with self._lock:
            return len(self._log)

    # --- state -------------------------------------------------------------
    def state(self, since: int = 0) -> dict[str, object]:
        with self._lock:
            steps = [
                {
                    "id": step.id,
                    "title": step.title,
                    "detail": step.detail,
                    "required": step.required,
                    "status": self._status[step.id],
                    "message": self._messages.get(step.id, ""),
                    "seconds": round(self._seconds.get(step.id, 0.0), 1),
                }
                for step in STEPS
            ]
            required_done = all(
                self._status[step.id] == OK for step in STEPS if step.required
            )
            return {
                "root": str(self.root),
                "python": {
                    "executable": sys.executable,
                    "version": platform.python_version(),
                    "ok": checks.python_ok(sys.version_info),
                    "bundled": payload.frozen(),
                    "required": checks.MIN_PYTHON_TEXT,
                },
                "platform": f"{platform.system()} {platform.release()}",
                "busy": self._busy,
                "running": self._running,
                "ready": required_done,
                "steps": steps,
                "log": [
                    {"n": line.n, "level": line.level, "text": line.text}
                    for line in self._log
                    if line.n > since
                ],
                "log_count": len(self._log),
                "values": self.public_values(),
            }

    @property
    def values(self) -> dict[str, str]:
        """Raw settings, for the terminal wizard. Never serialised to the browser."""
        with self._lock:
            return dict(self._env)

    # --- running -----------------------------------------------------------
    def start(self, step_id: str) -> None:
        """Begin a step in a worker thread so the UI can keep streaming its output."""
        with self._lock:
            if step_id not in self._status:
                raise SetupError(f"unknown step {step_id!r}")
            if self._busy:
                raise SetupError("another step is still running")
            self._busy = True
            self._running = step_id
        thread = threading.Thread(target=self.run_step, args=(step_id,), daemon=True)
        thread.start()

    def run_step(self, step_id: str) -> tuple[str, str]:
        """Run one step synchronously and record the honest result."""
        if step_id not in self._status:
            raise SetupError(f"unknown step {step_id!r}")
        with self._lock:
            if self._running == step_id:
                pass  # started by start(); the flag is already ours
            elif self._busy:
                raise SetupError("another step is still running")
            else:
                self._busy = True
                self._running = step_id
            self._status[step_id] = RUNNING

        started = time.time()
        try:
            handler = getattr(self, f"_do_{step_id}")
            status, message = handler()
        except SetupError as exc:
            status, message = FAIL, str(exc)
        except Exception as exc:  # noqa: BLE001 - a broken step must not kill the app
            status, message = FAIL, f"{type(exc).__name__}: {exc}"

        with self._lock:
            self._status[step_id] = status
            self._messages[step_id] = message
            self._seconds[step_id] = time.time() - started
            self._busy = False
            self._running = None

        mark = {OK: "ok", WARN: "warn", FAIL: "fail", SKIP: "skip"}[status]
        self._write_log(f"{message}", mark)
        return status, message

    # --- subprocess --------------------------------------------------------
    def _run(self, argv: list[str]) -> int:
        self._write_log("$ " + " ".join(argv))
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
        try:
            process = subprocess.Popen(
                argv,
                cwd=str(self.root),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
            )
        except (OSError, ValueError) as exc:
            self._write_log(f"could not start {argv[0]}: {exc}", "error")
            return 127
        assert process.stdout is not None
        for line in process.stdout:
            self._write_log(line.rstrip())
        return process.wait()

    def _python(self) -> Path:
        return checks.venv_python(self.root / ".venv")

    def base_python(self) -> list[str] | None:
        """The interpreter that builds the virtual environment.

        From a checkout that is the interpreter running setup. Inside a one-file
        executable it cannot be: `sys.executable` is the .exe itself, so the machine's
        own Python is used, and if there is none setup says so instead of guessing.
        """
        with self._lock:
            if self._base_probed:
                return self._base_argv
        found = None if payload.frozen() else [sys.executable]
        if found is None or not checks.python_ok(sys.version_info):
            found = checks.find_system_python()
        with self._lock:
            self._base_argv = found
            self._base_probed = True
        return found

    # --- steps -------------------------------------------------------------
    def _do_python(self) -> tuple[str, str]:
        version = platform.python_version()
        if payload.frozen() and checks.python_ok(sys.version_info):
            base = self.base_python()
            if base is None:
                return (
                    FAIL,
                    (
                        "this installer was built with Python "
                        f"{version}, but found no Python 3.12+ on this machine to build "
                        "the virtual environment with. Install it from "
                        "https://www.python.org/downloads/ (tick \"Add python.exe to "
                        "PATH\"), then run the installer again."
                    ),
                )
            return OK, f"Python {version} inside the installer; will build with {' '.join(base)}"
        if not checks.python_ok(sys.version_info):
            return (
                FAIL,
                (
                    f"This is Python {version}, but gigloop needs {checks.MIN_PYTHON_TEXT}. "
                    "Install a newer Python (python.org or your package manager), then "
                    "start this setup again."
                ),
            )
        return OK, f"Python {version} is new enough ({sys.executable})"

    def _do_venv(self) -> tuple[str, str]:
        if not payload.frozen() and not checks.python_ok(sys.version_info):
            return FAIL, "Fix the Python version first: the installer cannot build on it."
        base = self.base_python()
        if base is None:
            return FAIL, (
                "no Python 3.12 or newer was found on this machine, so the virtual "
                "environment cannot be built. Install it from "
                "https://www.python.org/downloads/ (tick \"Add python.exe to PATH\"), "
                "then run this step again."
            )

        venv_dir = self.root / ".venv"
        python = checks.venv_python(venv_dir)
        if not python.exists():
            self._write_log(f"creating virtual environment in {venv_dir}")
            if self._run([*base, "-m", "venv", str(venv_dir)]) != 0:
                return FAIL, "could not create .venv; the log above has pip's reason."

        install = [str(python), "-m", "pip", "install", "-e", ".[dev,app]"]
        code = self._run(install)
        if code != 0:
            self._write_log("pip failed; repairing it with ensurepip and retrying", "warn")
            self._run([str(python), "-m", "ensurepip", "--upgrade"])
            code = self._run(install)
        if code != 0:
            return FAIL, "pip install failed. The log above ends with the real error."
        return (
            OK,
            f"installed into {venv_dir.name} (this project, editable), the dev tools and "
            "the WorkJarvis window library",
        )

    def _do_env(self) -> tuple[str, str]:
        try:
            ids = checks.parse_user_ids(self._env["TELEGRAM_ALLOWED_USER_IDS"])
        except ValueError as exc:
            return FAIL, str(exc)
        path = self.save_env()
        if not ids:
            return (
                WARN,
                (
                    f"wrote {path.name}, but TELEGRAM_ALLOWED_USER_IDS is empty: "
                    "`gigloop serve` refuses to start while nobody is authorised."
                ),
            )
        return OK, f"wrote {path.name} with {len(ids)} allowed Telegram user id(s)"

    def _do_telegram(self) -> tuple[str, str]:
        token = self._env["TELEGRAM_BOT_TOKEN"].strip()
        if not token:
            return SKIP, "no bot token yet: paste one above (or in .env), then run this again."
        if not checks.looks_like_token(token):
            return (
                FAIL,
                (
                    "that does not look like a bot token. @BotFather sends something like "
                    "123456789:AA..."
                ),
            )
        try:
            ids = checks.parse_user_ids(self._env["TELEGRAM_ALLOWED_USER_IDS"])
        except ValueError as exc:
            return FAIL, str(exc)

        result = checks.verify_telegram(token)
        if not result.ok:
            return FAIL, result.error or "Telegram did not confirm this token."
        if not ids:
            return (
                WARN,
                (
                    f"token works: @{result.username}. No allowed user IDs though, so nobody "
                    "can command the bot."
                ),
            )
        listed = ", ".join(str(item) for item in sorted(ids))
        return OK, f"token works: @{result.username}; allowed user ids: {listed}"

    def _do_ollama(self) -> tuple[str, str]:
        binary = checks.find_ollama()
        if binary is None:
            return (
                SKIP,
                (
                    f"Ollama is not installed. Get it from {checks.OLLAMA_DOWNLOAD}, then "
                    "run this step again. Everything except drafting works without it."
                ),
            )

        model = self._env["MODEL_MAIN"]
        state = checks.probe_ollama(self._env["OLLAMA_BASE_URL"])
        if not state.running:
            return (
                WARN,
                (
                    f"Ollama is installed at {binary}, but its server is not answering "
                    f"({state.error}). Start it, then run this step again."
                ),
            )
        if checks.model_present(state.models, model):
            return OK, f"{model} is already pulled and the server is up"

        self._write_log(f"pulling {model}; this can take minutes on a slow connection")
        if self._run([binary, "pull", model]) != 0:
            return FAIL, f"could not pull {model}; the log above has Ollama's reason."
        return OK, f"pulled {model}"

    def _do_db(self) -> tuple[str, str]:
        python = self._python()
        if not python.exists():
            return FAIL, "install the package first: the database needs the real schema."
        if self._run([str(python), "-c", DB_SNIPPET]) != 0:
            return FAIL, "could not create the database; see the traceback above."
        return OK, "gigloop.db created (or already there) with the current schema"

    def _do_smoke(self) -> tuple[str, str]:
        python = self._python()
        if not python.exists():
            return FAIL, "install the package first, then run the smoke test."
        if self._run([str(python), "-m", "gigloop.cli", "demo"]) != 0:
            return (
                FAIL,
                (
                    "the offline demo did not pass. That is a real failure, not a missing "
                    "credential: read the output above."
                ),
            )
        return OK, "offline demo passed: scoring, linting, gate and evals all ran"

    # --- helpers used by the terminal mode ---------------------------------
    def next_command(self) -> str:
        """The command to run once setup has succeeded, with the right path."""
        python = self._python()
        return f"{python} -m gigloop.cli serve"
