"""The rubric.

Weights come from measured reply-rate data (see product-plan.md §1): client hiring
history predicts reply rate better than proposal wording, so it carries 20%, and
freshness carries 15% because reply rate is +78% inside 3-4 minutes.

Everything here is deterministic and testable. The model may refine `fit`, but the
rejects and the numbers are ours.
"""

from __future__ import annotations

import re
from dataclasses import replace

from .config import Settings
from .models import DATA, WEB, WRITING, Job, Profile, ScoreBreakdown

# Unpaid work, or taking the relationship off-platform: never worth a Connect.
HARD_REJECTS: tuple[tuple[str, str], ...] = (
    ("unpaid test", r"unpaid\s+(test|trial|sample|assignment)"),
    ("free sample work", r"free\s+(test|trial|sample)\s+(project|work|task)"),
    ("off-platform contact", r"(contact|reach|message|ping)\s+(me|us)\s+(at|on|via)\s+"
                            r"(whatsapp|telegram|skype|discord|email|gmail)"),
    ("outside upwork", r"\b(outside|off)\s+(of\s+)?upwork\b"),
)

# Vague, bait-shaped language that predicts scope creep.
VAGUE_MARKERS = (
    "long-term",
    "long term",
    "ongoing relationship",
    "rockstar",
    "ninja",
    "wear many hats",
    "partnership",
    "potential for more",
)

# Signs the brief has a defined, checkable deliverable.
CONCRETE_MARKERS = (
    "one page",
    "one-page",
    "single page",
    "landing page",
    "figma",
    "responsive",
    "csv",
    "spreadsheet",
    "clean up",
    "dedupe",
    "product description",
    "rewrite",
    "html",
    "react",
)

# Rough effort heuristics, in hours. Deliberately boring and easy to tune.
BASE_HOURS = {WEB: 6.0, DATA: 3.0, WRITING: 2.0}


def client_score(prior_hires: int) -> float:
    """Measured reply rates: 5-19 hires 5.5%, 1-4 4.3%, 20+ 3.3%, none 2.1%."""
    if 5 <= prior_hires <= 19:
        return 1.0
    if 1 <= prior_hires <= 4:
        return 0.7
    if prior_hires >= 20:
        return 0.5
    return 0.1


def freshness_score(minutes_ago: int) -> float:
    if minutes_ago < 5:
        return 1.0
    if minutes_ago <= 15:
        return 0.8
    if minutes_ago <= 60:
        return 0.5
    return 0.2


def fit_score(job: Job, profile: Profile) -> float:
    haystack = job.text.lower()
    skills = [s.lower() for s in profile.skills if s.strip()]
    if not skills:
        return 0.3
    hits = sum(1 for skill in skills if skill in haystack)
    denominator = min(3, len(skills))
    return min(1.0, hits / denominator) if hits else 0.1


def clarity_score(job: Job) -> float:
    text = job.description.lower()
    score = 0.5
    if any(marker in text for marker in CONCRETE_MARKERS):
        score += 0.25
    if any(marker in text for marker in VAGUE_MARKERS):
        score -= 0.3
    words = len(job.description.split())
    if 40 <= words <= 600:
        score += 0.15
    elif words < 15:
        score -= 0.2
    return max(0.0, min(1.0, score))


def estimate_hours(job: Job) -> float:
    base = BASE_HOURS.get(job.line, 5.0)
    words = len(job.description.split())
    scale = 1.0 + min(1.5, words / 400.0)
    return round(base * scale, 2)


def value_score(job: Job, settings: Settings) -> float:
    """Implied hourly rate versus the floor. Below floor -> 0."""
    hours = estimate_hours(job)
    if job.budget_type == "hourly":
        implied = job.budget_mid
    else:
        implied = job.budget_mid / hours if hours else 0.0
    floor = max(1.0, settings.rate_floor_hourly)
    return max(0.0, min(1.0, implied / (floor * 2)))  # 2x floor == full marks


def hard_reject(job: Job) -> str | None:
    text = job.text.lower()
    for label, pattern in HARD_REJECTS:
        if re.search(pattern, text):
            return label
    if job.budget_type == "fixed" and job.budget_min <= 0:
        return "no budget stated"
    return None


def score_job(job: Job, profile: Profile, settings: Settings) -> ScoreBreakdown:
    rejected = hard_reject(job)
    if rejected:
        return ScoreBreakdown(0, 0, 0, 0, 0, 0.0, rejected_reason=rejected)

    fit = fit_score(job, profile)
    client = client_score(job.client_prior_hires)
    clarity = clarity_score(job)
    fresh = freshness_score(job.posted_minutes_ago)
    value = value_score(job, settings)

    # Below the fixed floor is an automatic zero on value, not a soft penalty.
    if job.budget_type == "fixed" and job.budget_mid < settings.rate_floor_fixed:
        value = 0.0

    total = 5.0 * (0.30 * fit + 0.20 * client + 0.20 * clarity + 0.15 * fresh + 0.15 * value)
    return ScoreBreakdown(
        fit=round(fit, 3),
        client=round(client, 3),
        clarity=round(clarity, 3),
        freshness=round(fresh, 3),
        value=round(value, 3),
        total=round(min(5.0, total), 2),
    )


def is_worth_a_connect(score: ScoreBreakdown, settings: Settings) -> bool:
    return (not score.rejected) and score.total >= settings.score_threshold


def with_fit(score: ScoreBreakdown, fit: float) -> ScoreBreakdown:
    """Same job, same other parts, only the fit changes (model-refined score)."""
    fit = max(0.0, min(1.0, float(fit)))
    total = 5.0 * (
        0.30 * fit + 0.20 * score.client + 0.20 * score.clarity
        + 0.15 * score.freshness + 0.15 * score.value
    )
    return replace(score, fit=round(fit, 3), total=round(min(5.0, total), 2))


def detect_line(job: Job) -> str:
    """Best-effort service-line detection for jobs that do not declare one."""
    text = job.text.lower()
    if any(k in text for k in ("csv", "spreadsheet", "dedupe", "data clean", "dataset")):
        return DATA
    if any(k in text for k in ("copy", "wording", "product description", "article", "blog")):
        return WRITING
    return WEB
