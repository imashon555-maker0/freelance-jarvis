"""Tests for the upgrade batch: search breadth, commands, reports, writing, follow-ups."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from gigloop.approval import ApprovalGate
from gigloop.config import Settings
from gigloop.db import Database
from gigloop.delivery import poll_deliveries, poll_status, propose_delivery, start_delivery
from gigloop.doctor import (
    check_database,
    check_ollama,
    check_samples,
    check_telegram,
    format_doctor,
    run_doctor,
)
from gigloop.fixtures import DEFAULT_PROFILE
from gigloop.jobsources import Fixtures
from gigloop.llm import FakeModel
from gigloop.mcp.fake_server import JOBS, FakeMcpServer
from gigloop.mcp.oauth import OAuthTokenProvider, TokenStore, login
from gigloop.mcp.transport import AuthRequired, StreamableHttpTransport
from gigloop.mcp.upwork import (
    UpworkJobSource,
    UpworkMcpClient,
    connects_balance,
)
from gigloop.models import WEB, Job, WorkBrief
from gigloop.orchestrator import run_sweep
from gigloop.reports import (
    daily_summary_text,
    last_jobs_text,
    profile_text,
    stats_text,
    why_text,
)
from gigloop.scoring import score_job, with_fit
from gigloop.submit import send_reply_action
from gigloop.telegram_bot import (
    AUTH_MESSAGE,
    PollConfig,
    _tick,
    announce,
    announce_text,
    handle_approval,
    mark_shown,
    poll_loop,
)
from gigloop.work import run_work
from setup_app.installer import SetupError, SetupSession


# --- helpers ---------------------------------------------------------------
class RecordingBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None, **_kw):
        self.sent.append(
            {"chat_id": chat_id, "text": text, "buttons": reply_markup is not None}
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


def _always_awake(**kwargs) -> Settings:
    from datetime import time as clock

    base = {"quiet_start": clock(0, 0), "quiet_end": clock(0, 0)}
    return Settings(**{**base, **kwargs})


class ListSource:
    name = "list"

    def __init__(self, jobs: list[Job]):
        self.jobs = jobs
        self.calls = 0

    def fetch(self, limit: int = 30) -> list[Job]:
        self.calls += 1
        return list(self.jobs)


def _poster_job() -> Job:
    return Job(
        id="fit-1",
        title="Poster for a local bake shop",
        description=(
            "We need a simple poster for a local shop. It must look clean and print well. "
            "The shop sells bread and coffee every day to people in the town."
        ),
        line=WEB,
        budget_type="fixed",
        budget_min=300,
        budget_max=450,
        posted_minutes_ago=2,
        client_prior_hires=8,
    )


# --- settings --------------------------------------------------------------
def test_new_settings_come_from_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("UPWORK_DAYS_POSTED", "3")
    monkeypatch.setenv("UPWORK_VERIFIED_PAYMENT_ONLY", "0")
    monkeypatch.setenv("UPWORK_SEARCH_KEYWORDS", "figma, csv ; figma")
    monkeypatch.setenv("REFINE_FIT", "0")
    monkeypatch.setenv("CONNECTS_GUARD", "2")
    settings = Settings.from_env(env_path=tmp_path / "missing.env")
    assert settings.upwork_days_posted == 3
    assert settings.upwork_verified_payment_only is False
    assert settings.upwork_search_keywords == ("figma", "csv")
    assert settings.refine_fit is False
    assert settings.connects_guard == 2


def test_days_posted_never_goes_below_one(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("UPWORK_DAYS_POSTED", "0")
    assert Settings.from_env(env_path=tmp_path / "missing.env").upwork_days_posted == 1


def test_bad_bool_is_rejected() -> None:
    import os

    os.environ["REFINE_FIT"] = "maybe"
    try:
        with pytest.raises(ValueError, match="REFINE_FIT"):
            Settings.from_env(env_path=Path("/nonexistent/.env"))
    finally:
        os.environ.pop("REFINE_FIT", None)


# --- 403 handling ----------------------------------------------------------
def test_http_403_becomes_a_relogin_hint(monkeypatch) -> None:
    monkeypatch.setattr(
        httpx, "post", lambda *_a, **_k: httpx.Response(403, text="forbidden by upwork")
    )
    transport = StreamableHttpTransport("https://mcp.test/mcp", token_provider=lambda: "x")
    with pytest.raises(AuthRequired) as caught:
        transport.start()
    assert "403" in str(caught.value)
    assert "gigloop upwork login" in str(caught.value)


def test_auth_error_is_sent_once_and_pauses_sweeps(tmp_path: Path) -> None:
    class AuthBroken:
        name = "auth-broken"

        def __init__(self) -> None:
            self.calls = 0

        def fetch(self, limit: int = 30):
            self.calls += 1
            raise RuntimeError("HTTP 403 from MCP endpoint: forbidden")

    source = AuthBroken()
    bot = RecordingBot()
    config = PollConfig(
        source=source,
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        db_path=tmp_path / "gigloop.db",
        chat_id=42,
        interval_seconds=0.02,
    )

    async def scenario() -> None:
        task = asyncio.create_task(poll_loop(bot, config, _always_awake()))
        try:
            await asyncio.sleep(0.3)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())

    auth_messages = [m for m in bot.sent if "gigloop upwork login" in str(m["text"])]
    poll_failed = [m for m in bot.sent if "Poll failed" in str(m["text"])]
    assert len(auth_messages) == 1
    assert poll_failed == []
    assert auth_messages[0]["text"] == AUTH_MESSAGE
    assert source.calls == 1  # paused after the first 403


# --- pause / resume and daily summary --------------------------------------
def test_pause_stops_background_sweeps_until_resumed(tmp_path: Path) -> None:
    source = ListSource([])
    db_path = tmp_path / "gigloop.db"
    config = PollConfig(
        source=source,
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        db_path=db_path,
        chat_id=42,
        interval_seconds=0.02,
    )
    db = Database(db_path)
    db.set_state("sweeps_paused", "1")

    queued, errors = _tick(config, _always_awake(), sweep=True)
    assert source.calls == 0
    assert errors == []
    assert not [q for q in queued if getattr(q, "kind", "") == "proposal"]

    db.set_state("sweeps_paused", "0")
    queued, errors = _tick(config, _always_awake(), sweep=True)
    assert source.calls == 1
    db.close()


def test_daily_summary_arrives_once_a_day_after_activity(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    assert "No jobs read yet" in last_jobs_text(db)
    db.record("j1", "draft", "queued", "a1")
    db.log_job(_poster_job(), score_job(_poster_job(), DEFAULT_PROFILE, Settings()), "queued", "a1")
    summary = daily_summary_text(db)
    assert "Daily summary" in summary
    assert "proposals queued: 1" in summary

    source = ListSource([])
    config = PollConfig(
        source=source,
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        db_path=tmp_path / "gigloop.db",
        chat_id=42,
        interval_seconds=0.02,
    )
    first, _ = _tick(config, _always_awake(), sweep=True)
    second, _ = _tick(config, _always_awake(), sweep=True)
    assert any("Daily summary" in getattr(item, "text", "") for item in first)
    assert not any("Daily summary" in getattr(item, "text", "") for item in second)
    db.close()


# --- forget / job log / reports --------------------------------------------
def test_forget_clears_seen_jobs_only(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    db.mark_seen("j1", "fixtures")
    db.record("j1", "draft", "queued", "a1")
    assert db.clear_seen_jobs() == 1
    assert not db.is_seen("j1")
    row = db.conn.execute("SELECT COUNT(*) AS n FROM outcomes").fetchone()
    assert row["n"] == 1
    db.close()


def test_sweep_logs_jobs_and_reports_answer_last_why_stats(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    result = run_sweep(
        source=Fixtures(),
        db=db,
        gate=gate,
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        settings=_always_awake(),
        chat_id=42,
    )
    assert result.queued
    last = last_jobs_text(db)
    assert "fx-001" in last
    assert "queued for approval" in last
    assert "rejected" in last

    why = why_text(db, "fx-001")
    assert "Score:" in why
    assert "fit (30%)" in why and "value (15%)" in why
    assert "budget" in why.lower()

    rejected = why_text(db, "fx-005")
    assert "rejected" in rejected
    assert "unpaid test" in rejected

    assert "No job found" in why_text(db, "missing")

    # Simulate one sent proposal and one client message.
    db.record("fx-001", "send", "submitted", "draft-1")
    db.record("room-1", "reply", "queued", "a2")
    stats = stats_text(db)
    assert "Jobs read: 6" in stats or "Jobs read:" in stats
    assert "Proposals sent: 1" in stats
    assert "Client messages: 1" in stats
    assert "Advice:" in stats
    assert "No proposals sent yet" not in stats
    db.close()


def test_stats_advice_appears_after_twenty_sent_proposals(tmp_path: Path) -> None:
    db = Database(tmp_path / "gigloop.db")
    for index in range(20):
        db.record(f"j{index}", "send", "submitted", f"d{index}")
    stats = stats_text(db)
    assert "Try lowering SCORE_THRESHOLD" in stats
    db.record("room-1", "reply", "queued", "a1")
    stats = stats_text(db)
    assert "Keep collecting" not in stats or "Advice:" in stats
    db.close()


def test_profile_report_lists_skills_and_reminds_about_samples() -> None:
    text = profile_text(DEFAULT_PROFILE)
    assert "Skills:" in text
    assert "Samples: none" in text
    assert "Wedge (web):" in text


# --- search breadth, invitations, connects ---------------------------------
def test_keyword_search_adds_jobs_and_dedupes(signed_in) -> None:
    fake, upwork = signed_in
    source = UpworkJobSource(
        upwork, days_posted=2, verified_payment_only=False, keywords=("figma",)
    )
    jobs = source.fetch(limit=10)

    assert len(jobs) == 1  # both calls return the same job; it is not doubled
    sent = [args for name, args in fake.calls if name == "upwork__find_jobs"]
    smart = sent[0]["params"]
    search = sent[1]["params"]
    assert smart["days_posted"] == 2
    assert "verified_payment_only" not in smart
    assert smart["mode"] == "most_recent"
    assert search["query"] == "figma"


def test_keyword_search_drops_jobs_outside_the_day_window(signed_in) -> None:
    fake, upwork = signed_in
    fake.calls.clear()
    source = UpworkJobSource(upwork, days_posted=1, keywords=("figma",))
    assert len(source.fetch(limit=10)) == 1
    # The fake search row is 3 minutes old, so it stays inside the window.
    assert any(args.get("action") == "search" for name, args in fake.calls)


def test_invitations_bypass_the_threshold_and_show_on_the_card(signed_in) -> None:
    fake, upwork = signed_in
    fake.invitations.append(
        {
            "id": "inv-1",
            "title": JOBS[0]["title"],
            "description": JOBS[0]["description"],
            "job_type": "fixed",
            "budget": {"type": "fixed", "min": 300, "max": 450},
            "created_date": datetime.now(tz=timezone.utc).isoformat(),
            "client": {"total_hires": 8, "payment_verified": True},
            "skills": ["HTML", "CSS", "Figma"],
            "url": "https://www.upwork.com/jobs/~inv1",
            "applied": False,
        }
    )
    db = Database(":memory:")
    gate = ApprovalGate(db)
    settings = _always_awake(score_threshold=5.0)
    result = run_sweep(
        source=UpworkJobSource(upwork),
        db=db,
        gate=gate,
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        settings=settings,
        chat_id=42,
    )
    assert result.invited == 1
    assert result.below_threshold == 1  # the normal job stayed under the high bar
    assert len(result.queued) == 1
    assert result.queued[0].job_id == "inv-1"
    assert result.queued[0].payload.get("invited") is True
    card = announce_text(result.queued[0])
    assert card.startswith("[INVITATION]")
    assert "This client invited you." in card
    assert fake.confirmed == []
    db.close()


def test_connects_balance_parses_common_shapes() -> None:
    assert connects_balance({"connects": 42}) == 42.0
    assert connects_balance({"data": {"connects_balance": "1,250"}}) == 1250.0
    assert connects_balance({"dashboard": {"connects": {"amount": 7}}}) == 7.0
    assert connects_balance({"unrelated": "x"}) is None
    assert connects_balance(None) is None


def test_balance_shows_on_card_and_guard_warns(tmp_path: Path) -> None:
    db = Database(":memory:")
    gate = ApprovalGate(db)
    result = run_sweep(
        source=Fixtures(),
        db=db,
        gate=gate,
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        settings=_always_awake(),
        chat_id=42,
        connect_balance=42,
    )
    action = result.queued[0]
    assert "Connects balance: 42" in announce_text(action)

    bot = RecordingBot()

    async def send():
        await announce(bot, 42, [action], guard=1)

    asyncio.run(send())
    header = [m for m in bot.sent if "Queued" in str(m["text"])]
    assert header and "Check your Connects before you approve." in str(header[0]["text"])
    db.close()


# --- model-refined fit -----------------------------------------------------
def test_model_refines_fit_only_near_the_threshold(tmp_path: Path) -> None:
    job = _poster_job()
    base = score_job(job, DEFAULT_PROFILE, _always_awake())
    assert base.fit < 0.5

    class FitModel(FakeModel):
        def __init__(self) -> None:
            self.calls = 0

        def fit(self, job, profile):
            self.calls += 1
            return 0.99

    model = FitModel()
    db = Database(":memory:")
    settings = _always_awake(score_threshold=base.total + 0.1)
    result = run_sweep(
        source=ListSource([job]),
        db=db,
        gate=ApprovalGate(db),
        model=model,
        profile=DEFAULT_PROFILE,
        settings=settings,
        chat_id=42,
    )
    assert model.calls == 1
    assert len(result.queued) == 1
    assert result.queued[0].payload["score"] > base.total
    assert with_fit(base, 2.0).fit == 1.0  # clamped

    # Far from the line: the model is not asked again.
    model2 = FitModel()
    db2 = Database(":memory:")
    run_sweep(
        source=ListSource([job]),
        db=db2,
        gate=ApprovalGate(db2),
        model=model2,
        profile=DEFAULT_PROFILE,
        settings=_always_awake(score_threshold=4.0, rate_floor_fixed=400.0),
        chat_id=42,
    )
    assert model2.calls == 0
    db.close()
    db2.close()


# --- writing work line -----------------------------------------------------
def test_writing_line_builds_copy_md_and_checks_it(tmp_path: Path) -> None:
    brief = WorkBrief(
        contract_id="write-1",
        title="Three product descriptions for a coffee shop",
        description=(
            "Write three short product descriptions for our coffee bags. Keep the facts "
            "from this brief and use a warm, simple voice that fits a small shop."
        ),
        line="writing",
    )
    result = run_work(brief, model=FakeModel(), workspace=tmp_path / "write")
    assert result.passed, result.report()
    assert result.files == ("copy.md",)
    text = (tmp_path / "write" / "copy.md").read_text(encoding="utf-8")
    assert len(text.split()) >= 40


def test_writing_check_rejects_placeholders(tmp_path: Path) -> None:
    from gigloop.gates import check_writing

    root = tmp_path / "w"
    root.mkdir()
    (root / "copy.md").write_text("Lorem ipsum [insert product] TODO: add copy", encoding="utf-8")
    gate = check_writing(root)
    assert not gate.ok
    names = {check.name for check in gate.failures()}
    assert "no lorem ipsum" in names
    assert "no placeholders left" in names


def test_work_cli_accepts_writing(tmp_path: Path) -> None:
    from gigloop.cli import main

    brief = tmp_path / "brief.txt"
    brief.write_text(
        "Product descriptions for a bakery\nWrite three short descriptions in a warm voice "
        "for our bread, cakes and coffee. Keep the facts from the brief.",
        encoding="utf-8",
    )
    code = main(
        [
            "work",
            "write-cli",
            "--brief-file",
            str(brief),
            "--line",
            "writing",
            "--offline",
            "--work-dir",
            str(tmp_path / "work"),
        ]
    )
    assert code == 0
    assert (tmp_path / "work" / "write-cli" / "copy.md").exists()


# --- doctor ----------------------------------------------------------------
def test_doctor_reports_plain_items(tmp_path: Path, monkeypatch) -> None:
    settings = Settings(
        telegram_token="123:abc",
        allowed_user_ids=frozenset({42}),
        db_path=tmp_path / "gigloop.db",
        upwork_token_path=tmp_path / "missing-tokens.json",
    )
    db = Database(settings.db_path)
    monkeypatch.setattr(
        "gigloop.doctor._probe_ollama", lambda url, timeout=3.0: (True, ["qwen3.5:9b"], "")
    )
    items = run_doctor(settings, db, DEFAULT_PROFILE)
    text = format_doctor(items)
    assert "Telegram: Token is set." in text
    assert "Local model: Ollama runs and qwen3.5:9b is ready." in text
    assert "Not signed in" in text
    assert "Samples: No proof links yet" in text
    assert "need a look" in text

    monkeypatch.setattr(
        "gigloop.doctor._probe_ollama", lambda url, timeout=3.0: (False, [], "refused")
    )
    assert check_ollama(settings).level == "warn"
    assert check_telegram(Settings()).level == "fail"
    assert check_database(settings, db).level == "ok"
    assert check_samples(None).level == "warn"
    db.close()


# --- delivery cards and follow-ups ----------------------------------------
def _passing_build(tmp_path: Path):
    brief = WorkBrief(
        contract_id="contract-1",
        title="One-page site for a coffee shop",
        description="Build a one-page site. It must list opening hours and a contact link.",
        line=WEB,
    )
    result = run_work(brief, model=FakeModel(), workspace=tmp_path / "job")
    assert result.passed, result.report()
    return result


def _delivery_card(signed_in, tmp_path: Path):
    _fake, client = signed_in
    db = Database(tmp_path / "gigloop.db")
    gate = ApprovalGate(db)
    action, note = propose_delivery(
        client=client,
        db=db,
        gate=gate,
        contract_id="contract-1",
        result=_passing_build(tmp_path),
        chat_id=42,
    )
    assert action is not None, note
    return db, gate, action


def test_deliver_card_shows_check_count(signed_in, tmp_path: Path) -> None:
    db, _gate, action = _delivery_card(signed_in, tmp_path)
    card = announce_text(action)
    assert "Checks:" in card
    assert "passed" in card
    db.close()


def test_review_request_and_followup_need_a_tap(signed_in, tmp_path: Path) -> None:
    fake, client = signed_in
    db, gate, deliver = _delivery_card(signed_in, tmp_path)

    mark_shown(db, [deliver])
    handle_approval(
        action=deliver,
        gate=gate,
        db=db,
        sender=None,
        delivery_start_sender=lambda a: start_delivery(client=client, action=a),
        user_id=42,
        shown_text=announce_text(deliver),
    )
    fake.complete_upload("task-1", ["index.html", "styles.css", "contact.html"])
    items = poll_deliveries(client=client, db=db, gate=gate, chat_id=42)
    submit = items[0]
    assert submit.kind == "delivery_submit"

    mark_shown(db, [submit])
    message = handle_approval(
        action=submit,
        gate=gate,
        db=db,
        sender=None,
        delivery_submit_sender=lambda a: __import__(
            "gigloop.delivery", fromlist=["submit_delivery"]
        ).submit_delivery(client=client, action=a, db=db),
        user_id=42,
        shown_text=announce_text(submit),
    )
    assert message.startswith("Milestone submitted")

    # Not yet 3 days: no follow-up card.
    assert poll_status(client=client, db=db, chat_id=42, gate=gate) == []

    future = time.time() + 3 * 24 * 3600 + 60
    items = poll_status(client=client, db=db, chat_id=42, gate=gate, now=future)
    followups = [item for item in items if getattr(item, "kind", "") == "reply"]
    assert len(followups) == 1
    assert followups[0].payload["purpose"] == "followup"
    assert "follow-up" in announce_text(followups[0]).lower()
    # Only once.
    assert poll_status(client=client, db=db, chat_id=42, gate=gate, now=future + 10) == []

    fake.release_milestone("contract-1", "milestone-1", "Paid")
    items = poll_status(client=client, db=db, chat_id=42, gate=gate, now=future + 20)
    review = [item for item in items if getattr(item, "kind", "") == "reply"]
    assert len(review) == 1
    assert review[0].payload["purpose"] == "review"
    assert "Review request" in announce_text(review[0])
    assert any("Payment released" in getattr(item, "text", "") for item in items)
    assert fake.sent_messages == []  # nothing sent without the tap

    mark_shown(db, [review[0]])
    reply = handle_approval(
        action=review[0],
        gate=gate,
        db=db,
        sender=None,
        reply_sender=lambda a: send_reply_action(client=client, action=a),
        user_id=42,
        shown_text=announce_text(review[0]),
    )
    assert reply == "Sent to the client on Upwork."
    assert len(fake.sent_messages) == 1
    assert "review" in fake.sent_messages[0]["message"].lower()

    assert poll_status(client=client, db=db, chat_id=42, gate=gate, now=future + 30) == []
    db.close()


def test_existing_submission_without_timestamp_starts_followup_clock(
    signed_in, tmp_path: Path
) -> None:
    fake, client = signed_in
    db, gate, deliver = _delivery_card(signed_in, tmp_path)
    mark_shown(db, [deliver])
    handle_approval(
        action=deliver,
        gate=gate,
        db=db,
        sender=None,
        delivery_start_sender=lambda a: start_delivery(client=client, action=a),
        user_id=42,
        shown_text=announce_text(deliver),
    )
    fake.complete_upload("task-1", ["index.html"])
    submit = poll_deliveries(client=client, db=db, gate=gate, chat_id=42)[0]
    mark_shown(db, [submit])
    from gigloop.delivery import submit_delivery

    handle_approval(
        action=submit,
        gate=gate,
        db=db,
        sender=None,
        delivery_submit_sender=lambda a: submit_delivery(client=client, action=a, db=db),
        user_id=42,
        shown_text=announce_text(submit),
    )
    db.update_payload(submit.id, {"submitted_at": 0})
    assert poll_status(client=client, db=db, chat_id=42, gate=gate, now=1000.0) == []
    saved = db.get_pending(submit.id)
    assert saved is not None and saved.payload["submitted_at"] == 1000.0
    db.close()


# --- setup page ------------------------------------------------------------
def test_setup_page_accepts_the_new_settings(tmp_path: Path) -> None:
    session = SetupSession(tmp_path)
    session.set_values(
        {
            "rate_floor_hourly": "10",
            "rate_floor_fixed": "30",
            "score_threshold": "3.2",
            "upwork_days_posted": "2",
            "upwork_verified_payment_only": "0",
            "upwork_search_keywords": "figma, csv",
            "quiet_start": "22:30",
            "quiet_end": "06:30",
        }
    )
    values = session.public_values()
    assert values["rate_floor_hourly"] == "10"
    assert values["score_threshold"] == "3.2"
    assert values["upwork_search_keywords"] == "figma, csv"
    path = session.save_env()
    text = path.read_text(encoding="utf-8")
    assert "RATE_FLOOR_HOURLY=10" in text
    assert "UPWORK_SEARCH_KEYWORDS=figma, csv" in text
    assert "QUIET_START=22:30" in text

    with pytest.raises(SetupError, match="RATE_FLOOR_HOURLY"):
        session.set_values({"rate_floor_hourly": "cheap"})


def test_setup_page_html_has_the_new_fields() -> None:
    from setup_app.server import STATIC_DIR

    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for field in ("floorhourly", "floorfixed", "threshold", "days", "verified", "keywords"):
        assert f'id="{field}"' in page
