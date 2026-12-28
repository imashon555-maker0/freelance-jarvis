"""Wiring shared by the Telegram bot and the WorkJarvis desktop app.

`build_parts` reads the settings, connects to Upwork when a token exists, and returns
the pieces both surfaces use: the job source, the model, the send callbacks and the
poll config. Nothing here sends by itself: every send goes through a pending action
and an approval tap.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .approval import ApprovalGate
from .chat import run_chat
from .config import Settings
from .db import Database
from .delivery import (
    DeliveryReceipt,
    DeliveryStartReceipt,
    propose_delivery,
    start_delivery,
    submit_delivery,
)
from .fixtures import DEFAULT_PROFILE
from .jobsources import Fixtures, JobSource
from .llm import ModelClient, build_model
from .models import PendingAction
from .orchestrator import SweepResult, run_sweep
from .submit import ReplyReceipt, Receipt, send_reply_action, submit_action


@dataclass
class RuntimeParts:
    """Everything a sweep, chat check, work build or approval tap needs."""

    settings: Settings
    model: ModelClient
    source: JobSource
    chat_id: int
    signed_in: bool = False
    client: Any | None = None
    connects_reader: Callable[[], Any] | None = None
    send_proposal: Callable[[PendingAction], Receipt] | None = None
    send_reply: Callable[[PendingAction], ReplyReceipt] | None = None
    send_delivery_start: Callable[[PendingAction], DeliveryStartReceipt] | None = None
    send_delivery_submit: Callable[[PendingAction], DeliveryReceipt] | None = None
    # Set on `bot_data["poll"]` to switch the background loop on.
    poll: Any | None = None


def upwork_client(settings: Settings):
    """The live MCP client and token store. Reads the stored login; never opens a browser."""
    from .mcp.oauth import OAuthTokenProvider, TokenStore
    from .mcp.transport import StreamableHttpTransport
    from .mcp.upwork import UpworkMcpClient

    store = TokenStore(settings.upwork_token_path)
    transport = StreamableHttpTransport(
        settings.upwork_mcp_url, token_provider=OAuthTokenProvider(store)
    )
    return UpworkMcpClient(transport, org_uid=settings.upwork_org_uid), store


def build_parts(settings: Settings, *, model: ModelClient | None = None) -> RuntimeParts:
    """Build the shared parts. Without an Upwork token, sweeps use fixture jobs."""
    from .mcp.oauth import TokenStore

    chosen_model = model if model is not None else build_model(settings)
    chat_id = min(settings.allowed_user_ids) if settings.allowed_user_ids else 0
    parts = RuntimeParts(
        settings=settings,
        model=chosen_model,
        source=Fixtures(),
        chat_id=chat_id,
    )
    if TokenStore(settings.upwork_token_path).load() is None:
        return parts

    from .mcp.upwork import UpworkJobSource, connects_balance

    client, _store = upwork_client(settings)
    parts.signed_in = True
    parts.client = client
    parts.source = UpworkJobSource(
        client,
        days_posted=settings.upwork_days_posted,
        verified_payment_only=settings.upwork_verified_payment_only,
        keywords=settings.upwork_search_keywords,
    )

    def connects_reader() -> float | None:
        return connects_balance(client.dashboard())

    def sender(action: PendingAction) -> Receipt:
        worker = Database(settings.db_path)
        try:
            return submit_action(client=client, action=action, db=worker)
        finally:
            worker.close()

    def reply_sender(action: PendingAction) -> ReplyReceipt:
        return send_reply_action(client=client, action=action)

    def delivery_start_sender(action: PendingAction) -> DeliveryStartReceipt:
        return start_delivery(client=client, action=action)

    def delivery_submit_sender(action: PendingAction) -> DeliveryReceipt:
        worker = Database(settings.db_path)
        try:
            return submit_delivery(client=client, action=action, db=worker)
        finally:
            worker.close()

    parts.connects_reader = connects_reader
    parts.send_proposal = sender
    parts.send_reply = reply_sender
    parts.send_delivery_start = delivery_start_sender
    parts.send_delivery_submit = delivery_submit_sender
    if settings.poll_interval_seconds > 0 and chat_id:
        from .telegram_bot import PollConfig

        parts.poll = PollConfig(
            source=parts.source,
            model=chosen_model,
            profile=DEFAULT_PROFILE,
            db_path=settings.db_path,
            chat_id=chat_id,
            interval_seconds=float(settings.poll_interval_seconds),
            messages=client,
            deliveries=client,
            connects=connects_reader,
        )
    return parts


def _balance(parts: RuntimeParts) -> float | None:
    if parts.connects_reader is None:
        return None
    try:
        value = parts.connects_reader()
    except Exception:  # noqa: BLE001 - the dashboard is a bonus on the card
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def sweep_actions(
    settings: Settings, parts: RuntimeParts, chat_id: int
) -> tuple[list[PendingAction | Any], SweepResult]:
    """Run one sweep on its own connection and bind each queued card to its text."""
    from .telegram_bot import mark_shown

    db = Database(settings.db_path)
    try:
        result = run_sweep(
            source=parts.source,
            db=db,
            gate=ApprovalGate(db, settings.approval_ttl_minutes),
            model=parts.model,
            profile=DEFAULT_PROFILE,
            settings=settings,
            chat_id=chat_id,
            connect_balance=_balance(parts),
        )
        mark_shown(db, result.queued)
        return list(result.queued), result
    finally:
        db.close()


def chat_actions(settings: Settings, parts: RuntimeParts, chat_id: int):
    """Read unread client messages and queue reply drafts. Sends nothing."""
    from .telegram_bot import mark_shown

    if parts.client is None:
        raise RuntimeError("no Upwork client configured")
    db = Database(settings.db_path)
    try:
        result = run_chat(
            client=parts.client,
            db=db,
            gate=ApprovalGate(db, settings.approval_ttl_minutes),
            model=parts.model,
            profile=DEFAULT_PROFILE,
            settings=settings,
            chat_id=chat_id,
        )
        mark_shown(db, result.queued)
        return list(result.queued), result
    finally:
        db.close()


def work_actions(
    settings: Settings,
    parts: RuntimeParts,
    contract_id: str,
    line: str,
    chat_id: int,
    *,
    rounds: int = 3,
) -> tuple[Any, PendingAction | None, str]:
    """Build and check the work for one contract, then queue the Deliver card."""
    from .contract import work_for_contract
    from .telegram_bot import mark_shown

    if parts.client is None:
        raise RuntimeError("no Upwork client configured")
    db = Database(settings.db_path)
    try:
        gate = ApprovalGate(db, settings.approval_ttl_minutes)
        result = work_for_contract(
            parts.client,
            contract_id,
            model=parts.model,
            workspace=Path("work") / contract_id,
            line=line,
            rounds=rounds,
        )
        action, note = propose_delivery(
            client=parts.client,
            db=db,
            gate=gate,
            contract_id=contract_id,
            result=result,
            chat_id=chat_id,
        )
        if action is not None:
            mark_shown(db, [action])
        return result, action, note
    finally:
        db.close()


def make_application(settings: Settings, parts: RuntimeParts):
    """Build the Telegram application and put every runner on its bot_data."""
    from .telegram_bot import build_application

    db = Database(settings.db_path)
    gate = ApprovalGate(db, settings.approval_ttl_minutes)
    application = build_application(settings, db, gate)
    application.bot_data["profile"] = DEFAULT_PROFILE
    application.bot_data["send_proposal"] = parts.send_proposal
    application.bot_data["sweep"] = (
        lambda chat_id_for_notify: sweep_actions(settings, parts, chat_id_for_notify)[0]
    )
    if parts.signed_in:
        application.bot_data["chat"] = (
            lambda chat_id_for_notify: chat_actions(settings, parts, chat_id_for_notify)[0]
        )
        application.bot_data["send_reply"] = parts.send_reply
        application.bot_data["work"] = (
            lambda contract_id, line="web", chat_id=0: work_actions(
                settings, parts, contract_id, line, chat_id
            )
        )
        application.bot_data["send_delivery_start"] = parts.send_delivery_start
        application.bot_data["send_delivery_submit"] = parts.send_delivery_submit
    if parts.poll is not None:
        application.bot_data["poll"] = parts.poll
    return application
