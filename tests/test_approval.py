from __future__ import annotations

import pytest

from gigloop.approval import APPROVED, EXPIRED, ApprovalGate
from gigloop.db import Database


@pytest.fixture()
def gate() -> ApprovalGate:
    return ApprovalGate(Database(":memory:"), ttl_minutes=60)


def _propose(gate: ApprovalGate, body: str = "draft body"):
    return gate.propose(
        kind="proposal",
        job_id="job-1",
        chat_id=42,
        payload={"body": body},
        render=body,
    )


def test_approve_succeeds_once(gate: ApprovalGate) -> None:
    action = _propose(gate)
    assert gate.approve(action.id, action.content_hash).ok


def test_second_approve_is_refused(gate: ApprovalGate) -> None:
    action = _propose(gate)
    assert gate.approve(action.id, action.content_hash).ok
    second = gate.approve(action.id, action.content_hash)
    assert second.ok is False
    assert "already" in second.reason


def test_expired_approval_is_refused(gate: ApprovalGate) -> None:
    action = _propose(gate)
    decision = gate.approve(action.id, action.content_hash, now=action.expires_at + 1)
    assert decision.ok is False
    assert decision.status == EXPIRED


def test_changed_content_voids_the_approval(gate: ApprovalGate) -> None:
    action = _propose(gate, "original text")
    # The human was shown a different hash than what is stored now.
    decision = gate.approve(action.id, "f" * 64)
    assert decision.ok is False
    assert "changed" in decision.reason


def test_non_owner_cannot_approve(gate: ApprovalGate) -> None:
    action = _propose(gate)
    decision = gate.approve(
        action.id, action.content_hash, user_id=999, owner_id=action.chat_id
    )
    assert decision.ok is False
    assert decision.status == "denied"
    # and it is still pending for the real owner
    assert gate.approve(action.id, action.content_hash).ok


def test_reject_then_approve_fails(gate: ApprovalGate) -> None:
    action = _propose(gate)
    assert gate.reject(action.id).ok
    assert gate.approve(action.id, action.content_hash).ok is False


def test_unknown_action(gate: ApprovalGate) -> None:
    decision = gate.approve("nope", "0" * 64)
    assert decision.ok is False
    assert decision.status == "missing"


def test_expire_stale_marks_pending(gate: ApprovalGate) -> None:
    action = _propose(gate)
    assert gate.expire(now=action.expires_at + 1) == 1
    refresh = gate.db.get_pending(action.id)
    assert refresh is not None and refresh.status == "expired"


def test_status_after_approval(gate: ApprovalGate) -> None:
    action = _propose(gate)
    gate.approve(action.id, action.content_hash)
    stored = gate.db.get_pending(action.id)
    assert stored is not None and stored.status == APPROVED
    assert gate.db.pending_count() == 0
