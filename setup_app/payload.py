"""The project source baked inside a frozen build, and where it gets unpacked.

A one-file installer has to carry its own source: the person running it usually has
nothing else. `materialize()` copies that tree into an install directory first, so the
steps that follow (`pip install -e .`, the database, the demo) run exactly as they do
from a checkout.

Never copied: local state, secrets and anything that gets rebuilt. A second run only
writes files whose content actually changed, so it doubles as an upgrade.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

PAYLOAD_DIRNAME = "payload"

SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "build",
        "dist",
        "data",
        "deliverables",
        "logs",
    }
)
SKIP_FILES = frozenset({".env", "gigloop.db", "gigloop.db-wal", "gigloop.db-shm"})
SKIP_SUFFIXES = (".pyc", ".pyo")


def frozen() -> bool:
    """True when this process is a PyInstaller build rather than a checkout."""
    return bool(getattr(sys, "frozen", False))


def bundled_payload() -> Path | None:
    """The source tree inside the executable, or None when running from a checkout."""
    if not frozen():
        return None
    base = getattr(sys, "_MEIPASS", None)
    if not base:
        return None
    candidate = Path(base) / PAYLOAD_DIRNAME
    return candidate if candidate.is_dir() else None


def default_root() -> Path:
    """Where a shared .exe installs when the user does not pass --root."""
    override = os.environ.get("GIGLOOP_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / "gigloop"


def _skipped(rel: Path) -> bool:
    if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel.parts):
        return True
    return rel.name in SKIP_FILES or rel.suffix in SKIP_SUFFIXES


def materialize(source: Path | str, root: Path | str) -> int:
    """Copy the bundled source into `root`; return how many files were written."""
    source = Path(source)
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)

    written = 0
    for path in sorted(source.rglob("*")):
        if path.is_dir():
            continue
        rel = path.relative_to(source)
        if _skipped(rel):
            continue
        target = root / rel
        if target.is_file() and target.read_bytes() == path.read_bytes():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        written += 1
    return written
