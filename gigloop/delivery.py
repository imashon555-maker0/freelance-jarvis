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

from dataclasses import dataclass
from typing import Any, Protocol

from .approval import ApprovalGate
from .db import Database
from .models import PendingAction
from .submit import SubmitError
from .work import WorkResult

UPLOAD_OK_STATES = frozenset({"ok", "ready", "done", "complete", "completed", "uploaded"})
INACTIVE_MILESTONE_STATES = frozenset(
    {"paid", "cancelled", "canceled", "closed", "rejected", "notfunded", "deleted"}
)
ACTIVE_MILESTONE_STATES = frozenset({"active", "funded", "inprogress"})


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


def poll_deliveries(
    *,
    client: DeliveryClient,
    db: Database,
    gate: ApprovalGate,
    chat_id: int,
) -> list[PendingAction]:
    """Check waiting uploads. When files arrive, retain them and queue the Submit card."""
    queued: list[PendingAction] = []
    if not hasattr(db, "actions_with_status"):
        return queued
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
            continue
        uids, names = uploaded_files(status)
        if not uids:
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
            render=delivery_note(names or with_files),
        )
        db.record(action.job_id, "delivery", "ready_to_submit", submit_action.id)
        queued.append(submit_action)
    return queued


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
    return DeliveryReceipt(
        action_id=action.id,
        draft_id=draft_id,
        response=response if isinstance(response, dict) else {"raw": response},
    )
