from __future__ import annotations

from pathlib import Path

from gigloop.gates import check_build_log, check_data_cleanup, check_landing_page

GOOD_HTML = """<!doctype html>
<html><head><title>Acme</title>
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body><h1>Acme sells widgets for small teams</h1>
<p>We build the thing you keep postponing, on time and without fuss. Trusted by forty
small teams across three countries since twenty twenty one, and still answering email.
Every order ships within two working days, and every widget is checked by hand before it
leaves the workshop floor. Book a call and we will tell you honestly whether a widget is
the right answer for the job you have in front of you.</p>
<img src="hero.png" alt="Product photo">
<a href="contact.html">Contact</a></body></html>"""


def _site(tmp_path: Path, html: str, *, extra: dict[str, str] | None = None) -> Path:
    root = tmp_path / "site"
    root.mkdir()
    (root / "index.html").write_text(html, encoding="utf-8")
    (root / "hero.png").write_bytes(b"\x89PNG\r\n")
    for name, body in (extra or {}).items():
        (root / name).write_text(body, encoding="utf-8")
    return root


def test_complete_page_passes(tmp_path: Path) -> None:
    root = _site(tmp_path, GOOD_HTML, extra={"contact.html": "<html>ok</html>"})
    result = check_landing_page(root)
    assert result.ok, result.report()


def test_missing_index_is_reported(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    assert check_landing_page(root).ok is False


def test_placeholder_copy_fails(tmp_path: Path) -> None:
    html = GOOD_HTML.replace("Acme sells widgets", "Lorem ipsum dolor")
    root = _site(tmp_path, html, extra={"contact.html": "<html>ok</html>"})
    result = check_landing_page(root)
    assert not result.ok
    assert any("lorem" in c.name for c in result.failures())


def test_missing_alt_text_fails(tmp_path: Path) -> None:
    html = GOOD_HTML.replace(' alt="Product photo"', "")
    root = _site(tmp_path, html, extra={"contact.html": "<html>ok</html>"})
    assert any("alt" in c.name for c in check_landing_page(root).failures())


def test_broken_local_link_fails(tmp_path: Path) -> None:
    root = _site(tmp_path, GOOD_HTML)  # contact.html deliberately absent
    assert any("links" in c.name for c in check_landing_page(root).failures())


def test_missing_viewport_fails(tmp_path: Path) -> None:
    html = GOOD_HTML.replace('<meta name="viewport"', '<meta name="x-viewport"')
    root = _site(tmp_path, html, extra={"contact.html": "<html>ok</html>"})
    assert any("viewport" in c.name for c in check_landing_page(root).failures())


def test_build_log_errors_are_caught() -> None:
    assert check_build_log("built in 1.2s").ok
    assert not check_build_log("Error: cannot find module 'react'").ok


def test_data_cleanup_reconciles(tmp_path: Path) -> None:
    src = tmp_path / "in.csv"
    out = tmp_path / "out.csv"
    script = tmp_path / "clean.py"
    src.write_text("name,email\nA,a@x.com\nB,b@x.com\nA,a@x.com\n", encoding="utf-8")
    out.write_text("name,email\nA,a@x.com\nB,b@x.com\n", encoding="utf-8")
    script.write_text("open('out.csv','w').write('x')\n", encoding="utf-8")

    result = check_data_cleanup(src, out, script, required_columns=("name", "email"))
    assert result.ok, result.report()


def test_data_cleanup_flags_duplicates_and_missing_columns(tmp_path: Path) -> None:
    src = tmp_path / "in.csv"
    out = tmp_path / "out.csv"
    script = tmp_path / "clean.py"
    src.write_text("name,email\nA,a@x.com\nA,a@x.com\n", encoding="utf-8")
    out.write_text("name,email\nA,a@x.com\nA,a@x.com\n", encoding="utf-8")
    script.write_text("print('no write here')\n", encoding="utf-8")

    failures = check_data_cleanup(src, out, script, required_columns=("name", "phone"))
    names = [c.name for c in failures.failures()]
    assert any("duplicate" in n for n in names)
    assert any("required columns" in n for n in names)
    assert any("writes output" in n for n in names)


def test_missing_files_are_reported(tmp_path: Path) -> None:
    result = check_data_cleanup(
        tmp_path / "a.csv", tmp_path / "b.csv", tmp_path / "c.py"
    )
    assert not result.ok
    assert len(result.failures()) == 3
