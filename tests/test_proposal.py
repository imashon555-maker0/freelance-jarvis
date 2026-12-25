from __future__ import annotations

from dataclasses import replace

from gigloop.fixtures import DEFAULT_PROFILE
from gigloop.jobsources import Fixtures
from gigloop.models import ProposalDraft, Sample
from gigloop.proposal import MAX_WORDS, MIN_WORDS, grounded_in_brief, lint, render

JOB = Fixtures().fetch(1)[0]

GOOD = (
    "You need a single Figma page built as a responsive site, and the risk is the "
    "overlapping elements your designer used, which break on real phones. "
    "The tricky part is not the desktop view but the 360px one. "
    "I built a one-page site from a Figma file for a small studio last month and shipped it "
    "with breakpoint screenshots so the client could check each one: "
    "https://example.com/work/figma-page "
    "How I'd approach it: 1. Confirm the breakpoints from your file. "
    "2. Build and test on a real phone viewport. "
    "3. Hand over the repo with screenshots at each breakpoint. "
    "Happy to build the first section as a milestone so you can check quality first."
)


def test_good_draft_is_clean() -> None:
    assert lint(GOOD, JOB) == []


def test_greeting_opener_is_caught() -> None:
    assert any("greeting" in v or "self-introduction" in v for v in lint("Hi there, " + GOOD, JOB))


def test_self_intro_is_caught() -> None:
    text = GOOD.replace("You need", "I am a developer. You need", 1)
    assert any("self-introduction" in v for v in lint(text, JOB))


def test_resume_filler_is_caught() -> None:
    text = GOOD.replace("You need", "With over five years of experience, you need", 1)
    assert any("filler" in v for v in lint(text, JOB))


def test_question_is_caught() -> None:
    assert any("question" in v for v in lint(GOOD + " Should we start?", JOB))


def test_two_links_are_caught() -> None:
    text = GOOD + " https://example.com/second"
    assert any("links" in v for v in lint(text, JOB))


def test_title_restatement_is_caught() -> None:
    assert any("restates" in v for v in lint(JOB.title + ". " + GOOD, JOB))


def test_length_bounds() -> None:
    short = "You need a page. https://example.com/x"
    violations = lint(short, JOB)
    assert any("too short" in v for v in violations)

    long_text = GOOD + " " + " ".join(["word"] * (MAX_WORDS + 20))
    assert any("too long" in v for v in lint(long_text, JOB))


def test_render_includes_sample_proof_and_steps() -> None:
    draft = ProposalDraft(
        mirror_line="You need one page built from your Figma file, and the risk is mobile overlap.",
        risk_quote="overlapping elements on small screens",
        plan_steps=("Confirm breakpoints", "Build and test at 360px", "Hand over with screenshots"),
        close_line="Happy to start with the first section as a milestone.",
        line=JOB.line,
    )
    profile = replace(
        DEFAULT_PROFILE,
        samples=(
            Sample(
                label="SaaS one-pager",
                url="https://example.com/work/saas-one-pager",
                outcome="Figma to shipped in 2 days",
            ),
        ),
    )
    body = render(draft, profile, JOB)
    assert "SaaS one-pager — Figma to shipped in 2 days: https://example.com/work/saas-one-pager" in body
    assert "1. Confirm breakpoints" in body
    assert "?" not in body


def test_render_without_samples_has_no_link() -> None:
    draft = ProposalDraft(
        mirror_line="You need one page built from your Figma file, and the risk is mobile overlap.",
        risk_quote="overlapping elements on small screens",
        plan_steps=("Confirm breakpoints", "Build and test at 360px", "Hand over with screenshots"),
        close_line="Happy to start with the first section as a milestone.",
        line=JOB.line,
    )
    body = render(draft, DEFAULT_PROFILE, JOB)
    assert "http" not in body
    assert "no proof link" not in lint(body, JOB, require_link=bool(DEFAULT_PROFILE.samples))


def test_risk_must_come_from_the_brief() -> None:
    grounded = ProposalDraft(
        mirror_line="x",
        risk_quote="overlapping elements on small screens",
        plan_steps=(),
        close_line="",
    )
    invented = ProposalDraft(
        mirror_line="x",
        risk_quote="your database will corrupt the export at midnight",
        plan_steps=(),
        close_line="",
    )
    assert grounded_in_brief(grounded, JOB) is True
    assert grounded_in_brief(invented, JOB) is False


def test_min_words_matches_evidence_window() -> None:
    assert 100 <= MIN_WORDS <= MAX_WORDS <= 260
