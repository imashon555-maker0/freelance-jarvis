"""Delivery gate: start the Upwork upload, then submit the milestone after a second tap.

The official MCP cannot take local file bytes: `start_attachment_upload` returns a link
that the person opens in a browser. So delivery takes two approvals:

1. Tap **Deliver** -> `start_attachment_upload` (context=milestones) returns a link; the
   bot shows the link and the files to attach, and waits. Nothing is submitted yet.
2. When `get_upload_status` says the files are there, the bot retains them with
   `confirm_attachment_upload` and queues a second card: milestone, uploaded files, and
   the note to the client. Tap **Submit** -> `submit_milestones submit` (preview) ->
   `confirm_draft type=milestone_submit` -> what Upwork returned.

If Upwork asks for a step on its website (`action_required` / `finalize_url`), the bot
shows the link and does not claim the milestone is submitted.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Protocol

from .approval import ApprovalGate
from .db import Database
from .followups import (
    FOLLOWUP_AFTER_SECONDS,
    FOLLOWUP_PURPOSE,
    REVIEW_PURPOSE,
    followup_text,
    propose_followup,
    review_request_text,
)
from .llm import ModelClient
from .models import PendingAction
from .submit import SubmitError
from .work import WorkResult

UPLOAD_OK_STATES = frozenset({"ok", "ready", "done", "complete", "completed", "uploaded"})
INACTIVE_MILESTONE_STATES = frozenset(
    {"paid", "cancelled", "canceled", "closed", "rejected", "notfunded", "deleted"}
)
ACTIVE_MILESTONE_STATES = frozenset({"active", "funded", "inprogress"})
RELEASED_MILESTONE_STATES = frozenset({"paid", "released", "paymentreleased", "cleared"})
REMINDER_AFTER_SECONDS = 30 * 60
MAX_NOTE_CHARS = 1200


class DeliveryClient(Protocol):
    """The delivery calls we need; `UpworkMcpClient` satisfies this."""

    def list_milestones(self, contract_id: str, **kwargs: Any) -> list[dict[str, Any]]: ...

    def start_milestone_upload(self, *, reason: str = "") -> dict[str, Any]: ...

    def upload_status(self, task_id: str) -> dict[str, Any]: ...

    def confirm_upload(self, file_uids: list[str]) -> dict[str, Any]: ...

    def preview_milestone_submit(
        self,
        *,
        milestone_id: str,
        message: str,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]: ...

    def confirm_draft(self, draft_type: str, draft_id: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class DeliveryStartReceipt:
    action_id: str
    task_id: str
    fallback_url: str
    response: dict[str, Any]


@dataclass(frozen=True)
class DeliveryReceipt:
    action_id: str
    draft_id: str
    response: dict[str, Any]


@dataclass(frozen=True)
class Notice:
    """A plain Telegram message from the background loop: no buttons, no approval."""

    chat_id: int
    text: str


def _text(record: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
        if isinstance(value, dict):
            for inner in ("displayValue", "display_value", "value", "rawValue"):
                text = value.get(inner)
                if isinstance(text, str) and text.strip():
                    return " ".join(text.split())
    return ""


def _state_key(value: str) -> str:
    return "".join(ch for ch in value.lower() if ch.isalnum())


def parse_milestones(records: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Milestone id, short label and state from whichever keys the server uses."""
    milestones: list[dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        node = record.get("node") if isinstance(record.get("node"), dict) else record
        item = node.get("milestone") if isinstance(node.get("milestone"), dict) else node
        milestone_id = _text(item, ("id", "milestone_id", "milestoneId"))
        if not milestone_id:
            continue
        title = _text(item, ("title", "name", "description"))[:80]
        state = _text(item, ("state_label", "state", "status"))
        amount = _text(item, ("depositAmount", "fundedAmount", "amount"))
        label = title or f"Milestone {milestone_id}"
        if amount:
            label = f"{label} ({amount})"
        milestones.append({"id": milestone_id, "label": label, "state": state})
    return milestones


def choose_active(milestones: list[dict[str, str]]) -> dict[str, str] | None:
    """The one milestone safe to submit against: active/funded, or a lone unknown one."""
    for milestone in milestones:
        if _state_key(milestone.get("state", "")) in ACTIVE_MILESTONE_STATES:
            return milestone
    if len(milestones) == 1:
        state = _state_key(milestones[0].get("state", ""))
        if state not in INACTIVE_MILESTONE_STATES and state != "submitted":
            return milestones[0]
    return None


def delivery_note(file_names: list[str]) -> str:
    files = ", ".join(name for name in file_names if name) or "the attached files"
    return (
        "Hi, the work is ready. The attached files are: "
        f"{files}. Please take a look and tell me if you want any changes."
    )


def draft_delivery_note(
    model: ModelClient | None,
    file_names: list[str],
    check_report: str,
    *,
    db: Database | None = None,
    contract_id: str = "",
) -> str:
    """The note to the client: drafted by the local model, fixed text as the fallback.

    The human always reads the result on the Submit card before anything is sent.
    """
    fallback = delivery_note(file_names)
    if model is None:
        return fallback
    try:
        raw = model.note(tuple(file_names), check_report)
    except Exception as exc:  # noqa: BLE001 - a model failure must not block delivery
        if db is not None:
            db.record(contract_id, "delivery", "note_fallback", str(exc))
        return fallback
    text = " ".join(str(raw or "").split())
    if not text:
        if db is not None:
            db.record(contract_id, "delivery", "note_fallback", "empty note")
        return fallback
    return text[:MAX_NOTE_CHARS]


def propose_delivery(
    *,
    client: DeliveryClient,
    db: Database,
    gate: ApprovalGate,
    contract_id: str,
    result: WorkResult,
    chat_id: int,
) -> tuple[PendingAction | None, str]:
    """Queue the Deliver card for a passing build. Returns the action and a short note."""
    if not result.passed:
        return None, ""
    try:
        records = client.list_milestones(contract_id)
    except Exception as exc:  # noqa: BLE001 - the report still reaches the human
        db.record(contract_id, "delivery", "milestones_failed", str(exc))
        return None, f"No delivery card queued: could not read the milestones ({exc})."
    milestones = parse_milestones(records)
    active = choose_active(milestones)
    if active is None:
        states = ", ".join(m["state"] or "unknown" for m in milestones) or "none"
        db.record(contract_id, "delivery", "no_active_milestone", states)
        return None, (
            "No delivery card queued: no active milestone was found on this contract "
            f"(states: {states}). Submit the work on Upwork yourself."
        )
    # One open delivery per milestone: two cards could submit the same milestone twice.
    existing = [
        action
        for action in db.actions_for_job(contract_id)
        if action.status in {"pending", "approved"}
        and action.payload.get("milestone_id") == active["id"]
    ]
    for action in existing:
        submit_state = str(action.payload.get("submit_state") or "")
        if action.kind == "delivery_submit" and submit_state in {
            "submitted",
            "action_required",
        }:
            db.record(contract_id, "delivery", "already_submitted", action.id)
            return None, (
                "No delivery card queued: this milestone is already submitted "
                f"({submit_state}). Nothing new was queued."
            )
    if existing:
        db.record(contract_id, "delivery", "already_open", existing[0].id)
        return None, (
            "No delivery card queued: a delivery for this milestone is already open "
            f"({existing[0].id}). Use the existing card."
        )
    checks = result.gate.checks if result.gate is not None else ()
    action = gate.propose(
        kind="delivery",
        job_id=contract_id,
        chat_id=chat_id,
        payload={
            "contract_id": contract_id,
            "milestone_id": active["id"],
            "milestone_label": active["label"],
            "workspace": str(result.workspace),
            "files": list(result.files),
            "checks_passed": sum(1 for check in checks if check.passed),
            "checks_total": len(checks),
        },
        render=result.report(),
    )
    db.record(contract_id, "delivery", "queued", action.id)
    return action, "Delivery card queued."


def start_delivery(*, client: DeliveryClient, action: PendingAction) -> DeliveryStartReceipt:
    """Tap 1: open the milestone upload session. Returns the link the person opens."""
    if action.kind != "delivery":
        raise SubmitError("gate", f"unsupported action kind {action.kind!r}")
    payload = action.payload
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        raise SubmitError("gate", "no files were stored for this delivery")
    try:
        response = client.start_milestone_upload(reason="Deliverables for this milestone")
    except Exception as exc:  # surface the reason to the human
        raise SubmitError("upload", str(exc)) from exc
    data = response if isinstance(response, dict) else {"raw": response}
    task_id = _text(data, ("task_id", "taskId", "id"))
    fallback_url = _text(data, ("fallback_url", "fallbackUrl", "url"))
    if not task_id:
        raise SubmitError("upload", f"no task_id in the upload response: {data!r}")
    return DeliveryStartReceipt(action.id, task_id, fallback_url, data)


def uploaded_files(status: dict[str, Any]) -> tuple[list[str], list[str]]:
    """File uids and names once every listed upload is ready. Empty while still pending."""
    raw: list[Any] = []
    for key in ("files", "items", "uploads", "results", "data"):
        value = status.get(key)
        if isinstance(value, list):
            raw = value
            break
    uids: list[str] = []
    names: list[str] = []
    pending = False
    for item in raw:
        if not isinstance(item, dict):
            continue
        state = str(item.get("status") or item.get("state") or "ok").lower()
        if state not in UPLOAD_OK_STATES:
            pending = True
            continue
        uid = _text(item, ("file_uid", "fileUid", "file_id", "fileId", "uid", "id"))
        if not uid:
            pending = True
            continue
        uids.append(uid)
        names.append(_text(item, ("file_name", "fileName", "filename", "name")) or f"file-{len(uids)}")
    if pending or not uids:
        top = status.get("file_uids") or status.get("fileUids")
        top_state = str(status.get("status") or status.get("state") or "").lower()
        if isinstance(top, list) and top and top_state in UPLOAD_OK_STATES:
            uids = [str(item) for item in top if str(item).strip()]
            names = [f"file-{index}" for index in range(1, len(uids) + 1)]
            return uids, names
        return [], []
    return uids, names


def _upload_reminder(payload: dict[str, object]) -> str:
    link = str(payload.get("fallback_url") or "")
    files = ", ".join(str(item) for item in (payload.get("files") or []))
    lines = ["Reminder: the files are not on Upwork yet."]
    if link:
        lines.append(f"Open this link and attach them:\n{link}")
    else:
        lines.append("Open the contract workroom on Upwork and attach them.")
    if files:
        lines.append(f"Files: {files}")
    lines.append("Tap Cancel on the Deliver card to stop.")
    return "\n".join(lines)


def poll_deliveries(
    *,
    client: DeliveryClient,
    db: Database,
    gate: ApprovalGate,
    chat_id: int,
    model: ModelClient | None = None,
    now: float | None = None,
    reminder_after: float = REMINDER_AFTER_SECONDS,
) -> list[PendingAction | Notice]:
    """Check waiting uploads. Queue the Submit card when files arrive; remind once."""
    items: list[PendingAction | Notice] = []
    for action in db.actions_with_status("delivery", "approved"):
        payload = dict(action.payload)
        if payload.get("upload_state") != "waiting":
            continue
        task_id = str(payload.get("task_id") or "")
        if not task_id:
            continue
        try:
            status = client.upload_status(task_id)
        except Exception as exc:  # noqa: BLE001 - retry on the next tick
            db.record(action.job_id, "delivery", "upload_check_failed", str(exc))
            continue
        state = str(status.get("status") or status.get("state") or "").lower()
        if state in {"expired", "failed", "error"}:
            db.update_payload(action.id, {"upload_state": state})
            db.record(action.job_id, "delivery", f"upload_{state}", task_id)
            items.append(
                Notice(
                    chat_id=action.chat_id or chat_id,
                    text=(
                        f"Upload session {state}. Nothing was submitted. "
                        f"Run /work {action.job_id} again to start a new delivery."
                    ),
                )
            )
            continue
        uids, names = uploaded_files(status)
        if not uids:
            if not payload.get("reminder_sent"):
                started = float(payload.get("upload_started_at") or 0)
                moment = now if now is not None else time.time()
                if started and moment - started >= reminder_after:
                    db.update_payload(action.id, {"reminder_sent": True})
                    db.record(action.job_id, "delivery", "upload_reminder", task_id)
                    items.append(
                        Notice(
                            chat_id=action.chat_id or chat_id,
                            text=_upload_reminder(payload),
                        )
                    )
            continue
        try:
            client.confirm_upload(uids)
        except Exception as exc:  # noqa: BLE001 - retry on the next tick
            db.record(action.job_id, "delivery", "upload_confirm_failed", str(exc))
            continue
        db.update_payload(action.id, {"upload_state": "uploaded"})
        with_files = [
            name for name in (payload.get("files") or []) if isinstance(name, str)
        ] or names
        note = draft_delivery_note(
            model,
            names or with_files,
            action.render,
            db=db,
            contract_id=action.job_id,
        )
        submit_action = gate.propose(
            kind="delivery_submit",
            job_id=action.job_id,
            chat_id=chat_id,
            payload={
                "contract_id": action.job_id,
                "milestone_id": payload.get("milestone_id"),
                "milestone_label": payload.get("milestone_label"),
                "workspace": payload.get("workspace"),
                "files": payload.get("files") or [],
                "file_uids": uids,
                "file_names": names or with_files,
            },
            render=note,
        )
        db.record(action.job_id, "delivery", "ready_to_submit", submit_action.id)
        items.append(submit_action)
    return items


def poll_status(
    *,
    client: DeliveryClient,
    db: Database,
    chat_id: int,
    gate: ApprovalGate | None = None,
    now: float | None = None,
) -> list[PendingAction | Notice]:
    """Check submitted milestones. Send one message when the client releases payment.

    With `gate`, also queue one reply card after payment (a review request) and one
    follow-up card when a submitted milestone stays unpaid for 3 days. Both need a tap.
    """
    moment = now if now is not None else time.time()
    notices: list[PendingAction | Notice] = []
    for action in db.actions_with_status("delivery_submit", "approved"):
        payload = dict(action.payload)
        if payload.get("submit_state") not in {"submitted", "action_required"}:
            continue
        if payload.get("paid_notified"):
            continue
        contract_id = str(payload.get("contract_id") or action.job_id)
        milestone_id = str(payload.get("milestone_id") or "")
        if not contract_id or not milestone_id:
            continue
        try:
            milestones = parse_milestones(client.list_milestones(contract_id))
        except Exception as exc:  # noqa: BLE001 - retry on the next tick
            db.record(contract_id, "delivery", "status_check_failed", str(exc))
            continue
        found = next((m for m in milestones if m["id"] == milestone_id), None)
        if found is None:
            continue
        state = found.get("state") or ""
        if payload.get("last_state") != state:
            db.update_payload(action.id, {"last_state": state})
        label = str(payload.get("milestone_label") or milestone_id)
        if _state_key(state) in RELEASED_MILESTONE_STATES:
            db.update_payload(action.id, {"paid_notified": True})
            db.record(contract_id, "delivery", "payment_released", f"{milestone_id} {state}")
            notices.append(
                Notice(
                    chat_id=action.chat_id or chat_id,
                    text=(
                        f"Payment released: {label} on contract {contract_id}. "
                        f"Upwork state: {state}. Check your Upwork reports."
                    ),
                )
            )
            if gate is not None and not payload.get("review_asked"):
                db.update_payload(action.id, {"review_asked": True})
                review, _note = propose_followup(
                    client=client,
                    db=db,
                    gate=gate,
                    contract_id=contract_id,
                    milestone_label=label,
                    chat_id=action.chat_id or chat_id,
                    purpose=REVIEW_PURPOSE,
                    text=review_request_text(),
                    preview="(payment released — optional review request)",
                )
                if review is not None:
                    notices.append(review)
            continue
        if gate is not None and not payload.get("followup_asked"):
            submitted_at = float(payload.get("submitted_at") or 0)
            if not submitted_at:
                # Old submissions start the clock now rather than firing at once.
                db.update_payload(action.id, {"submitted_at": moment})
            elif moment - submitted_at >= FOLLOWUP_AFTER_SECONDS:
                db.update_payload(action.id, {"followup_asked": True})
                nudge, _note = propose_followup(
                    client=client,
                    db=db,
                    gate=gate,
                    contract_id=contract_id,
                    milestone_label=label,
                    chat_id=action.chat_id or chat_id,
                    purpose=FOLLOWUP_PURPOSE,
                    text=followup_text(),
                    preview="(3 days since delivery — follow-up reminder)",
                )
                if nudge is not None:
                    notices.append(nudge)
    return notices


def status_summary(db: Database) -> str:
    """One short block for /status: each submitted milestone and its last Upwork state."""
    tracked = [
        action
        for action in db.actions_with_status("delivery_submit", "approved")
        if action.payload.get("submit_state")
    ]
    if not tracked:
        return "Deliveries: none tracked."
    lines = ["Deliveries:"]
    for action in tracked:
        payload = action.payload
        label = str(payload.get("milestone_label") or payload.get("milestone_id") or "milestone")
        state = str(payload.get("last_state") or "not checked yet")
        lines.append(f"- {action.job_id} · {label}: {payload.get('submit_state')} · Upwork: {state}")
    return "\n".join(lines)


def submit_delivery(
    *, client: DeliveryClient, action: PendingAction, db: Database
) -> DeliveryReceipt:
    """Tap 2: preview then confirm the milestone submission. Never retried automatically."""
    if action.kind != "delivery_submit":
        raise SubmitError("gate", f"unsupported action kind {action.kind!r}")
    payload = dict(action.payload)
    if not action.render.strip():
        raise SubmitError("gate", "the stored note to the client is empty")
    milestone_id = str(payload.get("milestone_id") or "").strip()
    if not milestone_id:
        raise SubmitError("gate", "no milestone_id was stored for this delivery")
    attachments = [
        str(uid) for uid in (payload.get("file_uids") or []) if str(uid).strip()
    ]

    draft_id = str(payload.get("draft_id") or "") or None
    if draft_id is None:
        try:
            preview = client.preview_milestone_submit(
                milestone_id=milestone_id,
                message=action.render,
                attachments=attachments or None,
            )
        except Exception as exc:  # surface the reason to the human
            raise SubmitError("preview", str(exc)) from exc
        if not isinstance(preview, dict) or preview.get("error") or preview.get("error_code"):
            raise SubmitError("preview", f"unexpected preview response: {preview!r}")
        draft_id = str(preview.get("draft_id") or preview.get("preview_id") or "")
        if not draft_id:
            raise SubmitError("preview", f"no draft_id in the preview response: {preview!r}")
        preview_type = str(preview.get("type") or "milestone_submit")
        # Persist before confirming, so a crash does not create a second preview.
        db.update_payload(action.id, {"draft_id": draft_id, "preview_type": preview_type})
    else:
        preview_type = str(payload.get("preview_type") or "milestone_submit")

    try:
        response = client.confirm_draft(preview_type, draft_id)
    except Exception as exc:  # ambiguous: never retried automatically
        raise SubmitError("confirm", str(exc), draft_id=draft_id) from exc
    db.update_payload(action.id, {"submitted_at": time.time()})
    return DeliveryReceipt(
        action_id=action.id,
        draft_id=draft_id,
        response=response if isinstance(response, dict) else {"raw": response},
    )
