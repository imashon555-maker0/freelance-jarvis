"""Client chat: a new client message is shown with a draft, and one tap sends it."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import time as clock
from pathlib import Path

import httpx
import pytest

from gigloop.approval import ApprovalGate
from gigloop.chat import (
    _is_own_message,
    _message_id,
    _room_id,
    _room_unread,
    run_chat,
)
from gigloop.config import Settings
from gigloop.db import Database
from gigloop.fixtures import DEFAULT_PROFILE
from gigloop.llm import FakeModel
from gigloop.mcp.fake_server import FakeMcpServer
from gigloop.mcp.oauth import OAuthTokenProvider, TokenStore, login
from gigloop.mcp.transport import StreamableHttpTransport
from gigloop.mcp.upwork import UpworkJobSource, UpworkMcpClient
from gigloop.submit import ReplyReceipt, SubmitError, send_reply_action
from gigloop.telegram_bot import (
    PollConfig,
    announce_text,
    handle_approval,
    mark_shown,
    poll_loop,
)


@pytest.fixture()
def signed_in(tmp_path: Path):
    with FakeMcpServer() as fake:
        store = TokenStore(tmp_path / "tokens.json")
        login(
            fake.mcp_url,
            store,
            browser=lambda url: httpx.get(url, follow_redirects=True, timeout=10.0),
            open_browser=False,
        )
        transport = StreamableHttpTransport(
            fake.mcp_url, token_provider=OAuthTokenProvider(store)
        )
        yield fake, UpworkMcpClient(transport)


def _queue(client, tmp_path: Path, *, model=None, db=None, chat_id: int = 42):
    db = db or Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    result = run_chat(
        client=client,
        db=db,
        gate=gate,
        model=model or FakeModel(),
        profile=DEFAULT_PROFILE,
        settings=Settings(),
        chat_id=chat_id,
    )
    return db, gate, result


def _shown(db: Database, action) -> str:
    mark_shown(db, [action])
    return announce_text(action)


def test_a_client_message_is_queued_with_a_draft_and_nothing_is_sent(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db, _gate, result = _queue(client, tmp_path)

    assert len(result.queued) == 1, result.summary()
    action = result.queued[0]
    assert action.kind == "reply"
    assert action.payload["room_id"] == "room-1"
    assert action.payload["client_message"] == "Can you start on Monday? The budget is $300."
    assert action.render.strip()

    shown = announce_text(action)
    assert "Client message · Landing page job" in shown
    assert "Client: Can you start on Monday? The budget is $300." in shown
    assert "Your reply:" in shown and action.render in shown
    assert fake.sent_messages == []  # queued for approval, never sent
    # The older client message is history: marked seen, not a second card to answer.
    assert db.message_seen("room-1:msg-old")


def test_one_tap_sends_the_reply_and_a_second_tap_is_refused(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate, result = _queue(client, tmp_path)
    action = result.queued[0]
    shown = _shown(db, action)

    def send(a):
        return send_reply_action(client=client, action=a)

    message = handle_approval(
        action=action,
        gate=gate,
        db=db,
        sender=None,
        reply_sender=send,
        user_id=42,
        shown_text=shown,
    )

    assert message == "Sent to the client on Upwork."
    assert fake.sent_messages == [
        {"room_id": "room-1", "message": action.render, "id": "msg-sent-1"}
    ]

    again = handle_approval(
        action=db.get_pending(action.id),
        gate=gate,
        db=db,
        sender=None,
        reply_sender=send,
        user_id=42,
        shown_text=shown,
    )
    assert "Not sent" in again
    assert len(fake.sent_messages) == 1


def test_cancel_sends_nothing(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate, result = _queue(client, tmp_path)
    action = result.queued[0]
    _shown(db, action)

    decision = gate.reject(action.id)

    assert decision.ok
    assert fake.sent_messages == []


def test_a_changed_message_voids_the_tap(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate, result = _queue(client, tmp_path)
    action = result.queued[0]
    shown = _shown(db, action)

    db.update_payload(action.id, {"client_message": "A different request."})
    changed = db.get_pending(action.id)
    assert changed is not None
    sent: list[object] = []

    def send(a):
        sent.append(a)
        return ReplyReceipt(a.id, "room-1", "x", {})

    message = handle_approval(
        action=changed,
        gate=gate,
        db=db,
        sender=None,
        reply_sender=send,
        user_id=42,
        shown_text=shown,
    )

    assert "content changed" in message
    assert sent == []
    assert fake.sent_messages == []


def test_a_reply_tap_without_a_client_sends_nothing(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate, result = _queue(client, tmp_path)
    action = result.queued[0]

    message = handle_approval(
        action=action,
        gate=gate,
        db=db,
        sender=None,
        reply_sender=None,
        user_id=42,
        shown_text=_shown(db, action),
    )

    assert "nothing was sent" in message
    assert fake.sent_messages == []
    row = db.conn.execute(
        "SELECT result FROM outcomes WHERE kind = 'reply' ORDER BY id DESC"
    ).fetchone()
    assert row["result"] == "no_client"


def test_a_failed_reply_send_is_reported(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate, result = _queue(client, tmp_path)
    action = result.queued[0]

    def boom(_action):
        raise SubmitError("send", "timeout")

    message = handle_approval(
        action=action,
        gate=gate,
        db=db,
        sender=None,
        reply_sender=boom,
        user_id=42,
        shown_text=_shown(db, action),
    )

    assert "not sent (send)" in message
    assert fake.sent_messages == []


def test_polling_twice_queues_the_message_once(signed_in, tmp_path: Path) -> None:
    _fake, client = signed_in
    db, _gate, first = _queue(client, tmp_path)
    assert len(first.queued) == 1

    _db, _gate, second = _queue(client, tmp_path, db=db)

    assert second.queued == []


def test_our_sent_reply_is_not_answered_again(signed_in, tmp_path: Path) -> None:
    _fake, client = signed_in
    db, _gate, first = _queue(client, tmp_path)
    assert len(first.queued) == 1

    client.send_message("room-1", "Sure, Monday works.")

    _db, _gate, second = _queue(client, tmp_path, db=db)
    assert second.queued == []


def test_no_draft_queues_nothing_and_nothing_empty_is_sent(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in

    class MuteModel(FakeModel):
        def reply(self, room_title, client_message, history, profile):
            return ""

    db, _gate, result = _queue(client, tmp_path, model=MuteModel())

    assert result.queued == []
    assert result.blocked_by_draft == 1
    assert fake.sent_messages == []
    assert not db.message_seen("room-1:msg-1")  # retried on the next poll


def test_message_and_room_fields_accept_common_shapes() -> None:
    assert _room_id({"room_id": "r1"}) == "r1"
    assert _room_id({"id": 123}) == "123"
    assert _room_unread({"unread_count": 2}) is True
    assert _room_unread({"unread": False}) is False
    assert _room_unread({"id": "r1"}) is True  # no flag: we asked for unread rooms

    assert _is_own_message({"from_me": True}) is True
    assert _is_own_message({"author_type": "FREELANCER"}) is True
    assert _is_own_message({"is_mine": False, "sender": "Client"}) is False

    fingerprint = _message_id({"text": "hi", "sent_at": "t1"}, "r1")
    assert fingerprint == _message_id({"text": "hi", "sent_at": "t1"}, "r1")
    assert fingerprint != _message_id({"text": "hi", "sent_at": "t2"}, "r1")
    assert _message_id({"id": "m1"}, "r1") == "r1:m1"


def test_send_message_checks_length_before_the_network(signed_in) -> None:
    fake, client = signed_in
    with pytest.raises(ValueError):
        client.send_message("room-1", "A" * 10241)
    assert fake.sent_messages == []


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None, **_kw):
        self.sent.append({"chat_id": chat_id, "text": text, "buttons": reply_markup is not None})


class NoJobs:
    name = "none"

    def fetch(self, limit: int = 30):
        return []


def test_the_background_loop_pushes_client_messages_with_buttons(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    bot = FakeBot()
    settings = Settings(quiet_start=clock(0, 0), quiet_end=clock(0, 0))
    config = PollConfig(
        source=NoJobs(),
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        db_path=tmp_path / "gigloop.db",
        chat_id=42,
        interval_seconds=0.02,
        messages=client,
    )

    async def scenario() -> None:
        task = asyncio.create_task(poll_loop(bot, config, settings))
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not any(m["buttons"] for m in bot.sent):
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.15)  # more ticks: nothing new, so nothing more pushed
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())

    cards = [m for m in bot.sent if m["buttons"]]
    assert len(cards) == 1
    assert "Can you start on Monday?" in str(cards[0]["text"])
    assert "Your reply:" in str(cards[0]["text"])
    assert fake.sent_messages == []


def test_client_chat_ignores_quiet_hours_while_job_sweeps_wait(
    signed_in, tmp_path: Path
) -> None:
    _fake, client = signed_in
    bot = FakeBot()
    settings = Settings(quiet_start=clock(0, 0), quiet_end=clock(23, 59))
    config = PollConfig(
        source=UpworkJobSource(client),
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        db_path=tmp_path / "gigloop.db",
        chat_id=42,
        interval_seconds=0.02,
        messages=client,
    )

    async def scenario() -> None:
        task = asyncio.create_task(poll_loop(bot, config, settings))
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not any(m["buttons"] for m in bot.sent):
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.15)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())

    cards = [m for m in bot.sent if m["buttons"]]
    assert len(cards) == 1
    assert "Your reply:" in str(cards[0]["text"])
    # Quiet hours: the job sweep did not run, so no proposal card appeared.
    assert len(bot.sent) == 2  # the "Queued 1" header and one card
    assert "Bid:" not in str(cards[0]["text"])
    assert "Screening questions" not in str(cards[0]["text"])
