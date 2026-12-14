"""Weekly usage report for admins, sent as a silent message.

Covers the 7 days (UTC) before the report day and compares them with the
week before and with the average of the 4 weeks before. Weeks from before
usage events were recorded are left out of the comparison rather than counted
as zero, so a young history shows "—" instead of a misleading jump.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta

from src.bot.admin.data import SQL_TIME
from src.bot.services.notifier import AdminNotifier
from src.bot.storage.statistics import KIND_TRANSCRIPTION, StatisticsDB
from src.bot.utils.text import format_duration

logger = logging.getLogger(__name__)

WEEK = timedelta(days=7)
AVERAGE_WEEKS = 4
TOP_USERS = 3
# bot_state key holding the slot (SQL time) the last report was sent for.
STATE_KEY = "weekly_report_sent_for"
# The loop wakes at least this often, so a restart or clock jump is caught.
MAX_SLEEP_SECONDS = 3600


@dataclass(frozen=True)
class WeekStats:
    transcriptions: float = 0
    audio_seconds: float = 0
    active_users: float = 0
    new_users: float = 0
    cost_usd: float = 0


def _sql(moment: datetime) -> str:
    return moment.strftime(SQL_TIME)


async def week_stats(db: StatisticsDB, start: datetime, end: datetime) -> WeekStats:
    span = (_sql(start), _sql(end))
    [(transcriptions, audio, active, cost)] = await db.fetchall(
        """
        SELECT COALESCE(SUM(kind = ?), 0),
               COALESCE(SUM(CASE WHEN kind = ? THEN audio_seconds ELSE 0 END), 0),
               COUNT(DISTINCT user_id), COALESCE(SUM(cost_usd), 0)
        FROM usage_events WHERE created_at >= ? AND created_at < ?
        """,
        (KIND_TRANSCRIPTION, KIND_TRANSCRIPTION, *span),
    )
    [(new_users,)] = await db.fetchall(
        "SELECT COUNT(*) FROM known_users WHERE first_seen_at >= ? AND first_seen_at < ?",
        span,
    )
    return WeekStats(transcriptions, audio, active, new_users, cost)


def _average(weeks: list[WeekStats]) -> WeekStats | None:
    if not weeks:
        return None
    return WeekStats(**{
        f.name: sum(getattr(w, f.name) for w in weeks) / len(weeks)
        for f in fields(WeekStats)
    })


# User counts are small, and "+1100%" says less than "+3".
_ABSOLUTE = {"active_users", "new_users"}


def _change(value: float, base: WeekStats | None, attr: str) -> str:
    if base is None:
        return "—"
    before = getattr(base, attr)
    if attr in _ABSOLUTE:
        return f"{round(value - before):+d}"
    if before <= 0:
        return "—"
    return f"{round((value - before) / before * 100):+d}%"


async def _history_start(db: StatisticsDB) -> datetime | None:
    [(first,)] = await db.fetchall("SELECT MIN(created_at) FROM usage_events")
    if not first:
        return None
    return datetime.strptime(str(first)[:19], SQL_TIME).replace(tzinfo=UTC)


async def build_report(db: StatisticsDB, end: datetime) -> str:
    """The report for the 7 days before `end`."""
    start = end - WEEK
    this = await week_stats(db, start, end)

    # Only weeks fully covered by usage events are fit to compare with.
    history = await _history_start(db)
    earlier: list[WeekStats] = []
    for i in range(1, AVERAGE_WEEKS + 1):
        week_start = start - i * WEEK
        if history is None or week_start < history:
            break
        earlier.append(await week_stats(db, week_start, week_start + WEEK))
    last = earlier[0] if earlier else None
    average = _average(earlier)

    def line(label: str, attr: str, shown: str) -> str:
        value = getattr(this, attr)
        return f"{label}: {shown} ({_change(value, last, attr)} · {_change(value, average, attr)})"

    span = (_sql(start), _sql(end))
    [(stars,)] = await db.fetchall(
        "SELECT COALESCE(SUM(stars), 0) FROM donations "
        "WHERE created_at >= ? AND created_at < ?",
        span,
    )
    [(errors,)] = await db.fetchall(
        "SELECT COUNT(*) FROM error_statistics WHERE created_at >= ? AND created_at < ?",
        span,
    )
    top = await db.fetchall(
        """
        SELECT user_id, MAX(username), COUNT(*), SUM(audio_seconds)
        FROM usage_events WHERE kind = ? AND created_at >= ? AND created_at < ?
        GROUP BY user_id ORDER BY SUM(audio_seconds) DESC LIMIT ?
        """,
        (KIND_TRANSCRIPTION, *span, TOP_USERS),
    )
    sources = await db.fetchall(
        """
        SELECT source, COUNT(*) FROM usage_events
        WHERE kind = ? AND created_at >= ? AND created_at < ?
        GROUP BY source ORDER BY COUNT(*) DESC
        """,
        (KIND_TRANSCRIPTION, *span),
    )

    last_day = end - timedelta(days=1)
    lines = [
        f"📊 Weekly report: {start:%d %b} – {last_day:%d %b}",
        f"Change vs last week · vs {AVERAGE_WEEKS}-week average",
        "",
        line("Transcriptions", "transcriptions", f"{int(this.transcriptions)}"),
        line("Audio", "audio_seconds", format_duration(int(this.audio_seconds))),
        line("Active users", "active_users", f"{int(this.active_users)}"),
        line("New users", "new_users", f"{int(this.new_users)}"),
        line("API cost", "cost_usd", f"~${this.cost_usd:.2f}"),
        f"Donations: {int(stars)} ⭐",
        f"Errors: {int(errors)}",
    ]
    if top:
        lines.append("")
        lines.append("Top users: " + " · ".join(
            f"{'@' + name if name else uid} {format_duration(int(sec))} ({count})"
            for uid, name, count, sec in top
        ))
    if sources:
        lines.append("Sources: " + " · ".join(
            f"{src.replace('_', ' ')} {count}" for src, count in sources
        ))
    lines += ["", "Details: /admin"]
    return "\n".join(lines)


class WeeklyReport:
    """Sends `build_report` to admins once a week, silently.

    The slot each report was sent for is kept in the database, so a restart
    neither repeats nor skips one; after downtime only the latest is sent.
    """

    def __init__(
        self,
        notifier: AdminNotifier,
        db: StatisticsDB,
        weekday: int = 0,
        hour_utc: int = 7,
        enabled: bool = True,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._notifier = notifier
        self._db = db
        self._weekday = weekday % 7
        self._hour = min(max(hour_utc, 0), 23)
        self._enabled = enabled
        self._now = now

    def _latest_slot(self, now: datetime) -> datetime:
        """The most recent report time at or before `now`."""
        slot = now.replace(hour=self._hour, minute=0, second=0, microsecond=0)
        slot -= timedelta(days=(now.weekday() - self._weekday) % 7)
        return slot - WEEK if slot > now else slot

    async def send_if_due(self) -> bool:
        if not self._enabled or not self._notifier.admin_user_ids:
            return False
        slot = self._latest_slot(self._now())
        sent_for = await self._db.get_state(STATE_KEY)
        if sent_for is not None and sent_for >= _sql(slot):
            return False
        report = await build_report(
            self._db, slot.replace(hour=0, minute=0, second=0, microsecond=0)
        )
        # Saved first: a failed send loses one report instead of repeating
        # it every hour.
        await self._db.set_state(STATE_KEY, _sql(slot))
        await self._notifier.notify_admins(report, silent=True)
        return True

    async def run_forever(self) -> None:
        if not self._enabled:
            return
        while True:
            try:
                await self.send_if_due()
            except Exception:
                logger.exception("Weekly report failed")
            now = self._now()
            until_next = (self._latest_slot(now) + WEEK - now).total_seconds()
            await asyncio.sleep(min(MAX_SLEEP_SECONDS, max(until_next + 5, 30)))
