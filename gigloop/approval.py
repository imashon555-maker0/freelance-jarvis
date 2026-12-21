"""The approval gate.

Rules, in order of how much they matter:
1. The approval is bound to the exact text shown to the human (content hash).
2. It can succeed at most once (conditional UPDATE in db.consume_pending).
3. It expires (TTL), and an expired approval is refused.
4. Anything ambiguous is a no.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass

from .db import Database
from .models import PendingAction

APPROVED = "approved"
REJECTED = "rejected"
EXPIRED = "expired"


def content_hash(payload: dict[str, object], render: str) -> str:
    """Hash of the stored payload plus a text.

    It is the initial hash when an action is queued, and the Telegram surfaces replace
    it with `content_hash(action.payload, announce_text(action))` before the message
    goes out. A tap is checked against the text on the screen and the stored fields.
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256()
    digest.update(canonical.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(render.encode("utf-8"))
    return digest.hexdigest()


def text_hash(text: str) -> str:
    """Hash the exact message text a human was shown.

    The Telegram surface sends a message and then records this hash on the pending
    action. The tap hashes the message the human is looking at, so the approval is bound
    to that text and not to a copy of the stored hash.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Decision:
    ok: bool
    status: str
    reason: str
    action: PendingAction | None = None


class ApprovalGate:
    def __init__(self, db: Database, ttl_minutes: int = 60) -> None:
        self.db = db
        self.ttl_seconds = int(ttl_minutes * 60)

    def propose(
        self,
        *,
        kind: str,
        job_id: str,
        chat_id: int,
        payload: dict[str, object],
        render: str,
        now: float | None = None,
    ) -> PendingAction:
        moment = now if now is not None else time.time()
        action_id = secrets.token_hex(6)
        return self.db.create_pending(
            action_id=action_id,
            kind=kind,
            job_id=job_id,
            chat_id=chat_id,
            payload=payload,
            render=render,
            content_hash=content_hash(payload, render),
            created_at=moment,
            expires_at=moment + self.ttl_seconds,
        )

    def approve(
        self,
        action_id: str,
        shown_hash: str,
        *,
        user_id: int | None = None,
        owner_id: int | None = None,
        now: float | None = None,
    ) -> Decision:
        moment = now if now is not None else time.time()

        # 4. identity first: an unauthorised tap is not even a decision.
        if user_id is not None and owner_id is not None and user_id != owner_id:
            return Decision(False, "denied", "not the owner of this action")

        action = self.db.get_pending(action_id)
        if action is None:
            return Decision(False, "missing", "unknown action id")

        if action.status != "pending":
            return Decision(False, action.status, f"already {action.status}", action)

        if action.expires_at <= moment:
            self.db.decide_pending(action_id, EXPIRED, moment)
            return Decision(False, EXPIRED, "approval expired", action)

        # 1. the human must approve what they were actually shown.
        if action.content_hash != shown_hash:
            return Decision(False, "mismatch", "content changed since you were shown it", action)

        # 2. at most once, enforced in SQL.
        if not self.db.consume_pending(action_id, shown_hash, moment):
            return Decision(False, "raced", "already decided", action)

        return Decision(True, APPROVED, "approved", action)

    def reject(self, action_id: str, *, now: float | None = None) -> Decision:
        moment = now if now is not None else time.time()
        action = self.db.get_pending(action_id)
        if action is None:
            return Decision(False, "missing", "unknown action id")
        if not self.db.decide_pending(action_id, REJECTED, moment):
            return Decision(False, action.status, f"already {action.status}", action)
        return Decision(True, REJECTED, "rejected", action)

    def expire(self, *, now: float | None = None) -> int:
        return self.db.expire_stale(now if now is not None else time.time())
