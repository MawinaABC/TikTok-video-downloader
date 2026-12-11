from __future__ import annotations

import asyncio
from pathlib import Path

from app.services.instagram import InstagramService
from app.services.models import (
    DownloadedAudio,
    DownloadedCarousel,
    DownloadedPhotos,
    DownloadedVideo,
    MediaItem,
    MediaUnavailableError,
    Platform,
)
from app.services.tiktok import TikTokService
from app.services.url_parser import ParsedMediaUrl
from app.services.youtube import YouTubeService
from app.services.youtube_providers import DEFAULT_RAPIDAPI_YOUTUBE_HOST


class MediaDownloader:
    """Unified multi-platform facade routing TikTok, Instagram, and YouTube downloads."""

    def __init__(
        self,
        *,
        max_telegram_file_bytes: int = int(49.5 * 1024 * 1024),
        max_concurrent_downloads: int = 2,
        request_timeout_seconds: int = 25,
        download_timeout_seconds: int = 180,
        youtube_cookies: str | None = None,
        instagram_cookies: str | None = None,
        proxy_url: str | None = None,
        ffmpeg_location: str | None = None,
        rapidapi_key: str | None = None,
        rapidapi_youtube_host: str = DEFAULT_RAPIDAPI_YOUTUBE_HOST,
        cobalt_api_url: str | None = None,
        cobalt_api_key: str | None = None,
        youtube_worker_url: str | None = None,
        youtube_worker_token: str | None = None,
    ) -> None:
        self._semaphore = asyncio.Semaphore(max_concurrent_downloads)

        self.tiktok = TikTokService(
            max_telegram_file_bytes=max_telegram_file_bytes,
            max_concurrent_downloads=max_concurrent_downloads,
            request_timeout_seconds=request_timeout_seconds,
            download_timeout_seconds=download_timeout_seconds,
            proxy_url=proxy_url,
            semaphore=self._semaphore,
        )
        self.instagram = InstagramService(
            max_telegram_file_bytes=max_telegram_file_bytes,
            max_concurrent_downloads=max_concurrent_downloads,
            request_timeout_seconds=request_timeout_seconds,
            download_timeout_seconds=download_timeout_seconds,
            cookies_raw=instagram_cookies,
            proxy_url=proxy_url,
            ffmpeg_location=ffmpeg_location,
            semaphore=self._semaphore,
        )
        self.youtube = YouTubeService(
            max_telegram_file_bytes=max_telegram_file_bytes,
            max_concurrent_downloads=max_concurrent_downloads,
            request_timeout_seconds=request_timeout_seconds,
            download_timeout_seconds=download_timeout_seconds,
            cookies_raw=youtube_cookies,
            proxy_url=proxy_url,
            ffmpeg_location=ffmpeg_location,
            rapidapi_key=rapidapi_key,
            rapidapi_youtube_host=rapidapi_youtube_host,
            cobalt_api_url=cobalt_api_url,
            cobalt_api_key=cobalt_api_key,
            youtube_worker_url=youtube_worker_url,
            youtube_worker_token=youtube_worker_token,
            semaphore=self._semaphore,
        )

    async def close(self) -> None:
        await asyncio.gather(
            self.tiktok.close(),
            self.instagram.close(),
            self.youtube.close(),
            return_exceptions=True,
        )

    async def fetch_media(self, parsed: ParsedMediaUrl) -> MediaItem:
        if parsed.platform is Platform.TIKTOK:
            return await self.tiktok.fetch_media(parsed.url)
        if parsed.platform is Platform.INSTAGRAM:
            return await self.instagram.fetch_media(parsed.url)
        if parsed.platform is Platform.YOUTUBE:
            return await self.youtube.fetch_media(parsed.url)
        raise MediaUnavailableError("Эта платформа пока не поддерживается.")

    async def fetch_media_by_audio_key(self, key: str) -> MediaItem | None:
        if key.startswith("tt:"):
            return await self.tiktok.fetch_media_by_id(key[3:])
        if key.startswith("id:"):
            # Backward compatibility with older TikTok callback buttons
            return await self.tiktok.fetch_media_by_id(key[3:])
        if key.startswith("yt:"):
            return await self.youtube.fetch_media_by_id(key[3:])
        if key.startswith("ig:"):
            return await self.instagram.fetch_media_by_shortcode(key[3:])
        return None

    async def download_video(
        self,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        if media.platform is Platform.TIKTOK:
            return await self.tiktok.download_video(media, dest_dir, prefer_hd=prefer_hd)
        if media.platform is Platform.INSTAGRAM:
            return await self.instagram.download_video(media, dest_dir, prefer_hd=prefer_hd)
        if media.platform is Platform.YOUTUBE:
            return await self.youtube.download_video(media, dest_dir, prefer_hd=prefer_hd)
        raise MediaUnavailableError("Эта платформа пока не поддерживается.")

    async def download_photos(self, media: MediaItem, dest_dir: Path) -> DownloadedPhotos:
        if media.platform is Platform.TIKTOK:
            return await self.tiktok.download_photos(media, dest_dir)
        if media.platform is Platform.INSTAGRAM:
            return await self.instagram.download_photos(media, dest_dir)
        raise MediaUnavailableError("Скачивание фото-альбомов не поддерживается для этой платформы.")

    async def download_carousel(self, media: MediaItem, dest_dir: Path) -> DownloadedCarousel:
        if media.platform is Platform.INSTAGRAM:
            return await self.instagram.download_carousel(media, dest_dir)
        raise MediaUnavailableError("Скачивание смешанных каруселей не поддерживается для этой платформы.")

    async def download_audio(
        self,
        *,
        platform: Platform,
        source_url: str,
        dest_dir: Path,
        music_url: str | None = None,
        title: str | None = None,
        performer: str | None = None,
    ) -> DownloadedAudio:
        if platform is Platform.TIKTOK:
            if not music_url:
                raise MediaUnavailableError("Ссылка на аудиодорожку TikTok недоступна.")
            return await self.tiktok.download_audio(
                music_url, dest_dir, title=title, performer=performer
            )
        if platform is Platform.YOUTUBE:
            return await self.youtube.download_audio(
                source_url, dest_dir, title=title, performer=performer
            )
        if platform is Platform.INSTAGRAM:
            return await self.instagram.download_audio(
                source_url, dest_dir, title=title, performer=performer
            )
        raise MediaUnavailableError("Извлечение аудио не поддерживается для этой платформы.")
