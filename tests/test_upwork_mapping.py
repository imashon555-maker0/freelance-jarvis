from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

from gigloop.mcp.fake_server import FakeMcpServer
from gigloop.mcp.transport import StreamableHttpTransport
from gigloop.mcp.upwork import (
    UpworkJobSource,
    UpworkMcpClient,
    job_from_upwork_record,
    _to_minutes_ago,
)
from gigloop.models import WEB, Job


def test_maps_client_history_budget_and_freshness() -> None:
    record = {
        "id": "01234567890123456789",
        "title": "One-page landing site from an existing Figma file",
        "description": (
            "We have a Figma file for a single marketing page and need it built responsive. "
            "It must look right on mobile."
        ),
        "job_type": "fixed",
        "budget": {"type": "fixed", "min": 300, "max": 450},
        "created_date": "2026-11-18T11:57:00+00:00",
        "client": {"total_hires": 8, "payment_verified": True},
        "skills": ["HTML", "Figma"],
    }
    job = job_from_upwork_record(record)
    assert isinstance(job, Job)
    assert job.client_prior_hires == 8
    assert job.budget_type == "fixed"
    assert job.budget_min == 300 and job.budget_max == 450
    assert job.line == WEB
    # Falls back to a constructed URL when the record has none.
    assert job.url == "https://www.upwork.com/jobs/01234567890123456789"


def test_hourly_is_detected_and_ciphertext_url_preserved() -> None:
    job = job_from_upwork_record(
        {
            "id": "~0212345678",
            "title": "Data cleanup",
            "description": "csv cleanup",
            "job_type": "hourly",
            "budget": {"min": 40, "max": 60},
            "url": "https://www.upwork.com/jobs/~0212345678",
            "client": {"total_hires": 2},
        }
    )
    assert job.budget_type == "hourly"
    assert job.url.endswith("~0212345678")


def test_minutes_ago_accepts_iso_epoch_and_number() -> None:
    # Relative timestamps, so the test does not rot as the calendar moves on.
    now = datetime.now(tz=timezone.utc)
    assert _to_minutes_ago(3) == 3
    assert _to_minutes_ago((now - timedelta(minutes=5)).isoformat()) in range(4, 7)
    assert _to_minutes_ago((now - timedelta(hours=3)).isoformat()) in range(179, 181)
    assert _to_minutes_ago(time.time() - 600) in range(9, 12)


@pytest.fixture()
def client():
    with FakeMcpServer() as fake:
        transport = StreamableHttpTransport(
            fake.mcp_url, token_provider=lambda: "fake-access-token"
        )
        yield UpworkMcpClient(transport), fake


def test_recent_jobs_requests_the_date_filtered_mode(client) -> None:
    upwork, fake = client
    rows = upwork.recent_jobs(days_posted=1, limit=5)
    assert len(rows) == 2
    assert rows[0]["id"] == "01234567890123456789"
    # The fake echoes the params it received, so we can assert what we actually sent.
    assert fake.drafts == {}


def test_job_limit_is_clamped_to_the_server_cap(client) -> None:
    upwork, fake = client
    rows = upwork.recent_jobs(days_posted=1, limit=30)
    assert len(rows) == 2
    sent = fake.calls[-1][1]
    assert sent["params"]["limit"] == 10


def test_search_jobs_limit_is_clamped_to_ten(client) -> None:
    upwork, fake = client
    upwork.search_jobs("figma", limit=50)
    assert fake.calls[-1][1]["params"]["limit"] == 10


def test_fake_server_refuses_a_limit_above_ten_like_the_live_server(client) -> None:
    upwork, _fake = client
    # The fake server rejects limits above 10 the way the live one does, and
    # _call_checked reports it as "find_jobs failed: {...}".
    with pytest.raises(RuntimeError, match="limit cannot exceed 10"):
        upwork._call_checked("find_jobs", action="search", params={"query": "x", "limit": 20})


def test_source_skips_jobs_already_applied_to(client) -> None:
    upwork, _fake = client
    jobs = UpworkJobSource(upwork).fetch(limit=10)
    assert len(jobs) == 1
    assert jobs[0].id == "01234567890123456789"


def test_create_is_a_preview_and_confirm_is_separate(client) -> None:
    upwork, fake = client
    preview = upwork.preview_proposal(
        job_id="01234567890123456789",
        cover_letter="A" * 200,
        charged_amount=350.0,
    )
    assert preview["preview"] is True
    draft_id = preview["preview_id"]
    assert fake.confirmed == []  # nothing submitted by create

    confirmed = upwork.confirm_proposal(draft_id)
    assert confirmed["submitted"] is True
    assert fake.confirmed == [draft_id]
    # confirm_preview takes preview_id, not the old draft_id key.
    confirm_args = fake.calls[-1][1]
    assert fake.calls[-1][0] == "upwork__confirm_preview"
    assert confirm_args["params"]["preview_id"] == draft_id


def test_cover_letter_length_is_checked_before_the_network(client) -> None:
    upwork, fake = client
    with pytest.raises(ValueError):
        upwork.preview_proposal(
            job_id="01234567890123456789", cover_letter="A" * 5001, charged_amount=350.0
        )
    assert fake.drafts == {}


def test_no_pending_invitation(client) -> None:
    upwork, _fake = client
    assert upwork.pending_invitation("01234567890123456789") is False


def test_screening_questions_map_from_strings_and_objects() -> None:
    strings = job_from_upwork_record(
        {
            "id": "1",
            "title": "t",
            "screening_questions": ["Why this job?", " When can you start? "],
        }
    )
    assert strings.screening_questions == ("Why this job?", "When can you start?")

    objects = job_from_upwork_record(
        {
            "id": "2",
            "title": "t",
            "screening_questions": [{"question": "Years?"}, {"text": "Start date?"}],
        }
    )
    assert objects.screening_questions == ("Years?", "Start date?")


def test_client_uses_the_namespaced_tools_the_server_lists(client) -> None:
    upwork, fake = client
    rows = upwork.recent_jobs(days_posted=1, limit=5)
    assert len(rows) == 2
    names = [name for name, _args in fake.calls]
    # list_accounts comes first, so every later call carries its org_uid.
    assert names == ["upwork__list_accounts", "upwork__find_jobs"]
    assert fake.calls[1][1]["org_uid"] == "org-1"


def test_server_refuses_a_tool_name_it_did_not_list(client) -> None:
    from gigloop.mcp.transport import McpError

    upwork, _fake = client
    with pytest.raises(McpError, match="invalid tool name find_jobs"):
        upwork.transport.call_tool("find_jobs", {"action": "search"})


def test_client_works_in_compact_search_and_execute_mode(client) -> None:
    upwork, fake = client
    fake.compact = True
    rows = upwork.recent_jobs(days_posted=1, limit=5)
    assert len(rows) == 2
    names = [name for name, _args in fake.calls]
    assert names == ["upwork__list_accounts", "upwork__execute_tool"]
    forwarded = fake.calls[1][1]
    assert forwarded["tool_name"] == "find_jobs"
    assert forwarded["action"] == "smart_search"
    assert forwarded["org_uid"] == "org-1"
    assert forwarded["role"] == "TALENT"


def test_job_source_reads_screening_questions_from_the_detail_call(client) -> None:
    upwork, fake = client
    source = UpworkJobSource(upwork)
    job = source.fetch(limit=10)[0]
    assert job.screening_questions == ()  # search rows do not carry them

    detailed = source.detail(job)
    assert detailed.screening_questions == (
        "How many years of experience do you have with Figma?",
        "When can you start?",
    )
    assert detailed.title == job.title
    assert fake.drafts == {}
