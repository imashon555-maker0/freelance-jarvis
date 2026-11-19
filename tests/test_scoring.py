from __future__ import annotations

from gigloop.config import Settings
from gigloop.fixtures import DEFAULT_PROFILE
from gigloop.jobsources import Fixtures
from gigloop.models import WEB, Job
from gigloop.scoring import (
    client_score,
    freshness_score,
    hard_reject,
    is_worth_a_connect,
    score_job,
    value_score,
)

SETTINGS = Settings()


def _job(**overrides) -> Job:
    base = dict(
        id="t-1",
        title="One-page landing site from a Figma file",
        description=(
            "We have a Figma file for a single marketing page and need it built responsive. "
            "It must look right on mobile. The tricky part is overlapping elements on small "
            "screens."
        ),
        line=WEB,
        budget_type="fixed",
        budget_min=300,
        budget_max=450,
        posted_minutes_ago=3,
        client_prior_hires=8,
        skills=("html", "figma"),
    )
    base.update(overrides)
    return Job(**base)  # type: ignore[arg-type]


def test_client_history_matches_measured_reply_rates() -> None:
    assert client_score(8) == 1.0
    assert client_score(1) == 0.7
    assert client_score(25) == 0.5
    assert client_score(0) == 0.1


def test_freshness_decays() -> None:
    assert freshness_score(2) == 1.0
    assert freshness_score(10) == 0.8
    assert freshness_score(45) == 0.5
    assert freshness_score(240) == 0.2


def test_fresh_good_fit_scores_above_threshold() -> None:
    score = score_job(_job(), DEFAULT_PROFILE, SETTINGS)
    assert score.rejected is False
    assert score.total >= 4.0
    assert is_worth_a_connect(score, SETTINGS)


def test_unpaid_test_is_rejected() -> None:
    score = score_job(
        _job(description="We require an unpaid test before hiring. Must be responsive."),
        DEFAULT_PROFILE,
        SETTINGS,
    )
    assert score.rejected_reason == "unpaid test"
    assert score.total == 0.0


def test_off_platform_contact_is_rejected() -> None:
    score = score_job(
        _job(description="Quick job. Contact me on whatsapp to discuss."),
        DEFAULT_PROFILE,
        SETTINGS,
    )
    assert score.rejected_reason == "off-platform contact"


def test_below_rate_floor_zeroes_value() -> None:
    job = _job(budget_min=40, budget_max=60)
    # value_score itself is a ratio; the floor is applied by score_job.
    assert value_score(job, SETTINGS) > 0.0
    assert score_job(job, DEFAULT_PROFILE, SETTINGS).value == 0.0


def test_stale_new_client_scores_below_threshold() -> None:
    score = score_job(
        _job(
            posted_minutes_ago=200,
            client_prior_hires=0,
            budget_min=120,
            budget_max=None,
            description="Looking for a rockstar for a landing page, long-term partnership.",
        ),
        DEFAULT_PROFILE,
        SETTINGS,
    )
    assert score.total < 4.0
    assert is_worth_a_connect(score, SETTINGS) is False


def test_fixture_set_exercises_every_branch() -> None:
    jobs = {job.id: job for job in Fixtures().fetch(100)}
    rejected = [jid for jid, job in jobs.items() if hard_reject(job)]
    assert "fx-005" in rejected  # unpaid test
    assert "fx-006" in rejected  # off-platform contact

    good = score_job(jobs["fx-001"], DEFAULT_PROFILE, SETTINGS)
    bad_client = score_job(jobs["fx-004"], DEFAULT_PROFILE, SETTINGS)
    assert good.total > bad_client.total
    assert good.total >= 4.0
    assert bad_client.total < 4.0
