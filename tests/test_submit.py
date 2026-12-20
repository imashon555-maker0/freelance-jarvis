"""One tap on the Telegram button must submit exactly one proposal.

The round trip is exercised against the fake MCP server, so the whole path is real:
sweep -> queue -> gate approve -> `manage_proposals create` -> `confirm_draft`.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from gigloop.approval import ApprovalGate
from gigloop.config import Settings
from gigloop.db import Database
from gigloop.fixtures import DEFAULT_PROFILE
from gigloop.llm import FakeModel
from gigloop.mcp.fake_server import FakeMcpServer
from gigloop.mcp.oauth import OAuthTokenProvider, TokenStore, login
from gigloop.mcp.transport import StreamableHttpTransport
from gigloop.mcp.upwork import UpworkJobSource, UpworkMcpClient
from gigloop.models import Job
from gigloop.orchestrator import run_sweep
from gigloop.submit import Receipt, SubmitError, bid_amount, submit_action
from gigloop.telegram_bot import announce_text, handle_approval, mark_shown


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


def _queue_one(client: UpworkMcpClient, tmp_path: Path, chat_id: int = 42):
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    result = run_sweep(
        source=UpworkJobSource(client),
        db=db,
        gate=gate,
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        settings=Settings(),
        chat_id=chat_id,
    )
    assert len(result.queued) == 1, result.summary()
    return db, gate, result.queued[0]


def test_one_tap_previews_then_confirms(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate, action = _queue_one(client, tmp_path)

    assert fake.confirmed == []  # queuing submits nothing
    assert not fake.drafts

    decision = gate.approve(action.id, action.content_hash, user_id=42, owner_id=action.chat_id)
    assert decision.ok
    receipt = submit_action(client=client, action=db.get_pending(action.id), db=db)

    assert fake.confirmed == [receipt.draft_id]
    submitted = fake.drafts[receipt.draft_id]
    assert submitted["job_reference"] == action.job_id
    assert submitted["cover_letter"] == action.render
    assert submitted["charged_amount"] == 375.0  # midpoint of the 300-450 fixed budget
    assert [a["question"] for a in submitted["answers"]] == [
        "How many years of experience do you have with Figma?",
        "When can you start?",
    ]
    assert all(a["answer"].strip() for a in submitted["answers"])

    # The gate is what makes a double tap harmless: the second approve never gets through.
    again = gate.approve(action.id, action.content_hash)
    assert not again.ok
    assert fake.confirmed == [receipt.draft_id]


def test_retry_after_a_failed_confirm_reuses_the_draft(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate, action = _queue_one(client, tmp_path)
    assert gate.approve(action.id, action.content_hash).ok

    real_confirm = client.confirm_proposal

    def down(draft_id: str):
        raise httpx.ConnectError("network down")

    client.confirm_proposal = down
    with pytest.raises(SubmitError) as failure:
        submit_action(client=client, action=db.get_pending(action.id), db=db)
    assert failure.value.stage == "confirm"
    draft_id = failure.value.draft_id
    assert draft_id is not None

    client.confirm_proposal = real_confirm
    receipt = submit_action(client=client, action=db.get_pending(action.id), db=db)

    assert receipt.draft_id == draft_id
    assert fake.confirmed == [draft_id]
    assert len(fake.drafts) == 1  # no orphan preview was created for the retry


def _shown(db: Database, action) -> str:
    """Do what `announce` does: bind the action to the message text, then return it."""
    mark_shown(db, [action])
    return announce_text(action)


def test_button_without_a_client_sends_nothing(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action = gate.propose(
        kind="proposal",
        job_id="j1",
        chat_id=7,
        payload={"body": "hello", "charged_amount": 200.0},
        render="hello",
    )

    message = handle_approval(
        action=action, gate=gate, db=db, sender=None, user_id=7, shown_text=_shown(db, action)
    )

    assert "nothing was sent" in message
    assert db.get_pending(action.id).status == "approved"
    row = db.conn.execute("SELECT result FROM outcomes").fetchone()
    assert row["result"] == "no_client"


def test_button_reports_a_failed_send_instead_of_claiming_success(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action = gate.propose(
        kind="proposal",
        job_id="j2",
        chat_id=9,
        payload={"body": "hello", "charged_amount": 200.0},
        render="hello",
    )

    def boom(_action):
        raise SubmitError("confirm", "timeout", "draft-9")

    message = handle_approval(
        action=action, gate=gate, db=db, sender=boom, user_id=9, shown_text=_shown(db, action)
    )

    assert "not submitted (confirm)" in message
    row = db.conn.execute("SELECT result, detail FROM outcomes").fetchone()
    assert row["result"] == "failed"
    assert "timeout" in row["detail"]


def test_button_reports_a_submission_and_records_the_draft(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action = gate.propose(
        kind="proposal",
        job_id="j3",
        chat_id=11,
        payload={"body": "hello", "charged_amount": 200.0},
        render="hello",
    )

    def ok(_action):
        return Receipt(action_id=_action.id, job_id="j3", draft_id="draft-3", response={})

    message = handle_approval(
        action=action, gate=gate, db=db, sender=ok, user_id=11, shown_text=_shown(db, action)
    )

    assert "Submitted" in message and "draft-3" in message
    row = db.conn.execute("SELECT result, detail FROM outcomes").fetchone()
    assert row["result"] == "submitted"
    assert row["detail"] == "draft-3"


def test_a_non_owner_tap_is_refused(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action = gate.propose(
        kind="proposal",
        job_id="j4",
        chat_id=11,
        payload={"body": "hello", "charged_amount": 200.0},
        render="hello",
    )
    sent: list[object] = []

    message = handle_approval(
        action=action,
        gate=gate,
        db=db,
        sender=sent.append,
        user_id=99,
        shown_text=_shown(db, action),
    )

    assert "Not sent" in message
    assert sent == []
    assert db.get_pending(action.id).status == "pending"


def test_a_tap_on_text_that_was_not_shown_is_refused(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action = gate.propose(
        kind="proposal",
        job_id="j5",
        chat_id=11,
        payload={"body": "hello", "charged_amount": 200.0},
        render="hello",
    )
    sent: list[object] = []

    message = handle_approval(
        action=action,
        gate=gate,
        db=db,
        sender=sent.append,
        user_id=11,
        shown_text="a different message than the one that was sent",
    )

    assert "Not sent" in message
    assert sent == []
    assert db.get_pending(action.id).status == "pending"


def test_a_tap_without_the_shown_text_is_refused(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action = gate.propose(
        kind="proposal",
        job_id="j6",
        chat_id=11,
        payload={"body": "hello", "charged_amount": 200.0},
        render="hello",
    )
    sent: list[object] = []

    message = handle_approval(action=action, gate=gate, db=db, sender=sent.append, user_id=11)

    assert "Not sent" in message
    assert sent == []
    assert db.get_pending(action.id).status == "pending"


def test_the_tap_is_bound_to_the_message_that_was_sent(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action = gate.propose(
        kind="proposal",
        job_id="j7",
        chat_id=11,
        payload={"body": "hello", "charged_amount": 200.0, "title": "A job"},
        render="hello",
    )
    message = handle_approval(
        action=action,
        gate=gate,
        db=db,
        sender=None,
        user_id=11,
        shown_text=_shown(db, action),
    )

    assert "Approved" in message
    assert db.get_pending(action.id).status == "approved"


def test_the_approval_message_shows_the_bid_so_the_hash_covers_it(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    payload = {
        "title": "A job",
        "url": "https://example.test/job",
        "score": 4.5,
        "budget": "fixed 300-450",
        "charged_amount": 375.0,
        "body": "hello",
    }
    action = gate.propose(
        kind="proposal", job_id="j8", chat_id=11, payload=payload, render="hello"
    )

    text = announce_text(action)
    assert "Bid: $375 (budget: fixed 300-450)" in text

    # The message the human saw showed $375. If the stored bid changes afterwards, the
    # action no longer renders that message, so the tap is refused.
    mark_shown(db, [action])
    db.update_payload(action.id, {"charged_amount": 900.0})
    raised = db.get_pending(action.id)
    assert raised is not None
    sent: list[object] = []

    message = handle_approval(
        action=raised, gate=gate, db=db, sender=sent.append, user_id=11, shown_text=text
    )

    assert "Not sent" in message
    assert sent == []
    assert db.get_pending(action.id).status == "pending"


def test_screening_answers_are_shown_and_bound_to_the_tap(signed_in, tmp_path: Path) -> None:
    _fake, client = signed_in
    db, gate, action = _queue_one(client, tmp_path)
    shown = announce_text(action)
    assert "Screening questions" in shown
    assert "Q1: How many years of experience do you have with Figma?" in shown
    assert "A1: " in shown
    assert "A2: " in shown
    mark_shown(db, [action])

    # The message the human saw had the drafted answers. Changed answers void the tap.
    db.update_payload(action.id, {"screening_answers": ["invented answer", "now"]})
    changed = db.get_pending(action.id)
    assert changed is not None
    sent: list[object] = []
    message = handle_approval(
        action=changed, gate=gate, db=db, sender=sent.append, user_id=42, shown_text=shown
    )

    assert "Not sent" in message
    assert sent == []
    assert db.get_pending(action.id).status == "pending"


def test_submit_refuses_when_screening_questions_have_no_answers(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action = gate.propose(
        kind="proposal",
        job_id="j9",
        chat_id=42,
        payload={
            "charged_amount": 200.0,
            "screening_questions": ["Why me?"],
            "screening_answers": [],
        },
        render="hello",
    )
    assert gate.approve(action.id, action.content_hash).ok
    with pytest.raises(SubmitError) as failure:
        submit_action(client=object(), action=db.get_pending(action.id), db=db)
    assert failure.value.stage == "gate"


def test_a_job_is_skipped_when_its_questions_cannot_be_answered(
    signed_in, tmp_path: Path
) -> None:
    _fake, client = signed_in
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)

    class MuteAnswers(FakeModel):
        def answer(self, job, profile):
            return ()

    result = run_sweep(
        source=UpworkJobSource(client),
        db=db,
        gate=gate,
        model=MuteAnswers(),
        profile=DEFAULT_PROFILE,
        settings=Settings(),
        chat_id=42,
    )

    assert result.queued == []
    assert result.blocked_by_questions == 1
    row = db.conn.execute("SELECT result FROM outcomes WHERE kind = 'questions'").fetchone()
    assert row["result"] == "blocked_by_questions"


def test_bid_amount() -> None:
    def job(**kwargs) -> Job:
        base = {
            "id": "1",
            "title": "t",
            "description": "d",
            "line": "web",
            "budget_type": "fixed",
            "budget_min": 300.0,
            "budget_max": 450.0,
            "posted_minutes_ago": 5,
            "client_prior_hires": 3,
        }
        return Job(**{**base, **kwargs})

    assert bid_amount(job(), 30.0) == 375.0
    assert bid_amount(job(budget_max=None, budget_min=200.0), 30.0) == 200.0
    assert bid_amount(job(budget_type="hourly", budget_min=20.0, budget_max=40.0), 30.0) == 30.0
    assert bid_amount(job(budget_type="hourly", budget_min=55.0, budget_max=80.0), 30.0) == 55.0
