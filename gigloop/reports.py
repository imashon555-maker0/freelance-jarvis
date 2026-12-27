"""Plain-text reports for Telegram: /last, /why, /stats, /profile and the daily summary.

Everything here reads the local SQLite log and returns simple English text. No network
calls, no model calls, nothing sends.
"""

from __future__ import annotations

import json
import time

from .db import Database
from .models import Profile

STATUS_TEXT = {
    "rejected": "rejected",
    "below_threshold": "below threshold",
    "detail_failed": "details unreadable",
    "drafted": "drafted",
    "blocked_by_lint": "blocked by lint",
    "blocked_by_questions": "questions unanswered",
    "queued": "queued for approval",
}


def _age(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes}m ago"
    if minutes < 48 * 60:
        return f"{minutes // 60}h ago"
    return f"{minutes // (24 * 60)}d ago"


def last_jobs_text(db: Database, limit: int = 10) -> str:
    rows = db.recent_jobs_log(limit)
    if not rows:
        return "No jobs read yet. Send /sweep to read the newest jobs."
    lines = [f"Last {len(rows)} job(s) the bot read:"]
    for row in rows:
        status = STATUS_TEXT.get(str(row["status"]), str(row["status"]))
        mark = " invited ·" if str(row["status"]).startswith("invited") else ""
        lines.append("")
        lines.append(f"{row['job_id'][:16]} · score {float(row['score']):.2f} · {status}{mark}")
        lines.append(f"  {row['title'][:80]}")
        if row["budget"]:
            lines.append(f"  Budget: {row['budget']} · client hires: {row['hires']}")
        if row["note"]:
            lines.append(f"  Note: {str(row['note'])[:160]}")
    lines.append("")
    lines.append("Send /why <job id> for the score parts.")
    return "\n".join(lines)[:3900]


def why_text(db: Database, reference: str) -> str:
    row = db.find_job_log(reference)
    if row is None:
        return f"No job found with id starting {reference!r}. Send /last to see job ids."
    try:
        parts = json.loads(row["breakdown"] or "{}")
    except json.JSONDecodeError:
        parts = {}
    status = STATUS_TEXT.get(str(row["status"]), str(row["status"]))
    lines = [
        f"{row['title']}",
        row["url"] or f"job id {row['job_id']}",
        "",
        f"Score: {float(row['score']):.2f} · {status}",
        "  fit (30%): "
        f"{float(parts.get('fit', 0)):.2f} · client (20%): {float(parts.get('client', 0)):.2f}",
        "  clarity (20%): "
        f"{float(parts.get('clarity', 0)):.2f} · freshness (15%): "
        f"{float(parts.get('freshness', 0)):.2f} · value (15%): "
        f"{float(parts.get('value', 0)):.2f}",
        f"Budget: {row['budget'] or 'none'} · client hires: {row['hires']} · "
        f"posted {_age(int(row['minutes']))}",
    ]
    if row["note"]:
        lines.append(f"Note: {row['note']}")
    return "\n".join(lines)[:3900]


def _counts(db: Database, start: float, end: float | None = None) -> dict[tuple[str, str], int]:
    return {
        (str(row["kind"]), str(row["result"])): int(row["n"])
        for row in db.outcomes_between(start, end)
    }


def stats_text(db: Database, *, days: int = 7, now: float | None = None) -> str:
    moment = now if now is not None else time.time()
    start = moment - days * 86400
    counts = _counts(db, start)
    sent = counts.get(("send", "submitted"), 0)
    rejected = counts.get(("send", "rejected"), 0)
    client_messages = counts.get(("reply", "queued"), 0)
    replies_sent = counts.get(("reply", "sent"), 0)
    payments = counts.get(("delivery", "payment_released"), 0)
    read = db.jobs_logged_between(start)

    lines = [
        f"Last {days} day(s)",
        f"Jobs read: {read}",
        f"Proposals queued: {counts.get(('draft', 'queued'), 0)}",
        f"Proposals sent: {sent}",
        f"Proposals rejected: {rejected}",
        f"Client messages: {client_messages}",
        f"Replies sent: {replies_sent}",
        f"Payments released: {payments}",
        "",
        f"Advice: {_advice(sent, client_messages)}",
    ]
    return "\n".join(lines)


def _advice(sent: int, client_messages: int) -> str:
    if sent == 0:
        return "No proposals sent yet. Run /sweep and approve a card you like."
    if sent < 20:
        return "Keep collecting results. Advice becomes useful after 20 sent proposals."
    rate = client_messages / sent
    if rate >= 0.08:
        return "Replies are strong. Keep your current settings."
    if rate < 0.03:
        return (
            "Few replies so far. Try lowering SCORE_THRESHOLD by 0.2 in .env, and check "
            "/why on jobs that were skipped."
        )
    return "Replies are normal. Check /why on the jobs you send and keep going."


def daily_summary_text(db: Database, *, now: float | None = None) -> str:
    moment = now if now is not None else time.time()
    start = moment - 24 * 3600
    counts = _counts(db, start)
    read = db.jobs_logged_between(start)
    queued = counts.get(("draft", "queued"), 0)
    sent = counts.get(("send", "submitted"), 0)
    messages = counts.get(("reply", "queued"), 0)
    payments = counts.get(("delivery", "payment_released"), 0)
    return (
        "Daily summary (last 24 hours)\n"
        f"Jobs read: {read} · proposals queued: {queued} · sent: {sent}\n"
        f"Client messages: {messages} · payments released: {payments}\n"
        "Send /stats for the week."
    )


def profile_text(profile: Profile) -> str:
    lines = [
        "Your profile",
        f"Name: {profile.name}",
        f"Headline: {profile.headline}",
        "Skills: " + ", ".join(profile.skills),
    ]
    for line, wedge in profile.wedges.items():
        lines.append(f"Wedge ({line}): {wedge}")
    if profile.samples:
        lines.append("Samples:")
        for sample in profile.samples:
            lines.append(f"- {sample.label}: {sample.url}")
    else:
        lines.append(
            "Samples: none. Proposals go out without a proof link. Add a real link in "
            "gigloop/fixtures.py to raise client trust."
        )
    lines.append(
        "Skill changes: edit DEFAULT_PROFILE.skills in gigloop/fixtures.py. "
        "The fit score matches these words against the job text."
    )
    return "\n".join(lines)
