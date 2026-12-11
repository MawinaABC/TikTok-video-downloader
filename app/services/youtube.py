from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import aiohttp

from app.services.cookies import resolve_ffmpeg_location
from app.services.models import (
    DownloadedAudio,
    DownloadedVideo,
    FileTooLargeError,
    MediaDownloadError,
    MediaItem,
    MediaUnavailableError,
    YouTubeFallbackCardError,
)
from app.services.url_parser import extract_youtube_video_id
from app.services.youtube_providers import (
    DEFAULT_RAPIDAPI_YOUTUBE_HOST,
    CobaltYouTubeProvider,
    InvidiousYouTubeProvider,
    RapidAPIYouTubeProvider,
    RemoteWorkerYouTubeProvider,
    SelectedYouTubeFormat,
    YouTubeProvider,
    YtDlpYouTubeProvider,
    build_ffmpeg_mux_args,
    classify_youtube_error,
    fetch_youtube_oembed,
    is_ip_block_error,
    select_youtube_format,
)
from app.services.youtube_providers.base import USER_AGENT

logger = logging.getLogger(__name__)

# Backward-compatible export aliases
_classify_ytdlp_error = classify_youtube_error

_DIRECT_BLOCK_COOLDOWN_SECONDS = 900.0  # 15 min cooldown when server IP hits YouTube 429/403
_FALLBACK_CARD_REASON = (
    "YouTube временно ограничил прямую загрузку с сервера. "
    "Вы можете открыть видео или скачать его через браузер по кнопке ниже:"
)


class YouTubeService:
    """Pluggable YouTube extractor orchestrator with circuit-breaker & oEmbed fallback card."""

    def __init__(
        self,
        *,
        max_telegram_file_bytes: int = int(49.5 * 1024 * 1024),
        max_concurrent_downloads: int = 2,
        request_timeout_seconds: int = 25,
        download_timeout_seconds: int = 180,
        cookies_raw: str | None = None,
        proxy_url: str | None = None,
        ffmpeg_location: str | None = None,
        rapidapi_key: str | None = None,
        rapidapi_youtube_host: str = DEFAULT_RAPIDAPI_YOUTUBE_HOST,
        cobalt_api_url: str | None = None,
        cobalt_api_key: str | None = None,
        youtube_worker_url: str | None = None,
        youtube_worker_token: str | None = None,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        self.max_telegram_file_bytes = max_telegram_file_bytes
        self.request_timeout_seconds = request_timeout_seconds
        self.download_timeout_seconds = download_timeout_seconds
        self._ffmpeg_location = resolve_ffmpeg_location(ffmpeg_location)
        self._semaphore = semaphore or asyncio.Semaphore(max_concurrent_downloads)
        self._session: aiohttp.ClientSession | None = None
        self._direct_blocked_until: float = 0.0

        self.rapidapi = RapidAPIYouTubeProvider(
            api_key=rapidapi_key,
            api_host=rapidapi_youtube_host,
            max_telegram_file_bytes=max_telegram_file_bytes,
            request_timeout_seconds=max(request_timeout_seconds, 90),
            download_timeout_seconds=min(download_timeout_seconds, 120),
            ffmpeg_location=self._ffmpeg_location,
            proxy_url=proxy_url,
        )
        self.cobalt = CobaltYouTubeProvider(
            api_url=cobalt_api_url,
            api_key=cobalt_api_key,
            max_telegram_file_bytes=max_telegram_file_bytes,
            request_timeout_seconds=min(request_timeout_seconds, 20),
            download_timeout_seconds=min(download_timeout_seconds, 120),
        )
        self.remote_worker = RemoteWorkerYouTubeProvider(
            worker_url=youtube_worker_url,
            worker_token=youtube_worker_token,
            max_telegram_file_bytes=max_telegram_file_bytes,
            request_timeout_seconds=min(request_timeout_seconds, 20),
            download_timeout_seconds=download_timeout_seconds,
        )
        self.ytdlp = YtDlpYouTubeProvider(
            max_telegram_file_bytes=max_telegram_file_bytes,
            request_timeout_seconds=request_timeout_seconds,
            cookies_raw=cookies_raw,
            proxy_url=proxy_url,
            ffmpeg_location=self._ffmpeg_location,
        )
        self.invidious = InvidiousYouTubeProvider(
            max_telegram_file_bytes=max_telegram_file_bytes,
            download_timeout_seconds=min(download_timeout_seconds, 120),
            ffmpeg_location=self._ffmpeg_location,
        )

        self._all_providers: tuple[YouTubeProvider, ...] = (
            self.rapidapi,
            self.cobalt,
            self.remote_worker,
            self.ytdlp,
            self.invidious,
        )
        self._providers_by_name: dict[str, YouTubeProvider] = {
            provider.name: provider for provider in self._all_providers
        }

    @property
    def has_ffmpeg(self) -> bool:
        return bool(self._ffmpeg_location)

    @property
    def _prefer_mirrors_first(self) -> bool:
        return time.monotonic() < self._direct_blocked_until

    @property
    def active_provider_names(self) -> list[str]:
        """Return configured provider names in priority order (safe to expose in /health)."""
        return [p.name for p in self._all_providers if p.is_configured()]

    def _ordered_providers(self) -> list[YouTubeProvider]:
        ordered: list[YouTubeProvider] = [
            p
            for p in (self.rapidapi, self.cobalt, self.remote_worker)
            if p.is_configured()
        ]
        if self.ytdlp.has_clean_routing or not self._prefer_mirrors_first:
            ordered.append(self.ytdlp)
            ordered.append(self.invidious)
        else:
            # Skip direct yt-dlp while server IP is in 429/403 cooldown
            ordered.append(self.invidious)
        return ordered

    def _mark_direct_ip_blocked(self) -> None:
        if self.ytdlp.has_clean_routing:
            return
        self._direct_blocked_until = time.monotonic() + _DIRECT_BLOCK_COOLDOWN_SECONDS
        logger.warning(
            "YouTube direct server IP appears rate-limited; skipping direct yt-dlp for %ds.",
            int(_DIRECT_BLOCK_COOLDOWN_SECONDS),
        )

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.request_timeout_seconds)
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def fetch_media(self, url: str) -> MediaItem:
        video_id = extract_youtube_video_id(url)
        canonical_url = f"https://www.youtube.com/watch?v={video_id}" if video_id else url
        session = await self._get_session()

        last_exc: Exception | None = None
        for provider in self._ordered_providers():
            try:
                media = await provider.fetch_media(session, video_id, canonical_url)
                if media is not None:
                    return media
            except MediaUnavailableError:
                raise
            except Exception as exc:
                last_exc = exc
                if provider.name == self.ytdlp.name and is_ip_block_error(exc):
                    self._mark_direct_ip_blocked()
                logger.warning(
                    "YouTube provider '%s' fetch failed for %s: %s",
                    provider.name,
                    canonical_url,
                    exc,
                )

        # Graceful fallback card via official YouTube oEmbed (never 429-blocked on cloud IPs)
        oembed = await fetch_youtube_oembed(session, canonical_url)
        if oembed is not None:
            raise YouTubeFallbackCardError(
                _FALLBACK_CARD_REASON,
                video_url=canonical_url,
                video_id=video_id,
                title=oembed.title,
                author_name=oembed.author_name,
                thumbnail_url=oembed.thumbnail_url,
            )

        if last_exc is not None:
            raise classify_youtube_error(last_exc) from last_exc
        raise MediaDownloadError(
            "Не удалось загрузить видео с YouTube. Попробуйте повторить чуть позже."
        )

    async def fetch_media_by_id(self, video_id: str) -> MediaItem:
        return await self.fetch_media(f"https://www.youtube.com/watch?v={video_id}")

    async def download_video(
        self,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        async with self._semaphore:
            session = await self._get_session()
            video_id = media.video_id or extract_youtube_video_id(media.source_url)
            canonical_url = (
                f"https://www.youtube.com/watch?v={video_id}"
                if video_id
                else media.source_url
            )

            attempted: set[str] = set()
            primary = self._providers_by_name.get(media.provider)
            if primary is not None and primary.is_configured():
                attempted.add(primary.name)
                try:
                    return await primary.download_video(
                        session, media, dest_dir, prefer_hd=prefer_hd
                    )
                except (FileTooLargeError, MediaUnavailableError):
                    raise
                except Exception as exc:
                    if primary.name == self.ytdlp.name and is_ip_block_error(exc):
                        self._mark_direct_ip_blocked()
                    logger.warning(
                        "YouTube provider '%s' video download failed for %s: %s",
                        primary.name,
                        canonical_url,
                        exc,
                    )

            for provider in self._ordered_providers():
                if provider.name in attempted:
                    continue
                attempted.add(provider.name)
                try:
                    alt_media = await provider.fetch_media(session, video_id, canonical_url)
                    if alt_media is None:
                        continue
                    return await provider.download_video(
                        session, alt_media, dest_dir, prefer_hd=prefer_hd
                    )
                except (FileTooLargeError, MediaUnavailableError):
                    raise
                except Exception as exc:
                    if provider.name == self.ytdlp.name and is_ip_block_error(exc):
                        self._mark_direct_ip_blocked()
                    logger.warning(
                        "YouTube fallback provider '%s' video download failed for %s: %s",
                        provider.name,
                        canonical_url,
                        exc,
                    )

            title = media.title.strip()
            author_name = media.author.display_name
            thumbnail_url = media.cover_url
            if not title or not thumbnail_url:
                oembed = await fetch_youtube_oembed(session, canonical_url)
                if oembed is not None:
                    title = title or oembed.title
                    author_name = author_name or oembed.author_name
                    thumbnail_url = thumbnail_url or oembed.thumbnail_url

            raise YouTubeFallbackCardError(
                _FALLBACK_CARD_REASON,
                video_url=canonical_url,
                video_id=video_id,
                title=title or "YouTube",
                author_name=author_name or "YouTube",
                thumbnail_url=thumbnail_url,
            )

    async def download_audio(
        self,
        source_url: str,
        dest_dir: Path,
        *,
        title: str | None = None,
        performer: str | None = None,
    ) -> DownloadedAudio:
        async with self._semaphore:
            session = await self._get_session()
            video_id = extract_youtube_video_id(source_url)
            canonical_url = (
                f"https://www.youtube.com/watch?v={video_id}"
                if video_id
                else source_url
            )

            last_exc: Exception | None = None
            for provider in self._ordered_providers():
                try:
                    audio = await provider.download_audio(
                        session,
                        video_id,
                        canonical_url,
                        dest_dir,
                        title=title,
                        performer=performer,
                    )
                    if audio is not None:
                        return audio
                except (FileTooLargeError, MediaUnavailableError):
                    raise
                except Exception as exc:
                    last_exc = exc
                    if provider.name == self.ytdlp.name and is_ip_block_error(exc):
                        self._mark_direct_ip_blocked()
                    logger.warning(
                        "YouTube provider '%s' audio download failed for %s: %s",
                        provider.name,
                        canonical_url,
                        exc,
                    )

            if last_exc is not None:
                raise classify_youtube_error(last_exc) from last_exc
            raise MediaDownloadError(
                "Не удалось скачать аудиодорожку с YouTube. Попробуйте повторить позже."
            )


__all__ = [
    "SelectedYouTubeFormat",
    "YouTubeService",
    "_classify_ytdlp_error",
    "build_ffmpeg_mux_args",
    "classify_youtube_error",
    "select_youtube_format",
]
