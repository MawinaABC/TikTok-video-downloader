from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

import aiohttp

from app.services.models import (
    DownloadedAudio,
    DownloadedVideo,
    FileTooLargeError,
    MediaAuthor,
    MediaDownloadError,
    MediaItem,
    MediaType,
    Platform,
)
from app.services.youtube_providers.base import (
    YouTubeProvider,
    download_thumbnail,
    fetch_youtube_oembed,
    sanitize_filename,
    stream_url_to_file,
)

logger = logging.getLogger(__name__)


class CobaltYouTubeProvider(YouTubeProvider):
    """Self-hosted or private Cobalt API v10+ provider (ready-muxed MP4/MP3, zero FFmpeg)."""

    name = "cobalt"

    def __init__(
        self,
        *,
        api_url: str | None,
        api_key: str | None = None,
        max_telegram_file_bytes: int = int(49.5 * 1024 * 1024),
        request_timeout_seconds: int = 20,
        download_timeout_seconds: int = 120,
    ) -> None:
        self.api_url = (api_url or "").strip().rstrip("/") or None
        self.api_key = (api_key or "").strip() or None
        self.max_telegram_file_bytes = max_telegram_file_bytes
        self.request_timeout_seconds = request_timeout_seconds
        self.download_timeout_seconds = download_timeout_seconds

    def is_configured(self) -> bool:
        return bool(self.api_url)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Api-Key {self.api_key}"
        return headers

    async def _request_cobalt(
        self,
        session: aiohttp.ClientSession,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        if not self.api_url:
            return None
        timeout = aiohttp.ClientTimeout(total=self.request_timeout_seconds)
        try:
            async with session.post(
                self.api_url,
                json=payload,
                headers=self._headers(),
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    logger.warning(
                        "Cobalt API returned HTTP %d for %s", resp.status, payload.get("url")
                    )
                    return None
                data = await resp.json(content_type=None)
                if not isinstance(data, dict):
                    return None
                if data.get("status") in {"tunnel", "redirect"} and data.get("url"):
                    return data
                logger.warning(
                    "Cobalt API unexpected status=%s error=%s",
                    data.get("status"),
                    data.get("error"),
                )
                return None
        except Exception as exc:
            logger.warning("Cobalt API request failed: %s", exc)
            return None

    async def fetch_media(
        self,
        session: aiohttp.ClientSession,
        video_id: str | None,
        canonical_url: str,
    ) -> MediaItem | None:
        if not self.is_configured():
            return None

        hd_resp = await self._request_cobalt(
            session,
            {
                "url": canonical_url,
                "videoQuality": "720",
                "youtubeVideoCodec": "h264",
                "filenameStyle": "basic",
            },
        )
        if hd_resp is None:
            return None

        oembed = await fetch_youtube_oembed(session, canonical_url)
        title = oembed.title if oembed else "YouTube Video"
        author_name = oembed.author_name if oembed else "YouTube"
        cover = oembed.thumbnail_url if oembed else None

        return MediaItem(
            source_url=canonical_url,
            media_type=MediaType.VIDEO,
            platform=Platform.YOUTUBE,
            video_id=video_id,
            title=title,
            author=MediaAuthor(nickname=author_name, fallback_name="YouTube"),
            hd_video_url=str(hd_resp["url"]),
            supports_audio_extraction=True,
            music_title=title[:64],
            music_author=author_name,
            cover_url=cover,
            provider=self.name,
        )

    async def download_video(
        self,
        session: aiohttp.ClientSession,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        quality_order = [("720", True), ("480", False), ("360", False)] if prefer_hd else [("480", False), ("360", False)]
        last_large_err: FileTooLargeError | None = None
        used_fallback = False

        for idx, (quality, is_hd) in enumerate(quality_order):
            if idx == 0 and prefer_hd and media.hd_video_url:
                stream_url = media.hd_video_url
            else:
                resp = await self._request_cobalt(
                    session,
                    {
                        "url": media.source_url,
                        "videoQuality": quality,
                        "youtubeVideoCodec": "h264",
                        "filenameStyle": "basic",
                    },
                )
                if resp is None:
                    continue
                stream_url = str(resp["url"])

            out_path = dest_dir / f"yt_cobalt_{uuid.uuid4().hex}.mp4"
            try:
                size_bytes = await stream_url_to_file(
                    session,
                    stream_url,
                    out_path,
                    max_bytes=self.max_telegram_file_bytes,
                    timeout_seconds=self.download_timeout_seconds,
                    media=media,
                )
                thumb_path = await download_thumbnail(session, media.cover_url, dest_dir)
                return DownloadedVideo(
                    file_path=out_path,
                    media=media,
                    is_hd=is_hd,
                    size_bytes=size_bytes,
                    thumbnail_path=thumb_path,
                    used_quality_fallback=used_fallback,
                    quality_label=f"{quality}p",
                )
            except FileTooLargeError as exc:
                last_large_err = exc
                used_fallback = True
                continue

        if last_large_err is not None:
            raise last_large_err
        raise MediaDownloadError("Не удалось скачать видео через Cobalt API.")

    async def download_audio(
        self,
        session: aiohttp.ClientSession,
        video_id: str | None,
        source_url: str,
        dest_dir: Path,
        *,
        title: str | None = None,
        performer: str | None = None,
    ) -> DownloadedAudio | None:
        if not self.is_configured():
            return None

        resp = await self._request_cobalt(
            session,
            {
                "url": source_url,
                "downloadMode": "audio",
                "audioFormat": "mp3",
                "audioBitrate": "192",
                "filenameStyle": "basic",
            },
        )
        if resp is None:
            return None

        safe_title = (title or "YouTube Audio").strip()
        safe_performer = (performer or "YouTube").strip()
        out_path = dest_dir / f"{sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}.mp3"
        size_bytes = await stream_url_to_file(
            session,
            str(resp["url"]),
            out_path,
            max_bytes=self.max_telegram_file_bytes,
            timeout_seconds=self.download_timeout_seconds,
        )
        return DownloadedAudio(
            file_path=out_path,
            title=safe_title[:64],
            performer=safe_performer[:64],
            size_bytes=size_bytes,
        )
