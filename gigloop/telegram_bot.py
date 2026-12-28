"""Telegram surface.

Imported lazily by the CLI so the offline paths (demo, tests, evals) never require
python-telegram-bot. Every handler checks the allowlist first: an empty allowlist
authorises nobody.
"""

from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .approval import ApprovalGate, content_hash
from .chat import MessageClient, run_chat
from .config import Settings
from .contract import CONTRACT_ID
from .db import Database
from .doctor import format_doctor, run_doctor
from .delivery import (
    DeliveryClient,
    DeliveryReceipt,
    DeliveryStartReceipt,
    Notice,
    poll_deliveries,
    poll_status,
    status_summary,
)
from .jobsources import JobSource
from .llm import ModelClient
from .models import PendingAction, Profile
from .orchestrator import run_sweep
from .reports import daily_summary_text, last_jobs_text, profile_text, stats_text, why_text
from .submit import Receipt, ReplyReceipt, SubmitError

# A 403 or an expired OAuth token means the user must sign in again. The loop sends one
# plain message for this, then pauses sweeps for a few minutes so the chat is not
# flooded with the same failure every 75 seconds.
AUTH_FLAG = "__auth__"
AUTH_MESSAGE = (
    "Upwork refused the sign-in (HTTP 403). In the black window run "
    "`gigloop upwork login`, then send /sweep. Job checks will resume by themselves "
    "after a few minutes, or at once after you restart the bot."
)
AUTH_RETRY_SECONDS = 300.0

HELP_TEXT = (
    "gigloop ready.\n"
    "/sweep — run a sweep now\n"
    "/chat — check client messages now\n"
    "/work <contract_id> [web|writing] — build the work for a contract\n"
    "/queue — list pending approvals\n"
    "/status — pending approvals, deliveries and expiry\n"
    "/expire — drop stale approvals\n"
    "/last — the last jobs the bot read\n"
    "/why <job_id> — score parts and reason for one job\n"
    "/stats — last 7 days: jobs, proposals, replies, payments\n"
    "/forget — score seen jobs again at the next sweep\n"
    "/pause — stop job searches until /resume\n"
    "/resume — start job searches again\n"
    "/profile — your skills, wedges and sample links\n"
    "/doctor — check Telegram, model, Upwork sign-in and database\n"
    "/help — show this list"
)


def _is_auth_error(exc: BaseException) -> bool:
    from .mcp.transport import AuthRequired

    if isinstance(exc, AuthRequired):
        return True
    text = str(exc).lower()
    return "http 403" in text or "requires authorisation" in text


def _tag_error(prefix: str, exc: BaseException) -> str:
    """Auth failures get one shared flag; every other error keeps its real text."""
    if _is_auth_error(exc):
        return AUTH_FLAG
    return f"{prefix}{exc}"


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
    delivery_start_sender=None,  # Callable[[PendingAction], DeliveryStartReceipt] | None
    delivery_submit_sender=None,  # Callable[[PendingAction], DeliveryReceipt] | None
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
        content_hash(action.payload, shown_text),
        user_id=user_id,
        owner_id=action.chat_id if owner_id is None else owner_id,
    )
    if not decision.ok:
        return f"Not sent: {decision.reason}"

    is_reply = action.kind == "reply"
    is_delivery = action.kind in {"delivery", "delivery_submit"}
    kind = "reply" if is_reply else ("delivery" if is_delivery else "send")
    if is_reply:
        chosen = reply_sender
    elif action.kind == "delivery":
        chosen = delivery_start_sender
    elif action.kind == "delivery_submit":
        chosen = delivery_submit_sender
    else:
        chosen = sender
    if chosen is None:
        db.record(action.job_id, kind, "no_client", "approved with no client configured")
        return "Approved, but no Upwork client is configured, so nothing was sent."

    try:
        receipt = chosen(action)
    except SubmitError as exc:
        db.record(action.job_id, kind, "failed", str(exc))
        if is_reply or is_delivery:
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

    if action.kind == "delivery":
        if not isinstance(receipt, DeliveryStartReceipt):
            db.record(action.job_id, kind, "failed", f"unexpected receipt {receipt!r}")
            return "Approved, but the sender returned no receipt, so nothing is confirmed."
        db.update_payload(
            action.id,
            {
                "task_id": receipt.task_id,
                "fallback_url": receipt.fallback_url,
                "upload_state": "waiting",
                "upload_started_at": time.time(),
            },
        )
        db.record(action.job_id, "delivery", "upload_started", receipt.task_id)
        files = action.payload.get("files")
        names = ", ".join(str(item) for item in files) if isinstance(files, list) else ""
        if receipt.fallback_url:
            return (
                "Upload started on Upwork. Open this link and attach the files:\n"
                f"{receipt.fallback_url}\nFiles: {names}\n"
                "I will check when they arrive, then ask you to tap Submit milestone."
            )
        return (
            "Upload started on Upwork, but no upload link came back. Open the contract "
            f"workroom on Upwork and attach: {names}. I will check for the files."
        )

    if action.kind == "delivery_submit":
        if not isinstance(receipt, DeliveryReceipt):
            db.record(action.job_id, kind, "failed", f"unexpected receipt {receipt!r}")
            return "Approved, but the sender returned no receipt, so nothing is confirmed."
        response = receipt.response if isinstance(receipt.response, dict) else {}
        finalize_url = str(response.get("finalize_url") or response.get("finalizeUrl") or "")
        status = str(response.get("status") or "").lower()
        if finalize_url or status == "action_required":
            db.update_payload(
                action.id,
                {
                    "submit_state": "action_required",
                    "finalize_url": finalize_url,
                    "submitted_at": time.time(),
                },
            )
            db.record(action.job_id, "delivery", "action_required", finalize_url)
            link = finalize_url or "open the contract on Upwork"
            return (
                "Milestone sent for review, but one step finishes on Upwork's website: "
                f"{link}"
            )
        db.update_payload(
            action.id, {"submit_state": "submitted", "submitted_at": time.time()}
        )
        db.record(action.job_id, "delivery", "submitted", receipt.draft_id)
        return "Milestone submitted for client review. Nothing else is sent."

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

    def _profile(context: ContextTypes.DEFAULT_TYPE) -> Profile:
        profile = context.application.bot_data.get("profile")
        if profile is not None:
            return profile
        from .fixtures import DEFAULT_PROFILE

        return DEFAULT_PROFILE

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        await update.effective_message.reply_text(HELP_TEXT)

    async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        await update.effective_message.reply_text(HELP_TEXT)

    async def pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        db.set_state("sweeps_paused", "1")
        await update.effective_message.reply_text(
            "Job searches paused. No sweep will run until you send /resume. "
            "Client chat and delivery checks still run. /sweep still checks once."
        )

    async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        db.set_state("sweeps_paused", "0")
        await update.effective_message.reply_text("Job searches on again.")

    async def forget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        count = db.clear_seen_jobs()
        await update.effective_message.reply_text(
            f"Forgot {count} seen job(s). The next sweep will score them again with your "
            "current floors and threshold."
        )

    async def last(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        await update.effective_message.reply_text(last_jobs_text(db))

    async def why(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        args = context.args or []
        if not args:
            await update.effective_message.reply_text("Usage: /why <job_id>  (send /last to see ids)")
            return
        await update.effective_message.reply_text(why_text(db, str(args[0])))

    async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        await update.effective_message.reply_text(stats_text(db))

    async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        await update.effective_message.reply_text(profile_text(_profile(context)))

    async def doctor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        profile_obj = _profile(context)

        def _collect():
            worker = Database(settings.db_path)
            try:
                return run_doctor(settings, worker, profile_obj)
            finally:
                worker.close()

        items = await asyncio.to_thread(_collect)
        await update.effective_message.reply_text(format_doctor(items))

    async def sweep(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        runner = context.application.bot_data.get("sweep")
        if runner is None:
            await update.effective_message.reply_text("No sweep configured.")
            return
        await update.effective_message.reply_text("Sweeping…")
        chat_id = int(update.effective_chat.id)
        try:
            queued = await asyncio.to_thread(runner, chat_id_for_notify=chat_id)
        except Exception as exc:  # noqa: BLE001 - show the real reason
            await update.effective_message.reply_text(f"Sweep failed: {exc}")
            return
        if not queued:
            await update.effective_message.reply_text("Nothing cleared the bar this sweep.")
            return
        mark_shown(db, queued)
        await announce(context.bot, chat_id, queued, guard=settings.connects_guard)

    async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        runner = context.application.bot_data.get("chat")
        if runner is None:
            await update.effective_message.reply_text("No client chat configured.")
            return
        await update.effective_message.reply_text("Checking client messages…")
        chat_id = int(update.effective_chat.id)
        try:
            queued = await asyncio.to_thread(runner, chat_id_for_notify=chat_id)
        except Exception as exc:  # noqa: BLE001 - show the real reason
            await update.effective_message.reply_text(f"Chat failed: {exc}")
            return
        if not queued:
            await update.effective_message.reply_text("No new client messages.")
            return
        mark_shown(db, queued)
        await announce(context.bot, chat_id, queued, guard=settings.connects_guard)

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
            await update.effective_message.reply_text(
                "Usage: /work <contract_id> [web|writing]"
            )
            return
        contract_id = str(args[0]).strip()
        line = str(args[1]).strip().lower() if len(args) > 1 else "web"
        if not CONTRACT_ID.fullmatch(contract_id):
            await update.effective_message.reply_text(
                "Contract id may contain only letters, digits, dot, dash and underscore."
            )
            return
        if line == "data":
            await update.effective_message.reply_text(
                "Data cleanup needs the CSV file from your PC, so it does not run from "
                "/work. In the black window run: "
                f"gigloop upwork work {contract_id} --line data --input-file client.csv. "
                "Then send /work " + contract_id + " only if the brief alone is enough."
            )
            return
        if line not in {"web", "writing"}:
            await update.effective_message.reply_text(
                "Unknown work type. Use /work <contract_id> [web|writing]."
            )
            return
        await update.effective_message.reply_text(
            "Reading the contract and building. This can take a few minutes."
        )
        chat_id = int(update.effective_chat.id)
        try:
            result, delivery, note = await asyncio.to_thread(
                runner, contract_id, line, chat_id
            )
        except Exception as exc:  # noqa: BLE001 - show the real reason
            await update.effective_message.reply_text(f"Work failed: {exc}")
            return
        report = result.report()
        if len(report) > 4000:
            report = report[:3990] + "\n… (cut)"
        await update.effective_message.reply_text(report)
        if delivery is not None:
            mark_shown(db, [delivery])
            await announce(context.bot, chat_id, [delivery], guard=settings.connects_guard)
        elif result.passed and note:
            await update.effective_message.reply_text(note)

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
        await update.effective_message.reply_text(
            f"Pending: {db.pending_count()}\n{status_summary(db)}"
        )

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
                delivery_start_sender=context.application.bot_data.get("send_delivery_start"),
                delivery_submit_sender=context.application.bot_data.get("send_delivery_submit"),
                user_id=int(user_id or 0),
                shown_text=shown_text,
            )
            await query.edit_message_text(message)
            return

        if verb == "no":
            decision = gate.reject(action_id)
            if action.kind == "reply":
                rejected_kind = "reply"
            elif action.kind in {"delivery", "delivery_submit"}:
                rejected_kind = "delivery"
            else:
                rejected_kind = "send"
            db.record(action.job_id, rejected_kind, "rejected")
            await query.edit_message_text(
                "Rejected." if decision.ok else f"Already {decision.status}."
            )
            return

        await query.edit_message_text("Unknown action.")

    async def on_startup(application) -> None:
        # Other surfaces (the WorkJarvis app) use this loop to send cards while the bot runs.
        application.bot_data["loop"] = asyncio.get_running_loop()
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
    application.add_handler(CommandHandler("help", help_cmd))
    application.add_handler(CommandHandler("sweep", sweep))
    application.add_handler(CommandHandler("chat", chat))
    application.add_handler(CommandHandler("work", work))
    application.add_handler(CommandHandler("queue", queue))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("expire", expire))
    application.add_handler(CommandHandler("last", last))
    application.add_handler(CommandHandler("why", why))
    application.add_handler(CommandHandler("stats", stats))
    application.add_handler(CommandHandler("forget", forget))
    application.add_handler(CommandHandler("pause", pause))
    application.add_handler(CommandHandler("resume", resume))
    application.add_handler(CommandHandler("profile", profile))
    application.add_handler(CommandHandler("doctor", doctor))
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
    # Set when signed in to Upwork: each tick also checks waiting uploads.
    deliveries: DeliveryClient | None = None
    # Optional: reads the Connects balance from the Upwork dashboard (best effort).
    connects: object | None = None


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
    purpose = str(payload.get("purpose") or "")
    if purpose:
        label = "Review request" if purpose == "review" else "Follow-up"
        return f"{label} · {title}\n\nYour reply:\n{action.render}"
    sender = str(payload.get("sender") or "")
    message = str(payload.get("client_message") or "")
    if len(message) > CLIENT_MESSAGE_LIMIT:
        message = message[:CLIENT_MESSAGE_LIMIT] + "\n… (cut for display)"
    header = f"Client message · {title}".strip()
    if sender and sender.lower() not in {title.lower(), "client"}:
        header += f"\nFrom: {sender}"
    return f"{header}\n\nClient: {message}\n\nYour reply:\n{action.render}"


def _delivery_announce_text(action: PendingAction) -> str:
    payload = action.payload
    lines = [f"Deliver work · contract {payload.get('contract_id') or action.job_id}"]
    milestone = payload.get("milestone_label") or payload.get("milestone_id")
    if milestone:
        lines.append(f"Milestone: {milestone}")
    files = payload.get("files")
    if isinstance(files, list) and files:
        lines.append("Files: " + ", ".join(str(item) for item in files))
    passed = payload.get("checks_passed")
    total = payload.get("checks_total")
    if isinstance(passed, int) and isinstance(total, int):
        lines.append(f"Checks: {passed} of {total} passed")
    workspace = payload.get("workspace")
    if workspace:
        lines.append(f"Folder: {workspace}")
    lines.append("")
    lines.append(action.render)
    lines.append("")
    lines.append("Tap Deliver to start the Upwork upload step. Nothing is submitted yet.")
    return "\n".join(lines)


def _delivery_submit_announce_text(action: PendingAction) -> str:
    payload = action.payload
    lines = [f"Submit milestone · contract {payload.get('contract_id') or action.job_id}"]
    milestone = payload.get("milestone_label") or payload.get("milestone_id")
    if milestone:
        lines.append(f"Milestone: {milestone}")
    names = payload.get("file_names") or payload.get("files")
    if isinstance(names, list) and names:
        lines.append("Attachments: " + ", ".join(str(item) for item in names))
    lines.append("")
    lines.append("Note to client:")
    lines.append(action.render)
    lines.append("")
    lines.append("Tap Submit to send this for client review.")
    return "\n".join(lines)


TELEGRAM_TEXT_LIMIT = 4000


def _cap_text(text: str, limit: int = TELEGRAM_TEXT_LIMIT) -> str:
    """Telegram rejects messages over 4096 characters, so every card is cut to fit.

    The cut is deterministic and lives inside `announce_text`, so the text that is sent
    and the text the tap is checked against are always the same string.
    """
    if len(text) <= limit:
        return text
    return text[: limit - 20].rstrip() + "\n… (cut)"


def announce_text(action: PendingAction) -> str:
    """The exact message a queued action is shown in. Pure, so its hash is stable.

    Everything the submission spends is in this text: the draft, the bid, the budget,
    and any screening questions with their answers. The tap is checked against this
    message, so the human can approve only what they have seen. A card that would be
    too long for Telegram is cut to fit, before it is sent and before it is hashed.
    """
    return _cap_text(_announce_body(action))


def _announce_body(action: PendingAction) -> str:
    if action.kind == "delivery":
        return _delivery_announce_text(action)
    if action.kind == "delivery_submit":
        return _delivery_submit_announce_text(action)
    if action.kind == "reply":
        return _reply_announce_text(action)
    title = str(action.payload.get("title") or action.job_id)
    url = str(action.payload.get("url") or "")
    score = action.payload.get("score")
    header = f"{title}\n{url}".strip()
    if score is not None:
        header = f"[score {score}] {header}"
    if action.payload.get("invited"):
        header = f"[INVITATION] {header}"
    bid = action.payload.get("charged_amount")
    if isinstance(bid, (int, float)) and not isinstance(bid, bool):
        budget = action.payload.get("budget")
        money = f"Bid: ${float(bid):g}"
        if budget:
            money += f" (budget: {budget})"
        if action.payload.get("invited"):
            money += "\nThis client invited you."
        header = f"{header}\n{money}"
    balance = action.payload.get("connects_balance")
    if isinstance(balance, (int, float)) and not isinstance(balance, bool):
        header = f"{header}\nConnects balance: {float(balance):g}"
    screening = _screening_block(action.payload)
    body = f"{screening}\n\n{action.render}" if screening else action.render
    return f"{header}\n\n{body}"


def mark_shown(db: Database, queued: list[PendingAction | Notice]) -> None:
    """Bind each action to the shown text AND its stored fields, before it is sent.

    Hashing the payload as well as the text means a field the card does not print (a
    milestone id, a file uid, an answer) cannot change under an already-shown tap.
    """
    for action in queued:
        if isinstance(action, PendingAction):
            db.set_shown_hash(action.id, content_hash(action.payload, announce_text(action)))


async def announce(
    bot, chat_id: int, queued: list[PendingAction | Notice], *, guard: int = 5
) -> None:
    """Deliver each queued draft with its own buttons, then any plain notices."""
    if not queued:
        return
    actions = [item for item in queued if isinstance(item, PendingAction)]
    notices = [item for item in queued if isinstance(item, Notice)]
    if actions:
        header = f"Queued {len(actions)} for approval."
        if guard > 0 and len(actions) >= guard:
            header += " Check your Connects before you approve."
        await bot.send_message(chat_id=chat_id, text=header)
    for action in actions:
        await bot.send_message(
            chat_id=chat_id,
            text=announce_text(action),
            reply_markup=approval_keyboard(action.id, action.kind),
        )
    for notice in notices:
        await bot.send_message(chat_id=notice.chat_id or chat_id, text=notice.text)


def _connects_balance(config: PollConfig) -> float | None:
    reader = config.connects
    if reader is None:
        return None
    try:
        value = reader()  # type: ignore[operator]
    except Exception:  # noqa: BLE001 - a dashboard failure never blocks a sweep
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _tick(
    config: PollConfig, settings: Settings, *, sweep: bool = True
) -> tuple[list[PendingAction | Notice], list[str]]:
    """One tick in a worker thread, on its own connection. Returns (queued, errors).

    A separate SQLite connection is what makes `asyncio.to_thread` safe here: sqlite3
    objects belong to the thread that created them, and the handlers keep using theirs.
    `sweep=False` skips job search but still reads client chat and checks deliveries.
    One failing stage never stops the others in the same tick.
    """
    db = Database(config.db_path)
    try:
        gate = ApprovalGate(db, ttl_minutes=settings.approval_ttl_minutes)
        queued: list[PendingAction | Notice] = []
        errors: list[str] = []
        paused = db.get_state("sweeps_paused") == "1"
        if sweep and not paused:
            try:
                result = run_sweep(
                    source=config.source,
                    db=db,
                    gate=gate,
                    model=config.model,
                    profile=config.profile,
                    settings=settings,
                    chat_id=config.chat_id,
                    connect_balance=_connects_balance(config),
                )
                queued.extend(result.queued)
            except Exception as exc:  # noqa: BLE001 - keep the other stages running
                errors.append(_tag_error("", exc))
        if sweep and config.chat_id:
            today = datetime.now().date().isoformat()
            since = datetime.now().timestamp() - 86400
            has_activity = bool(db.jobs_logged_between(since) or db.outcomes_between(since))
            if has_activity and db.get_state("last_summary_day") != today:
                db.set_state("last_summary_day", today)
                queued.append(
                    Notice(chat_id=config.chat_id, text=daily_summary_text(db))
                )
        if config.messages is not None:
            try:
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
            except Exception as exc:  # noqa: BLE001
                errors.append(_tag_error("chat: ", exc))
        if config.deliveries is not None:
            try:
                queued.extend(
                    poll_deliveries(
                        client=config.deliveries,
                        db=db,
                        gate=gate,
                        chat_id=config.chat_id,
                        model=config.model,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(_tag_error("delivery: ", exc))
            try:
                queued.extend(
                    poll_status(
                        client=config.deliveries,
                        db=db,
                        chat_id=config.chat_id,
                        gate=gate,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(_tag_error("status: ", exc))
        mark_shown(db, queued)
        return queued, errors
    finally:
        db.close()


async def poll_loop(bot, config: PollConfig, settings: Settings) -> None:
    """Sweep every `interval_seconds` and push anything new to the owner.

    Deliberately unkillable: a failed tick, or a Telegram send that fails, is reported
    once and the loop carries on, so a cold model or a flaky connection cannot silently
    end the feed. Quiet hours pause job sweeps, not client chat or delivery checks: a
    client message or an upload still reaches you at night. The same error is not
    repeated every tick; a sign-in failure pauses sweeps for a few minutes so the chat
    is not flooded, and the bot tells you the one command that fixes it.
    """
    last_errors: set[str] = set()
    auth_pause_until = 0.0
    while True:
        awake = not settings.in_quiet_hours(datetime.now().time())
        if awake or config.messages is not None or config.deliveries is not None:
            do_sweep = awake and time.time() >= auth_pause_until
            queued: list[PendingAction | Notice] = []
            errors: list[str] = []
            try:
                queued, errors = await asyncio.to_thread(
                    _tick, config, settings, sweep=do_sweep
                )
            except Exception as exc:  # noqa: BLE001 - a tick must never end the loop
                errors = [str(exc)]
            if queued:
                try:
                    await announce(
                        bot, config.chat_id, queued, guard=settings.connects_guard
                    )
                except Exception as exc:  # noqa: BLE001 - a send failure must not end the loop
                    errors.append(f"could not send the cards: {exc}")
            auth_failed = AUTH_FLAG in errors
            shown = [error for error in errors if error != AUTH_FLAG]
            if auth_failed:
                auth_pause_until = time.time() + AUTH_RETRY_SECONDS
                shown.append(AUTH_MESSAGE)
            for error in shown:
                if error in last_errors:
                    continue
                if error == AUTH_MESSAGE:
                    await _safe_send(bot, config.chat_id, AUTH_MESSAGE)
                else:
                    await _safe_send(bot, config.chat_id, f"Poll failed: {error}")
            if last_errors and not shown:
                await _safe_send(bot, config.chat_id, "Poll works again.")
            last_errors = set(shown)
        await asyncio.sleep(config.interval_seconds)


async def _safe_send(bot, chat_id: int, text: str) -> None:
    """A blocked bot or a dead network must not take the loop down with it."""
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except Exception as exc:  # noqa: BLE001 - logged, never raised
        print(f"could not message {chat_id}: {exc}", file=sys.stderr)


def approval_keyboard(action_id: str, kind: str = "proposal"):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    if kind == "delivery":
        send_label = "✅ Deliver"
    elif kind == "delivery_submit":
        send_label = "✅ Submit"
    else:
        send_label = "✅ Send"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(send_label, callback_data=f"ok:{action_id}"),
                InlineKeyboardButton("✖ Cancel", callback_data=f"no:{action_id}"),
            ]
        ]
    )
