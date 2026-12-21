"""SQLite state: seen jobs, pending approvals, outcomes.

The at-most-once guarantee lives here: approval is a conditional UPDATE, so only the
first matching transition from 'pending' can ever succeed.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .models import PendingAction

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_jobs (
    job_id     TEXT PRIMARY KEY,
    first_seen REAL NOT NULL,
    source     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_actions (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    job_id       TEXT NOT NULL,
    chat_id      INTEGER NOT NULL,
    payload      TEXT NOT NULL,
    render       TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_at   REAL NOT NULL,
    expires_at   REAL NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    decided_at   REAL
);

CREATE INDEX IF NOT EXISTS idx_pending_status
    ON pending_actions(status, expires_at);

CREATE TABLE IF NOT EXISTS outcomes (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    kind   TEXT NOT NULL,
    result TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS seen_messages (
    message_id TEXT PRIMARY KEY,
    room_id    TEXT NOT NULL,
    first_seen REAL NOT NULL
);
"""


def _action_from_row(row: sqlite3.Row) -> PendingAction:
    return PendingAction(
        id=row["id"],
        kind=row["kind"],
        job_id=row["job_id"],
        chat_id=row["chat_id"],
        render=row["render"],
        content_hash=row["content_hash"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        payload=_load_payload(row["payload"]),
        status=row["status"],
    )


def _load_payload(raw: str | None) -> dict[str, object]:
    """Stored payloads are JSON text; a corrupt one must not break the gate."""
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


class Database:
    """Thin, explicit wrapper. One connection; all writes are immediate transactions."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # --- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # --- seen jobs ---------------------------------------------------------
    def is_seen(self, job_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM seen_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return row is not None

    def mark_seen(self, job_id: str, source: str, now: float | None = None) -> bool:
        """True if this call is what first marked it (i.e. the job is new)."""
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO seen_jobs (job_id, first_seen, source) VALUES (?, ?, ?)",
            (job_id, now if now is not None else time.time(), source),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def unmark_seen(self, job_id: str) -> None:
        """Let the next sweep retry a job whose drafting failed (e.g. model was down)."""
        self.conn.execute("DELETE FROM seen_jobs WHERE job_id = ?", (job_id,))
        self.conn.commit()

    # --- pending actions ---------------------------------------------------
    def create_pending(
        self,
        *,
        action_id: str,
        kind: str,
        job_id: str,
        chat_id: int,
        payload: dict[str, object],
        render: str,
        content_hash: str,
        created_at: float,
        expires_at: float,
    ) -> PendingAction:
        self.conn.execute(
            """
            INSERT INTO pending_actions
                (id, kind, job_id, chat_id, payload, render, content_hash,
                 created_at, expires_at, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                action_id,
                kind,
                job_id,
                chat_id,
                json.dumps(payload, sort_keys=True),
                render,
                content_hash,
                created_at,
                expires_at,
            ),
        )
        self.conn.commit()
        return PendingAction(
            id=action_id,
            kind=kind,
            job_id=job_id,
            chat_id=chat_id,
            render=render,
            content_hash=content_hash,
            created_at=created_at,
            expires_at=expires_at,
            payload=dict(payload),
        )

    def get_pending(self, action_id: str) -> PendingAction | None:
        row = self.conn.execute(
            "SELECT * FROM pending_actions WHERE id = ?", (action_id,)
        ).fetchone()
        if row is None:
            return None
        return _action_from_row(row)

    def actions_with_status(self, kind: str, status: str) -> list[PendingAction]:
        """All actions of one kind in one state, oldest first (delivery upload polling)."""
        rows = self.conn.execute(
            "SELECT * FROM pending_actions WHERE kind = ? AND status = ? "
            "ORDER BY created_at",
            (kind, status),
        ).fetchall()
        return [_action_from_row(row) for row in rows]

    def actions_for_job(
        self, job_id: str, kinds: tuple[str, ...] = ("delivery", "delivery_submit")
    ) -> list[PendingAction]:
        """Every action for one job in any state, oldest first (duplicate guard)."""
        placeholders = ",".join("?" for _ in kinds)
        rows = self.conn.execute(
            f"SELECT * FROM pending_actions WHERE job_id = ? AND kind IN ({placeholders}) "
            "ORDER BY created_at",
            (job_id, *kinds),
        ).fetchall()
        return [_action_from_row(row) for row in rows]

    def update_payload(self, action_id: str, patch: dict[str, object]) -> bool:
        """Merge into the stored payload (the post-approval draft_id lives here).

        The content hash is deliberately left alone: it records what the human was
        shown, not what we learned afterwards.
        """
        row = self.conn.execute(
            "SELECT payload FROM pending_actions WHERE id = ?", (action_id,)
        ).fetchone()
        if row is None:
            return False
        data = _load_payload(row["payload"])
        data.update(patch)
        cursor = self.conn.execute(
            "UPDATE pending_actions SET payload = ? WHERE id = ?",
            (json.dumps(data, sort_keys=True), action_id),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def set_shown_hash(self, action_id: str, shown_hash: str) -> bool:
        """Record the hash of the message that was actually sent to the human.

        Called before the message goes out, so the hash already matches the text on the
        screen when the first tap can arrive. It replaces the hash stored at queue time.
        """
        cursor = self.conn.execute(
            "UPDATE pending_actions SET content_hash = ? WHERE id = ? AND status = 'pending'",
            (shown_hash, action_id),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def consume_pending(self, action_id: str, content_hash: str, now: float) -> bool:
        """Mark approved exactly once. False for expired, decided, or changed content."""
        cursor = self.conn.execute(
            """
            UPDATE pending_actions
               SET status = 'approved', decided_at = ?
             WHERE id = ?
               AND status = 'pending'
               AND content_hash = ?
               AND expires_at > ?
            """,
            (now, action_id, content_hash, now),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def decide_pending(self, action_id: str, status: str, now: float) -> bool:
        """Reject/withdraw. Only valid from 'pending'."""
        cursor = self.conn.execute(
            """
            UPDATE pending_actions
               SET status = ?, decided_at = ?
             WHERE id = ? AND status = 'pending'
            """,
            (status, now, action_id),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def expire_stale(self, now: float | None = None) -> int:
        moment = now if now is not None else time.time()
        cursor = self.conn.execute(
            """
            UPDATE pending_actions
               SET status = 'expired', decided_at = ?
             WHERE status = 'pending' AND expires_at <= ?
            """,
            (moment, moment),
        )
        self.conn.commit()
        return cursor.rowcount

    def pending_count(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM pending_actions WHERE status = 'pending'"
        ).fetchone()
        return int(row["n"])

    # --- seen client messages ----------------------------------------------
    def message_seen(self, message_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM seen_messages WHERE message_id = ?", (message_id,)
        ).fetchone()
        return row is not None

    def mark_message_seen(self, message_id: str, room_id: str, now: float | None = None) -> bool:
        """True if this call is what first marked it (i.e. the message is new)."""
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO seen_messages (message_id, room_id, first_seen) "
            "VALUES (?, ?, ?)",
            (message_id, room_id, now if now is not None else time.time()),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    # --- outcomes ----------------------------------------------------------
    def record(self, job_id: str, kind: str, result: str, detail: str = "") -> None:
        self.conn.execute(
            "INSERT INTO outcomes (job_id, kind, result, detail, at) VALUES (?, ?, ?, ?, ?)",
            (job_id, kind, result, detail, time.time()),
        )
        self.conn.commit()
