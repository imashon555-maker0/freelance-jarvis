"""The installer is the first thing a stranger runs, so it is tested like a product.

These tests never touch the network, never run pip, and never write outside tmp_path.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from setup_app import checks, payload
from setup_app.envfile import parse_env, write_env
from setup_app.installer import STEPS, SetupError, SetupSession
from setup_app.server import make_handler


# --- .env handling ---------------------------------------------------------
def test_write_env_preserves_comments_and_other_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# my notes\nTELEGRAM_BOT_TOKEN=old\nQUIET_START=22:00\n", encoding="utf-8")

    write_env(env, {"TELEGRAM_BOT_TOKEN": "111:new"})

    text = env.read_text(encoding="utf-8")
    assert "# my notes" in text
    assert "TELEGRAM_BOT_TOKEN=111:new" in text
    assert "QUIET_START=22:00" in text
    assert "old" not in text


def test_write_env_appends_missing_keys_once(tmp_path):
    env = tmp_path / ".env"
    env.write_text("DB_PATH=gigloop.db\n", encoding="utf-8")

    write_env(env, {"MODEL_MAIN": "qwen3.5:9b"})
    write_env(env, {"MODEL_MAIN": "qwen3.5:9b"})

    values = parse_env(env.read_text(encoding="utf-8"))
    assert values == {"DB_PATH": "gigloop.db", "MODEL_MAIN": "qwen3.5:9b"}
    assert env.read_text(encoding="utf-8").count("MODEL_MAIN") == 1


def test_write_env_strips_a_utf8_bom(tmp_path):
    env = tmp_path / ".env"
    env.write_bytes("\ufeffTELEGRAM_ALLOWED_USER_IDS=42\n".encode("utf-8"))

    write_env(env, {"TELEGRAM_ALLOWED_USER_IDS": "99"})

    text = env.read_text(encoding="utf-8")
    assert "\ufeff" not in text
    assert text.count("TELEGRAM_ALLOWED_USER_IDS") == 1
    assert parse_env(text) == {"TELEGRAM_ALLOWED_USER_IDS": "99"}


def test_env_file_is_owner_only(tmp_path):
    env = tmp_path / ".env"
    write_env(env, {"TELEGRAM_BOT_TOKEN": "1:secret"})
    if os.name == "nt":
        # Windows locks the file with an ACL, not mode bits. The installer workflow
        # checks that ACL on a real Windows runner.
        return
    assert env.stat().st_mode & 0o077 == 0


def test_run_decodes_child_output_even_when_it_is_not_valid_utf8(tmp_path):
    import sys

    session = SetupSession(tmp_path)
    code = "import sys; sys.stdout.buffer.write(b'progress ' + b'x' * 37 + b'\\x8f\\n')"

    assert session._run([sys.executable, "-c", code]) == 0
    logged = [line["text"] for line in session.state()["log"]]
    assert any("progress " + "x" * 37 in text for text in logged)


def test_env_windows_lock_uses_only_the_current_user_sid(tmp_path):
    from setup_app import envfile

    line = '"PC\\alice","S-1-5-21-1-2-3-1001"\r\n'
    assert envfile._parse_whoami_sid(line) == "S-1-5-21-1-2-3-1001"
    assert envfile._parse_whoami_sid("ERROR: no user\n") is None
    assert envfile._parse_whoami_sid("") is None
    argv = envfile._lock_argv(tmp_path / ".env", "S-1-5-21-1-2-3-1001")
    assert argv == [
        "icacls",
        str(tmp_path / ".env"),
        "/inheritance:r",
        "/grant:r",
        "*S-1-5-21-1-2-3-1001:(F)",
    ]


# --- probes ----------------------------------------------------------------
def test_python_gate_is_312():
    assert checks.python_ok((3, 12))
    assert checks.python_ok((3, 13, 1))
    assert not checks.python_ok((3, 11, 9))
    assert not checks.python_ok((2, 7))


def test_parse_user_ids():
    assert checks.parse_user_ids("42") == frozenset({42})
    assert checks.parse_user_ids(" 42 , 43; ") == frozenset({42, 43})
    assert checks.parse_user_ids("") == frozenset()
    with pytest.raises(ValueError):
        checks.parse_user_ids("not-a-number")


def test_runtime_accepts_the_same_user_id_list_as_setup(tmp_path, monkeypatch):
    from gigloop.config import Settings

    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", " 42 , 43; ")
    settings = Settings.from_env(env_path=tmp_path / "missing.env")
    assert settings.allowed_user_ids == checks.parse_user_ids(" 42 , 43; ") == frozenset({42, 43})


def test_model_tag_matching():
    assert checks.model_present(["qwen3.5:9b"], "qwen3.5:9b")
    # A bare name means :latest to Ollama, so it must not match a specific tag.
    assert checks.model_present(["qwen3.5:latest"], "qwen3.5")
    assert not checks.model_present(["qwen3.5:9b"], "qwen3.5")
    assert not checks.model_present(["llama3:8b"], "qwen3.5:9b")


def test_find_system_python_prefers_a_working_interpreter(monkeypatch):
    monkeypatch.setattr(checks.shutil, "which", lambda name: f"/usr/bin/{name}")
    tried: list[list[str]] = []

    def fake_runs(argv):
        tried.append(list(argv))
        return argv[0] == "python3"

    monkeypatch.setattr(checks, "_runs_python", fake_runs)

    assert checks.find_system_python() == ["python3"]
    assert tried[0] == ["py", "-3.13"]  # Windows launcher is tried first


def test_find_system_python_admits_when_it_is_missing(monkeypatch):
    monkeypatch.setattr(checks.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(checks, "_runs_python", lambda argv: False)
    assert checks.find_system_python() is None


def test_token_shape_check():
    assert checks.looks_like_token("123456789:" + "A" * 35)
    assert not checks.looks_like_token("123456789")
    assert not checks.looks_like_token("abc:def")


# --- session ---------------------------------------------------------------
def test_steps_start_with_python_and_install():
    ids = [step.id for step in STEPS]
    assert ids[:2] == ["python", "venv"]
    assert ids.count("venv") == 1


def test_state_never_contains_the_token(tmp_path):
    session = SetupSession(tmp_path)
    session.set_values({"telegram_token": "999:SECRET-VALUE"})
    dumped = json.dumps(session.state())
    assert "SECRET-VALUE" not in dumped
    assert session.state()["values"]["telegram_token_set"] is True


def test_env_step_writes_and_warns_without_ids(tmp_path):
    (tmp_path / ".env").write_text("# keep me\nTELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
    session = SetupSession(tmp_path)
    session.set_values({"telegram_token": "999:xyz", "model_main": "qwen3.5:4b"})

    status, _message = session.run_step("env")

    assert status == "warn"
    text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "# keep me" in text
    assert "TELEGRAM_BOT_TOKEN=999:xyz" in text
    assert "MODEL_MAIN=qwen3.5:4b" in text


def test_env_step_fails_on_non_numeric_ids(tmp_path):
    session = SetupSession(tmp_path)
    session.set_values({"allowed_user_ids": "me"})
    status, message = session.run_step("env")
    assert status == "fail"
    assert "numeric" in message


def test_telegram_step_skips_without_a_token(tmp_path):
    session = SetupSession(tmp_path)
    status, message = session.run_step("telegram")
    assert status == "skip"
    assert "token" in message.lower()


def test_unknown_step_is_refused(tmp_path):
    session = SetupSession(tmp_path)
    with pytest.raises(SetupError):
        session.start("format-hard-drive")


def test_only_one_step_runs_at_a_time(tmp_path):
    session = SetupSession(tmp_path)
    session._busy = True  # stands in for a step that is mid-flight
    with pytest.raises(SetupError):
        session.start("python")


def test_venv_step_refuses_to_invent_an_older_python(tmp_path, monkeypatch):
    session = SetupSession(tmp_path)
    monkeypatch.setattr(checks, "python_ok", lambda _version: False)
    status, message = session.run_step("venv")
    assert status == "fail"
    assert "Python version" in message


def test_ollama_step_is_honest_when_missing(tmp_path, monkeypatch):
    session = SetupSession(tmp_path)
    monkeypatch.setattr(checks, "find_ollama", lambda: None)
    status, message = session.run_step("ollama")
    assert status == "skip"
    assert "ollama.com" in message


# --- the payload inside a one-file executable ------------------------------
def _fake_project(source):
    (source / "gigloop" / "__pycache__").mkdir(parents=True)
    (source / "gigloop" / "__pycache__" / "cli.pyc").write_bytes(b"junk")
    (source / "gigloop" / "cli.py").write_text("print('hi')\n", encoding="utf-8")
    (source / "gigloop.egg-info").mkdir()
    (source / "gigloop.egg-info" / "PKG-INFO").write_text("old\n", encoding="utf-8")
    (source / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (source / ".env.example").write_text("TELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
    (source / ".env").write_text("TELEGRAM_BOT_TOKEN=from-the-builder\n", encoding="utf-8")
    (source / "data").mkdir()
    (source / "data" / "gigloop.db").write_text("state\n", encoding="utf-8")


def test_payload_unpacks_sources_but_not_state_or_secrets(tmp_path):
    source = tmp_path / "bundled"
    source.mkdir()
    _fake_project(source)
    root = tmp_path / "install"
    root.mkdir()
    (root / ".env").write_text("TELEGRAM_BOT_TOKEN=mine\n", encoding="utf-8")

    written = payload.materialize(source, root)

    assert (root / "gigloop" / "cli.py").read_text(encoding="utf-8") == "print('hi')\n"
    assert (root / "pyproject.toml").is_file()
    assert (root / ".env.example").is_file()
    assert (root / ".env").read_text(encoding="utf-8") == "TELEGRAM_BOT_TOKEN=mine\n"
    assert not (root / "data").exists()
    assert not (root / "gigloop" / "__pycache__").exists()
    assert not (root / "gigloop.egg-info").exists()
    assert written == 3  # cli.py, pyproject.toml, .env.example


def test_payload_second_run_writes_nothing(tmp_path):
    source = tmp_path / "bundled"
    source.mkdir()
    _fake_project(source)
    root = tmp_path / "install"

    assert payload.materialize(source, root) == 3
    assert payload.materialize(source, root) == 0


def test_payload_leaves_a_checkout_alone(tmp_path):
    # Not frozen, so there is nothing to unpack and no install directory invented.
    assert payload.bundled_payload() is None
    assert payload.materialize(tmp_path / "missing", tmp_path / "root") == 0


# --- the page --------------------------------------------------------------
def _serve(session, token: str = "test-token-123"):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(session, token))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_page_and_api_serve(tmp_path):
    session = SetupSession(tmp_path)
    token = "test-token-123"
    server, base = _serve(session, token)
    auth = {"X-Setup-Token": token}
    try:
        with urllib.request.urlopen(f"{base}/", timeout=5) as response:
            assert response.status == 200
            page = response.read()
        assert b"gigloop" in page
        # The page carries the per-run token for its own API calls, and nothing else.
        assert token.encode() in page
        assert b"__SETUP_TOKEN__" not in page

        with urllib.request.urlopen(
            urllib.request.Request(f"{base}/api/state", headers=auth), timeout=5
        ) as response:
            state = json.load(response)
        assert len(state["steps"]) == len(STEPS)
        assert state["busy"] is False

        request = urllib.request.Request(
            f"{base}/api/env",
            data=json.dumps(
                {"telegram_token": "1:secret-token", "allowed_user_ids": "42"}
            ).encode(),
            headers={**auth, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            saved = json.load(response)
        assert saved["values"]["telegram_token_set"] is True
        assert "secret-token" not in json.dumps(saved)

        bad = urllib.request.Request(
            f"{base}/api/step",
            data=json.dumps({"id": "nope"}).encode(),
            headers={**auth, "Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(bad, timeout=5)
        assert caught.value.code == 409
    finally:
        server.shutdown()
        server.server_close()


def test_api_refuses_a_request_without_the_setup_token(tmp_path):
    """A page from another site can reach 127.0.0.1, but it cannot read this token."""
    session = SetupSession(tmp_path)
    server, base = _serve(session, "right-token")
    try:
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f"{base}/api/state", timeout=5)
        assert caught.value.code == 403

        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/state", headers={"X-Setup-Token": "wrong-token"}
                ),
                timeout=5,
            )
        assert caught.value.code == 403

        # The shape a cross-site form can send without a preflight: plain text, no token.
        forged = urllib.request.Request(
            f"{base}/api/env",
            data=b'{"telegram_token":"999:attacker"}',
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(forged, timeout=5)
        assert caught.value.code == 403
        assert session.values["TELEGRAM_BOT_TOKEN"] == ""

        # Even with the token, a non-JSON body is refused.
        plain = urllib.request.Request(
            f"{base}/api/env",
            data=b'{"telegram_token":"999:attacker"}',
            headers={"X-Setup-Token": "right-token", "Content-Type": "text/plain"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(plain, timeout=5)
        assert caught.value.code == 415
        assert session.values["TELEGRAM_BOT_TOKEN"] == ""
    finally:
        server.shutdown()
        server.server_close()
