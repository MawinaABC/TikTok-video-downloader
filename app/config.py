from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from app.services.youtube_providers import DEFAULT_RAPIDAPI_YOUTUBE_HOST


def _parse_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return max(minimum, value)


def _parse_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, value)


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return default


@dataclass(frozen=True)
class Config:
    bot_token: str
    bot_mode: str
    webhook_base_url: str | None
    webhook_path: str
    webhook_secret: str
    host: str
    port: int
    port_explicit: bool
    keep_alive_enabled: bool
    keep_alive_interval_seconds: int
    user_cooldown_seconds: float
    max_concurrent_downloads: int
    max_links_per_message: int
    max_telegram_file_bytes: int
    request_timeout_seconds: int
    download_timeout_seconds: int
    youtube_cookies: str | None
    instagram_cookies: str | None
    proxy_url: str | None
    ffmpeg_location: str | None
    rapidapi_key: str | None
    rapidapi_youtube_host: str
    cobalt_api_url: str | None
    cobalt_api_key: str | None
    youtube_worker_url: str | None
    youtube_worker_token: str | None
    log_level: str

    @property
    def use_webhook(self) -> bool:
        if self.bot_mode == "webhook":
            return True
        if self.bot_mode == "polling":
            return False
        return bool(self.webhook_base_url)

    @property
    def full_webhook_url(self) -> str:
        if not self.webhook_base_url:
            raise ValueError(
                "WEBHOOK_URL or RENDER_EXTERNAL_URL must be set for webhook mode."
            )
        return f"{self.webhook_base_url}{self.webhook_path}"

    @classmethod
    def from_env(cls) -> "Config":
        load_dotenv(Path(__file__).resolve().parent.parent / ".env")

        bot_token = os.getenv("BOT_TOKEN", "").strip()
        if not bot_token:
            raise ValueError("BOT_TOKEN environment variable is required.")

        raw_mode = os.getenv("BOT_MODE", "auto").strip().lower()
        if raw_mode not in {"auto", "webhook", "polling"}:
            raw_mode = "auto"

        raw_base_url = (
            os.getenv("WEBHOOK_URL", "").strip()
            or os.getenv("RENDER_EXTERNAL_URL", "").strip()
        )
        webhook_base_url = raw_base_url.rstrip("/") if raw_base_url else None

        raw_path = os.getenv("WEBHOOK_PATH", "/webhook").strip() or "/webhook"
        webhook_path = raw_path if raw_path.startswith("/") else f"/{raw_path}"

        raw_secret = os.getenv("WEBHOOK_SECRET", "").strip()
        if raw_secret:
            webhook_secret = raw_secret
        else:
            # Deterministic secret so Render restarts preserve Telegram webhook verification
            webhook_secret = hashlib.sha256(
                f"{bot_token}:ttbot-webhook-secret".encode("utf-8")
            ).hexdigest()[:48]

        raw_port = os.getenv("PORT", "").strip()
        port_explicit = bool(raw_port)
        port = _parse_int("PORT", 10000, minimum=1)

        cfg = cls(
            bot_token=bot_token,
            bot_mode=raw_mode,
            webhook_base_url=webhook_base_url,
            webhook_path=webhook_path,
            webhook_secret=webhook_secret,
            host=os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=port,
            port_explicit=port_explicit,
            keep_alive_enabled=_parse_bool("KEEP_ALIVE_ENABLED", True),
            keep_alive_interval_seconds=_parse_int(
                "KEEP_ALIVE_INTERVAL_SECONDS", 600, minimum=60
            ),
            user_cooldown_seconds=_parse_float("USER_COOLDOWN_SECONDS", 3.0, 0.0),
            max_concurrent_downloads=_parse_int("MAX_CONCURRENT_DOWNLOADS", 2, 1),
            max_links_per_message=_parse_int("MAX_LINKS_PER_MESSAGE", 3, 1),
            max_telegram_file_bytes=int(49.5 * 1024 * 1024),
            request_timeout_seconds=_parse_int("REQUEST_TIMEOUT_SECONDS", 25, 5),
            download_timeout_seconds=_parse_int("DOWNLOAD_TIMEOUT_SECONDS", 180, 15),
            youtube_cookies=os.getenv("YOUTUBE_COOKIES", "").strip() or None,
            instagram_cookies=os.getenv("INSTAGRAM_COOKIES", "").strip() or None,
            proxy_url=os.getenv("PROXY_URL", "").strip() or None,
            ffmpeg_location=os.getenv("FFMPEG_LOCATION", "").strip() or None,
            rapidapi_key=os.getenv("RAPIDAPI_KEY", "").strip() or None,
            rapidapi_youtube_host=(
                os.getenv(
                    "RAPIDAPI_YOUTUBE_HOST",
                    DEFAULT_RAPIDAPI_YOUTUBE_HOST,
                ).strip()
                or DEFAULT_RAPIDAPI_YOUTUBE_HOST
            ),
            cobalt_api_url=(
                os.getenv("COBALT_API_URL", "").strip().rstrip("/") or None
            ),
            cobalt_api_key=os.getenv("COBALT_API_KEY", "").strip() or None,
            youtube_worker_url=(
                os.getenv("YOUTUBE_WORKER_URL", "").strip().rstrip("/") or None
            ),
            youtube_worker_token=os.getenv("YOUTUBE_WORKER_TOKEN", "").strip() or None,
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        )

        if cfg.use_webhook and not cfg.webhook_base_url:
            raise ValueError(
                "BOT_MODE=webhook requires WEBHOOK_URL or RENDER_EXTERNAL_URL."
            )

        return cfg
