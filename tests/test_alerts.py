"""Tests for admin activity alerts: new users, big uploads, heavy use."""

import os
import tempfile
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.services.alerts import MB, ActivityAlerts, AlertThresholds
from src.bot.services.notifier import AdminNotifier
from src.bot.storage.statistics import (
    KIND_SUMMARIZATION,
    KIND_TRANSCRIPTION,
    StatisticsDB,
    UsageEvent,
)

ADMIN_ID = 111


@pytest.fixture
async def db_path() -> str:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    yield path  # type: ignore[misc]
    os.unlink(path)


@pytest.fixture
async def db(db_path: str) -> StatisticsDB:
    stats_db = StatisticsDB(db_path)
    await stats_db.initialize()
    yield stats_db  # type: ignore[misc]
    await stats_db.close()


@pytest.fixture
def notifier() -> AsyncMock:
    n = AsyncMock(spec=AdminNotifier)
    n.admin_user_ids = [ADMIN_ID]
    return n


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _alerts(
    notifier: AsyncMock,
    db: StatisticsDB,
    clock: Clock | None = None,
    enabled: bool = True,
    **thresholds: object,
) -> ActivityAlerts:
    return ActivityAlerts(
        notifier, db, AlertThresholds(**thresholds),  # type: ignore[arg-type]
        enabled=enabled, clock=clock or Clock(),
    )


def _private_message(
    user_id: int = 42, text: str | None = "/start", **media: object
) -> MagicMock:
    update = MagicMock()
    user = update.effective_user
    user.id = user_id
    user.username = "newbie"
    user.full_name = "New Bie"
    user.language_code = "ru"
    user.is_bot = False
    message = update.message
    for attr in ("voice", "video_note", "audio", "video", "document", "photo", "sticker"):
        setattr(message, attr, media.get(attr))
    message.text = text
    return update


def _sent(notifier: AsyncMock) -> list[str]:
    return [c.args[0] for c in notifier.notify_admins.await_args_list]


async def _transcribe(
    db: StatisticsDB,
    alerts: ActivityAlerts,
    user_id: int = 42,
    seconds: float = 60,
    download_bytes: int = 100_000,
    kind: str = KIND_TRANSCRIPTION,
) -> None:
    """Record a transcription the way the handlers do, then check it."""
    event = UsageEvent(
        user_id=user_id, username="u", kind=kind, source="video_note",
        audio_seconds=seconds, download_bytes=download_bytes, cost_usd=0.25,
    )
    await db.record_event(event)
    await alerts.check_usage(event)


# --- new users ---


async def test_new_user_alerted_once(notifier: AsyncMock, db: StatisticsDB) -> None:
    alerts = _alerts(notifier, db)
    await alerts.on_private_message(_private_message(), MagicMock())
    await alerts.on_private_message(_private_message(text="hi"), MagicMock())

    [text] = _sent(notifier)
    assert "New user" in text
    assert "New Bie" in text and "@newbie" in text and "ID 42" in text
    assert "Language: ru" in text
    assert "First message: /start" in text


async def test_new_user_first_message_shows_kind_not_content(
    notifier: AsyncMock, db: StatisticsDB
) -> None:
    alerts = _alerts(notifier, db)
    await alerts.on_private_message(_private_message(1, text="my secret"), MagicMock())
    await alerts.on_private_message(
        _private_message(2, text=None, voice=MagicMock()), MagicMock()
    )
    first, second = _sent(notifier)
    assert "my secret" not in first and "text message" in first
    assert "voice message" in second


async def test_known_user_survives_restart(
    notifier: AsyncMock, db: StatisticsDB, db_path: str
) -> None:
    await _alerts(notifier, db).on_private_message(_private_message(), MagicMock())
    notifier.notify_admins.reset_mock()

    # A fresh process has an empty cache; the DB still knows the user.
    await _alerts(notifier, db).on_private_message(_private_message(), MagicMock())
    notifier.notify_admins.assert_not_awaited()


async def test_existing_users_are_not_new(notifier: AsyncMock, db_path: str) -> None:
    """Users with usage from before the known_users table aren't announced."""
    db = StatisticsDB(db_path)
    await db.initialize()
    await db.record_usage(42, "old", 60)
    await db.close()

    db = StatisticsDB(db_path)
    await db.initialize()
    try:
        await _alerts(notifier, db).on_private_message(_private_message(), MagicMock())
        notifier.notify_admins.assert_not_awaited()
    finally:
        await db.close()


async def test_admin_is_not_announced(notifier: AsyncMock, db: StatisticsDB) -> None:
    await _alerts(notifier, db).on_private_message(
        _private_message(ADMIN_ID), MagicMock()
    )
    notifier.notify_admins.assert_not_awaited()


async def test_users_registered_while_alerts_off(
    notifier: AsyncMock, db: StatisticsDB
) -> None:
    """Turning alerts back on doesn't announce users who came meanwhile."""
    await _alerts(notifier, db, enabled=False).on_private_message(
        _private_message(), MagicMock()
    )
    await _alerts(notifier, db, new_users=False).on_private_message(
        _private_message(7), MagicMock()
    )
    notifier.notify_admins.assert_not_awaited()

    alerts = _alerts(notifier, db)
    await alerts.on_private_message(_private_message(), MagicMock())
    await alerts.on_private_message(_private_message(7), MagicMock())
    notifier.notify_admins.assert_not_awaited()


# --- big uploads ---


async def test_long_audio_alert(notifier: AsyncMock, db: StatisticsDB) -> None:
    alerts = _alerts(notifier, db, long_audio_seconds=1800)
    await _transcribe(db, alerts, seconds=1799)
    notifier.notify_admins.assert_not_awaited()

    await _transcribe(db, alerts, seconds=3600 + 12 * 60)
    [text] = _sent(notifier)
    assert "Big upload" in text and "@u" in text
    assert "video note" in text and "1h 12m" in text and "~$0.25" in text


async def test_large_file_alert(notifier: AsyncMock, db: StatisticsDB) -> None:
    alerts = _alerts(notifier, db, large_file_bytes=100 * MB)
    await _transcribe(db, alerts, download_bytes=340 * MB)
    [text] = _sent(notifier)
    assert "340 MB" in text


async def test_big_upload_cooldown(notifier: AsyncMock, db: StatisticsDB) -> None:
    clock = Clock()
    alerts = _alerts(notifier, db, clock, long_audio_seconds=600)
    await _transcribe(db, alerts, seconds=700)
    await _transcribe(db, alerts, seconds=700)
    assert len(_sent(notifier)) == 1

    # Another user isn't held back by the first one's cooldown.
    await _transcribe(db, alerts, user_id=43, seconds=700)
    assert len(_sent(notifier)) == 2

    clock.now += 6 * 3600
    await _transcribe(db, alerts, seconds=700)
    assert len(_sent(notifier)) == 3


async def test_zero_thresholds_turn_alerts_off(
    notifier: AsyncMock, db: StatisticsDB
) -> None:
    alerts = _alerts(
        notifier, db, long_audio_seconds=0, large_file_bytes=0,
        hourly_transcriptions=0, daily_audio_seconds=0,
    )
    for _ in range(30):
        await _transcribe(db, alerts, seconds=5 * 3600, download_bytes=2000 * MB)
    notifier.notify_admins.assert_not_awaited()


# --- heavy use ---


async def test_many_transcriptions_in_an_hour(
    notifier: AsyncMock, db: StatisticsDB
) -> None:
    alerts = _alerts(notifier, db, hourly_transcriptions=5)
    for _ in range(4):
        await _transcribe(db, alerts)
    notifier.notify_admins.assert_not_awaited()

    for _ in range(10):
        await _transcribe(db, alerts)
    [text] = _sent(notifier)
    assert "Heavy use" in text
    assert "Last hour: 5 transcriptions" in text


async def test_much_audio_in_a_day(notifier: AsyncMock, db: StatisticsDB) -> None:
    alerts = _alerts(notifier, db, long_audio_seconds=0, daily_audio_seconds=7200)
    await _transcribe(db, alerts, seconds=3600)
    notifier.notify_admins.assert_not_awaited()

    await _transcribe(db, alerts, seconds=3600)
    [text] = _sent(notifier)
    assert "2 transcriptions, 2h 0m of audio, ~$0.50" in text


async def test_summaries_dont_count(notifier: AsyncMock, db: StatisticsDB) -> None:
    alerts = _alerts(notifier, db, hourly_transcriptions=2)
    for _ in range(5):
        await _transcribe(db, alerts, kind=KIND_SUMMARIZATION)
    notifier.notify_admins.assert_not_awaited()


# --- muting ---


async def test_disabled_sends_nothing(notifier: AsyncMock, db: StatisticsDB) -> None:
    alerts = _alerts(
        notifier, db, enabled=False, long_audio_seconds=1, hourly_transcriptions=1
    )
    await alerts.on_private_message(_private_message(), MagicMock())
    await _transcribe(db, alerts, seconds=7200)
    notifier.notify_admins.assert_not_awaited()


async def test_admin_usage_not_reported(notifier: AsyncMock, db: StatisticsDB) -> None:
    alerts = _alerts(notifier, db, long_audio_seconds=1, hourly_transcriptions=1)
    await _transcribe(db, alerts, user_id=ADMIN_ID, seconds=7200)
    notifier.notify_admins.assert_not_awaited()


async def test_check_failure_is_swallowed(notifier: AsyncMock, db: StatisticsDB) -> None:
    notifier.notify_admins.side_effect = RuntimeError("telegram down")
    alerts = _alerts(notifier, db, long_audio_seconds=1)
    await _transcribe(db, alerts, seconds=60)  # must not raise
