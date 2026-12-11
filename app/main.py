from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from app.bot.handlers import create_router
from app.bot.middlewares import UpdateDeduplicationMiddleware
from app.bot.storage import AudioCache, CooldownTracker, UserSettingsStore
from app.config import Config
from app.services.cookies import runtime_capabilities
from app.services.downloader import MediaDownloader
from app.services.keep_alive import SelfKeepAlive

logger = logging.getLogger(__name__)


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        stream=sys.stdout,
    )


def create_bot(config: Config) -> Bot:
    return Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def create_downloader(config: Config) -> MediaDownloader:
    return MediaDownloader(
        max_telegram_file_bytes=config.max_telegram_file_bytes,
        max_concurrent_downloads=config.max_concurrent_downloads,
        request_timeout_seconds=config.request_timeout_seconds,
        download_timeout_seconds=config.download_timeout_seconds,
        youtube_cookies=config.youtube_cookies,
        instagram_cookies=config.instagram_cookies,
        proxy_url=config.proxy_url,
        ffmpeg_location=config.ffmpeg_location,
        rapidapi_key=config.rapidapi_key,
        rapidapi_youtube_host=config.rapidapi_youtube_host,
        cobalt_api_url=config.cobalt_api_url,
        cobalt_api_key=config.cobalt_api_key,
        youtube_worker_url=config.youtube_worker_url,
        youtube_worker_token=config.youtube_worker_token,
    )


def create_dispatcher(config: Config, downloader: MediaDownloader) -> Dispatcher:
    dp = Dispatcher()
    dp.update.outer_middleware(UpdateDeduplicationMiddleware())

    settings_store = UserSettingsStore()
    audio_cache = AudioCache()
    cooldown_tracker = CooldownTracker(cooldown_seconds=config.user_cooldown_seconds)

    dp.include_router(
        create_router(
            downloader=downloader,
            settings_store=settings_store,
            audio_cache=audio_cache,
            cooldown_tracker=cooldown_tracker,
            max_links_per_message=config.max_links_per_message,
        )
    )
    return dp


async def register_bot_commands(bot: Bot) -> None:
    commands = [
        BotCommand(command="start", description="Запустить бота и узнать возможности"),
        BotCommand(command="help", description="Справка и поддерживаемые ссылки"),
        BotCommand(command="settings", description="Настройки качества, подписи и MP3"),
    ]
    await bot.set_my_commands(commands)


def create_health_app(
    mode: str,
    ffmpeg_location: str | None = None,
    youtube_providers: list[str] | None = None,
) -> web.Application:
    app = web.Application()
    capabilities: dict[str, object] = {
        **runtime_capabilities(ffmpeg_location),
        "youtube_providers": (
            list(youtube_providers)
            if youtube_providers is not None
            else ["yt-dlp", "invidious"]
        ),
    }

    async def health_handler(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "service": "tiktok-video-downloader-bot",
                "platforms": ["tiktok", "instagram", "youtube"],
                "mode": mode,
                "runtime": capabilities,
            }
        )

    # aiohttp's add_get automatically registers HEAD routes as well
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    return app


def create_webhook_app(
    config: Config,
    dp: Dispatcher,
    bot: Bot,
    downloader: MediaDownloader,
) -> web.Application:
    app = create_health_app(
        mode="webhook",
        ffmpeg_location=config.ffmpeg_location,
        youtube_providers=downloader.youtube.active_provider_names,
    )
    keep_alive: SelfKeepAlive | None = (
        SelfKeepAlive(
            f"{config.webhook_base_url}/health",
            interval_seconds=config.keep_alive_interval_seconds,
        )
        if config.keep_alive_enabled and config.webhook_base_url
        else None
    )

    async def on_startup(bot: Bot) -> None:
        webhook_url = config.full_webhook_url
        logger.info("Setting Telegram webhook to %s", webhook_url)
        await bot.set_webhook(
            url=webhook_url,
            secret_token=config.webhook_secret,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=False,
        )
        await register_bot_commands(bot)
        if keep_alive is not None:
            keep_alive.start()
        logger.info("Bot started in webhook mode.")

    async def on_shutdown(bot: Bot) -> None:
        # Keep webhook registered across Render free-tier sleep/wake cycles
        logger.info("Shutting down bot cleanly (preserving Telegram webhook)...")
        if keep_alive is not None:
            await keep_alive.stop()
        await downloader.close()
        await bot.session.close()

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    webhook_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=config.webhook_secret,
        handle_in_background=True,
    )
    webhook_handler.register(app, path=config.webhook_path)
    setup_application(app, dp, bot=bot)
    return app


async def _run_polling(config: Config) -> None:
    downloader = create_downloader(config)
    bot = create_bot(config)
    dp = create_dispatcher(config, downloader)

    runner: web.AppRunner | None = None
    try:
        if config.port_explicit:
            # Expose health server if running polling mode inside a web service container
            health_app = create_health_app(
                mode="polling",
                ffmpeg_location=config.ffmpeg_location,
                youtube_providers=downloader.youtube.active_provider_names,
            )
            runner = web.AppRunner(health_app)
            await runner.setup()
            site = web.TCPSite(runner, host=config.host, port=config.port)
            await site.start()
            logger.info("Health server listening on %s:%d", config.host, config.port)

        await bot.delete_webhook(drop_pending_updates=False)
        await register_bot_commands(bot)
        logger.info("Bot started in polling mode.")
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
        )
    finally:
        if runner is not None:
            await runner.cleanup()
        await downloader.close()
        await bot.session.close()


def _run_webhook(config: Config) -> None:
    downloader = create_downloader(config)
    bot = create_bot(config)
    dp = create_dispatcher(config, downloader)
    app = create_webhook_app(config, dp, bot, downloader)
    logger.info("Starting aiohttp webhook server on %s:%d", config.host, config.port)
    web.run_app(app, host=config.host, port=config.port, access_log=None)


def run() -> None:
    config = Config.from_env()
    configure_logging(config.log_level)

    if config.use_webhook:
        _run_webhook(config)
    else:
        asyncio.run(_run_polling(config))


if __name__ == "__main__":
    run()
