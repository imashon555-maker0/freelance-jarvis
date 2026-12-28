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

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_log (
    job_id    TEXT PRIMARY KEY,
    at        REAL NOT NULL,
    title     TEXT NOT NULL DEFAULT '',
    url       TEXT NOT NULL DEFAULT '',
    line      TEXT NOT NULL DEFAULT '',
    budget    TEXT NOT NULL DEFAULT '',
    hires     INTEGER NOT NULL DEFAULT 0,
    minutes   INTEGER NOT NULL DEFAULT 0,
    score     REAL NOT NULL DEFAULT 0,
    status    TEXT NOT NULL DEFAULT '',
    note      TEXT NOT NULL DEFAULT '',
    breakdown TEXT NOT NULL DEFAULT '{}'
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
        self.conn = sqlite3.connect(str(self.path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        # The WorkJarvis window polls this file while a sweep writes, so every
        # connection waits for the lock instead of failing at once.
        self.conn.execute("PRAGMA busy_timeout=30000")
        try:
            current = self.conn.execute("PRAGMA journal_mode").fetchone()
            if current is None or str(current[0]).lower() != "wal":
                self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            # Another connection holds the file for a moment; WAL stays as it was set.
            pass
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

    def clear_seen_jobs(self) -> int:
        """Forget every seen job so the next sweep scores them again under new floors."""
        cursor = self.conn.execute("DELETE FROM seen_jobs")
        self.conn.commit()
        return cursor.rowcount

    # --- small key/value state (pause flag, daily summary day) --------------
    def get_state(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    # --- job log: the last jobs the bot read, for /last and /why -----------
    def log_job(self, job, score, status: str, note: str = "") -> None:
        budget = f"{job.budget_type} {job.budget_min:g}"
        if job.budget_max is not None and job.budget_max != job.budget_min:
            budget += f"-{job.budget_max:g}"
        breakdown = json.dumps(
            {
                "fit": score.fit,
                "client": score.client,
                "clarity": score.clarity,
                "freshness": score.freshness,
                "value": score.value,
            },
            sort_keys=True,
        )
        self.conn.execute(
            """
            INSERT INTO job_log
                (job_id, at, title, url, line, budget, hires, minutes, score, status,
                 note, breakdown)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                at=excluded.at, title=excluded.title, url=excluded.url, line=excluded.line,
                budget=excluded.budget, hires=excluded.hires, minutes=excluded.minutes,
                score=excluded.score, status=excluded.status, note=excluded.note,
                breakdown=excluded.breakdown
            """,
            (
                job.id,
                time.time(),
                job.title,
                job.url,
                job.line,
                budget,
                int(job.client_prior_hires),
                int(job.posted_minutes_ago),
                float(score.total),
                status,
                note,
                breakdown,
            ),
        )
        self.conn.commit()

    def recent_jobs_log(self, limit: int = 10) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM job_log ORDER BY at DESC LIMIT ?", (limit,)
        ).fetchall()

    def find_job_log(self, reference: str) -> sqlite3.Row | None:
        """Find one logged job by full id or the start of its id."""
        ref = reference.strip()
        if not ref:
            return None
        exact = self.conn.execute(
            "SELECT * FROM job_log WHERE job_id = ?", (ref,)
        ).fetchone()
        if exact is not None:
            return exact
        escaped = ref.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return self.conn.execute(
            "SELECT * FROM job_log WHERE job_id LIKE ? ESCAPE '\\' ORDER BY at DESC LIMIT 1",
            (escaped + "%",),
        ).fetchone()

    def outcomes_between(self, start: float, end: float | None = None) -> list[sqlite3.Row]:
        if end is None:
            return self.conn.execute(
                "SELECT kind, result, COUNT(*) AS n FROM outcomes WHERE at >= ? "
                "GROUP BY kind, result",
                (start,),
            ).fetchall()
        return self.conn.execute(
            "SELECT kind, result, COUNT(*) AS n FROM outcomes WHERE at >= ? AND at < ? "
            "GROUP BY kind, result",
            (start, end),
        ).fetchall()

    def jobs_logged_between(self, start: float, end: float | None = None) -> int:
        if end is None:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM job_log WHERE at >= ?", (start,)
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM job_log WHERE at >= ? AND at < ?", (start, end)
            ).fetchone()
        return int(row["n"])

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

    def pending_actions(self, limit: int = 20) -> list[PendingAction]:
        """Every waiting action, newest first (the WorkJarvis approval queue)."""
        rows = self.conn.execute(
            "SELECT * FROM pending_actions WHERE status = 'pending' "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [_action_from_row(row) for row in rows]

    def delivery_actions(self, limit: int = 40) -> list[PendingAction]:
        """Delivery cards in every state, newest first (the WorkJarvis works list)."""
        rows = self.conn.execute(
            "SELECT * FROM pending_actions WHERE kind IN ('delivery', 'delivery_submit') "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [_action_from_row(row) for row in rows]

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

    def recent_outcomes(self, limit: int = 30) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM outcomes ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

    def offer_count(self) -> int:
        """How many proposals were queued for approval (one per APPROVED/send-ready job)."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM outcomes WHERE kind = 'draft' AND result = 'queued'"
        ).fetchone()
        return int(row["n"])
