"""Draft messages after delivery: a review request after payment, a nudge after silence.

Both are ordinary reply cards on Telegram: nothing is sent until you tap Send. The room
is looked up from the contract, and a purpose already pending or sent is never queued
twice.
"""

from __future__ import annotations

from typing import Any, Protocol

from .approval import ApprovalGate
from .db import Database
from .models import PendingAction

REVIEW_PURPOSE = "review"
FOLLOWUP_PURPOSE = "followup"
FOLLOWUP_AFTER_SECONDS = 3 * 24 * 60 * 60


class FollowupClient(Protocol):
    def find_contract_room(self, contract_id: str, **kwargs: Any) -> str: ...


def review_request_text() -> str:
    return (
        "Thanks for releasing the payment. If you are happy with the work, a short "
        "review on Upwork helps me a lot. If anything needs a small fix, tell me and "
        "I will take care of it."
    )


def followup_text() -> str:
    return (
        "Just checking in on the work I sent. If anything needs a change, tell me and "
        "I will fix it. When you have a moment, please release the milestone so the "
        "payment can go through."
    )


def _already_open(db: Database, contract_id: str, purpose: str) -> bool:
    for action in db.actions_for_job(contract_id, kinds=("reply",)):
        if action.payload.get("purpose") == purpose:
            return True
    return False


def propose_followup(
    *,
    client: Any,
    db: Database,
    gate: ApprovalGate,
    contract_id: str,
    milestone_label: str,
    chat_id: int,
    purpose: str,
    text: str,
    preview: str,
) -> tuple[PendingAction | None, str]:
    """Queue one reply card for a contract room, or explain why nothing was queued."""
    if _already_open(db, contract_id, purpose):
        return None, f"Already queued for {contract_id} ({purpose})."
    find_room = getattr(client, "find_contract_room", None)
    if find_room is None:
        return None, "This client cannot look up the contract room."
    try:
        room_id = str(find_room(contract_id) or "").strip()
    except Exception as exc:  # noqa: BLE001 - a missing room must not stop the tick
        db.record(contract_id, purpose, "room_failed", str(exc))
        return None, f"Could not look up the contract room ({exc})."
    if not room_id:
        db.record(contract_id, purpose, "no_room", contract_id)
        return None, f"No chat room found for {contract_id}; open the workroom on Upwork."
    action = gate.propose(
        kind="reply",
        job_id=contract_id,
        chat_id=chat_id,
        payload={
            "room_id": room_id,
            "room_title": f"Contract {contract_id}",
            "message_id": "",
            "sender": "",
            "client_message": preview,
            "purpose": purpose,
            "milestone_label": milestone_label,
            "body": text,
        },
        render=text,
    )
    db.record(contract_id, purpose, "queued", action.id)
    return action, "queued"
