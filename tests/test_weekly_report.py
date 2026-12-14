"""Tests for the silent weekly usage report."""

import os
import tempfile
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from src.bot.admin.data import SQL_TIME
from src.bot.services.notifier import AdminNotifier
from src.bot.services.weekly_report import WeeklyReport, build_report
from src.bot.storage.statistics import (
    KIND_SPEECH,
    KIND_SUMMARIZATION,
    KIND_TRANSCRIPTION,
    StatisticsDB,
)

# Monday; the report ending here covers Mon 16 – Sun 22 Nov 2026.
END = datetime(2026, 11, 23, tzinfo=UTC)
WEEK = timedelta(days=7)


@pytest.fixture
async def db() -> StatisticsDB:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    stats_db = StatisticsDB(path)
    await stats_db.initialize()
    yield stats_db  # type: ignore[misc]
    await stats_db.close()
    os.unlink(path)


@pytest.fixture
def notifier() -> AsyncMock:
    n = AsyncMock(spec=AdminNotifier)
    n.admin_user_ids = [111]
    return n


async def _events(
    db: StatisticsDB,
    week_start: datetime,
    count: int,
    user_id: int = 1,
    username: str | None = "alice",
    seconds: float = 600,
    source: str = "voice",
    kind: str = KIND_TRANSCRIPTION,
) -> None:
    """`count` events spread over the week starting at `week_start`."""
    for i in range(count):
        when = week_start + timedelta(hours=i)
        await db.fetchall(
            "INSERT INTO usage_events (created_at, user_id, username, kind, source, "
            "audio_seconds, cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (when.strftime(SQL_TIME), user_id, username, kind, source, seconds, 0.1),
        )


async def _new_user(db: StatisticsDB, user_id: int, when: datetime) -> None:
    await db.fetchall(
        "INSERT INTO known_users (user_id, first_seen_at) VALUES (?, ?)",
        (user_id, when.strftime(SQL_TIME)),
    )


async def test_report_compares_with_last_week_and_average(db: StatisticsDB) -> None:
    this_week = END - WEEK
    await _events(db, this_week, 3, user_id=1, username="alice")
    await _events(db, this_week, 1, user_id=2, username=None, source="secretary")
    await _events(db, this_week, 2, kind=KIND_SUMMARIZATION, seconds=0)
    # Last week 2, the three before 6 each: average (2 + 6 + 6 + 6) / 4 = 5.
    await _events(db, this_week - WEEK, 2)
    for i in (2, 3, 4):
        await _events(db, this_week - i * WEEK, 6)
    await _new_user(db, 5, this_week + timedelta(days=1))
    await db.record_donation(1, "alice", 50, "ch")  # now: outside the week

    report = await build_report(db, END)

    assert "Weekly report: 16 Nov – 22 Nov" in report
    assert "Transcriptions: 4 (+100% · -20%)" in report
    assert "Audio: 40m 0s (+100% · -20%)" in report
    assert "Active users: 2 (+1 · +1)" in report
    assert "New users: 1 (+1 · +1)" in report
    assert "API cost: ~$0.60" in report  # summaries count toward cost
    assert "Donations: 0 ⭐" in report
    assert "Top users: @alice 30m 0s (3) · 2 10m 0s (1)" in report
    assert "Sources: voice 3 · secretary 1" in report


async def test_voiceover_audio_is_not_counted_as_transcribed(db: StatisticsDB) -> None:
    this_week = END - WEEK
    await _events(db, this_week, 2)
    await _events(db, this_week, 1, kind=KIND_SPEECH, source="text")

    report = await build_report(db, END)

    assert "Transcriptions: 2 " in report
    assert "Audio: 20m 0s " in report
    assert "API cost: ~$0.30" in report  # voiceovers do count toward cost


async def test_young_history_is_not_compared(db: StatisticsDB) -> None:
    # Events began mid last week: that week is partial, so nothing to compare.
    await _events(db, END - WEEK - timedelta(days=3), 1)
    await _events(db, END - WEEK, 5)

    report = await build_report(db, END)

    assert "Transcriptions: 5 (— · —)" in report


async def test_empty_week(db: StatisticsDB) -> None:
    report = await build_report(db, END)
    assert "Transcriptions: 0 (— · —)" in report
    assert "Top users" not in report


def _scheduler(
    notifier: AsyncMock, db: StatisticsDB, clock: list[datetime], **kwargs: object
) -> WeeklyReport:
    return WeeklyReport(notifier, db, now=lambda: clock[0], **kwargs)  # type: ignore[arg-type]


async def test_sent_silently_once_per_week(
    notifier: AsyncMock, db: StatisticsDB
) -> None:
    clock = [datetime(2026, 11, 25, 12, 0, tzinfo=UTC)]  # Wednesday
    report = _scheduler(notifier, db, clock)

    # The first run catches up on this Monday's report.
    assert await report.send_if_due()
    text = notifier.notify_admins.await_args.args[0]
    assert "16 Nov – 22 Nov" in text
    assert notifier.notify_admins.await_args.kwargs == {"silent": True}

    assert not await report.send_if_due()
    clock[0] = datetime(2026, 11, 30, 6, 59, tzinfo=UTC)  # next Monday, too early
    assert not await report.send_if_due()

    clock[0] = datetime(2026, 11, 30, 7, 0, tzinfo=UTC)
    assert await report.send_if_due()
    assert "23 Nov – 29 Nov" in notifier.notify_admins.await_args.args[0]
    assert notifier.notify_admins.await_count == 2


async def test_restart_does_not_resend(notifier: AsyncMock, db: StatisticsDB) -> None:
    clock = [datetime(2026, 11, 25, 12, 0, tzinfo=UTC)]
    assert await _scheduler(notifier, db, clock).send_if_due()
    assert not await _scheduler(notifier, db, clock).send_if_due()


async def test_custom_day_and_hour(notifier: AsyncMock, db: StatisticsDB) -> None:
    clock = [datetime(2026, 11, 27, 17, 59, tzinfo=UTC)]  # Friday
    report = _scheduler(notifier, db, clock, weekday=4, hour_utc=18)
    assert await report.send_if_due()  # catches up on last Friday's
    assert "13 Nov – 19 Nov" in notifier.notify_admins.await_args.args[0]

    clock[0] = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)
    assert await report.send_if_due()
    assert "20 Nov – 26 Nov" in notifier.notify_admins.await_args.args[0]


async def test_disabled(notifier: AsyncMock, db: StatisticsDB) -> None:
    clock = [datetime(2026, 11, 25, 12, 0, tzinfo=UTC)]
    assert not await _scheduler(notifier, db, clock, enabled=False).send_if_due()
    notifier.notify_admins.assert_not_awaited()
