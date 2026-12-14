"""Secretary mode — transcribe voice messages in users' DM chats."""

import asyncio
import html
import logging
import os
import tempfile
import time
import uuid

from telegram import Bot, BusinessConnection, Message, Update, User
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError
from telegram.ext import ContextTypes

from src.bot.keyboards import (
    CALLBACK_SEC_TRANSCRIBE,
    secretary_transcribe_keyboard,
)
from src.bot.locales import t
from src.bot.services.alerts import ActivityAlerts
from src.bot.services.audio import extract_audio, get_audio_duration
from src.bot.services.notifier import AdminNotifier
from src.bot.services.pricing import Pricing
from src.bot.services.transcription import EmptyTranscriptionError, TranscriptionClient
from src.bot.storage.statistics import KIND_TRANSCRIPTION, StatisticsDB, UsageEvent
from src.bot.utils.files import file_size
from src.bot.utils.retry import with_network_retry
from src.bot.utils.text import format_duration, split_message

logger = logging.getLogger(__name__)

# Untranscribed manual prompts are auto-deleted after this many seconds.
PROMPT_TTL_SECONDS = 86400  # 1 day


class SecretaryHandler:
    """Handles business (secretary) messages."""

    def __init__(
        self,
        transcriber: TranscriptionClient,
        notifier: AdminNotifier,
        stats_db: StatisticsDB,
        max_audio_duration: int,
        transcription_timeout: int = 900,
        ffmpeg_timeout: int = 120,
        file_download_timeout: int = 60,
        pricing: Pricing | None = None,
        alerts: ActivityAlerts | None = None,
    ) -> None:
        self._pricing = pricing or Pricing()
        self._alerts = alerts
        self._transcriber = transcriber
        self._notifier = notifier
        self._stats_db = stats_db
        self._max_audio_duration = max_audio_duration
        self._transcription_timeout = transcription_timeout
        self._ffmpeg_timeout = ffmpeg_timeout
        self._file_download_timeout = file_download_timeout
        # business_connection_id -> BusinessConnection
        self._connections: dict[str, BusinessConnection] = {}
        # Dedup: file_id -> timestamp — prevents double-transcription
        # when both chat participants have the bot as secretary.
        self._recent_file_ids: dict[str, float] = {}
        self._dedup_ttl = 60  # seconds

    def _cleanup_recent_files(self) -> None:
        now = time.monotonic()
        expired = [
            fid for fid, ts in self._recent_file_ids.items()
            if now - ts > self._dedup_ttl
        ]
        for fid in expired:
            del self._recent_file_ids[fid]

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    async def handle_business_connection(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle a user connecting/disconnecting the bot as secretary."""
        conn = update.business_connection
        if conn is None:
            return

        user = conn.user
        if conn.is_enabled:
            self._connections[conn.id] = conn
            await self._stats_db.save_secretary_connection(
                user.id, conn.id, user.username
            )
            logger.info(
                "Secretary connected: user %s (%d), connection %s",
                user.username, user.id, conn.id,
            )
            await self._notifier.notify_secretary_event(
                "connected", user.username, user.id
            )
            # Send welcome DM explaining how secretary mode works
            lang = user.language_code or "en"
            try:
                await context.bot.send_message(
                    chat_id=user.id,
                    text=t("secretary_welcome", lang),
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                logger.warning(
                    "Could not send secretary welcome to user %d",
                    user.id,
                )
        else:
            self._connections.pop(conn.id, None)
            await self._stats_db.remove_secretary_connection(user.id)
            logger.info(
                "Secretary disconnected: user %s (%d), connection %s",
                user.username, user.id, conn.id,
            )
            await self._notifier.notify_secretary_event(
                "disconnected", user.username, user.id
            )

    async def load_connections_from_db(
        self, bot: Bot
    ) -> None:
        """Restore active connections from DB on startup."""
        rows = await self._stats_db.get_all_secretary_connections()
        for user_id, connection_id in rows:
            try:
                conn = await bot.get_business_connection(connection_id)
                self._connections[connection_id] = conn
                logger.info(
                    "Restored secretary connection %s for user %d",
                    connection_id, user_id,
                )
            except Exception:
                logger.warning(
                    "Could not restore connection %s for user %d "
                    "— removing stale entry",
                    connection_id, user_id,
                )
                await self._stats_db.remove_secretary_connection(user_id)

    # ------------------------------------------------------------------
    # Business message handling
    # ------------------------------------------------------------------

    async def handle_business_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle an incoming business message — auto or manual mode."""
        message = update.business_message
        if message is None or message.business_connection_id is None:
            return

        biz_conn_id = message.business_connection_id

        # Only handle voice messages and video notes
        if not message.voice and not message.video_note:
            return

        # Dedup: skip if this file was already processed recently
        # (happens when both chat participants have the bot as secretary).
        file_id = (
            message.voice.file_id if message.voice
            else message.video_note.file_id
        )
        self._cleanup_recent_files()
        if file_id in self._recent_file_ids:
            logger.debug("Skipping duplicate file_id %s", file_id)
            return

        # Determine the bot-owner user from the connection
        conn = self._connections.get(biz_conn_id)
        if conn is None:
            # Try to fetch connection info via API and persist it
            try:
                conn = await context.bot.get_business_connection(biz_conn_id)
                self._connections[biz_conn_id] = conn
                await self._stats_db.save_secretary_connection(
                    conn.user.id, biz_conn_id, conn.user.username
                )
            except Exception:
                logger.warning("Could not fetch business connection %s", biz_conn_id)
                return

        owner_user = conn.user

        # Skip if the connection doesn't allow replies (user didn't grant
        # the "Reply to messages" permission in Chat Automation).
        if not getattr(conn, "can_reply", True):
            logger.debug(
                "Connection %s does not allow replies, skipping",
                biz_conn_id,
            )
            return

        # Smart dedup: if the owner sent this message (outgoing) and the
        # other person also has the bot as secretary, skip — the
        # recipient's connection will handle it as an incoming message.
        # NOTE: do NOT record file_id before this check; otherwise the
        # outgoing event "burns" the id and the incoming event is blocked.
        if message.from_user and message.from_user.id == owner_user.id:
            other_user_id = message.chat.id
            if await self._stats_db.is_user_secretary_connected(other_user_id):
                logger.debug(
                    "Skipping outgoing message from %d — recipient %d "
                    "also has secretary",
                    owner_user.id, other_user_id,
                )
                return

        # Record file_id only after we commit to processing this message.
        self._recent_file_ids[file_id] = time.monotonic()

        lang = owner_user.language_code or "en"
        await self._safe_send_prompt(context.bot, message, biz_conn_id, lang)

    # ------------------------------------------------------------------
    # Prompt + auto-deletion
    # ------------------------------------------------------------------

    async def _send_prompt(
        self,
        bot: Bot,
        message: Message,
        biz_conn_id: str,
        lang: str,
    ) -> None:
        """Send a prompt with a Transcribe button and track it for
        auto-deletion if it is never tapped."""
        chat_id = message.chat.id
        duration = message.voice.duration if message.voice else (
            message.video_note.duration if message.video_note else 0
        )
        dur_str = format_duration(duration) if duration else "?"

        prompt = await bot.send_message(
            chat_id=chat_id,
            text=t("secretary_manual_prompt", lang, duration=dur_str),
            reply_to_message_id=message.message_id,
            reply_markup=secretary_transcribe_keyboard(
                message.message_id, biz_conn_id, lang
            ),
            business_connection_id=biz_conn_id,
        )

        if prompt is not None:
            await self._stats_db.add_pending_prompt(
                biz_conn_id, chat_id, prompt.message_id
            )

    async def _safe_send_prompt(
        self,
        bot: Bot,
        message: Message,
        biz_conn_id: str,
        lang: str,
    ) -> None:
        """Wrapper around _send_prompt that handles Business_peer_invalid
        gracefully (e.g. stale connection after reconnect)."""
        try:
            await self._send_prompt(bot, message, biz_conn_id, lang)
        except BadRequest as e:
            if "business_peer_invalid" in str(e).lower():
                logger.warning(
                    "Business_peer_invalid for connection %s, chat %d — "
                    "the connection may have been recently reconnected",
                    biz_conn_id, message.chat.id,
                )
            else:
                raise

    async def delete_expired_prompts(
        self, bot: Bot, older_than_seconds: int = PROMPT_TTL_SECONDS
    ) -> int:
        """Delete untranscribed prompts older than the TTL. Returns the
        number of prompts removed from tracking."""
        rows = await self._stats_db.get_expired_pending_prompts(
            older_than_seconds
        )
        for conn_id, chat_id, message_id in rows:
            try:
                await bot.delete_business_messages(conn_id, [message_id])
            except Exception:
                logger.warning(
                    "Could not delete expired prompt %d in chat %d",
                    message_id, chat_id,
                )
            await self._stats_db.remove_pending_prompt(conn_id, message_id)
        if rows:
            logger.info("Cleaned up %d expired secretary prompt(s)", len(rows))
        return len(rows)

    async def handle_transcribe_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle the Transcribe button press in manual mode."""
        query = update.callback_query
        if not query or not query.data:
            return

        parts = query.data.split(":")
        if len(parts) != 3 or parts[0] != CALLBACK_SEC_TRANSCRIBE:
            return

        await query.answer()

        try:
            int(parts[1])  # validate message ID is numeric
        except ValueError:
            return
        biz_conn_id = parts[2]

        conn = self._connections.get(biz_conn_id)
        if conn is None:
            try:
                conn = await context.bot.get_business_connection(biz_conn_id)
                self._connections[biz_conn_id] = conn
            except Exception:
                logger.warning("Could not fetch business connection %s", biz_conn_id)
                return

        owner_user = conn.user
        lang = owner_user.language_code or "en"

        # The callback query message is the prompt we sent
        prompt_msg = query.message
        if prompt_msg is None:
            return

        # This prompt is being transcribed — stop tracking it for deletion.
        await self._stats_db.remove_pending_prompt(
            biz_conn_id, prompt_msg.message_id
        )

        # Edit prompt to "Transcribing..."
        await context.bot.edit_message_text(
            chat_id=prompt_msg.chat.id,
            message_id=prompt_msg.message_id,
            text=t("transcribing", lang),
            business_connection_id=biz_conn_id,
        )

        # Get the original voice message (the one the prompt replied to)
        original_message = prompt_msg.reply_to_message
        if original_message is None:
            await context.bot.edit_message_text(
                chat_id=prompt_msg.chat.id,
                message_id=prompt_msg.message_id,
                text=t("something_went_wrong", lang),
                business_connection_id=biz_conn_id,
            )
            return

        await self._do_transcription(
            context.bot, original_message, prompt_msg, biz_conn_id,
            owner_user, lang,
        )

    # ------------------------------------------------------------------
    # Shared transcription logic
    # ------------------------------------------------------------------

    async def _do_transcription(
        self,
        bot: Bot,
        message: Message,
        status_msg: Message,
        biz_conn_id: str,
        owner_user: User,
        lang: str,
    ) -> None:
        """Download, transcribe, and send the result."""

        chat_id = message.chat.id
        file_id: str | None = None
        duration: int | None = None
        is_video = False
        file_type = "unknown"

        if message.voice:
            file_id = message.voice.file_id
            duration = message.voice.duration
            file_type = "voice message"
        elif message.video_note:
            file_id = message.video_note.file_id
            duration = message.video_note.duration
            is_video = True
            file_type = "video note"

        if not file_id:
            return

        if duration and duration > self._max_audio_duration:
            max_min = self._max_audio_duration // 60
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=status_msg.message_id,
                text=t(
                    'audio_too_long', lang,
                    duration=format_duration(duration),
                    max_min=max_min,
                ),
                business_connection_id=biz_conn_id,
            )
            return

        file_path: str | None = None
        audio_path: str | None = None
        try:
            # Download file
            try:
                # A local Bot API server downloads the whole file before it
                # answers getFile, so the default 5 s read timeout is too short.
                tg_file = await with_network_retry(
                    lambda: bot.get_file(
                        file_id, read_timeout=self._file_download_timeout
                    ),
                    timeout=self._file_download_timeout,
                    description="secretary get_file",
                )
            except BadRequest as e:
                if "file is too big" in str(e).lower():
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_msg.message_id,
                        text=t('file_too_large', lang),
                        business_connection_id=biz_conn_id,
                    )
                    await self._notifier.notify_error(
                        "Secretary: file too large",
                        username=owner_user.username,
                        error_detail=f"{file_type}, exceeded 20 MB",
                    )
                    return
                raise
            except TimeoutError:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_msg.message_id,
                    text=t('download_timeout', lang),
                    business_connection_id=biz_conn_id,
                )
                await self._notifier.notify_error(
                    "Secretary: file download timeout",
                    username=owner_user.username,
                    error_detail=f"{file_type}, timed out after {self._file_download_timeout}s",
                )
                return
            except NetworkError as e:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_msg.message_id,
                    text=t('download_timeout', lang),
                    business_connection_id=biz_conn_id,
                )
                await self._notifier.notify_error(
                    "Secretary: file download network error",
                    username=owner_user.username,
                    error_detail=f"{file_type}, {e!r}",
                )
                return

            ext = (tg_file.file_path or "").rsplit(".", 1)[-1] if tg_file.file_path else "ogg"
            file_path = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.{ext}")
            try:
                await with_network_retry(
                    lambda: tg_file.download_to_drive(custom_path=file_path),
                    timeout=self._file_download_timeout,
                    description="secretary download_to_drive",
                )
            except BadRequest as e:
                if "file is too big" in str(e).lower():
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_msg.message_id,
                        text=t('file_too_large', lang),
                        business_connection_id=biz_conn_id,
                    )
                    await self._notifier.notify_error(
                        "Secretary: file too large",
                        username=owner_user.username,
                        error_detail=f"{file_type}, exceeded 20 MB",
                    )
                    return
                raise
            except TimeoutError:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_msg.message_id,
                    text=t('download_timeout', lang),
                    business_connection_id=biz_conn_id,
                )
                return
            except NetworkError as e:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_msg.message_id,
                    text=t('download_timeout', lang),
                    business_connection_id=biz_conn_id,
                )
                await self._notifier.notify_error(
                    "Secretary: file download network error",
                    username=owner_user.username,
                    error_detail=f"{file_type}, {e!r}",
                )
                return

            # Extract audio from video if needed
            if is_video:
                try:
                    audio_path = await extract_audio(
                        file_path, timeout=self._ffmpeg_timeout
                    )
                except RuntimeError as e:
                    msg_key = (
                        "video_timeout"
                        if "timed out" in str(e).lower()
                        else "extraction_failed"
                    )
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_msg.message_id,
                        text=t(msg_key, lang),
                        business_connection_id=biz_conn_id,
                    )
                    await self._notifier.notify_error(
                        "Secretary: audio extraction failed",
                        username=owner_user.username,
                        error_detail=str(e),
                    )
                    return
            else:
                audio_path = file_path

            # Get actual duration if not provided
            if duration is None:
                measured = await get_audio_duration(audio_path)
                if measured is not None:
                    duration = int(measured)
                    if duration > self._max_audio_duration:
                        max_min = self._max_audio_duration // 60
                        await bot.edit_message_text(
                            chat_id=chat_id,
                            message_id=status_msg.message_id,
                            text=t(
                                'audio_too_long', lang,
                                duration=format_duration(duration),
                                max_min=max_min,
                            ),
                            business_connection_id=biz_conn_id,
                        )
                        return

            # Transcribe (with one retry on timeout)
            transcript = None
            for attempt in range(2):
                try:
                    transcript = await asyncio.wait_for(
                        asyncio.to_thread(
                            self._transcriber.transcribe, audio_path
                        ),
                        timeout=self._transcription_timeout,
                    )
                    break
                except TimeoutError:
                    if attempt == 0:
                        logger.warning(
                            "Secretary transcription timed out for user %s, retrying",
                            owner_user.username,
                        )
                        continue
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_msg.message_id,
                        text=t('transcription_timeout', lang),
                        business_connection_id=biz_conn_id,
                    )
                    await self._notifier.notify_error(
                        "Secretary: transcription timeout",
                        username=owner_user.username,
                        error_detail=f"Timed out after {self._transcription_timeout}s",
                        audio_duration=duration,
                    )
                    return
                except EmptyTranscriptionError:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_msg.message_id,
                        text=t('no_speech', lang),
                        business_connection_id=biz_conn_id,
                    )
                    return
                except RuntimeError as e:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_msg.message_id,
                        text=t('something_went_wrong', lang),
                        business_connection_id=biz_conn_id,
                    )
                    await self._notifier.notify_error(
                        "Secretary: transcription failed",
                        username=owner_user.username,
                        error_detail=str(e),
                        audio_duration=duration,
                    )
                    return

            if transcript is None:
                return

            # Record secretary usage
            await self._stats_db.record_secretary_usage(
                owner_user.id, owner_user.username, duration or 0
            )
            billed = transcript.billed_seconds or duration or 0
            event = UsageEvent(
                user_id=owner_user.id,
                username=owner_user.username,
                kind=KIND_TRANSCRIPTION,
                source="secretary",
                audio_seconds=duration or billed,
                download_bytes=file_size(file_path),
                upload_bytes=file_size(audio_path),
                output_chars=len(transcript.text),
                cost_usd=self._pricing.transcription_cost(billed),
            )
            await self._stats_db.record_event(event)
            if self._alerts is not None:
                await self._alerts.check_usage(event)

            # Send transcription as a bare expandable blockquote so it
            # takes minimal visual space in the chat.
            escaped_text = html.escape(transcript.text)

            # Split the escaped text first, then wrap each chunk in
            # blockquote tags so HTML is never broken by the splitter.
            bq_overhead = len("<blockquote expandable></blockquote>")
            raw_chunks = split_message(
                escaped_text, max_length=4096 - bq_overhead
            )
            for i, chunk in enumerate(raw_chunks):
                text = f"<blockquote expandable>{chunk}</blockquote>"
                if i == 0:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_msg.message_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        business_connection_id=biz_conn_id,
                    )
                else:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        business_connection_id=biz_conn_id,
                    )

            logger.info(
                "Secretary transcribed %s for user %s (%d), duration=%s",
                file_type, owner_user.username, owner_user.id,
                format_duration(duration) if duration else "unknown",
            )

        except Exception as e:
            logger.exception(
                "Secretary: unexpected error for user %d", owner_user.id
            )
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_msg.message_id,
                    text=t('something_went_wrong', lang),
                    business_connection_id=biz_conn_id,
                )
            except Exception:
                pass
            await self._notifier.notify_error(
                "Secretary: unexpected error",
                username=owner_user.username,
                error_detail=str(e),
                audio_duration=duration,
            )
        finally:
            if file_path and os.path.exists(file_path):
                os.remove(file_path)
            if audio_path and audio_path != file_path and os.path.exists(audio_path):
                os.remove(audio_path)
