"""Tests for WorkJarvis: the controller, the loopback server and the shared runtime."""

from __future__ import annotations

import http.client
import json
import threading
import time
from pathlib import Path

from gigloop.approval import ApprovalGate
from gigloop.config import Settings
from gigloop.db import Database
from gigloop.fixtures import DEFAULT_PROFILE
from gigloop.llm import FakeModel
from gigloop.runtime import build_parts, make_application
from workjarvis.controller import Controller
from workjarvis.server import make_server

TEST_TOKEN = "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"


def make_settings(tmp_path: Path, **overrides) -> Settings:
    base = {
        "db_path": tmp_path / "gigloop.db",
        "data_dir": tmp_path / "data",
        "upwork_token_path": tmp_path / "data" / "upwork_tokens.json",
        "telegram_token": None,
        "allowed_user_ids": frozenset(),
    }
    base.update(overrides)
    return Settings(**base)


def make_controller(tmp_path: Path, **overrides) -> Controller:
    settings = make_settings(tmp_path, **overrides)
    parts = build_parts(settings, model=FakeModel())
    return Controller(settings, root=tmp_path, parts=parts)


def wait_idle(controller: Controller, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        snapshot = controller.state()
        if snapshot["busy"] is None:
            return snapshot
        time.sleep(0.05)
    raise AssertionError("controller stayed busy")


# --- controller ------------------------------------------------------------
def test_empty_state_has_the_window_fields(tmp_path: Path) -> None:
    snapshot = make_controller(tmp_path).state()
    for key in (
        "bot",
        "paused",
        "busy",
        "signed_in",
        "pending",
        "works",
        "jobs",
        "stats",
        "settings",
        "log",
    ):
        assert key in snapshot
    assert snapshot["pending"] == []
    assert snapshot["works"] == []
    assert snapshot["bot"]["state"] == "stopped"
    assert snapshot["signed_in"] is False
    assert snapshot["settings"]["model"] == "qwen3.5:9b"


def test_sweep_fills_the_queue_and_approvals_use_the_gate(tmp_path: Path) -> None:
    controller = make_controller(tmp_path)
    ok, message = controller.start_sweep()
    assert ok, message
    snapshot = wait_idle(controller)
    pending = snapshot["pending"]
    assert pending, "the fixture sweep should queue at least one proposal"
    card = pending[0]
    assert card["badge"] == "PROPOSAL"
    assert card["action_label"] == "Send proposal"
    assert card["title"]
    assert "score" in card["text"].lower() or "\n" in card["text"]

    db = Database(controller.settings.db_path)
    try:
        assert db.pending_count() == len(pending)
    finally:
        db.close()

    ok, message = controller.approve(card["id"])
    assert ok is False, "no Upwork client is configured, so nothing can be sent"
    assert "no Upwork client" in message
    db = Database(controller.settings.db_path)
    try:
        stored = db.get_pending(card["id"])
        assert stored is not None and stored.status == "approved"
    finally:
        db.close()

    second = wait_idle(controller)["pending"]
    assert all(item["id"] != card["id"] for item in second)
    ok, again = controller.approve(card["id"])
    assert ok is False and "already approved" in again

    if second:
        ok, rejected = controller.reject(second[0]["id"])
        assert ok, rejected
        assert "Rejected" in rejected
        ok, dup = controller.reject(second[0]["id"])
        assert ok is False and "already rejected" in dup.lower()


def test_pause_resume_forget_and_expire(tmp_path: Path) -> None:
    controller = make_controller(tmp_path)
    controller.set_paused(True)
    assert controller.state()["paused"] is True
    controller.set_paused(False)
    assert controller.state()["paused"] is False

    ok, text = controller.forget()
    assert ok and "Forgot" in text

    db = Database(controller.settings.db_path)
    try:
        gate = ApprovalGate(db, 60)
        gate.propose(
            kind="proposal",
            job_id="job-1",
            chat_id=0,
            payload={"title": "Old job"},
            render="Old draft",
            now=time.time() - 7200,
        )
        assert db.pending_count() == 1
    finally:
        db.close()
    ok, text = controller.expire()
    assert ok and "Expired 1" in text
    assert controller.state()["pending"] == []


def test_work_button_validates_before_it_starts(tmp_path: Path) -> None:
    controller = make_controller(tmp_path)
    ok, text = controller.start_work("bad id!", "web")
    assert ok is False and "Contract id" in text
    ok, text = controller.start_work("c-1", "data")
    assert ok is False and "CSV" in text
    ok, text = controller.start_work("c-1", "astrology")
    assert ok is False and "Unknown work type" in text
    ok, text = controller.start_work("c-1", "web")
    assert ok is False and "gigloop upwork login" in text


def test_start_bot_without_token_or_owner_is_refused(tmp_path: Path) -> None:
    controller = make_controller(tmp_path)
    ok, text = controller.start_bot()
    assert ok is False and "No Telegram bot token" in text

    controller = make_controller(tmp_path, telegram_token=TEST_TOKEN)
    ok, text = controller.start_bot()
    assert ok is False and "TELEGRAM_ALLOWED_USER_IDS" in text

    ok, text = controller.stop_bot()
    assert ok is False and "not running" in text


def test_notify_without_a_running_bot_keeps_the_cards_in_the_queue(tmp_path: Path) -> None:
    controller = make_controller(tmp_path)
    controller.start_sweep()
    snapshot = wait_idle(controller)
    assert snapshot["pending"]
    # A second notify with no bot must not raise and must say where the cards are.
    db = Database(controller.settings.db_path)
    try:
        actions = db.pending_actions(5)
    finally:
        db.close()
    controller._notify(actions)
    texts = [line["text"] for line in controller.state()["log"]]
    assert any("Start the bot" in text for text in texts)


def test_make_application_wires_the_shared_runners(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path, telegram_token=TEST_TOKEN, allowed_user_ids=frozenset({123})
    )
    parts = build_parts(settings, model=FakeModel())
    assert parts.signed_in is False
    application = make_application(settings, parts)
    assert application.bot_data["profile"] == DEFAULT_PROFILE
    assert callable(application.bot_data["sweep"])
    assert application.bot_data["send_proposal"] is None
    assert "chat" not in application.bot_data
    assert "work" not in application.bot_data
    assert "poll" not in application.bot_data


# --- HTTP server -----------------------------------------------------------
def _request(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = "test-token",
    body: dict | None = None,
    headers: dict | None = None,
    host: str | None = None,
) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        sent = {"Host": host} if host else {}
        if token is not None:
            sent["X-Workjarvis-Token"] = token
        if body is not None:
            sent["Content-Type"] = "application/json"
            raw = json.dumps(body).encode("utf-8")
        else:
            raw = None
        if headers:
            sent.update(headers)
        connection.request(method, path, body=raw, headers=sent)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def test_http_server_serves_the_page_and_guards_the_api(tmp_path: Path) -> None:
    controller = make_controller(tmp_path)
    server = make_server(controller, "127.0.0.1", 0, token="test-token")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        status, body = _request(port, "GET", "/", token=None)
        assert status == 200
        page = body.decode("utf-8")
        assert "WorkJarvis" in page or "WORK" in page
        assert "__WORKJARVIS_TOKEN__" not in page
        assert "test-token" in page

        status, _ = _request(port, "GET", "/api/state", token=None)
        assert status == 403
        status, _ = _request(port, "GET", "/api/state", token="wrong")
        assert status == 403
        status, _ = _request(port, "GET", "/api/state", host="evil.example")
        assert status == 403

        status, body = _request(port, "GET", "/api/state?since=0")
        assert status == 200
        data = json.loads(body)
        assert data["paused"] is False
        assert data["bot"]["state"] == "stopped"

        # POST needs JSON and the token; a cross-origin caller is refused.
        status, _ = _request(
            port, "POST", "/api/action", body=None, headers={"Content-Type": "text/plain"}
        )
        assert status == 415
        status, _ = _request(port, "POST", "/api/action", token=None, body={"op": "pause"})
        assert status == 403
        status, _ = _request(
            port, "POST", "/api/action", body={"op": "pause"}, headers={"Origin": "http://evil.example"}
        )
        assert status == 403

        status, body = _request(port, "POST", "/api/action", body={"op": "pause"})
        assert status == 200
        assert json.loads(body)["ok"] is True
        assert controller.state()["paused"] is True

        status, body = _request(port, "POST", "/api/action", body={"op": "resume"})
        assert status == 200
        assert controller.state()["paused"] is False

        status, body = _request(port, "POST", "/api/action", body={"op": "nonsense"})
        assert status == 400
        assert json.loads(body)["ok"] is False

        status, body = _request(
            port, "POST", "/api/action", body={"op": "work", "contract_id": "bad id"}
        )
        assert status == 409
        assert "Contract id" in json.loads(body)["message"]

        status, body = _request(port, "POST", "/api/action", body={"op": "doctor"})
        assert status == 200
        doctor = json.loads(body)["doctor"]
        assert [item["label"] for item in doctor][:2] == ["Telegram", "Local model"]
    finally:
        server.shutdown()
        server.server_close()
