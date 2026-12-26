"""Read and write `.env` without destroying comments, order, or unrelated keys.

A setup tool that rewrites someone's `.env` from scratch is a setup tool people learn to
distrust, so this edits in place and only appends keys that were missing.
"""

from __future__ import annotations

import csv
import io
import os
import subprocess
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
        return parse_env(file.read_text(encoding="utf-8-sig"))
    except OSError:
        return {}


def _parse_whoami_sid(output: str) -> str | None:
    """SID from `whoami /user /fo csv /nh`, e.g. "PC\\alice","S-1-5-21-..."."""
    try:
        row = next(csv.reader(io.StringIO(output)))
    except (StopIteration, csv.Error):
        return None
    sid = row[-1].strip() if row else ""
    return sid if sid.startswith("S-") else None


def _current_user_sid() -> str | None:
    """The current Windows user's security ID, or None if it cannot be read."""
    try:
        done = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return _parse_whoami_sid(done.stdout)


def _lock_argv(path: Path, sid: str) -> list[str]:
    """The icacls call that replaces a file's permissions with one entry for `sid`."""
    return ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"]


def lock_to_owner(path: Path | str) -> None:
    """Make `path` readable and writable only by the current user.

    POSIX uses chmod 0600. A Windows file inherits permissions that let every account
    on the PC read it, so `os.chmod` is not enough there: remove the inherited entries
    and grant the file only to the current user's security ID. Raises OSError when the
    lock cannot be applied.
    """
    file = Path(path)
    if os.name != "nt":
        file.chmod(0o600)
        return
    sid = _current_user_sid()
    if sid is None:
        raise OSError(f"could not find your Windows user ID to lock {file}")
    try:
        done = subprocess.run(
            _lock_argv(file, sid),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError(f"could not lock {file} to your Windows user: {exc}") from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip() or f"exit code {done.returncode}"
        raise OSError(f"could not lock {file} to your Windows user: {detail}")


def write_env(path: Path | str, values: dict[str, str]) -> None:
    """Update `values` in place, appending any key the file did not have."""
    file = Path(path)
    # utf-8-sig drops a BOM from Notepad-style files, so the first key still matches.
    existing = file.read_text(encoding="utf-8-sig") if file.exists() else ""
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
    # The file holds a bot token. Keep it readable only by its owner.
    lock_to_owner(file)
