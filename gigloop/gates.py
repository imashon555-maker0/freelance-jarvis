"""Deterministic delivery gates — the checks that cost nothing and cannot disagree.

Try these first for every service line; only ask a model to judge what code cannot.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class GateResult:
    checks: tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return all(check.passed for check in self.checks)

    def failures(self) -> list[Check]:
        return [check for check in self.checks if not check.passed]

    def report(self) -> str:
        # Detail explains a failure; showing it on a pass reads as if it failed.
        lines = [
            f"{'PASS' if c.passed else 'FAIL'}  {c.name}"
            + (f" — {c.detail}" if (c.detail and not c.passed) else "")
            for c in self.checks
        ]
        return "\n".join(lines)


IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
ALT_RE = re.compile(r"\balt\s*=\s*[\"'][^\"']+[\"']", re.IGNORECASE)
HREF_RE = re.compile(r"""href\s*=\s*["']([^"'#]+)["']""", re.IGNORECASE)


def check_landing_page(root: Path, *, viewport_required: bool = True) -> GateResult:
    """Static checks on a built landing page. No browser needed."""
    index = root / "index.html"
    if not index.exists():
        return GateResult((Check("index.html exists", False, f"missing at {index}"),))

    html = index.read_text(encoding="utf-8", errors="replace")
    lowered = html.lower()
    checks: list[Check] = [Check("index.html exists", True)]

    checks.append(
        Check("no lorem ipsum", "lorem ipsum" not in lowered, "placeholder copy found")
    )
    # Count visible words, not markup: 60 HTML tokens can be almost no copy at all.
    visible = re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html))
    visible_words = len(visible.split())
    checks.append(
        Check("has real copy", visible_words >= 40, f"only {visible_words} visible words")
    )
    checks.append(
        Check(
            "viewport meta",
            (not viewport_required) or 'name="viewport"' in lowered or "name='viewport'" in lowered,
            "no responsive viewport meta",
        )
    )
    checks.append(Check("has title", "<title" in lowered, "no <title>"))

    images = IMG_RE.findall(html)
    missing_alt = [img for img in images if not ALT_RE.search(img)]
    checks.append(
        Check(
            "images have alt text",
            not missing_alt,
            f"{len(missing_alt)} image(s) without alt",
        )
    )

    broken = []
    for href in HREF_RE.findall(html):
        if href.startswith(("http://", "https://", "mailto:", "tel:", "data:")):
            continue
        target = (root / href.split("?")[0]).resolve()
        if not target.exists():
            broken.append(href)
    checks.append(
        Check("local links resolve", not broken, f"missing: {', '.join(broken[:5])}")
    )

    return GateResult(tuple(checks))


def check_writing(root: Path, *, min_words: int = 40) -> GateResult:
    """Static checks on a writing deliverable: one markdown file of real copy."""
    copy = root / "copy.md"
    if not copy.exists():
        return GateResult((Check("copy.md exists", False, f"missing at {copy}"),))
    text = copy.read_text(encoding="utf-8", errors="replace")
    lowered = text.lower()
    checks: list[Check] = [
        Check("copy.md exists", True),
        Check("no lorem ipsum", "lorem ipsum" not in lowered, "placeholder copy found"),
        Check("has real copy", len(text.split()) >= min_words, f"only {len(text.split())} words"),
        Check(
            "no placeholders left",
            not any(token in lowered for token in ("[insert", "[your", "tbd", "todo:")),
            "placeholder text found",
        ),
    ]
    return GateResult(tuple(checks))


def check_build_log(log: str) -> GateResult:
    lowered = log.lower()
    bad = any(token in lowered for token in ("error", "failed", "cannot find module"))
    return GateResult((Check("build log clean", not bad, "errors in build output"),))


def _read_rows(path: Path) -> tuple[list[str], list[list[str]]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        rows = list(reader)
    if not rows:
        return [], []
    return [c.strip() for c in rows[0]], rows[1:]


def check_data_cleanup(
    input_csv: Path,
    output_csv: Path,
    script: Path,
    *,
    required_columns: tuple[str, ...] = (),
) -> GateResult:
    """Reconcile a cleaned output against its input, and require a re-runnable script."""
    checks: list[Check] = []

    for path, name in ((input_csv, "input csv"), (output_csv, "output csv"), (script, "script")):
        checks.append(Check(f"{name} exists", path.exists(), str(path)))

    if not (output_csv.exists() and input_csv.exists()):
        return GateResult(tuple(checks))

    in_header, in_rows = _read_rows(input_csv)
    out_header, out_rows = _read_rows(output_csv)

    checks.append(
        Check(
            "output is not empty",
            bool(out_rows),
            "no data rows in output",
        )
    )
    checks.append(
        Check(
            "row count reconciles",
            len(out_rows) <= len(in_rows),
            f"output has {len(out_rows)} rows vs {len(in_rows)} input",
        )
    )
    checks.append(
        Check(
            "no duplicate rows",
            len({tuple(r) for r in out_rows}) == len(out_rows),
            "duplicate rows in output",
        )
    )

    missing = [col for col in required_columns if col not in out_header]
    checks.append(
        Check("required columns present", not missing, f"missing: {', '.join(missing)}")
    )

    blanks = 0
    for row in out_rows:
        blanks += sum(1 for cell in row if not str(cell).strip())
    checks.append(
        Check(
            "no blank required cells",
            blanks == 0 or not required_columns,
            f"{blanks} blank cell(s)",
        )
    )

    if script.exists():
        body = script.read_text(encoding="utf-8", errors="replace")
        writes = any(token in body for token in ("to_csv", "writer", "write(", "open("))
        checks.append(Check("script writes output", writes, "script does not appear to write"))

    return GateResult(tuple(checks))
