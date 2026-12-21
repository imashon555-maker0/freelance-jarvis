"""Job runner: build a deliverable in its own folder, check it, fix it.

No sends. The runner writes files only inside its own workspace, runs the deterministic
checks for the service line, and gives failed checks back to the model for another round.
The result is a report plus files for the human; delivery is a separate gate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .gates import GateResult, check_landing_page
from .llm import ModelClient
from .models import WEB, WorkBrief

MAX_ROUNDS = 3
MAX_FILES = 20
MAX_FILE_BYTES = 512_000
MAX_TOTAL_BYTES = 1_000_000
SAFE_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
NOT_CHECKED = (
    "how the page looks in a real browser",
    "whether the copy matches the meaning of the brief",
)


@dataclass
class WorkResult:
    contract_id: str
    workspace: Path
    line: str
    rounds_used: int = 0
    gate: GateResult | None = None
    files: tuple[str, ...] = ()
    refused: str | None = None
    notes: tuple[str, ...] = NOT_CHECKED

    @property
    def passed(self) -> bool:
        return self.refused is None and self.gate is not None and self.gate.ok

    def report(self) -> str:
        lines = [f"Work for {self.contract_id} ({self.line})", f"Folder: {self.workspace}"]
        if self.files:
            lines.append("Files: " + ", ".join(self.files))
        if self.gate is not None:
            lines.append("")
            lines.append(self.gate.report())
        if self.refused:
            lines.append(f"\nNot ready: {self.refused}")
        elif self.passed:
            lines.append("\nChecks passed. Nothing was sent to the client.")
        else:
            lines.append("\nChecks failed after the last round. Nothing was sent to the client.")
        if self.notes:
            lines.append("\nNot checked:")
            lines.extend(f"- {note}" for note in self.notes)
        return "\n".join(lines)


def _safe_target(root: Path, name: object) -> Path:
    """A relative path with plain parts only, inside `root`."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("empty file name")
    cleaned = name.strip().replace("\\", "/")
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        raise ValueError(f"absolute path not allowed: {name}")
    parts = cleaned.split("/")
    if len(parts) > 3 or any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        raise ValueError(f"unsafe path: {name}")
    if not all(SAFE_PART.fullmatch(part) for part in parts):
        raise ValueError(f"unsafe path: {name}")
    target = (root / Path(*parts)).resolve()
    if root not in target.parents:
        raise ValueError(f"path escapes the job folder: {name}")
    return target


def _write_files(root: Path, files: dict[str, object]) -> tuple[str, ...]:
    """Check every file first, then write them all. Nothing is written on a refused set."""
    if len(files) > MAX_FILES:
        raise ValueError(f"too many files ({len(files)})")
    pending: list[tuple[Path, str]] = []
    total = 0
    for name, content in files.items():
        if not isinstance(content, str):
            raise ValueError(f"{name}: content is not text")
        size = len(content.encode("utf-8"))
        if size > MAX_FILE_BYTES:
            raise ValueError(f"{name}: file too large ({size} bytes)")
        total += size
        pending.append((_safe_target(root, name), content))
    if total > MAX_TOTAL_BYTES:
        raise ValueError(f"model output too large ({total} bytes)")
    written: list[str] = []
    for target, content in pending:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        written.append(str(target.relative_to(root)))
    return tuple(sorted(written))


def run_work(
    brief: WorkBrief,
    *,
    model: ModelClient,
    workspace: Path | str,
    rounds: int = MAX_ROUNDS,
) -> WorkResult:
    """Build and check the work for one brief. Never sends anything."""
    root = Path(workspace)
    result = WorkResult(contract_id=brief.contract_id, workspace=root, line=brief.line)
    if brief.line != WEB:
        result.refused = (
            f"no runner for the {brief.line!r} service line yet; only web pages are built"
        )
        return result
    if rounds < 1:
        result.refused = "rounds must be at least 1"
        return result

    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    result.workspace = root
    feedback: tuple[str, ...] = ()

    for round_number in range(1, rounds + 1):
        files = model.build(brief, feedback)
        if not isinstance(files, dict) or not files:
            result.refused = "model returned no files"
            return result
        try:
            result.files = _write_files(root, files)
        except ValueError as exc:
            result.refused = f"refused the model's file output: {exc}"
            return result
        result.rounds_used = round_number
        gate = check_landing_page(root)
        result.gate = gate
        if gate.ok:
            return result
        feedback = tuple(f"{check.name}: {check.detail}" for check in gate.failures())

    return result
