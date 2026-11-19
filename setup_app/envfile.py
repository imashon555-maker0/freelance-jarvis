"""Read and write `.env` without destroying comments, order, or unrelated keys.

A setup tool that rewrites someone's `.env` from scratch is a setup tool people learn to
distrust, so this edits in place and only appends keys that were missing.
"""

from __future__ import annotations

import os
from pathlib import Path


def parse_env(text: str) -> dict[str, str]:
    """Parse simple KEY=VALUE lines. Values are returned verbatim (quotes included)."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        if key:
            values[key] = value.strip()
    return values


def read_env(path: Path | str) -> dict[str, str]:
    file = Path(path)
    if not file.exists():
        return {}
    try:
        return parse_env(file.read_text(encoding="utf-8"))
    except OSError:
        return {}


def write_env(path: Path | str, values: dict[str, str]) -> None:
    """Update `values` in place, appending any key the file did not have."""
    file = Path(path)
    existing = file.read_text(encoding="utf-8") if file.exists() else ""
    pending = dict(values)

    lines = existing.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.partition("=")[0].strip()
        if key in pending:
            lines[index] = f"{key}={pending.pop(key)}"

    if pending:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(f"{key}={value}" for key, value in pending.items())

    file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if os.name == "posix":
        # The file holds a bot token. Keep it readable only by its owner.
        file.chmod(0o600)
