"""The background loop: a new job is pushed once, quietly, and survives a bad tick."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import time as clock
from pathlib import Path

import httpx
import pytest

from gigloop.config import Settings
from gigloop.fixtures import DEFAULT_PROFILE
from gigloop.llm import FakeModel
from gigloop.mcp.fake_server import FakeMcpServer
from gigloop.mcp.oauth import OAuthTokenProvider, TokenStore, login
from gigloop.mcp.transport import StreamableHttpTransport
from gigloop.mcp.upwork import UpworkJobSource, UpworkMcpClient
from gigloop.telegram_bot import PollConfig, poll_loop


class FakeBot:
    """Records what would have been sent; `buttons` marks an approval message."""

    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None, **_kw):
        self.sent.append({"chat_id": chat_id, "text": text, "buttons": reply_markup is not None})


async def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def _run(bot: FakeBot, config: PollConfig, settings: Settings, body) -> None:
    task = asyncio.create_task(poll_loop(bot, config, settings))
    try:
        await body()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.fixture()
def live_source(tmp_path: Path):
    with FakeMcpServer() as fake:
        store = TokenStore(tmp_path / "tokens.json")
        login(
            fake.mcp_url,
            store,
            browser=lambda url: httpx.get(url, follow_redirects=True, timeout=10.0),
            open_browser=False,
        )
        transport = StreamableHttpTransport(
            fake.mcp_url, token_provider=OAuthTokenProvider(store)
        )
        yield fake, UpworkJobSource(UpworkMcpClient(transport))


def _config(source, tmp_path: Path, *, interval: float = 0.02) -> PollConfig:
    return PollConfig(
        source=source,
        model=FakeModel(),
        profile=DEFAULT_PROFILE,
        db_path=tmp_path / "gigloop.db",
        chat_id=42,
        interval_seconds=interval,
    )


def _always_awake() -> Settings:
    """Quiet hours that never cover any minute, so the loop runs whatever the clock says."""
    return Settings(quiet_start=clock(0, 0), quiet_end=clock(0, 0))


def test_a_new_job_is_pushed_once_with_buttons(live_source, tmp_path: Path) -> None:
    fake, source = live_source
    bot = FakeBot()
    settings = _always_awake()

    async def scenario() -> None:
        async def body() -> None:
            assert await _wait_for(lambda: any(m["buttons"] for m in bot.sent))
            # Five more ticks: the job is already seen, so nothing is pushed again.
            await asyncio.sleep(0.3)

        await _run(bot, _config(source, tmp_path), settings, body)

    asyncio.run(scenario())

    headers = [m for m in bot.sent if "Queued" in str(m["text"])]
    drafts = [m for m in bot.sent if m["buttons"]]
    assert len(headers) == 1
    assert len(drafts) == 1
    assert all(m["chat_id"] == 42 for m in bot.sent)
    assert "figma" in str(drafts[0]["text"]).lower()
    assert fake.confirmed == []  # pushed, not submitted


def test_quiet_hours_are_skipped_without_sweeping(live_source, tmp_path: Path) -> None:
    _fake, source = live_source
    bot = FakeBot()
    # A window that covers every minute except 23:59.
    settings = Settings(quiet_start=clock(0, 0), quiet_end=clock(23, 59))

    async def scenario() -> None:
        await _run(bot, _config(source, tmp_path), settings, lambda: asyncio.sleep(0.3))

    asyncio.run(scenario())

    assert bot.sent == []


class BrokenSource:
    name = "broken"

    def __init__(self) -> None:
        self.calls = 0

    def fetch(self, limit: int = 30):
        self.calls += 1
        raise RuntimeError("upstream down")


def test_a_failed_tick_is_reported_and_the_loop_survives(tmp_path: Path) -> None:
    source = BrokenSource()
    bot = FakeBot()
    settings = _always_awake()

    async def scenario() -> None:
        task = asyncio.create_task(
            poll_loop(bot, _config(source, tmp_path), settings)
        )
        try:
            assert await _wait_for(lambda: bool(bot.sent))
            await asyncio.sleep(0.15)
            assert not task.done()  # still polling after the failure
            assert source.calls >= 2  # it kept trying
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())

    assert "Poll failed: upstream down" in str(bot.sent[0]["text"])
