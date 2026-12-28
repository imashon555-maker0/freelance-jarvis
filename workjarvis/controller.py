"""The WorkJarvis backend: one object the local app server reads and drives.

It owns the bot thread, runs sweeps, chat checks and work builds in worker threads,
approves pending actions through the same gate as Telegram, and turns the SQLite state
into JSON for the window. Every method opens its own database connection, because the
HTTP server answers each request on its own thread.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

from gigloop.approval import ApprovalGate
from gigloop.config import Settings
from gigloop.contract import CONTRACT_ID
from gigloop.db import Database
from gigloop.doctor import OK, run_doctor
from gigloop.fixtures import DEFAULT_PROFILE
from gigloop.models import PendingAction
from gigloop.reports import _advice
from gigloop.runtime import (
    RuntimeParts,
    build_parts,
    chat_actions,
    make_application,
    sweep_actions,
    work_actions,
)
from gigloop.telegram_bot import announce, announce_text, handle_approval

MAX_LOG_LINES = 200

def _now() -> float:
    return time.time()


class Controller:
    """State and actions behind the WorkJarvis window."""

    def __init__(
        self,
        settings: Settings,
        *,
        root: Path | str | None = None,
        parts: RuntimeParts | None = None,
        model=None,
    ) -> None:
        self.settings = settings
        self.root = Path(root) if root is not None else Path.cwd()
        self.parts = parts if parts is not None else build_parts(settings, model=model)
        self._lock = threading.RLock()
        self._busy: str | None = None
        self._bot_thread: threading.Thread | None = None
        self._bot_application = None
        self._bot_state = "stopped"  # stopped | starting | running | error
        self._bot_message = ""
        self._log: list[dict[str, object]] = []
        self._log_seq = 0
        self._last_result = ""
        self._last_result_at = 0.0
        self._doctor: list[dict[str, object]] | None = None
        self._doctor_at = 0.0
        self._revision = 0

    # --- log --------------------------------------------------------------
    def _add_log(self, text: str, level: str = "info") -> None:
        with self._lock:
            self._log_seq += 1
            self._log.append(
                {"n": self._log_seq, "at": _now(), "level": level, "text": str(text)[:2000]}
            )
            if len(self._log) > MAX_LOG_LINES:
                del self._log[: len(self._log) - MAX_LOG_LINES]
            self._revision += 1

    def _finish(self, text: str, level: str = "info") -> None:
        with self._lock:
            self._last_result = text
            self._last_result_at = _now()
            self._revision += 1
        first = next((line for line in text.splitlines() if line.strip()), "Done.")
        self._add_log(first, level)

    # --- bot thread -------------------------------------------------------
    def _bot_view(self) -> tuple[str, str]:
        with self._lock:
            alive = self._bot_thread is not None and self._bot_thread.is_alive()
            state = self._bot_state if alive else ("error" if self._bot_state == "error" else "stopped")
            application = self._bot_application
            message = self._bot_message
        if state == "starting" and application is not None:
            if application.bot_data.get("loop") is not None:
                state = "running"
        return state, message

    def start_bot(self) -> tuple[bool, str]:
        with self._lock:
            alive = self._bot_thread is not None and self._bot_thread.is_alive()
            if alive and self._bot_state in {"starting", "running"}:
                return False, "The bot is already running."
            if not self.settings.telegram_token:
                return False, "No Telegram bot token in .env. Run setup.bat to add one."
            if not self.settings.allowed_user_ids:
                return (
                    False,
                    "TELEGRAM_ALLOWED_USER_IDS is empty, so nobody can use the bot.",
                )
            self._bot_state = "starting"
            self._bot_message = ""
            self._bot_application = None
            thread = threading.Thread(target=self._bot_main, name="gigloop-bot", daemon=True)
            self._bot_thread = thread
            self._revision += 1
        thread.start()
        self._add_log("Bot is starting …")
        return True, "Bot is starting. Telegram answers in a moment."

    def _bot_main(self) -> None:
        try:
            application = make_application(self.settings, self.parts)
            with self._lock:
                self._bot_application = application
            application.run_polling(stop_signals=None)
            with self._lock:
                was = self._bot_state
                if self._bot_state != "error":
                    self._bot_state = "stopped"
                    self._bot_message = "Bot stopped."
            if was != "stopped":
                self._add_log("Bot stopped.")
        except Exception as exc:  # noqa: BLE001 - the window must show the real reason
            with self._lock:
                self._bot_state = "error"
                self._bot_message = str(exc)
            self._add_log(f"Bot could not start: {exc}", "error")
        finally:
            with self._lock:
                self._bot_application = None
                self._revision += 1

    def stop_bot(self) -> tuple[bool, str]:
        with self._lock:
            thread = self._bot_thread
        if thread is None or not thread.is_alive():
            return False, "The bot is not running."
        deadline = time.time() + 10.0
        loop = None
        application = None
        while time.time() < deadline:
            with self._lock:
                application = self._bot_application
            if application is not None:
                loop = application.bot_data.get("loop")
                if loop is not None:
                    break
            if not thread.is_alive():
                break
            time.sleep(0.1)
        if loop is not None and application is not None:
            with self._lock:
                self._bot_state = "stopped"
            try:
                loop.call_soon_threadsafe(application.stop_running)
            except RuntimeError:
                pass
        thread.join(timeout=25.0)
        if thread.is_alive():
            self._add_log("The bot is still closing its connections. Try Stop again in a moment.", "warn")
            return True, "Stop asked. The bot is still closing connections."
        with self._lock:
            if self._bot_state != "error":
                self._bot_state = "stopped"
                self._bot_message = "Bot stopped."
        self._add_log("Bot stopped.")
        return True, "Bot stopped."

    def _notify(self, queued) -> None:
        """Send queued cards to Telegram when the bot runs. The queue works without it."""
        if not queued:
            return
        with self._lock:
            application = self._bot_application
        loop = application.bot_data.get("loop") if application is not None else None
        actions = sum(1 for item in queued if isinstance(item, PendingAction))
        if application is None or loop is None or not loop.is_running():
            if actions:
                self._add_log(
                    f"{actions} card(s) are in the queue. Start the bot to get them on Telegram too."
                )
            return

        async def _send() -> None:
            await announce(
                application.bot,
                self.parts.chat_id,
                queued,
                guard=self.settings.connects_guard,
            )

        try:
            asyncio.run_coroutine_threadsafe(_send(), loop).result(timeout=90)
            if actions:
                self._add_log(f"{actions} card(s) sent to Telegram.")
        except Exception as exc:  # noqa: BLE001 - the queue still holds the cards
            self._add_log(
                f"Cards are in the queue, but Telegram did not take them: {exc}", "warn"
            )

    # --- busy slot --------------------------------------------------------
    def _claim(self, name: str) -> bool:
        with self._lock:
            if self._busy is not None:
                return False
            self._busy = name
            self._revision += 1
            return True

    def _release(self) -> None:
        with self._lock:
            self._busy = None
            self._revision += 1

    # --- actions ----------------------------------------------------------
    def start_sweep(self) -> tuple[bool, str]:
        if not self._claim("Sweep"):
            return False, "Something else is running. Wait for it to finish."
        threading.Thread(target=self._sweep_worker, name="wj-sweep", daemon=True).start()
        return True, "New sweep started. This can take a minute."

    def _sweep_worker(self) -> None:
        try:
            queued, result = sweep_actions(self.settings, self.parts, self.parts.chat_id)
            text = result.summary()
            if queued:
                text += f"\n{len(queued)} card(s) queued for your tap."
            self._finish(text)
            self._notify(queued)
        except Exception as exc:  # noqa: BLE001 - show the real reason
            self._finish(f"Sweep failed: {exc}", "error")
        finally:
            self._release()

    def start_chat(self) -> tuple[bool, str]:
        if not self.parts.signed_in:
            return False, "Sign in to Upwork first. In the black window run: gigloop upwork login"
        if not self._claim("Chat"):
            return False, "Something else is running. Wait for it to finish."
        threading.Thread(target=self._chat_worker, name="wj-chat", daemon=True).start()
        return True, "Checking client messages."

    def _chat_worker(self) -> None:
        try:
            queued, result = chat_actions(self.settings, self.parts, self.parts.chat_id)
            text = result.summary()
            if queued:
                text += f"\n{len(queued)} card(s) queued for your tap."
            self._finish(text)
            self._notify(queued)
        except Exception as exc:  # noqa: BLE001 - show the real reason
            self._finish(f"Chat check failed: {exc}", "error")
        finally:
            self._release()

    def start_work(self, contract_id: object, line: object = "web") -> tuple[bool, str]:
        contract_id = str(contract_id or "").strip()
        if not CONTRACT_ID.fullmatch(contract_id):
            return (
                False,
                "Contract id may contain only letters, digits, dot, dash and underscore.",
            )
        line = str(line or "web").strip().lower()
        if line == "data":
            return (
                False,
                "Data cleanup needs the client's CSV file from your PC. In the black "
                f"window run: gigloop upwork work {contract_id} --line data --input-file "
                "client.csv",
            )
        if line not in {"web", "writing"}:
            return False, "Unknown work type. Use web or writing."
        if not self.parts.signed_in:
            return False, "Sign in to Upwork first. In the black window run: gigloop upwork login"
        if not self._claim("Work"):
            return False, "Something else is running. Wait for it to finish."
        threading.Thread(
            target=self._work_worker, args=(contract_id, line), name="wj-work", daemon=True
        ).start()
        return True, f"Building the work for contract {contract_id}. This can take a few minutes."

    def _work_worker(self, contract_id: str, line: str) -> None:
        try:
            result, action, note = work_actions(
                self.settings, self.parts, contract_id, line, self.parts.chat_id
            )
            text = result.report()
            if note:
                text += f"\n{note}"
            self._finish(text)
            if action is not None:
                self._notify([action])
        except Exception as exc:  # noqa: BLE001 - show the real reason
            self._finish(f"Work failed: {exc}", "error")
        finally:
            self._release()

    def set_paused(self, paused: bool) -> tuple[bool, str]:
        db = Database(self.settings.db_path)
        try:
            db.set_state("sweeps_paused", "1" if paused else "0")
        finally:
            db.close()
        text = (
            "Job searches paused. Client chat and delivery checks still run."
            if paused
            else "Job searches on again."
        )
        self._add_log(text)
        return True, text

    def forget(self) -> tuple[bool, str]:
        db = Database(self.settings.db_path)
        try:
            count = db.clear_seen_jobs()
        finally:
            db.close()
        text = f"Forgot {count} seen job(s). The next sweep scores them again."
        self._add_log(text)
        return True, text

    def expire(self) -> tuple[bool, str]:
        db = Database(self.settings.db_path)
        try:
            count = ApprovalGate(db, self.settings.approval_ttl_minutes).expire()
        finally:
            db.close()
        text = f"Expired {count} stale card(s)."
        self._add_log(text)
        return True, text

    def approve(self, action_id: object) -> tuple[bool, str]:
        action_id = str(action_id or "").strip()
        db = Database(self.settings.db_path)
        try:
            action = db.get_pending(action_id)
            if action is None:
                return False, "Unknown action. It may have expired."
            message = handle_approval(
                action=action,
                gate=ApprovalGate(db, self.settings.approval_ttl_minutes),
                db=db,
                sender=self.parts.send_proposal,
                reply_sender=self.parts.send_reply,
                delivery_start_sender=self.parts.send_delivery_start,
                delivery_submit_sender=self.parts.send_delivery_submit,
                user_id=int(action.chat_id),
                shown_text=announce_text(action),
            )
        finally:
            db.close()
        ok = not message.startswith(("Not sent", "Approved, but"))
        self._add_log(message, "info" if ok else "warn")
        return ok, message

    def reject(self, action_id: object) -> tuple[bool, str]:
        action_id = str(action_id or "").strip()
        db = Database(self.settings.db_path)
        try:
            gate = ApprovalGate(db, self.settings.approval_ttl_minutes)
            decision = gate.reject(action_id)
            if not decision.ok:
                if decision.status == "missing":
                    return False, "Unknown action. It may have expired."
                return False, f"Already {decision.status}."
            action = db.get_pending(action_id)
            if action is not None:
                if action.kind == "reply":
                    kind = "reply"
                elif action.kind in {"delivery", "delivery_submit"}:
                    kind = "delivery"
                else:
                    kind = "send"
                db.record(action.job_id, kind, "rejected")
        finally:
            db.close()
        message = "Rejected. Nothing was sent."
        self._add_log(message)
        return True, message

    def run_doctor(self) -> list[dict[str, object]]:
        db = Database(self.settings.db_path)
        try:
            items = run_doctor(self.settings, db, DEFAULT_PROFILE)
        finally:
            db.close()
        data = [
            {"level": item.level, "label": item.label, "text": item.text} for item in items
        ]
        with self._lock:
            self._doctor = data
            self._doctor_at = _now()
            self._revision += 1
        bad = sum(1 for item in items if item.level != OK)
        self._add_log(
            "Doctor: all checks look good." if bad == 0 else f"Doctor: {bad} item(s) need a look."
        )
        return data

    def shutdown(self) -> None:
        """Called when the window closes: the bot stops with the app."""
        if self._bot_thread is not None and self._bot_thread.is_alive():
            self.stop_bot()

    # --- state for the window ---------------------------------------------
    def _action_view(self, action: PendingAction, now: float) -> dict[str, object]:
        payload = action.payload
        kind = action.kind
        if kind == "proposal":
            badge, label = "PROPOSAL", "Send proposal"
            title = str(payload.get("title") or action.job_id)
            score = payload.get("score")
            sub = f"score {score}" if score is not None else ""
        elif kind == "reply":
            purpose = str(payload.get("purpose") or "")
            if purpose == "review":
                badge, label = "REVIEW", "Send review request"
            elif purpose == "followup":
                badge, label = "FOLLOW-UP", "Send follow-up"
            else:
                badge, label = "REPLY", "Send reply"
            title = str(payload.get("room_title") or payload.get("contract_id") or action.job_id)
            sub = "client message"
        elif kind == "delivery":
            badge, label = "DELIVER", "Start delivery"
            title = str(payload.get("contract_id") or action.job_id)
            sub = str(payload.get("milestone_label") or "")
        else:
            badge, label = "SUBMIT", "Submit milestone"
            title = str(payload.get("contract_id") or action.job_id)
            sub = str(payload.get("milestone_label") or "")
        return {
            "id": action.id,
            "kind": kind,
            "badge": badge,
            "action_label": label,
            "title": title,
            "sub": sub,
            "job_id": action.job_id,
            "text": announce_text(action),
            "created_at": action.created_at,
            "expires_at": action.expires_at,
            "expires_in": max(0, int(action.expires_at - now)),
        }

    def _works(self, db: Database) -> list[dict[str, object]]:
        items: dict[str, dict[str, object]] = {}
        for action in db.delivery_actions():
            payload = action.payload
            contract_id = str(payload.get("contract_id") or action.job_id)
            entry = items.setdefault(
                contract_id,
                {
                    "contract_id": contract_id,
                    "stage": "",
                    "tone": "idle",
                    "detail": "",
                    "workspace": "",
                    "files": [],
                    "checks": "",
                    "milestone": "",
                    "updated": 0.0,
                },
            )
            entry["updated"] = max(float(entry["updated"]), action.created_at)
            if payload.get("milestone_label"):
                entry["milestone"] = str(payload.get("milestone_label"))
            if payload.get("workspace"):
                entry["workspace"] = str(payload.get("workspace"))
            files = payload.get("files")
            if isinstance(files, list) and files:
                entry["files"] = [str(item) for item in files]
            passed, total = payload.get("checks_passed"), payload.get("checks_total")
            if isinstance(passed, int) and isinstance(total, int):
                entry["checks"] = f"{passed} of {total} checks passed"
            state = str(payload.get("submit_state") or "")
            if action.kind == "delivery":
                if action.status == "pending":
                    entry["stage"], entry["tone"] = "Needs your tap: deliver", "wait"
                elif action.status == "approved":
                    upload = str(payload.get("upload_state") or "")
                    if upload == "waiting":
                        entry["stage"], entry["tone"] = "Waiting for files on Upwork", "info"
                    else:
                        entry["stage"], entry["tone"] = (
                            f"Upload {upload or 'started'}",
                            "info",
                        )
                elif action.status == "rejected":
                    entry["stage"], entry["tone"] = "Delivery card rejected", "idle"
            elif action.kind == "delivery_submit":
                if action.status == "pending":
                    entry["stage"], entry["tone"] = "Needs your tap: submit milestone", "wait"
                elif action.status == "approved":
                    if payload.get("paid_notified"):
                        entry["stage"], entry["tone"] = "Paid. Payment released.", "done"
                    elif state == "submitted":
                        entry["stage"], entry["tone"] = "Submitted. Waiting for the client.", "info"
                    elif state == "action_required":
                        entry["stage"], entry["tone"] = "Finish on the Upwork website", "wait"
                        entry["detail"] = str(payload.get("finalize_url") or "")
                    else:
                        entry["stage"], entry["tone"] = "Submit approved", "info"
                elif action.status == "rejected":
                    entry["stage"], entry["tone"] = "Submit card rejected", "idle"
        work_root = self.root / "work"
        if work_root.is_dir():
            try:
                folders = sorted(p for p in work_root.iterdir() if p.is_dir())
            except OSError:
                folders = []
            for folder in folders:
                name = folder.name
                if name in items:
                    continue
                items[name] = {
                    "contract_id": name,
                    "stage": "Built. No delivery card yet.",
                    "tone": "idle",
                    "detail": "",
                    "workspace": str(folder),
                    "files": [],
                    "checks": "",
                    "milestone": "",
                    "updated": folder.stat().st_mtime,
                }
        return sorted(items.values(), key=lambda item: float(item["updated"]), reverse=True)

    def _job_view(self, row) -> dict[str, object]:
        import json

        try:
            parts = json.loads(row["breakdown"] or "{}")
        except (json.JSONDecodeError, TypeError):
            parts = {}
        return {
            "job_id": row["job_id"],
            "title": row["title"],
            "url": row["url"],
            "line": row["line"],
            "budget": row["budget"],
            "hires": row["hires"],
            "minutes": row["minutes"],
            "score": row["score"],
            "status": row["status"],
            "note": row["note"],
            "parts": parts if isinstance(parts, dict) else {},
            "at": row["at"],
        }

    def _stats(self, db: Database, days: int = 7) -> dict[str, object]:
        moment = _now()
        start = moment - days * 86400
        counts = {
            (str(row["kind"]), str(row["result"])): int(row["n"])
            for row in db.outcomes_between(start)
        }
        sent = counts.get(("send", "submitted"), 0)
        client_messages = counts.get(("reply", "queued"), 0)
        return {
            "days": days,
            "jobs_read": db.jobs_logged_between(start),
            "proposals_queued": counts.get(("draft", "queued"), 0),
            "proposals_sent": sent,
            "proposals_rejected": counts.get(("send", "rejected"), 0),
            "client_messages": client_messages,
            "replies_sent": counts.get(("reply", "sent"), 0),
            "payments": counts.get(("delivery", "payment_released"), 0),
            "advice": _advice(sent, client_messages),
        }

    def _settings_view(self) -> dict[str, object]:
        s = self.settings
        return {
            "model": s.model_main,
            "threshold": s.score_threshold,
            "days": s.upwork_days_posted,
            "verified_only": s.upwork_verified_payment_only,
            "keywords": list(s.upwork_search_keywords),
            "quiet": f"{s.quiet_start.strftime('%H:%M')}–{s.quiet_end.strftime('%H:%M')}",
            "poll_seconds": s.poll_interval_seconds,
            "allowed_users": len(s.allowed_user_ids),
            "token_set": bool(s.telegram_token),
            "root": str(self.root),
        }

    def state(self, since: int = 0) -> dict[str, object]:
        now = _now()
        db = Database(self.settings.db_path)
        try:
            pending = [self._action_view(a, now) for a in db.pending_actions(20)]
            works = self._works(db)
            jobs = [self._job_view(row) for row in db.recent_jobs_log(15)]
            outcomes = [
                {
                    "job_id": row["job_id"],
                    "kind": row["kind"],
                    "result": row["result"],
                    "detail": str(row["detail"])[:200],
                    "at": row["at"],
                }
                for row in db.recent_outcomes(25)
            ]
            stats = self._stats(db)
            paused = db.get_state("sweeps_paused") == "1"
        finally:
            db.close()
        bot_state, bot_message = self._bot_view()
        with self._lock:
            log = [line for line in self._log if int(line["n"]) > since]
            return {
                "now": now,
                "bot": {"state": bot_state, "message": bot_message},
                "paused": paused,
                "busy": self._busy,
                "busy_label": self._busy,
                "signed_in": self.parts.signed_in,
                "sweeps_available": True,
                "pending": pending,
                "works": works,
                "jobs": jobs,
                "outcomes": outcomes,
                "stats": stats,
                "last_result": self._last_result,
                "last_result_at": self._last_result_at,
                "doctor": self._doctor,
                "doctor_at": self._doctor_at,
                "settings": self._settings_view(),
                "log": log,
                "log_count": self._log_seq,
            }

