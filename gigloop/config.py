"""Settings loaded from the environment (and .env when python-dotenv is installed)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path

try:  # optional dependency, harmless if missing
    from dotenv import load_dotenv
except ModuleNotFoundError:  # pragma: no cover

    def load_dotenv(*_args: object, **_kwargs: object) -> bool:
        return False


def _str(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _int(name: str, default: int) -> int:
    return int(_float(name, float(default)))


def _parse_time(raw: str) -> time:
    hour, _, minute = raw.strip().partition(":")
    return time(int(hour), int(minute or 0))


def _time(name: str, default: time) -> time:
    raw = os.environ.get(name, "").strip()
    return _parse_time(raw) if raw else default


def _times(name: str, default: tuple[time, ...]) -> tuple[time, ...]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    parsed = tuple(_parse_time(part) for part in raw.split(",") if part.strip())
    return parsed or default


def _user_ids(name: str) -> frozenset[int]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return frozenset()
    ids: list[int] = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(int(part))
        except ValueError as exc:
            raise ValueError(f"{name} must be numeric IDs, got {part!r}") from exc
    return frozenset(ids)


@dataclass(frozen=True)
class Settings:
    """All tunables in one immutable object."""

    db_path: Path = Path("gigloop.db")
    data_dir: Path = Path("data")

    telegram_token: str | None = None
    allowed_user_ids: frozenset[int] = field(default_factory=frozenset)

    ollama_base_url: str = "http://127.0.0.1:11434/v1"
    model_main: str = "qwen3.5:9b"
    model_vision: str = "qwen3-vl:4b"
    max_context_tokens: int = 8000

    rate_floor_hourly: float = 30.0
    rate_floor_fixed: float = 150.0
    score_threshold: float = 4.0

    approval_ttl_minutes: int = 60

    upwork_mcp_url: str = "https://mcp.upwork.com/mcp"
    upwork_token_path: Path = Path("data/upwork_tokens.json")

    quiet_start: time = time(23, 0)
    quiet_end: time = time(7, 0)
    sweep_times: tuple[time, ...] = (time(8, 30), time(18, 30))

    # Seconds between background sweeps; 0 turns the loop off. Reply rate is +78% inside
    # 3-4 minutes, so a sweep a minute is what keeps us inside that window.
    poll_interval_seconds: int = 75

    @classmethod
    def from_env(cls, env_path: str | Path = ".env") -> Settings:
        load_dotenv(env_path, override=False)
        return cls(
            db_path=Path(_str("DB_PATH", "gigloop.db")),
            data_dir=Path(_str("DATA_DIR", "data")),
            telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() or None,
            allowed_user_ids=_user_ids("TELEGRAM_ALLOWED_USER_IDS"),
            ollama_base_url=_str("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1"),
            model_main=_str("MODEL_MAIN", "qwen3.5:9b"),
            model_vision=_str("MODEL_VISION", "qwen3-vl:4b"),
            max_context_tokens=_int("MAX_CONTEXT_TOKENS", 8000),
            rate_floor_hourly=_float("RATE_FLOOR_HOURLY", 30.0),
            rate_floor_fixed=_float("RATE_FLOOR_FIXED", 150.0),
            score_threshold=_float("SCORE_THRESHOLD", 4.0),
            approval_ttl_minutes=_int("APPROVAL_TTL_MINUTES", 60),
            upwork_mcp_url=_str("UPWORK_MCP_URL", "https://mcp.upwork.com/mcp"),
            upwork_token_path=Path(_str("UPWORK_TOKEN_PATH", "data/upwork_tokens.json")),
            quiet_start=_time("QUIET_START", time(23, 0)),
            quiet_end=_time("QUIET_END", time(7, 0)),
            sweep_times=_times("SWEEP_TIMES", (time(8, 30), time(18, 30))),
            poll_interval_seconds=_int("POLL_INTERVAL_SECONDS", 75),
        )

    def is_authorised(self, user_id: int) -> bool:
        """Deny by default: an empty allowlist authorises nobody."""
        return user_id in self.allowed_user_ids

    def in_quiet_hours(self, now: time) -> bool:
        """Handles windows that wrap past midnight."""
        start, end = self.quiet_start, self.quiet_end
        if start == end:
            return False
        if start < end:
            return start <= now < end
        return now >= start or now < end
