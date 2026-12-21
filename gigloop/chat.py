"""Client chat: read new client messages, draft a reply, queue it for one tap.

Nothing here sends. It reads unread rooms through the Upwork MCP wrapper, skips messages
already seen and our own messages, drafts a short reply from the profile with the local
model, and queues one pending action per client message. The Telegram surface shows the
client message and the draft; only a tap on Send calls `send_message`.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Protocol

from .approval import ApprovalGate
from .config import Settings
from .db import Database
from .llm import ModelClient
from .models import PendingAction, Profile

OWN_SENDER_TYPES = frozenset(
    {"me", "self", "freelancer", "talent", "owner", "outbound", "outgoing"}
)
OWN_FLAGS = ("is_mine", "from_me", "isMine", "mine", "sent_by_me", "is_self")


class MessageClient(Protocol):
    """The two read calls we need; `UpworkMcpClient` satisfies this."""

    def list_rooms(
        self, *, limit: int = 20, unread_only: bool = True
    ) -> list[dict[str, Any]]: ...

    def room_messages(
        self, room_id: str, *, limit: int = 20
    ) -> list[dict[str, Any]]: ...


@dataclass
class ChatResult:
    rooms: int = 0
    messages: int = 0
    client_messages: int = 0
    already_seen: int = 0
    blocked_by_draft: int = 0
    queued: list[PendingAction] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"rooms {self.rooms} · messages {self.messages} · client {self.client_messages} · "
            f"seen {self.already_seen} · no draft {self.blocked_by_draft} · "
            f"queued {len(self.queued)}"
        )


def _room_id(room: dict[str, Any]) -> str:
    for key in ("id", "room_id", "roomId", "ciphertext"):
        value = room.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    return ""


def _room_title(room: dict[str, Any]) -> str:
    for key in (
        "title",
        "name",
        "room_name",
        "subject",
        "job_title",
        "participant_name",
        "client_name",
    ):
        value = room.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


def _room_unread(room: dict[str, Any]) -> bool:
    """Unread if a flag says so. No flag at all counts as unread: we asked unread_only."""
    for key in ("unread", "has_unread", "hasUnread", "is_unread", "isUnread"):
        if key in room and room[key] is not None:
            return bool(room[key])
    for key in ("unread_count", "unreadCount", "unread_messages"):
        if key in room and room[key] is not None:
            try:
                return int(room[key]) > 0
            except (TypeError, ValueError):
                return bool(room[key])
    return True


def _message_text(record: dict[str, Any]) -> str:
    for key in (
        "message",
        "text",
        "content",
        "body",
        "message_text",
        "messageText",
        "story",
    ):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _message_sender(record: dict[str, Any]) -> str:
    for key in (
        "sender_name",
        "senderName",
        "author_name",
        "authorName",
        "from_name",
        "fromName",
        "sender",
        "author",
        "from",
    ):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            for inner in ("name", "display_name", "displayName", "full_name"):
                name = value.get(inner)
                if isinstance(name, str) and name.strip():
                    return name.strip()
    return ""


def _is_own_message(record: dict[str, Any]) -> bool:
    """True only with evidence that we sent it; an unknown shape counts as a client message."""
    for key in OWN_FLAGS:
        if key in record and record[key] is not None and bool(record[key]):
            return True
    for key in ("sender_type", "sender_role", "author_type", "author_role", "direction"):
        value = record.get(key)
        if isinstance(value, str) and value.strip().lower() in OWN_SENDER_TYPES:
            return True
    return _message_sender(record).lower() in {"me", "self"}


def _message_id(record: dict[str, Any], room_id: str) -> str:
    """Stable id, scoped to the room. Falls back to a fingerprint when the server has none."""
    for key in ("id", "message_id", "messageId", "story_id", "storyId", "uuid"):
        value = record.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return f"{room_id}:{str(value).strip()}"
    stamp = ""
    for key in (
        "created_at",
        "createdAt",
        "sent_at",
        "sentAt",
        "timestamp",
        "time",
        "createdDateTime",
    ):
        value = record.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            stamp = str(value)
            break
    raw = "\x00".join((room_id, stamp, _message_sender(record), _message_text(record)))
    return f"{room_id}:fp-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]}"


def run_chat(
    *,
    client: MessageClient,
    db: Database,
    gate: ApprovalGate,
    model: ModelClient,
    profile: Profile,
    settings: Settings,
    chat_id: int,
    room_limit: int = 20,
    message_limit: int = 20,
) -> ChatResult:
    """Read unread rooms and queue one approvable reply per new client message.

    Never sends. A message already seen is skipped, and so is our own message. A message
    the model cannot draft a reply for is recorded and skipped, not guessed at.
    """
    result = ChatResult()
    rooms = client.list_rooms(limit=room_limit, unread_only=True)
    result.rooms = len(rooms)

    for room in rooms:
        if not isinstance(room, dict):
            continue
        room_id = _room_id(room)
        if not room_id or not _room_unread(room):
            continue
        title = _room_title(room)
        records = client.room_messages(room_id, limit=message_limit)
        result.messages += len(records)

        # The server returns newest first. Reverse so history reads in time order.
        parsed = [
            {
                "id": _message_id(record, room_id),
                "own": _is_own_message(record),
                "sender": _message_sender(record),
                "text": _message_text(record),
            }
            for record in reversed(records)
            if isinstance(record, dict)
        ]

        # Only the newest client message in a room needs a reply. Earlier messages and
        # our own messages are history: mark them seen so a first poll never floods you
        # with old threads.
        client_positions = [
            index for index, item in enumerate(parsed) if item["text"] and not item["own"]
        ]
        if not client_positions:
            for item in parsed:
                if item["text"] and item["own"]:
                    db.mark_message_seen(item["id"], room_id)
            continue
        latest = client_positions[-1]
        for index, item in enumerate(parsed):
            if not item["text"]:
                continue
            if item["own"] or index < latest:
                db.mark_message_seen(item["id"], room_id)

        item = parsed[latest]
        text = item["text"]
        if db.message_seen(item["id"]):
            result.already_seen += 1
            continue

        result.client_messages += 1
        history = tuple(
            f"{'Me' if earlier['own'] else 'Client'}: {earlier['text']}"
            for earlier in parsed[max(0, latest - 6):latest]
            if earlier["text"]
        )
        draft = str(model.reply(title, text, history, profile)).strip()
        if not draft:
            # Leave it unseen: the next poll tries again, and nothing empty is sent.
            result.blocked_by_draft += 1
            db.record(room_id, "reply", "no_draft", text[:200])
            continue
        db.mark_message_seen(item["id"], room_id)

        action = gate.propose(
            kind="reply",
            job_id=room_id,
            chat_id=chat_id,
            payload={
                "room_id": room_id,
                "room_title": title,
                "message_id": item["id"],
                "sender": item["sender"],
                "client_message": text,
                "body": draft,
            },
            render=draft,
        )
        db.record(room_id, "reply", "queued", action.id)
        result.queued.append(action)

    return result
