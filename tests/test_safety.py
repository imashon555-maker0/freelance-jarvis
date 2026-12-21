"""Safety and stability checks: duplicate delivery, expired upload, long cards, loop survival."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import time as clock
from pathlib import Path

import httpx
import pytest

from gigloop.approval import ApprovalGate
from gigloop.config import Settings
from gigloop.db import Database
from gigloop.delivery import (
    Notice,
    poll_deliveries,
    propose_delivery,
    start_delivery,
    submit_delivery,
)
from gigloop.fixtures import DEFAULT_PROFILE
from gigloop.jobsources import Fixtures
from gigloop.llm import FakeModel
from gigloop.mcp.fake_server import FakeMcpServer
from gigloop.mcp.oauth import OAuthTokenProvider, TokenStore, login
from gigloop.mcp.transport import StreamableHttpTransport
from gigloop.mcp.upwork import UpworkJobSource, UpworkMcpClient, _records
from gigloop.models import WEB, PendingAction, WorkBrief
from gigloop.orchestrator import run_sweep
from gigloop.submit import Receipt
from gigloop.telegram_bot import (
    PollConfig,
    announce_text,
    handle_approval,
    mark_shown,
    poll_loop,
)
from gigloop.work import run_work

AWAY = Settings(quiet_start=clock(0, 0), quiet_end=clock(0, 0))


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


def _passing_result(tmp_path: Path):
    brief = WorkBrief(
        contract_id="contract-1",
        title="One-page site for a coffee shop",
        description="Build a one-page site. It must list opening hours and a contact link.",
        line=WEB,
    )
    result = run_work(brief, model=FakeModel(), workspace=tmp_path / "job")
    assert result.passed, result.report()
    return result


def _delivery_card(client, tmp_path: Path):
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action, note = propose_delivery(
        client=client,
        db=db,
        gate=gate,
        contract_id="contract-1",
        result=_passing_result(tmp_path),
        chat_id=42,
    )
    assert action is not None, note
    return db, gate, action


def _shown(db: Database, action) -> str:
    mark_shown(db, [action])
    return announce_text(action)


def test_a_second_delivery_for_the_same_milestone_is_refused(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db, gate, first = _delivery_card(client, tmp_path)
    result = _passing_result(tmp_path)

    again, note = propose_delivery(
        client=client,
        db=db,
        gate=gate,
        contract_id="contract-1",
        result=result,
        chat_id=42,
    )
    assert again is None
    assert "already open" in note

    # Deliver tap, upload arrives, Submit card is pending: still refused.
    handle_approval(
        action=first,
        gate=gate,
        db=db,
        sender=None,
        delivery_start_sender=lambda a: start_delivery(client=client, action=a),
        user_id=42,
        shown_text=_shown(db, first),
    )
    fake.complete_upload("task-1", ["index.html", "styles.css", "contact.html"])
    queued = poll_deliveries(client=client, db=db, gate=gate, chat_id=42)
    submit = queued[0]
    assert isinstance(submit, PendingAction)

    again, note = propose_delivery(
        client=client,
        db=db,
        gate=gate,
        contract_id="contract-1",
        result=result,
        chat_id=42,
    )
    assert again is None
    assert "already open" in note

    # Submit tap finishes it: a new run of /work must not offer a second submission.
    handle_approval(
        action=submit,
        gate=gate,
        db=db,
        sender=None,
        delivery_submit_sender=lambda a: submit_delivery(client=client, action=a, db=db),
        user_id=42,
        shown_text=_shown(db, submit),
    )
    again, note = propose_delivery(
        client=client,
        db=db,
        gate=gate,
        contract_id="contract-1",
        result=result,
        chat_id=42,
    )
    assert again is None
    assert "already submitted" in note
    assert len(fake.submitted_milestones) == 1


def test_an_expired_upload_sends_one_notice_and_nothing_is_submitted(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db, gate, action = _delivery_card(client, tmp_path)
    handle_approval(
        action=action,
        gate=gate,
        db=db,
        sender=None,
        delivery_start_sender=lambda a: start_delivery(client=client, action=a),
        user_id=42,
        shown_text=_shown(db, action),
    )
    del fake.uploads["task-1"]  # the server forgets the upload session

    items = poll_deliveries(client=client, db=db, gate=gate, chat_id=42)

    assert len(items) == 1
    notice = items[0]
    assert isinstance(notice, Notice)
    assert "Upload session expired. Nothing was submitted." in notice.text
    assert "/work contract-1" in notice.text
    assert poll_deliveries(client=client, db=db, gate=gate, chat_id=42) == []
    assert fake.submitted_milestones == []
    assert fake.confirmed_uploads == []


def test_a_long_card_is_cut_to_fit_telegram_and_the_tap_still_works(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action = gate.propose(
        kind="proposal",
        job_id="job-1",
        chat_id=42,
        payload={
            "title": "Long card",
            "url": "https://upwork.test/jobs/job-1",
            "charged_amount": 100.0,
            "screening_questions": ["Why you?"],
            "screening_answers": ["A" * 5000],
            "body": "Short draft.",
        },
        render="Short draft.",
    )

    text = announce_text(action)

    assert len(text) <= 4000
    assert text.endswith("… (cut)")

    mark_shown(db, [action])
    message = handle_approval(
        action=action,
        gate=gate,
        db=db,
        sender=lambda a: Receipt(action_id=a.id, job_id=a.job_id, draft_id="draft-1", response={}),
        user_id=42,
        shown_text=announce_text(action),
    )
    assert message.startswith("Submitted to Upwork.")
    assert db.get_pending(action.id).status == "approved"


class FlakyBot:
    """Fails every send until `ok` is turned on."""

    def __init__(self) -> None:
        self.ok = False
        self.sent: list[dict[str, object]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None, **_kw):
        if not self.ok:
            raise RuntimeError("telegram down")
        self.sent.append(
            {"chat_id": chat_id, "text": text, "buttons": reply_markup is not None}
        )


async def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


def test_the_loop_survives_a_telegram_send_failure_and_sends_the_card_later(
    signed_in, tmp_path: Path
) -> None:
    _fake, client = signed_in
    source = UpworkJobSource(client)
    bot = FlakyBot()
    config = PollConfig(
        source=source,
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        db_path=tmp_path / "gigloop.db",
        chat_id=42,
        interval_seconds=0.02,
    )

    async def scenario() -> None:
        task = asyncio.create_task(poll_loop(bot, config, AWAY))
        try:
            await asyncio.sleep(0.15)
            assert not task.done()  # failed sends did not end the loop
            bot.ok = True
            assert await _wait_for(lambda: any(m["buttons"] for m in bot.sent))
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())

    cards = [m for m in bot.sent if m["buttons"]]
    assert len(cards) == 1


class BrokenSource:
    name = "broken"

    def fetch(self, limit: int = 30):
        raise RuntimeError("upstream down")


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None, **_kw):
        self.sent.append(
            {"chat_id": chat_id, "text": text, "buttons": reply_markup is not None}
        )


def test_a_failed_sweep_does_not_stop_client_chat_in_the_same_tick(
    signed_in, tmp_path: Path
) -> None:
    _fake, client = signed_in
    bot = FakeBot()
    config = PollConfig(
        source=BrokenSource(),
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        db_path=tmp_path / "gigloop.db",
        chat_id=42,
        interval_seconds=0.02,
        messages=client,
        deliveries=client,
    )

    async def scenario() -> None:
        task = asyncio.create_task(poll_loop(bot, config, AWAY))
        try:
            assert await _wait_for(lambda: any(m["buttons"] for m in bot.sent))
            await asyncio.sleep(0.05)
            assert not task.done()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())

    assert any(m["buttons"] for m in bot.sent)  # the reply card still arrived
    assert any("Poll failed: upstream down" in str(m["text"]) for m in bot.sent)


class FailingDraftModel(FakeModel):
    def __init__(self) -> None:
        self.attempted: list[str] = []

    def draft(self, job, profile):
        self.attempted.append(job.id)
        raise RuntimeError("ollama is down")


def test_a_failed_model_draft_does_not_lose_the_job(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    model = FailingDraftModel()

    with pytest.raises(RuntimeError, match="ollama is down"):
        run_sweep(
            source=Fixtures(),
            db=db,
            gate=gate,
            model=model,
            profile=DEFAULT_PROFILE,
            settings=AWAY,
            chat_id=42,
        )

    assert model.attempted, "the fixture should reach the draft stage"
    assert not db.is_seen(model.attempted[0])  # the next sweep tries it again


def test_records_ignores_error_and_empty_payloads() -> None:
    assert _records({"error": "rate limited"}) == []
    assert _records({"error_code": "bad"}) == []
    assert _records({}) == []
    assert _records({"jobs": [{"id": "1"}]}) == [{"id": "1"}]
    assert _records([{"id": "2"}]) == [{"id": "2"}]
