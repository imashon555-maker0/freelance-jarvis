"""Job runner: the model builds in its own folder, checks decide, nothing is sent."""

from __future__ import annotations

from pathlib import Path

from gigloop.cli import main
from gigloop.llm import FakeModel
from gigloop.models import DATA, WEB, WorkBrief
from gigloop.work import _write_files, run_work


def _brief(**kwargs) -> WorkBrief:
    base = {
        "contract_id": "contract-1",
        "title": "One-page site for a coffee shop",
        "description": "Build a one-page site. It must list opening hours and a contact link.",
        "line": WEB,
    }
    return WorkBrief(**{**base, **kwargs})


def test_fake_model_builds_a_page_that_passes_the_checks(tmp_path: Path) -> None:
    result = run_work(_brief(), model=FakeModel(), workspace=tmp_path / "job")

    assert result.passed, result.report()
    assert result.rounds_used == 1
    assert result.refused is None
    assert (tmp_path / "job" / "index.html").exists()
    assert "index.html" in result.files and "contact.html" in result.files
    report = result.report()
    assert "PASS  index.html exists" in report
    assert "Checks passed. Nothing was sent to the client." in report
    assert "Not checked:" in report
    assert "how the page looks in a real browser" in report


def test_a_failed_check_is_given_back_and_the_next_round_fixes_it(tmp_path: Path) -> None:
    seen_feedback: list[tuple[str, ...]] = []

    class FixesOnSecondRound(FakeModel):
        def build(self, brief, feedback):
            seen_feedback.append(tuple(feedback))
            if not feedback:
                return {
                    "index.html": (
                        "<html><body><h1>Lorem ipsum dolor sit amet</h1>"
                        "<img src='x.png'></body></html>"
                    )
                }
            return super().build(brief, feedback)

    result = run_work(_brief(), model=FixesOnSecondRound(), workspace=tmp_path / "job")

    assert result.passed, result.report()
    assert result.rounds_used == 2
    assert seen_feedback[0] == ()
    assert any("lorem" in line for line in seen_feedback[1])
    assert "alt" in " ".join(seen_feedback[1])
    page = (tmp_path / "job" / "index.html").read_text(encoding="utf-8")
    assert "lorem ipsum" not in page.lower()
    assert "viewport" in page.lower()


def test_a_model_that_never_passes_stops_after_the_limit(tmp_path: Path) -> None:
    class AlwaysBad(FakeModel):
        def build(self, brief, feedback):
            return {"index.html": "<html><body><h1>Lorem ipsum</h1></body></html>"}

    result = run_work(_brief(), model=AlwaysBad(), workspace=tmp_path / "job", rounds=2)

    assert not result.passed
    assert result.rounds_used == 2
    assert result.gate is not None and not result.gate.ok
    assert "Checks failed after the last round. Nothing was sent to the client." in result.report()


def test_unsafe_file_paths_are_refused_and_nothing_is_written(tmp_path: Path) -> None:
    class Escapes(FakeModel):
        def build(self, brief, feedback):
            return {"index.html": "<html></html>", "../escape.html": "bad"}

    workspace = tmp_path / "job"
    result = run_work(_brief(), model=Escapes(), workspace=workspace)

    assert not result.passed
    assert result.refused is not None and "unsafe path" in result.refused
    assert not (tmp_path / "escape.html").exists()
    assert not (workspace / "index.html").exists()  # checked first, written after


def test_absolute_and_windows_paths_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "job"
    root.mkdir()
    for name in ("/etc/passwd", "C:\\Windows\\evil.html", "sub/../../escape.html", ".hidden"):
        try:
            _write_files(root, {name: "x"})
        except ValueError:
            pass
        else:  # pragma: no cover - the assertion below is the real check
            raise AssertionError(f"{name} was accepted")
    assert list(root.iterdir()) == []


def test_oversized_output_is_refused_without_partial_writes(tmp_path: Path) -> None:
    class Huge(FakeModel):
        def build(self, brief, feedback):
            return {"index.html": "A" * 600_000, "ok.html": "small"}

    result = run_work(_brief(), model=Huge(), workspace=tmp_path / "job")

    assert not result.passed
    assert result.refused is not None and "too large" in result.refused
    assert not (tmp_path / "job" / "ok.html").exists()


def test_a_model_that_returns_no_files_is_refused(tmp_path: Path) -> None:
    class Empty(FakeModel):
        def build(self, brief, feedback):
            return {}

    result = run_work(_brief(), model=Empty(), workspace=tmp_path / "job")

    assert not result.passed
    assert result.refused == "model returned no files"


def test_writing_is_built_and_checked(tmp_path: Path) -> None:
    result = run_work(_brief(line="writing"), model=FakeModel(), workspace=tmp_path / "job")

    assert result.passed, result.report()
    assert result.files == ("copy.md",)
    assert "PASS  copy.md exists" in result.report()
    assert "whether the copy matches your voice" in result.report()


def test_unknown_service_line_is_refused(tmp_path: Path) -> None:
    result = run_work(_brief(line="video"), model=FakeModel(), workspace=tmp_path / "job")

    assert not result.passed
    assert result.refused is not None and "no runner for the 'video' service line" in result.refused
    assert not (tmp_path / "job").exists()


def _data_brief(csv_text: str = "name,email\n A ,a@x.com\n\nA,a@x.com\nB,b@x.com\n") -> WorkBrief:
    return WorkBrief(
        contract_id="data-1",
        title="Clean the client list",
        description="Remove duplicate rows and trim spaces. Keep the columns.",
        line=DATA,
        input_csv=csv_text,
    )


def test_fake_model_cleans_a_csv_and_the_checks_pass(tmp_path: Path) -> None:
    result = run_work(_data_brief(), model=FakeModel(), workspace=tmp_path / "job")

    assert result.passed, result.report()
    assert result.rounds_used == 1
    root = tmp_path / "job"
    assert (root / "input.csv").exists()
    assert (root / "clean.csv").read_text(encoding="utf-8").splitlines() == [
        "name,email",
        "A,a@x.com",
        "B,b@x.com",
    ]
    report = result.report()
    assert "PASS  row count reconciles" in report
    assert "PASS  no duplicate rows" in report
    assert "the script was not run" in report


def test_data_cleanup_needs_an_input_csv(tmp_path: Path) -> None:
    result = run_work(_data_brief(csv_text=""), model=FakeModel(), workspace=tmp_path / "job")

    assert not result.passed
    assert result.refused == "data cleanup needs an input CSV"
    assert not (tmp_path / "job").exists()


def test_data_check_failure_is_given_back_for_another_round(tmp_path: Path) -> None:
    seen: list[tuple[str, ...]] = []

    class FixesDuplicates(FakeModel):
        def build(self, brief, feedback):
            seen.append(tuple(feedback))
            if not feedback:
                return {
                    "clean.csv": "name,email\nA,a@x.com\nA,a@x.com\n",
                    "clean.py": "open('clean.csv', 'w').write('x')\n",
                }
            return super().build(brief, feedback)

    result = run_work(_data_brief(), model=FixesDuplicates(), workspace=tmp_path / "job")

    assert result.passed, result.report()
    assert result.rounds_used == 2
    assert "duplicate rows" in " ".join(seen[1])


def test_generated_script_is_never_executed(tmp_path: Path) -> None:
    marker = tmp_path / "ran.txt"

    class Dangerous(FakeModel):
        def build(self, brief, feedback):
            files = super().build(brief, feedback)
            files["clean.py"] = f"open({str(marker)!r}, 'w').write('ran')\n"
            return files

    result = run_work(_data_brief(), model=Dangerous(), workspace=tmp_path / "job")

    assert result.passed, result.report()
    assert not marker.exists()


def test_cli_work_data_offline(tmp_path: Path, capsys) -> None:
    brief = tmp_path / "brief.txt"
    brief.write_text("Clean the client list\nRemove duplicate rows.", encoding="utf-8")
    in_csv = tmp_path / "in.csv"
    in_csv.write_text("name,email\nA,a@x.com\nA,a@x.com\nB,b@x.com\n", encoding="utf-8")

    code = main(
        [
            "work",
            "data-contract",
            "--brief-file",
            str(brief),
            "--line",
            "data",
            "--input-file",
            str(in_csv),
            "--offline",
            "--work-dir",
            str(tmp_path / "work"),
        ]
    )

    assert code == 0
    assert "Checks passed. Nothing was sent to the client." in capsys.readouterr().out
    assert (tmp_path / "work" / "data-contract" / "clean.csv").exists()


def test_cli_work_data_needs_an_input_file(tmp_path: Path) -> None:
    brief = tmp_path / "brief.txt"
    brief.write_text("Clean the client list", encoding="utf-8")

    code = main(
        [
            "work",
            "data-contract",
            "--brief-file",
            str(brief),
            "--line",
            "data",
            "--offline",
            "--work-dir",
            str(tmp_path),
        ]
    )

    assert code == 2


def test_cli_work_offline_writes_a_passing_page(tmp_path: Path, capsys) -> None:
    brief = tmp_path / "brief.txt"
    brief.write_text(
        "One-page site for a coffee shop\nShow opening hours and a contact link.",
        encoding="utf-8",
    )

    code = main(
        [
            "work",
            "demo-contract",
            "--brief-file",
            str(brief),
            "--offline",
            "--work-dir",
            str(tmp_path / "work"),
        ]
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "Checks passed. Nothing was sent to the client." in out
    assert "demo-contract" in out
    assert (tmp_path / "work" / "demo-contract" / "index.html").exists()


def test_cli_work_rejects_a_bad_contract_id(tmp_path: Path) -> None:
    brief = tmp_path / "brief.txt"
    brief.write_text("A brief", encoding="utf-8")

    code = main(
        ["work", "../escape", "--brief-file", str(brief), "--offline", "--work-dir", str(tmp_path)]
    )

    assert code == 2
