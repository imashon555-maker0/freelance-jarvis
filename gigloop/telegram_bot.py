"""Telegram surface.

Imported lazily by the CLI so the offline paths (demo, tests, evals) never require
python-telegram-bot. Every handler checks the allowlist first: an empty allowlist
authorises nobody.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .approval import ApprovalGate, text_hash
from .chat import MessageClient, run_chat
from .config import Settings
from .contract import CONTRACT_ID
from .db import Database
from .jobsources import JobSource
from .llm import ModelClient
from .models import PendingAction, Profile
from .orchestrator import run_sweep
from .submit import Receipt, ReplyReceipt, SubmitError


def handle_approval(
    *,
    action: PendingAction,
    gate: ApprovalGate,
    db: Database,
    sender,  # Callable[[PendingAction], Receipt] | None
    user_id: int,
    owner_id: int | None = None,
    shown_text: str | None = None,
    reply_sender=None,  # Callable[[PendingAction], ReplyReceipt] | None
) -> str:
    """The whole outcome of one tap: approve, submit, and say exactly what happened.

    Kept free of Telegram types so the dangerous path is testable without a bot token.
    The gate consumes the action before anything is sent, so a failure here is never
    retried for the human: an ambiguous confirm must not be sent twice.

    `shown_text` is the message the human is looking at. The approval is checked against
    a hash of that text, not against the hash stored when the action was queued. The
    stored action must also still render that same message, so a payload change made
    after the message was sent (a new bid, for example) voids the approval.
    """
    if shown_text is None:
        return "Not sent: I cannot read the message you tapped, so I cannot check it."
    if announce_text(action) != shown_text:
        return "Not sent: content changed since you were shown it"

    decision = gate.approve(
        action.id,
        text_hash(shown_text),
        user_id=user_id,
        owner_id=action.chat_id if owner_id is None else owner_id,
    )
    if not decision.ok:
        return f"Not sent: {decision.reason}"

    is_reply = action.kind == "reply"
    kind = "reply" if is_reply else "send"
    chosen = reply_sender if is_reply else sender
    if chosen is None:
        db.record(action.job_id, kind, "no_client", "approved with no client configured")
        return "Approved, but no Upwork client is configured, so nothing was sent."

    try:
        receipt = chosen(action)
    except SubmitError as exc:
        db.record(action.job_id, kind, "failed", str(exc))
        if is_reply:
            return f"Approved, but not sent ({exc.stage}): {exc}"
        return f"Approved, but not submitted ({exc.stage}): {exc}"
    except Exception as exc:  # noqa: BLE001 - the human needs the real reason
        db.record(action.job_id, kind, "failed", repr(exc))
        return f"Approved, but the send failed: {exc}"

    if is_reply:
        if not isinstance(receipt, ReplyReceipt):  # a sender that lies about success is worse
            db.record(action.job_id, kind, "failed", f"unexpected receipt {receipt!r}")
            return "Approved, but the sender returned no receipt, so nothing is confirmed."
        db.record(action.job_id, "reply", "sent", receipt.message_id)
        return "Sent to the client on Upwork."

    if not isinstance(receipt, Receipt):  # a sender that lies about success is worse
        db.record(action.job_id, "send", "failed", f"unexpected receipt {receipt!r}")
        return "Approved, but the sender returned no receipt, so nothing is confirmed."

    db.record(action.job_id, "send", "submitted", receipt.draft_id)
    return f"Submitted to Upwork. Draft {receipt.draft_id}. Connects were spent on this one."


def _authorised(settings: Settings, update) -> bool:  # type: ignore[no-untyped-def]
    user = getattr(update, "effective_user", None)
    if user is None or user.id is None:
        return False
    return settings.is_authorised(int(user.id))


def build_application(settings: Settings, db: Database, gate: ApprovalGate):
    from telegram import Update
    from telegram.ext import (
        Application,
        CallbackQueryHandler,
        CommandHandler,
        ContextTypes,
    )

    if not settings.telegram_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set (see .env.example)")

    async def guard(update: Update) -> bool:
        if not _authorised(settings, update):
            if update.effective_message:
                await update.effective_message.reply_text("Not authorised.")
            return False
        return True

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        await update.effective_message.reply_text(
            "gigloop ready.\n"
            "/sweep — run a sweep now\n"
            "/chat — check client messages now\n"
            "/work <contract_id> — build the work for a contract\n"
            "/queue — list pending approvals\n"
            "/status — counts and expiry\n"
            "/expire — drop stale approvals"
        )

    async def sweep(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        runner = context.application.bot_data.get("sweep")
        if runner is None:
            await update.effective_message.reply_text("No sweep configured.")
            return
        await update.effective_message.reply_text("Sweeping…")
        queued = runner(chat_id_for_notify=int(update.effective_chat.id))
        if not queued:
            await update.effective_message.reply_text("Nothing cleared the bar this sweep.")
            return
        mark_shown(db, queued)
        await announce(context.bot, int(update.effective_chat.id), queued)

    async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        runner = context.application.bot_data.get("chat")
        if runner is None:
            await update.effective_message.reply_text("No client chat configured.")
            return
        await update.effective_message.reply_text("Checking client messages…")
        queued = runner(chat_id_for_notify=int(update.effective_chat.id))
        if not queued:
            await update.effective_message.reply_text("No new client messages.")
            return
        mark_shown(db, queued)
        await announce(context.bot, int(update.effective_chat.id), queued)

    async def work(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        runner = context.application.bot_data.get("work")
        if runner is None:
            await update.effective_message.reply_text(
                "No work runner configured. Sign in to Upwork first (`gigloop upwork login`)."
            )
            return
        args = context.args or []
        if not args:
            await update.effective_message.reply_text("Usage: /work <contract_id> [web]")
            return
        contract_id = str(args[0]).strip()
        line = str(args[1]).strip().lower() if len(args) > 1 else "web"
        if not CONTRACT_ID.fullmatch(contract_id):
            await update.effective_message.reply_text(
                "Contract id may contain only letters, digits, dot, dash and underscore."
            )
            return
        if line != "web":
            await update.effective_message.reply_text(
                "Only web pages run from /work for now. Data cleanup needs the CSV file: "
                f"gigloop upwork work {contract_id} --line data --input-file client.csv"
            )
            return
        await update.effective_message.reply_text(
            "Reading the contract and building. This can take a few minutes."
        )
        try:
            result = await asyncio.to_thread(runner, contract_id, line)
        except Exception as exc:  # noqa: BLE001 - show the real reason
            await update.effective_message.reply_text(f"Work failed: {exc}")
            return
        report = result.report()
        if len(report) > 4000:
            report = report[:3990] + "\n… (cut)"
        await update.effective_message.reply_text(report)

    async def queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        rows = db.conn.execute(
            "SELECT id, job_id, expires_at FROM pending_actions "
            "WHERE status='pending' ORDER BY created_at DESC LIMIT 10"
        ).fetchall()
        if not rows:
            await update.effective_message.reply_text("Nothing pending.")
            return
        for row in rows:
            await update.effective_message.reply_text(
                f"{row['id']} · {row['job_id']} · expires {int(row['expires_at'])}"
            )

    async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        await update.effective_message.reply_text(f"Pending: {db.pending_count()}")

    async def expire(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        count = gate.expire()
        await update.effective_message.reply_text(f"Expired {count}.")

    async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        await query.answer()

        # Identity check before anything else: an unauthorised tap is not a decision.
        if not _authorised(settings, update):
            await query.edit_message_text("Not authorised.")
            return

        data = query.data or ""
        if ":" not in data:
            await query.edit_message_text("Malformed callback.")
            return

        verb, action_id = data.split(":", 1)
        action = db.get_pending(action_id)
        if action is None:
            await query.edit_message_text("Unknown or expired action.")
            return

        user_id = update.effective_user.id if update.effective_user else None
        # The message on the screen is what the human is approving, so hash that.
        shown_text = query.message.text if query.message is not None else None
        if verb == "ok":
            message = handle_approval(
                action=action,
                gate=gate,
                db=db,
                sender=context.application.bot_data.get("send_proposal"),
                reply_sender=context.application.bot_data.get("send_reply"),
                user_id=int(user_id or 0),
                shown_text=shown_text,
            )
            await query.edit_message_text(message)
            return

        if verb == "no":
            decision = gate.reject(action_id)
            db.record(action.job_id, "reply" if action.kind == "reply" else "send", "rejected")
            await query.edit_message_text(
                "Rejected." if decision.ok else f"Already {decision.status}."
            )
            return

        await query.edit_message_text("Unknown action.")

    async def on_startup(application) -> None:
        config = application.bot_data.get("poll")
        if config is None:
            return
        application.create_task(poll_loop(application.bot, config, settings))
        print(f"polling for new jobs every {config.interval_seconds:g}s")

    application = (
        Application.builder()
        .token(settings.telegram_token)
        .post_init(on_startup)
        .build()
    )
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("sweep", sweep))
    application.add_handler(CommandHandler("chat", chat))
    application.add_handler(CommandHandler("work", work))
    application.add_handler(CommandHandler("queue", queue))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("expire", expire))
    application.add_handler(CallbackQueryHandler(on_callback))
    return application


@dataclass(frozen=True)
class PollConfig:
    """What the background loop needs; set on `bot_data["poll"]` to switch it on."""

    source: JobSource
    model: ModelClient
    profile: Profile
    db_path: Path
    chat_id: int
    interval_seconds: float = 75.0
    # Set when signed in to Upwork: each tick also reads unread client messages.
    messages: MessageClient | None = None


def _screening_block(payload: dict[str, object]) -> str:
    """The client's screening questions with the drafted answers, as shown to the human."""
    questions = payload.get("screening_questions")
    answers = payload.get("screening_answers")
    if not isinstance(questions, list) or not questions:
        return ""
    lines = ["Screening questions"]
    for index, question in enumerate(questions):
        answer = ""
        if isinstance(answers, list) and index < len(answers):
            answer = str(answers[index])
        lines.append(f"Q{index + 1}: {question}")
        lines.append(f"A{index + 1}: {answer}")
    return "\n".join(lines)


CLIENT_MESSAGE_LIMIT = 1500


def _reply_announce_text(action: PendingAction) -> str:
    """What the human sees for a client message: the message and the drafted reply."""
    payload = action.payload
    title = str(payload.get("room_title") or action.job_id)
    sender = str(payload.get("sender") or "")
    message = str(payload.get("client_message") or "")
    if len(message) > CLIENT_MESSAGE_LIMIT:
        message = message[:CLIENT_MESSAGE_LIMIT] + "\n… (cut for display)"
    header = f"Client message · {title}".strip()
    if sender and sender.lower() not in {title.lower(), "client"}:
        header += f"\nFrom: {sender}"
    return f"{header}\n\nClient: {message}\n\nYour reply:\n{action.render}"


def announce_text(action: PendingAction) -> str:
    """The exact message a queued action is shown in. Pure, so its hash is stable.

    Everything the submission spends is in this text: the draft, the bid, the budget,
    and any screening questions with their answers. The tap is checked against this
    message, so the human can approve only what they have seen.
    """
    if action.kind == "reply":
        return _reply_announce_text(action)
    title = str(action.payload.get("title") or action.job_id)
    url = str(action.payload.get("url") or "")
    score = action.payload.get("score")
    header = f"{title}\n{url}".strip()
    if score is not None:
        header = f"[score {score}] {header}"
    bid = action.payload.get("charged_amount")
    if isinstance(bid, (int, float)) and not isinstance(bid, bool):
        budget = action.payload.get("budget")
        money = f"Bid: ${float(bid):g}"
        if budget:
            money += f" (budget: {budget})"
        header = f"{header}\n{money}"
    screening = _screening_block(action.payload)
    body = f"{screening}\n\n{action.render}" if screening else action.render
    return f"{header}\n\n{body}"


def mark_shown(db: Database, queued: list[PendingAction]) -> None:
    """Bind each action to the text it will be shown in, before it is sent."""
    for action in queued:
        db.set_shown_hash(action.id, text_hash(announce_text(action)))


async def announce(bot, chat_id: int, queued: list[PendingAction]) -> None:
    """Deliver each queued draft with its own buttons. Nothing is sent without a tap."""
    if not queued:
        return
    await bot.send_message(chat_id=chat_id, text=f"Queued {len(queued)} for approval.")
    for action in queued:
        await bot.send_message(
            chat_id=chat_id,
            text=announce_text(action),
            reply_markup=approval_keyboard(action.id),
        )


def _tick(
    config: PollConfig, settings: Settings, *, sweep: bool = True
) -> list[PendingAction]:
    """One tick in a worker thread, on its own connection.

    A separate SQLite connection is what makes `asyncio.to_thread` safe here: sqlite3
    objects belong to the thread that created them, and the handlers keep using theirs.
    `sweep=False` skips job search but still reads client messages.
    """
    db = Database(config.db_path)
    try:
        gate = ApprovalGate(db, ttl_minutes=settings.approval_ttl_minutes)
        queued: list[PendingAction] = []
        if sweep:
            result = run_sweep(
                source=config.source,
                db=db,
                gate=gate,
                model=config.model,
                profile=config.profile,
                settings=settings,
                chat_id=config.chat_id,
            )
            queued.extend(result.queued)
        if config.messages is not None:
            chat_result = run_chat(
                client=config.messages,
                db=db,
                gate=gate,
                model=config.model,
                profile=config.profile,
                settings=settings,
                chat_id=config.chat_id,
            )
            queued.extend(chat_result.queued)
        mark_shown(db, queued)
        return queued
    finally:
        db.close()


async def poll_loop(bot, config: PollConfig, settings: Settings) -> None:
    """Sweep every `interval_seconds` and push anything new to the owner.

    Deliberately unkillable: a failed tick is reported once and the loop carries on, so
    a cold model or a flaky connection cannot silently end the feed. Quiet hours pause
    job sweeps, not client chat: a client message still reaches you at night.
    """
    while True:
        awake = not settings.in_quiet_hours(datetime.now().time())
        if awake or config.messages is not None:
            try:
                queued = await asyncio.to_thread(_tick, config, settings, sweep=awake)
            except Exception as exc:  # noqa: BLE001 - a tick must never end the loop
                await _safe_send(bot, config.chat_id, f"Poll failed: {exc}")
            else:
                if queued:
                    await announce(bot, config.chat_id, queued)
        await asyncio.sleep(config.interval_seconds)


async def _safe_send(bot, chat_id: int, text: str) -> None:
    """A blocked bot or a dead network must not take the loop down with it."""
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except Exception as exc:  # noqa: BLE001 - logged, never raised
        print(f"could not message {chat_id}: {exc}", file=sys.stderr)


def approval_keyboard(action_id: str):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Send", callback_data=f"ok:{action_id}"),
                InlineKeyboardButton("✖ Cancel", callback_data=f"no:{action_id}"),
            ]
        ]
    )
