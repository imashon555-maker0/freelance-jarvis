#!/usr/bin/env bash
# gigloop setup — macOS / Linux launcher.
# Needs nothing but Python 3.12+; it creates the virtual environment itself.
set -euo pipefail
cd "$(dirname "$0")"

PY=""
for candidate in python3.13 python3.12 python3 python; do
  if command -v "$candidate" >/dev/null 2>&1; then
    if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
      PY="$candidate"
      break
    fi
  fi
done

if [ -z "$PY" ]; then
  cat <<'MSG'
gigloop needs Python 3.12 or newer, and I could not find it.

  macOS:   brew install python@3.12     (or https://www.python.org/downloads/)
  Linux:   sudo apt install python3.12  (or your distribution's package)

Then run ./setup.sh again.
MSG
  exit 1
fi

exec "$PY" -m setup_app "$@"
