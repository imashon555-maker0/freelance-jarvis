"""One sweep: fetch -> dedupe -> score -> draft -> lint -> queue for approval.

The orchestrator never sends anything. Its output is a list of pending actions waiting
for a human tap, which is the whole safety property of the product.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .approval import ApprovalGate
from .config import Settings
from .db import Database
from .jobsources import JobSource
from .llm import ModelClient
from .models import Job, PendingAction, Profile, ScoreBreakdown
from .proposal import grounded_in_brief, lint, render
from .scoring import is_worth_a_connect, score_job, with_fit
from .submit import bid_amount


@dataclass
class Candidate:
    job: Job
    score: ScoreBreakdown
    render: str | None = None
    violations: tuple[str, ...] = ()


@dataclass
class SweepResult:
    fetched: int = 0
    new: int = 0
    invited: int = 0
    rejected: int = 0
    below_threshold: int = 0
    drafted: int = 0
    blocked_by_lint: int = 0
    detail_failed: int = 0
    blocked_by_questions: int = 0
    queued: list[PendingAction] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"fetched {self.fetched} · new {self.new} · invitations {self.invited} · "
            f"rejected {self.rejected} · "
            f"below threshold {self.below_threshold} · drafted {self.drafted} · "
            f"blocked by lint {self.blocked_by_lint} · detail failed {self.detail_failed} · "
            f"blocked by questions {self.blocked_by_questions} · queued {len(self.queued)}"
        )


def _with_details(source: JobSource, job: Job) -> Job | None:
    """Ask the source for the full record (screening questions) when it can.

    Returns None when the read fails, so one unreadable job is skipped and the sweep
    continues.
    """
    fetch = getattr(source, "detail", None)
    if fetch is None:
        return job
    try:
        return fetch(job)
    except Exception:  # noqa: BLE001 - one unreadable job is skipped, not fatal
        return None


def _refine_score(
    score: ScoreBreakdown, job: Job, profile: Profile, model: ModelClient, settings: Settings
) -> ScoreBreakdown:
    """Let the local model refine the keyword fit, only for jobs near the threshold.

    Jobs far from the line are not worth a model call. A model failure keeps the
    deterministic score.
    """
    if not settings.refine_fit or score.rejected:
        return score
    fit_method = getattr(model, "fit", None)
    if fit_method is None:
        return score
    low = settings.score_threshold - 1.0
    high = settings.score_threshold + 0.75
    if not (low <= score.total <= high):
        return score
    try:
        value = fit_method(job, profile)
    except Exception:  # noqa: BLE001 - model down: keep the deterministic score
        return score
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return score
    return with_fit(score, float(value))


def _invitations(source: JobSource) -> list[Job]:
    """Client invitations when the source can read them; an error here is not fatal."""
    fetch = getattr(source, "fetch_invitations", None)
    if fetch is None:
        return []
    try:
        return [job for job in fetch() if isinstance(job, Job)]
    except Exception:  # noqa: BLE001 - invitations are a bonus, not a requirement
        return []


def run_sweep(
    *,
    source: JobSource,
    db: Database,
    gate: ApprovalGate,
    model: ModelClient,
    profile: Profile,
    settings: Settings,
    chat_id: int,
    limit: int = 30,
    connect_balance: float | None = None,
) -> SweepResult:
    result = SweepResult()
    jobs = source.fetch(limit=limit)
    invited_jobs = _invitations(source)
    result.fetched = len(jobs) + len(invited_jobs)

    for job in [*invited_jobs, *jobs]:
        if not db.mark_seen(job.id, getattr(source, "name", "unknown")):
            continue  # already handled in a previous sweep
        result.new += 1
        if job.invited:
            result.invited += 1

        score = score_job(job, profile, settings)
        score = _refine_score(score, job, profile, model, settings)
        candidate = Candidate(job=job, score=score)

        if score.rejected:
            result.rejected += 1
            db.record(job.id, "score", "rejected", score.rejected_reason or "")
            db.log_job(job, score, "rejected", score.rejected_reason or "")
            result.candidates.append(candidate)
            continue

        if not job.invited and not is_worth_a_connect(score, settings):
            result.below_threshold += 1
            db.record(job.id, "score", "below_threshold", f"{score.total}")
            db.log_job(job, score, "below_threshold", f"{score.total} < {settings.score_threshold}")
            result.candidates.append(candidate)
            continue

        # Full records carry the screening questions; search rows do not. Only jobs
        # worth a Connect pay for this read.
        detailed = _with_details(source, job)
        if detailed is None:
            result.detail_failed += 1
            db.record(job.id, "detail", "failed", "could not read the full job record")
            db.log_job(job, score, "detail_failed", "could not read the full job record")
            result.candidates.append(candidate)
            continue
        job = detailed
        candidate.job = job

        try:
            draft = model.draft(job, profile)
        except Exception:
            # Free the job so the next sweep retries it when the model is back.
            db.unmark_seen(job.id)
            raise
        body = render(draft, profile, job)

        problems: list[str] = []
        if not grounded_in_brief(draft, job):
            problems.append("named risk is not quoted from the brief")
        problems.extend(lint(body, job, require_link=bool(profile.samples)))

        candidate.render = body
        candidate.violations = tuple(problems)
        result.drafted += 1

        if problems:
            # A draft that fails the lint never reaches the human.
            result.blocked_by_lint += 1
            note = "; ".join(problems)
            db.record(job.id, "draft", "blocked_by_lint", note)
            db.log_job(job, score, "blocked_by_lint", note)
            result.candidates.append(candidate)
            continue

        questions = job.screening_questions
        answers: tuple[str, ...] = ()
        if questions:
            try:
                answers = tuple(str(item).strip() for item in model.answer(job, profile))
            except Exception:
                db.unmark_seen(job.id)
                raise
            if len(answers) != len(questions) or not all(answers):
                # No answers, or partial ones: skip the job rather than guess.
                result.blocked_by_questions += 1
                note = "no complete answers from the model"
                db.record(job.id, "questions", "blocked_by_questions", note)
                db.log_job(job, score, "blocked_by_questions", note)
                result.candidates.append(candidate)
                continue

        payload: dict[str, object] = {
            "title": job.title,
            "url": job.url,
            "score": score.total,
            "budget": f"{job.budget_type} {job.budget_min}-{job.budget_max}",
            "budget_type": job.budget_type,
            # Needed by `manage_proposals create`; deciding it at queue time keeps
            # the number the human approved identical to the number we submit.
            "charged_amount": bid_amount(job, settings.rate_floor_hourly),
            "body": body,
            "screening_questions": list(questions),
            "screening_answers": list(answers),
        }
        if job.invited:
            payload["invited"] = True
        if connect_balance is not None:
            payload["connects_balance"] = connect_balance
        action = gate.propose(
            kind="proposal",
            job_id=job.id,
            chat_id=chat_id,
            payload=payload,
            render=body,
        )
        db.record(job.id, "draft", "queued", action.id)
        db.log_job(job, score, "queued", action.id)
        result.queued.append(action)
        result.candidates.append(candidate)

    return result
