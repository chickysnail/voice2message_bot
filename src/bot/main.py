import asyncio
import logging
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler

from aiohttp import web
from telegram import Update
from telegram.ext import (
    Application,
    BusinessConnectionHandler,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

from src.bot.admin.web import AdminDashboard
from src.bot.config import Settings
from src.bot.handlers import BotHandlers
from src.bot.secretary import PROMPT_TTL_SECONDS, SecretaryHandler
from src.bot.services.alerts import MB, ActivityAlerts, AlertThresholds
from src.bot.services.local_bot_api import LocalBotApiServer
from src.bot.services.media_download import (
    INSTAGRAM,
    YOUTUBE,
    MediaResolver,
    RapidAPIMediaResolver,
    YtDlpMediaResolver,
)
from src.bot.services.monitoring import Heartbeat
from src.bot.services.notifier import AdminNotifier
from src.bot.services.pricing import Pricing
from src.bot.services.summarization import OpenAISummarizer
from src.bot.services.transcription import ElevenLabsTranscriber
from src.bot.services.tts import ElevenLabsSpeech
from src.bot.services.weekly_report import WeeklyReport
from src.bot.storage.media_audio_store import MediaAudioStore
from src.bot.storage.statistics import StatisticsDB
from src.bot.storage.transcription_store import TranscriptionStore
from src.bot.voiceover import TEXT_FILE_EXTENSIONS, VoiceoverHandler

logger = logging.getLogger(__name__)


def setup_logging(level: str) -> None:
    log_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    log_handler = RotatingFileHandler(
        "voice2message_bot.log", maxBytes=10 * 1024 * 1024, backupCount=5
    )
    logging.basicConfig(
        format=log_format,
        level=getattr(logging, level.upper(), logging.INFO),
        handlers=[log_handler, logging.StreamHandler()],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)


async def health_handler(request: web.Request) -> web.Response:
    """Health check endpoint — returns 200 if the event loop is alive."""
    return web.Response(text="ok")


async def run_health_server(
    port: int, dashboard: AdminDashboard | None = None
) -> web.AppRunner:
    """Start the HTTP server: health checks and the admin dashboard."""
    app = web.Application()
    app.router.add_get("/health", health_handler)
    if dashboard is not None:
        dashboard.register(app)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Health check server running on port %d", port)
    return runner


def main() -> None:
    settings = Settings()  # type: ignore[call-arg]
    setup_logging(settings.log_level)

    # Build services
    transcriber = ElevenLabsTranscriber(
        settings.elevenlabs_api_key,
        timeout=settings.transcription_timeout,
    )
    summarizer = OpenAISummarizer(
        settings.openai_api_key,
        timeout=settings.summarization_timeout,
    )
    media_resolvers: dict[str, MediaResolver] = {
        INSTAGRAM: YtDlpMediaResolver(
            cookies_file=settings.instagram_cookies_file,
            timeout=settings.file_download_timeout,
        )
    }
    if settings.rapidapi_key:
        if settings.youtube_rapidapi_host:
            media_resolvers[YOUTUBE] = RapidAPIMediaResolver(
                settings.rapidapi_key,
                host=settings.youtube_rapidapi_host,
                path=settings.youtube_rapidapi_path,
                query_param=settings.youtube_rapidapi_query_param,
                method=settings.youtube_rapidapi_method,
                param_value=settings.youtube_rapidapi_param_value,
                timeout=settings.file_download_timeout,
            )
    store = TranscriptionStore(ttl_seconds=settings.transcription_ttl)
    media_audio_store = MediaAudioStore(ttl_seconds=settings.link_audio_ttl)
    stats_db = StatisticsDB(settings.database_path)
    pricing = Pricing(
        elevenlabs_usd_per_hour=settings.elevenlabs_usd_per_hour,
        star_usd=settings.star_usd,
        tts_usd_per_1k_chars=settings.tts_usd_per_1k_chars,
    )

    # Build application
    builder = Application.builder().token(settings.telegram_bot_token)
    bot_api: LocalBotApiServer | None = None
    if settings.telegram_api_id and settings.telegram_api_hash:
        bot_api = LocalBotApiServer(
            settings.telegram_api_id,
            settings.telegram_api_hash,
            settings.telegram_bot_api_dir,
        )
        bot_api.start(settings.telegram_bot_token)
        builder = (
            builder.base_url(f"{bot_api.url}/bot")
            .base_file_url(f"{bot_api.url}/file/bot")
            .local_mode(True)
        )
    application = builder.build()

    notifier = AdminNotifier(application.bot, settings.admin_user_ids)
    alerts = ActivityAlerts(
        notifier,
        stats_db,
        AlertThresholds(
            new_users=settings.alert_new_users,
            long_audio_seconds=settings.alert_long_audio_minutes * 60,
            large_file_bytes=settings.alert_large_file_mb * MB,
            hourly_transcriptions=settings.alert_hourly_transcriptions,
            daily_audio_seconds=settings.alert_daily_audio_minutes * 60,
        ),
        enabled=settings.admin_alerts,
    )
    weekly_report = WeeklyReport(
        notifier,
        stats_db,
        weekday=settings.weekly_report_weekday,
        hour_utc=settings.weekly_report_hour_utc,
        enabled=settings.weekly_report,
    )

    voiceover: VoiceoverHandler | None = None
    if settings.tts_voice_id:
        voiceover = VoiceoverHandler(
            speech=ElevenLabsSpeech(
                settings.elevenlabs_api_key,
                settings.tts_voice_id,
                settings.tts_model,
                timeout=settings.tts_timeout,
            ),
            notifier=notifier,
            stats_db=stats_db,
            admin_ids=settings.admin_user_ids,
            pricing=pricing,
            quota_minutes=settings.tts_user_quota_minutes,
            quota_days=settings.tts_quota_days,
            confirm_usd=settings.tts_confirm_usd,
            notify_admins=settings.tts_notify_admins,
            ffmpeg_timeout=settings.ffmpeg_timeout,
            file_download_timeout=settings.file_download_timeout,
        )

    handlers = BotHandlers(
        transcriber=transcriber,
        summarizer=summarizer,
        notifier=notifier,
        store=store,
        stats_db=stats_db,
        max_audio_duration=settings.max_audio_duration,
        transcription_timeout=settings.transcription_timeout,
        ffmpeg_timeout=settings.ffmpeg_timeout,
        file_download_timeout=settings.file_download_timeout,
        media_resolvers=media_resolvers,
        media_audio_store=media_audio_store,
        pricing=pricing,
        donation_nudge_usd=settings.donation_nudge_usd,
        donation_nudge_interval_seconds=settings.donation_nudge_interval_days * 86400,
        dashboard_url=settings.dashboard_url,
        alerts=alerts,
        voiceover=voiceover is not None,
    )

    secretary = SecretaryHandler(
        transcriber=transcriber,
        notifier=notifier,
        stats_db=stats_db,
        max_audio_duration=settings.max_audio_duration,
        transcription_timeout=settings.transcription_timeout,
        ffmpeg_timeout=settings.ffmpeg_timeout,
        file_download_timeout=settings.file_download_timeout,
        pricing=pricing,
        alerts=alerts,
    )

    dashboard = AdminDashboard(
        stats_db,
        pricing,
        bot_token=settings.telegram_bot_token,
        admin_ids=settings.admin_user_ids,
        elevenlabs_api_key=settings.elevenlabs_api_key,
    )

    # Sees every private message before the handlers below (group -1 runs
    # first and doesn't stop them), to spot new users. Non-blocking, so the
    # user's reply doesn't wait on the admin DM.
    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE,
            alerts.on_private_message,
            block=False,
        ),
        group=-1,
    )

    # Register handlers
    application.add_handler(CommandHandler("start", handlers.start))
    application.add_handler(CommandHandler("help", handlers.help_command))
    application.add_handler(CommandHandler("stats", handlers.stats_command))
    application.add_handler(CommandHandler("logs", handlers.logs_command))
    application.add_handler(CommandHandler("admin", handlers.admin_command))
    application.add_handler(CommandHandler("secretary", handlers.secretary_command))
    application.add_handler(CommandHandler("broadcast", handlers.broadcast_command))

    audio_filter = (
        filters.VOICE
        | filters.VIDEO_NOTE
        | filters.AUDIO
        | filters.VIDEO
        | filters.Document.AUDIO
    ) & filters.UpdateType.MESSAGE
    application.add_handler(MessageHandler(audio_filter, handlers.handle_audio))

    if voiceover is not None:
        text_file_filter: filters.BaseFilter = filters.Document.MimeType("text/plain")
        for ext in TEXT_FILE_EXTENSIONS:
            text_file_filter |= filters.Document.FileExtension(ext.lstrip("."))
        application.add_handler(
            MessageHandler(
                text_file_filter & filters.UpdateType.MESSAGE, voiceover.offer_for_file
            )
        )

    # Secretary (business) handlers
    application.add_handler(
        BusinessConnectionHandler(secretary.handle_business_connection)
    )
    business_audio_filter = (
        filters.VOICE | filters.VIDEO_NOTE
    ) & filters.UpdateType.BUSINESS_MESSAGE
    application.add_handler(
        MessageHandler(business_audio_filter, secretary.handle_business_message)
    )

    # Pattern-filtered callback handler must be registered before the
    # general one — python-telegram-bot only runs the first matching
    # handler in a group.
    application.add_handler(
        CallbackQueryHandler(
            secretary.handle_transcribe_callback,
            pattern=r"^sec_transcribe:",
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            handlers.handle_donate_callback,
            pattern=r"^donate:",
        )
    )
    if voiceover is not None:
        # Non-blocking: a long voiceover mustn't hold up everyone else's updates.
        application.add_handler(
            CallbackQueryHandler(
                voiceover.handle_callback,
                pattern=r"^tts(_yes|_no)?$",
                block=False,
            )
        )
    application.add_handler(CallbackQueryHandler(handlers.handle_callback))

    # Payment handlers (Telegram Stars donations)
    application.add_handler(PreCheckoutQueryHandler(handlers.handle_pre_checkout))
    application.add_handler(
        MessageHandler(
            filters.SUCCESSFUL_PAYMENT,
            handlers.handle_successful_payment,
        )
    )

    # Text message handler — transcribe supported links, else nudge
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.UpdateType.MESSAGE,
            handlers.handle_text,
        )
    )

    health_runner: web.AppRunner | None = None
    cleanup_task: asyncio.Task[None] | None = None
    bot_api_cleanup_task: asyncio.Task[None] | None = None
    weekly_report_task: asyncio.Task[None] | None = None
    heartbeat = Heartbeat(
        settings.heartbeat_url,
        settings.heartbeat_interval_seconds,
    )

    async def prompt_cleanup_loop(app: Application) -> None:  # type: ignore[type-arg]
        """Periodically delete untranscribed prompts older than the TTL."""
        while True:
            try:
                await secretary.delete_expired_prompts(
                    app.bot, PROMPT_TTL_SECONDS
                )
                media_audio_store.cleanup()
            except Exception:
                logger.exception("Prompt cleanup sweep failed")
            await asyncio.sleep(3600)

    async def post_init(app: Application) -> None:  # type: ignore[type-arg]
        nonlocal health_runner, cleanup_task, bot_api_cleanup_task, weekly_report_task
        await stats_db.initialize()

        # Start health check server
        health_runner = await run_health_server(settings.health_port, dashboard)

        # Notify admins that bot has (re)started
        now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        for admin_id in settings.admin_user_ids:
            try:
                await app.bot.send_message(
                    chat_id=admin_id,
                    text=f"\U0001f7e2 Bot started at {now}",
                )
            except Exception:
                logger.exception(
                    "Failed to send startup notification to admin %d",
                    admin_id,
                )

        # Restore secretary connections from DB
        await secretary.load_connections_from_db(app.bot)

        # Start the background sweep that auto-deletes stale prompts.
        cleanup_task = asyncio.create_task(prompt_cleanup_loop(app))
        if bot_api is not None:
            bot_api_cleanup_task = asyncio.create_task(
                bot_api.delete_old_downloads_forever()
            )
        weekly_report_task = asyncio.create_task(weekly_report.run_forever())

        # Pings an external monitor while alive; a crash stops the pings and the
        # monitor is what raises the alert.
        heartbeat.start()

        logger.info("Bot started. Admin IDs: %s", settings.admin_user_ids)

    async def post_shutdown(app: Application) -> None:  # type: ignore[type-arg]
        now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        for admin_id in settings.admin_user_ids:
            try:
                await app.bot.send_message(
                    chat_id=admin_id,
                    text=f"\U0001f534 Bot shutting down at {now}",
                )
            except Exception:
                logger.warning(
                    "Failed to send shutdown notification to admin %d",
                    admin_id,
                )
        await heartbeat.stop()
        if cleanup_task is not None:
            cleanup_task.cancel()
        if bot_api_cleanup_task is not None:
            bot_api_cleanup_task.cancel()
        if weekly_report_task is not None:
            weekly_report_task.cancel()
        if health_runner:
            await health_runner.cleanup()
        await stats_db.close()

    application.post_init = post_init
    application.post_shutdown = post_shutdown

    logger.info("Starting bot...")
    try:
        application.run_polling(allowed_updates=Update.ALL_TYPES)
    finally:
        if bot_api is not None:
            bot_api.stop()


if __name__ == "__main__":
    main()
