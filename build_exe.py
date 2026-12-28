"""Build the single-file installer executable.

    python build_exe.py

Writes `dist/GigloopSetup.exe` on Windows and `dist/GigloopSetup` elsewhere, then prints
its size. PyInstaller cannot cross-compile, so build each platform on that platform.

Needs PyInstaller, which is not a runtime dependency of gigloop:

    python -m pip install pyinstaller
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build" / "exe"
PAYLOAD = BUILD / "payload"
ENTRY = BUILD / "exe_entry.py"
DIST = ROOT / "dist"
NAME = "GigloopSetup"

# What the executable carries inside itself, so a stranger needs nothing else.
PAYLOAD_ITEMS = (
    "gigloop",
    "setup_app",
    "workjarvis",
    "pyproject.toml",
    "README.md",
    ".env.example",
)

IGNORE = shutil.ignore_patterns(
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "build",
    "dist",
    "data",
    "deliverables",
    "logs",
    "*.egg-info",
    "*.pyc",
    ".env",
    "*.db",
    "*.db-wal",
    "*.db-shm",
)

ENTRY_SOURCE = """\
import sys

from setup_app.__main__ import main

sys.exit(main())
"""


def stage_payload() -> None:
    """Copy the source the .exe will unpack, without state, secrets or caches."""
    if PAYLOAD.exists():
        shutil.rmtree(PAYLOAD)
    PAYLOAD.mkdir(parents=True)
    for item in PAYLOAD_ITEMS:
        source = ROOT / item
        if not source.exists():
            raise SystemExit(f"cannot build: {item} is missing from {ROOT}")
        target = PAYLOAD / item
        if source.is_dir():
            shutil.copytree(source, target, ignore=IGNORE)
        else:
            shutil.copy2(source, target)


def write_entry() -> None:
    ENTRY.parent.mkdir(parents=True, exist_ok=True)
    ENTRY.write_text(ENTRY_SOURCE, encoding="utf-8")


def main() -> int:
    if importlib.util.find_spec("PyInstaller") is None:
        print("PyInstaller is not installed. Run:\n\n    python -m pip install pyinstaller\n")
        return 1

    stage_payload()
    write_entry()

    sep = os.pathsep  # ';' on Windows, ':' elsewhere
    argv = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--console",
        "--name",
        NAME,
        "--distpath",
        str(DIST),
        "--workpath",
        str(BUILD / "work"),
        "--specpath",
        str(BUILD),
        "--paths",
        str(ROOT),
        "--add-data",
        f"{PAYLOAD}{sep}payload",
        "--add-data",
        f"{ROOT / 'setup_app' / 'static'}{sep}setup_app/static",
        str(ENTRY),
    ]
    print("$ " + " ".join(argv), flush=True)
    if subprocess.run(argv, cwd=ROOT, check=False).returncode != 0:
        print("\nPyInstaller failed; the output above says why.")
        return 1

    binary = DIST / (NAME + (".exe" if os.name == "nt" else ""))
    if not binary.is_file():
        print(f"\nbuilt, but {binary} is not there. Check PyInstaller's output.")
        return 1
    size = binary.stat().st_size / (1024 * 1024)
    print(f"\n{binary}  ({size:.1f} MB)")
    print("Share that one file. It unpacks gigloop into ~/gigloop on first run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
