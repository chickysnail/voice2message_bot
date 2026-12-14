"""DMs to admins about unusual activity.

Errors already reach admins through `AdminNotifier`. These alerts cover things
that work fine but are worth a look: a new user, a very long or very large
upload, one user transcribing far more than usual. A zero threshold turns one
alert off, `enabled=False` all of them.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from telegram import Message, Update
from telegram.ext import ContextTypes

from src.bot.services.notifier import AdminNotifier
from src.bot.storage.statistics import KIND_TRANSCRIPTION, StatisticsDB, UsageEvent
from src.bot.utils.text import format_duration

logger = logging.getLogger(__name__)

MB = 1024 * 1024
HOUR = 3600
DAY = 24 * HOUR

# After an alert about a user, the same kind of alert about them waits this
# long, so a user working through a pile of lectures sends one alert, not ten.
COOLDOWN_SECONDS = 6 * HOUR

_UPLOAD = "upload"
_HEAVY_USE = "heavy_use"

# Message attributes checked in order to name what a first message was.
_MESSAGE_KINDS = (
    ("voice", "voice message"),
    ("video_note", "video note"),
    ("audio", "audio file"),
    ("video", "video"),
    ("document", "document"),
    ("photo", "photo"),
    ("sticker", "sticker"),
)


@dataclass(frozen=True)
class AlertThresholds:
    """When to alert. 0 (or False) turns that alert off."""

    new_users: bool = True
    # One transcription at least this long, or downloaded at least this big.
    long_audio_seconds: int = 30 * 60
    large_file_bytes: int = 100 * MB
    # One user's transcriptions: this many within an hour, or this much audio
    # within 24 hours.
    hourly_transcriptions: int = 15
    daily_audio_seconds: int = 2 * HOUR


def _who(user_id: int, username: str | None, name: str | None = None) -> str:
    parts = [p for p in (name, f"@{username}" if username else None) if p]
    parts.append(f"ID {user_id}")
    return " · ".join(parts)


def _size(n: int) -> str:
    if n >= 1024 * MB:
        return f"{n / (1024 * MB):.1f} GB"
    return f"{n / MB:.1f} MB" if n < 10 * MB else f"{n / MB:.0f} MB"


def _describe(message: Message) -> str:
    """What the message was, without its content (a command is shown)."""
    for attr, label in _MESSAGE_KINDS:
        if getattr(message, attr, None):
            return label
    text = message.text or ""
    if text.startswith("/"):
        return text[:64]
    return "text message" if text else "other"


class ActivityAlerts:
    """Tells admins about new users, big uploads and heavy use.

    Activity by admins themselves is never reported.
    """

    def __init__(
        self,
        notifier: AdminNotifier,
        stats_db: StatisticsDB,
        thresholds: AlertThresholds | None = None,
        enabled: bool = True,
        cooldown_seconds: float = COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._notifier = notifier
        self._stats_db = stats_db
        self._thresholds = thresholds or AlertThresholds()
        self._enabled = enabled
        self._cooldown = cooldown_seconds
        self._clock = clock
        # Users already registered by this process; spares a DB write per message.
        self._known: set[int] = set()
        # (user_id, alert kind) -> when it was last sent.
        self._last_alert: dict[tuple[int, str], float] = {}

    def _should_report(self, user_id: int) -> bool:
        admins = self._notifier.admin_user_ids
        return self._enabled and bool(admins) and user_id not in admins

    def _cooled_down(self, user_id: int, kind: str) -> bool:
        """True (and starts the cooldown) if this alert may be sent now."""
        now = self._clock()
        last = self._last_alert.get((user_id, kind))
        if last is not None and now - last < self._cooldown:
            return False
        self._last_alert[(user_id, kind)] = now
        return True

    async def on_private_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Runs before the regular handlers for every private message.

        Users are registered even while alerts are off, so turning them back
        on doesn't announce everyone who arrived in the meantime.
        """
        user = update.effective_user
        message = update.message
        if user is None or message is None or user.is_bot or user.id in self._known:
            return
        try:
            is_new = await self._stats_db.register_user(user.id, user.username)
        except Exception:
            logger.exception("Could not register user %d", user.id)
            return
        self._known.add(user.id)
        if not is_new or not self._thresholds.new_users:
            return
        if not self._should_report(user.id):
            return
        lines = [f"👋 New user: {_who(user.id, user.username, user.full_name)}"]
        if user.language_code:
            lines.append(f"Language: {user.language_code}")
        lines.append(f"First message: {_describe(message)}")
        await self._notifier.notify_admins("\n".join(lines))

    async def check_usage(self, event: UsageEvent) -> None:
        """Call after a transcription has been recorded."""
        if event.kind != KIND_TRANSCRIPTION or not self._should_report(event.user_id):
            return
        try:
            await self._check_upload(event)
            await self._check_heavy_use(event)
        except Exception:
            logger.exception("Activity alert check failed for user %d", event.user_id)

    async def _check_upload(self, event: UsageEvent) -> None:
        th = self._thresholds
        long_audio = 0 < th.long_audio_seconds <= event.audio_seconds
        large_file = 0 < th.large_file_bytes <= event.download_bytes
        if not (long_audio or large_file):
            return
        if not self._cooled_down(event.user_id, _UPLOAD):
            return
        details = [event.source.replace("_", " "), format_duration(int(event.audio_seconds))]
        if event.download_bytes:
            details.append(_size(event.download_bytes))
        details.append(f"~${event.cost_usd:.2f}")
        await self._notifier.notify_admins(
            f"🐘 Big upload: {_who(event.user_id, event.username)}\n"
            + ", ".join(details)
        )

    async def _check_heavy_use(self, event: UsageEvent) -> None:
        th = self._thresholds
        if not (th.hourly_transcriptions or th.daily_audio_seconds):
            return
        hour_count, _, _ = await self._stats_db.get_recent_transcriptions(
            event.user_id, HOUR
        )
        day_count, day_audio, day_cost = await self._stats_db.get_recent_transcriptions(
            event.user_id, DAY
        )
        busy_hour = 0 < th.hourly_transcriptions <= hour_count
        long_day = 0 < th.daily_audio_seconds <= day_audio
        if not (busy_hour or long_day):
            return
        if not self._cooled_down(event.user_id, _HEAVY_USE):
            return
        await self._notifier.notify_admins(
            f"📈 Heavy use: {_who(event.user_id, event.username)}\n"
            f"Last hour: {hour_count} transcriptions\n"
            f"Last 24 h: {day_count} transcriptions, "
            f"{format_duration(int(day_audio))} of audio, ~${day_cost:.2f}"
        )
