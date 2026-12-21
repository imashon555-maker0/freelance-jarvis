"""Delivery gate: Deliver starts the Upwork upload; Submit sends the milestone after a tap."""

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
    choose_active,
    delivery_note,
    parse_milestones,
    poll_deliveries,
    poll_status,
    propose_delivery,
    start_delivery,
    status_summary,
    submit_delivery,
    uploaded_files,
)
from gigloop.fixtures import DEFAULT_PROFILE
from gigloop.llm import FakeModel
from gigloop.mcp.fake_server import FakeMcpServer
from gigloop.mcp.oauth import OAuthTokenProvider, TokenStore, login
from gigloop.mcp.transport import StreamableHttpTransport
from gigloop.mcp.upwork import UpworkMcpClient
from gigloop.models import WEB, PendingAction, WorkBrief
from gigloop.submit import SubmitError
from gigloop.telegram_bot import (
    PollConfig,
    announce,
    announce_text,
    handle_approval,
    mark_shown,
    poll_loop,
)
from gigloop.work import run_work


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


def _delivery_card(client, tmp_path: Path, chat_id: int = 42):
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action, note = propose_delivery(
        client=client,
        db=db,
        gate=gate,
        contract_id="contract-1",
        result=_passing_result(tmp_path),
        chat_id=chat_id,
    )
    assert action is not None, note
    return db, gate, action


def _shown(db: Database, action) -> str:
    mark_shown(db, [action])
    return announce_text(action)


def _ready_to_submit(fake, client, tmp_path: Path):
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
    fake.complete_upload("task-1", ["index.html", "styles.css", "contact.html"])
    queued = poll_deliveries(client=client, db=db, gate=gate, chat_id=42)
    assert len(queued) == 1
    return db, gate, queued[0]


def test_a_passing_build_queues_a_deliver_card(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    _db, _gate, action = _delivery_card(client, tmp_path)

    assert action.kind == "delivery"
    assert action.job_id == "contract-1"
    assert action.payload["milestone_id"] == "milestone-1"
    text = announce_text(action)
    assert "Deliver work · contract contract-1" in text
    assert "Milestone: Landing page ($375.00)" in text
    assert "Files: contact.html, index.html, styles.css" in text
    assert "PASS  index.html exists" in text
    assert "Tap Deliver to start the Upwork upload step. Nothing is submitted yet." in text
    assert fake.uploads == {}
    assert fake.submitted_milestones == []


def test_deliver_tap_starts_the_upload_and_shows_the_link(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate, action = _delivery_card(client, tmp_path)

    message = handle_approval(
        action=action,
        gate=gate,
        db=db,
        sender=None,
        delivery_start_sender=lambda a: start_delivery(client=client, action=a),
        user_id=42,
        shown_text=_shown(db, action),
    )

    assert "https://upwork.test/upload/task-1" in message
    assert "index.html" in message
    stored = db.get_pending(action.id)
    assert stored is not None
    assert stored.payload["task_id"] == "task-1"
    assert stored.payload["upload_state"] == "waiting"
    assert fake.uploads == {"task-1": []}
    assert fake.confirmed_uploads == []
    assert fake.submitted_milestones == []


def test_a_changed_delivery_card_voids_the_tap(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate, action = _delivery_card(client, tmp_path)
    shown = _shown(db, action)
    db.update_payload(action.id, {"milestone_id": "milestone-999"})
    changed = db.get_pending(action.id)
    assert changed is not None
    started: list[object] = []

    def start(a):
        started.append(a)
        return start_delivery(client=client, action=a)

    message = handle_approval(
        action=changed,
        gate=gate,
        db=db,
        sender=None,
        delivery_start_sender=start,
        user_id=42,
        shown_text=shown,
    )

    assert "content changed" in message
    assert started == []
    assert fake.uploads == {}


def test_poll_queues_submit_once_the_files_arrive(signed_in, tmp_path: Path) -> None:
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

    # Nothing uploaded yet: no card, nothing confirmed.
    assert poll_deliveries(client=client, db=db, gate=gate, chat_id=42) == []
    assert fake.confirmed_uploads == []

    fake.complete_upload("task-1", ["index.html", "styles.css", "contact.html"])
    queued = poll_deliveries(client=client, db=db, gate=gate, chat_id=42)

    assert len(queued) == 1
    submit = queued[0]
    assert submit.kind == "delivery_submit"
    assert submit.payload["milestone_id"] == "milestone-1"
    assert submit.payload["file_uids"] == ["file-1", "file-2", "file-3"]
    assert submit.render == (
        "Hi, the work is ready. The attached files are: index.html, styles.css, contact.html. "
        "Please take a look and tell me if you want any changes."
    )
    assert fake.confirmed_uploads == [["file-1", "file-2", "file-3"]]
    assert fake.submitted_milestones == []
    text = announce_text(submit)
    assert "Submit milestone · contract contract-1" in text
    assert "Attachments: index.html, styles.css, contact.html" in text
    assert "Note to client:" in text and submit.render in text
    assert "Tap Submit to send this for client review." in text

    # A second poll does not queue the same card again.
    assert poll_deliveries(client=client, db=db, gate=gate, chat_id=42) == []


def test_submit_tap_previews_then_confirms_and_a_second_tap_is_refused(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db, gate, submit = _ready_to_submit(fake, client, tmp_path)
    shown = _shown(db, submit)

    def send(a):
        return submit_delivery(client=client, action=a, db=db)

    message = handle_approval(
        action=submit,
        gate=gate,
        db=db,
        sender=None,
        delivery_submit_sender=send,
        user_id=42,
        shown_text=shown,
    )

    assert message == "Milestone submitted for client review. Nothing else is sent."
    stored_submit = db.get_pending(submit.id)
    assert stored_submit is not None
    assert stored_submit.payload["submit_state"] == "submitted"
    assert fake.submitted_milestones == ["milestone-draft-1"]
    draft = fake.milestone_drafts["milestone-draft-1"]
    assert draft["milestone_id"] == "milestone-1"
    assert draft["message"] == submit.render
    assert draft["attachments"] == ["file-1", "file-2", "file-3"]

    again = handle_approval(
        action=db.get_pending(submit.id),
        gate=gate,
        db=db,
        sender=None,
        delivery_submit_sender=send,
        user_id=42,
        shown_text=shown,
    )
    assert "Not sent" in again
    assert fake.submitted_milestones == ["milestone-draft-1"]


def test_a_website_step_is_shown_instead_of_claiming_success(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db, gate, submit = _ready_to_submit(fake, client, tmp_path)
    fake.milestone_confirm_result = {
        "status": "action_required",
        "finalize_url": "https://upwork.test/finish",
    }

    message = handle_approval(
        action=submit,
        gate=gate,
        db=db,
        sender=None,
        delivery_submit_sender=lambda a: submit_delivery(client=client, action=a, db=db),
        user_id=42,
        shown_text=_shown(db, submit),
    )

    assert "https://upwork.test/finish" in message
    assert "finishes on Upwork's website" in message
    stored_submit = db.get_pending(submit.id)
    assert stored_submit is not None
    assert stored_submit.payload["submit_state"] == "action_required"
    assert fake.submitted_milestones == []  # not counted as submitted
    row = db.conn.execute(
        "SELECT result FROM outcomes WHERE kind = 'delivery' ORDER BY id DESC"
    ).fetchone()
    assert row["result"] == "action_required"


def test_a_failed_preview_is_reported_and_nothing_is_confirmed(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db, gate, submit = _ready_to_submit(fake, client, tmp_path)

    def down(**_kwargs):
        raise httpx.ConnectError("network down")

    client.preview_milestone_submit = down
    message = handle_approval(
        action=submit,
        gate=gate,
        db=db,
        sender=None,
        delivery_submit_sender=lambda a: submit_delivery(client=client, action=a, db=db),
        user_id=42,
        shown_text=_shown(db, submit),
    )

    assert "not sent (preview)" in message
    assert fake.milestone_drafts == {}
    assert fake.submitted_milestones == []


def test_no_active_milestone_queues_no_card(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    fake.milestones["contract-1"] = [{"id": "m1", "title": "Old", "state": "Paid"}]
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

    assert action is None
    assert "no active milestone" in note
    row = db.conn.execute("SELECT result FROM outcomes WHERE kind = 'delivery'").fetchone()
    assert row["result"] == "no_active_milestone"


def test_submit_refuses_a_card_without_a_milestone(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action = gate.propose(
        kind="delivery_submit",
        job_id="contract-1",
        chat_id=42,
        payload={"contract_id": "contract-1"},
        render="Hi, here is the work.",
    )
    assert gate.approve(action.id, action.content_hash).ok

    with pytest.raises(SubmitError) as failure:
        submit_delivery(client=object(), action=db.get_pending(action.id), db=db)
    assert failure.value.stage == "gate"


def test_milestone_and_upload_shapes_are_read_tolerantly() -> None:
    records = [
        {"node": {"milestone": {"id": "m2", "description": "Second", "state": "Paid"}}},
        {
            "milestone": {
                "milestone_id": "m3",
                "title": "Third",
                "status": "Active",
                "fundedAmount": "$100",
            }
        },
    ]
    parsed = parse_milestones(records)
    assert [item["id"] for item in parsed] == ["m2", "m3"]
    assert choose_active(parsed)["id"] == "m3"
    assert choose_active([{"id": "x", "label": "x", "state": "Submitted"}]) is None
    assert choose_active([{"id": "x", "label": "x", "state": "Active"}])["id"] == "x"

    assert uploaded_files({"files": [], "status": "pending"}) == ([], [])
    partial = {
        "files": [
            {"file_uid": "f1", "file_name": "a", "status": "ok"},
            {"file_uid": "f2", "file_name": "b", "status": "pending"},
        ]
    }
    assert uploaded_files(partial) == ([], [])
    assert uploaded_files({"status": "ok", "file_uids": ["u1", "u2"]}) == (
        ["u1", "u2"],
        ["file-1", "file-2"],
    )
    ready = {"files": [{"file_uid": "f1", "file_name": "index.html", "status": "ok"}]}
    assert uploaded_files(ready) == (["f1"], ["index.html"])


def test_one_upload_reminder_is_sent_after_thirty_minutes(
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
    stored = db.get_pending(action.id)
    assert stored is not None
    started = float(stored.payload["upload_started_at"])

    assert poll_deliveries(client=client, db=db, gate=gate, chat_id=42, now=started + 1799) == []

    items = poll_deliveries(client=client, db=db, gate=gate, chat_id=42, now=started + 1801)

    assert len(items) == 1
    notice = items[0]
    assert isinstance(notice, Notice)
    assert notice.chat_id == 42
    assert "Reminder: the files are not on Upwork yet." in notice.text
    assert "https://upwork.test/upload/task-1" in notice.text
    assert "Files: contact.html, index.html, styles.css" in notice.text
    assert poll_deliveries(client=client, db=db, gate=gate, chat_id=42, now=started + 5000) == []
    assert fake.confirmed_uploads == []
    assert fake.submitted_milestones == []


def test_no_reminder_after_the_files_arrive(signed_in, tmp_path: Path) -> None:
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
    stored = db.get_pending(action.id)
    assert stored is not None
    started = float(stored.payload["upload_started_at"])
    fake.complete_upload("task-1", ["index.html"])

    items = poll_deliveries(client=client, db=db, gate=gate, chat_id=42, now=started + 9000)

    assert [item.kind for item in items if not isinstance(item, Notice)] == ["delivery_submit"]
    assert not any(isinstance(item, Notice) for item in items)


class NoteModel:
    def __init__(self, text: str = "", error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.seen: list[tuple[tuple[str, ...], str]] = []

    def note(self, file_names: tuple[str, ...], check_report: str) -> str:
        self.seen.append((file_names, check_report))
        if self.error is not None:
            raise self.error
        return self.text


def _waiting_upload(fake, client, tmp_path: Path):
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
    fake.complete_upload("task-1", ["index.html", "styles.css", "contact.html"])
    return db, gate


def test_the_client_note_comes_from_the_local_model(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate = _waiting_upload(fake, client, tmp_path)
    model = NoteModel("Hi, the page is ready.  Open index.html on your phone and tell me what to change.")

    items = poll_deliveries(
        client=client, db=db, gate=gate, chat_id=42, model=model
    )

    submit = items[0]
    assert isinstance(submit, PendingAction)
    assert submit.render == (
        "Hi, the page is ready. Open index.html on your phone and tell me what to change."
    )
    assert "Note to client:\n" + submit.render in announce_text(submit)
    files, report = model.seen[0]
    assert files == ("index.html", "styles.css", "contact.html")
    assert "Checks passed" in report


def test_a_failed_or_empty_model_note_falls_back_to_the_fixed_text(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db, gate = _waiting_upload(fake, client, tmp_path)
    model = NoteModel(error=RuntimeError("model is down"))

    items = poll_deliveries(client=client, db=db, gate=gate, chat_id=42, model=model)

    submit = items[0]
    assert isinstance(submit, PendingAction)
    assert submit.render == delivery_note(["index.html", "styles.css", "contact.html"])
    row = db.conn.execute(
        "SELECT result, detail FROM outcomes WHERE kind = 'delivery' "
        "AND result = 'note_fallback'"
    ).fetchone()
    assert row is not None and "model is down" in row["detail"]


def test_empty_model_note_falls_back_to_the_fixed_text(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate = _waiting_upload(fake, client, tmp_path)

    items = poll_deliveries(
        client=client, db=db, gate=gate, chat_id=42, model=NoteModel("   ")
    )

    submit = items[0]
    assert isinstance(submit, PendingAction)
    assert submit.render == delivery_note(["index.html", "styles.css", "contact.html"])


def _submitted(fake, client, tmp_path: Path):
    db, gate, submit = _ready_to_submit(fake, client, tmp_path)
    handle_approval(
        action=submit,
        gate=gate,
        db=db,
        sender=None,
        delivery_submit_sender=lambda a: submit_delivery(client=client, action=a, db=db),
        user_id=42,
        shown_text=_shown(db, submit),
    )
    return db, submit


def test_payment_release_sends_one_notice_and_shows_in_status(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db, _submit = _submitted(fake, client, tmp_path)

    assert poll_status(client=client, db=db, chat_id=42) == []
    assert "Upwork: Active" in status_summary(db)

    fake.release_milestone("contract-1", "milestone-1", "Paid")
    notices = poll_status(client=client, db=db, chat_id=42)

    assert len(notices) == 1
    assert notices[0].chat_id == 42
    assert "Payment released: Landing page ($375.00) on contract contract-1." in notices[0].text
    assert "Upwork state: Paid." in notices[0].text
    assert poll_status(client=client, db=db, chat_id=42) == []
    summary = status_summary(db)
    assert "- contract-1 · Landing page ($375.00): submitted · Upwork: Paid" in summary
    row = db.conn.execute(
        "SELECT result FROM outcomes WHERE kind = 'delivery' AND result = 'payment_released'"
    ).fetchone()
    assert row is not None


def test_status_check_failure_is_recorded_and_not_notified(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db, _submit = _submitted(fake, client, tmp_path)

    def down(_contract_id: str):
        raise httpx.ConnectError("network down")

    client.list_milestones = down

    assert poll_status(client=client, db=db, chat_id=42) == []
    row = db.conn.execute(
        "SELECT detail FROM outcomes WHERE kind = 'delivery' "
        "AND result = 'status_check_failed'"
    ).fetchone()
    assert row is not None and "network down" in row["detail"]
    assert (
        "- contract-1 · Landing page ($375.00): submitted · Upwork: not checked yet"
        in status_summary(db)
    )


def test_status_summary_is_empty_with_no_deliveries(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    assert status_summary(db) == "Deliveries: none tracked."


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None, **_kw):
        self.sent.append(
            {"chat_id": chat_id, "text": text, "buttons": reply_markup is not None}
        )


def test_announce_sends_a_notice_without_buttons() -> None:
    bot = FakeBot()

    asyncio.run(announce(bot, 42, [Notice(chat_id=42, text="hello notice")]))

    assert bot.sent == [{"chat_id": 42, "text": "hello notice", "buttons": False}]


class NoJobs:
    name = "none"

    def fetch(self, limit: int = 30):
        return []


def test_the_background_loop_pushes_the_submit_card_after_upload(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db_path = tmp_path / "gigloop.db"
    db = Database(db_path)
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
    handle_approval(
        action=action,
        gate=gate,
        db=db,
        sender=None,
        delivery_start_sender=lambda a: start_delivery(client=client, action=a),
        user_id=42,
        shown_text=_shown(db, action),
    )
    fake.complete_upload("task-1", ["index.html"])

    bot = FakeBot()
    settings = Settings(quiet_start=clock(0, 0), quiet_end=clock(0, 0))
    config = PollConfig(
        source=NoJobs(),
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        db_path=db_path,
        chat_id=42,
        interval_seconds=0.02,
        deliveries=client,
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
    assert "Submit milestone" in str(cards[0]["text"])
    assert fake.confirmed_uploads == [["file-1"]]
    assert fake.submitted_milestones == []
