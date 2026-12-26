"""One tap, one submission.

The approval gate decides *whether* to submit. This decides *how*, against Upwork's
two-step write:

    manage_proposals create  -> preview + draft_id  (nothing submitted, no Connects spent)
    confirm_draft            -> the proposal is submitted

Two details make this safe to call from a button:

1. The draft id is written back into the pending action as soon as the preview returns.
   If the process dies between preview and confirm, the retry confirms the draft we
   already have rather than previewing again and leaving an orphan.
2. Every failure carries the stage it failed at. A failed *preview* provably submitted
   nothing; a failed *confirm* is ambiguous (the request may have landed), so nothing
   here ever retries a confirm automatically.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .db import Database
from .models import Job, PendingAction


class SubmitError(RuntimeError):
    """A submission that did not complete, with the stage that failed."""

    def __init__(self, stage: str, message: str, draft_id: str | None = None) -> None:
        super().__init__(f"{stage}: {message}")
        self.stage = stage
        self.draft_id = draft_id


class ProposalClient(Protocol):
    """The two calls we need; `UpworkMcpClient` satisfies this."""

    def preview_proposal(
        self, *, job_id: str, cover_letter: str, charged_amount: float, **kwargs: Any
    ) -> dict[str, Any]: ...

    def confirm_proposal(self, draft_id: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Receipt:
    action_id: str
    job_id: str
    draft_id: str
    response: dict[str, Any]


class MessageClient(Protocol):
    """The send call a reply needs; `UpworkMcpClient` satisfies this."""

    def send_message(self, room_id: str, message: str, **kwargs: Any) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ReplyReceipt:
    action_id: str
    room_id: str
    message_id: str
    response: dict[str, Any]


def bid_amount(job: Job, rate_floor_hourly: float) -> float:
    """What we offer. Fixed: the midpoint of the posted range. Hourly: never under the floor.

    Bidding at the midpoint rather than the top keeps us inside the client's budget
    without the discount signalling that we misread the brief.
    """
    if job.budget_type == "hourly":
        return float(max(rate_floor_hourly, job.budget_min))
    return float(round(job.budget_mid))


def screening_answers(payload: dict[str, object]) -> list[dict[str, str]] | None:
    """The approved question/answer pairs in the shape `manage_proposals create` wants.

    Upwork requires `answers` at preview time when a job has screening questions. A
    missing or partial set is refused here, never patched up.
    """
    questions = payload.get("screening_questions")
    if not questions:
        return None
    answers = payload.get("screening_answers")
    if not isinstance(questions, list) or not isinstance(answers, list):
        raise SubmitError("gate", "screening questions have no approved answers")
    if len(questions) != len(answers) or not all(str(a).strip() for a in answers):
        raise SubmitError("gate", "screening questions have no approved answers")
    return [{"question": str(q), "answer": str(a)} for q, a in zip(questions, answers)]


def submit_action(*, client: ProposalClient, action: PendingAction, db: Database) -> Receipt:
    """Submit one approved proposal. Raises `SubmitError` at the stage that failed."""
    if action.kind != "proposal":
        raise SubmitError("gate", f"unsupported action kind {action.kind!r}")

    payload = dict(action.payload)
    if not action.render.strip():
        raise SubmitError("gate", "the stored draft is empty")

    draft_id = str(payload.get("draft_id") or "") or None

    if draft_id is None:
        amount = payload.get("charged_amount")
        if not amount:
            raise SubmitError(
                "gate", "no charged_amount was stored for this action; re-queue it"
            )
        answers = screening_answers(payload)
        try:
            preview = client.preview_proposal(
                job_id=action.job_id,
                cover_letter=action.render,
                charged_amount=float(amount),
                answers=answers,
            )
        except Exception as exc:  # surface the reason to the human
            raise SubmitError("preview", str(exc)) from exc

        preview_id = ""
        if isinstance(preview, dict):
            preview_id = str(preview.get("draft_id") or preview.get("preview_id") or "")
        if not preview_id:
            raise SubmitError("preview", f"no draft_id in the preview response: {preview!r}")

        draft_id = preview_id
        # Persist before confirming: a crash here must not orphan the draft.
        db.update_payload(
            action.id, {"draft_id": draft_id, "connects_cost": preview.get("connects_cost")}
        )

    try:
        response = client.confirm_proposal(draft_id)
    except Exception as exc:  # ambiguous: never retried automatically
        raise SubmitError("confirm", str(exc), draft_id=draft_id) from exc

    return Receipt(
        action_id=action.id,
        job_id=action.job_id,
        draft_id=draft_id,
        response=response if isinstance(response, dict) else {"raw": response},
    )


def send_reply_action(*, client: MessageClient, action: PendingAction) -> ReplyReceipt:
    """Send one approved reply. Direct write, so the approval gate is the only guard.

    A failure raises `SubmitError("send", ...)` and is never retried automatically.
    """
    if action.kind != "reply":
        raise SubmitError("gate", f"unsupported action kind {action.kind!r}")
    if not action.render.strip():
        raise SubmitError("gate", "the stored reply is empty")
    room_id = str(action.payload.get("room_id") or action.job_id or "").strip()
    if not room_id:
        raise SubmitError("gate", "no room_id was stored for this reply; re-queue it")

    try:
        response = client.send_message(room_id, action.render)
    except Exception as exc:  # surface the reason to the human
        raise SubmitError("send", str(exc)) from exc

    data = response if isinstance(response, dict) else {"raw": response}
    sent_id = str(data.get("message_id") or data.get("story_id") or data.get("id") or "")
    return ReplyReceipt(
        action_id=action.id,
        room_id=room_id,
        message_id=sent_id,
        response=data,
    )
