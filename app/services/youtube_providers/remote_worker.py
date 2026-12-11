from __future__ import annotations

import logging
import uuid
from pathlib import Path
from urllib.parse import quote

import aiohttp

from app.services.models import (
    DownloadedAudio,
    DownloadedVideo,
    MediaAuthor,
    MediaItem,
    MediaType,
    MediaUnavailableError,
    Platform,
)
from app.services.youtube_providers.base import (
    YouTubeProvider,
    download_thumbnail,
    safe_int,
    sanitize_filename,
    stream_url_to_file,
)

logger = logging.getLogger(__name__)


class RemoteWorkerYouTubeProvider(YouTubeProvider):
    """Delegates YouTube extraction/download to a clean-IP HTTP worker service."""

    name = "remote_worker"

    def __init__(
        self,
        *,
        worker_url: str | None,
        worker_token: str | None = None,
        max_telegram_file_bytes: int = int(49.5 * 1024 * 1024),
        request_timeout_seconds: int = 20,
        download_timeout_seconds: int = 180,
    ) -> None:
        self.worker_url = (worker_url or "").strip().rstrip("/") or None
        self.worker_token = (worker_token or "").strip() or None
        self.max_telegram_file_bytes = max_telegram_file_bytes
        self.request_timeout_seconds = request_timeout_seconds
        self.download_timeout_seconds = download_timeout_seconds

    def is_configured(self) -> bool:
        return bool(self.worker_url)

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.worker_token:
            headers["Authorization"] = f"Bearer {self.worker_token}"
        return headers

    async def fetch_media(
        self,
        session: aiohttp.ClientSession,
        video_id: str | None,
        canonical_url: str,
    ) -> MediaItem | None:
        if not self.is_configured() or not self.worker_url:
            return None

        timeout = aiohttp.ClientTimeout(total=self.request_timeout_seconds)
        try:
            async with session.get(
                f"{self.worker_url}/info",
                params={"url": canonical_url},
                headers=self._headers(),
                timeout=timeout,
            ) as resp:
                if resp.status == 404:
                    raise MediaUnavailableError("Видео YouTube недоступно или удалено.")
                if resp.status != 200:
                    logger.warning(
                        "Remote YouTube worker /info returned HTTP %d for %s",
                        resp.status,
                        canonical_url,
                    )
                    return None
                data = await resp.json(content_type=None)
        except MediaUnavailableError:
            raise
        except Exception as exc:
            logger.warning("Remote YouTube worker /info failed: %s", exc)
            return None

        if not isinstance(data, dict):
            return None

        title = str(data.get("title") or "").strip()
        author_name = str(data.get("author") or "").strip() or None
        return MediaItem(
            source_url=canonical_url,
            media_type=MediaType.VIDEO,
            platform=Platform.YOUTUBE,
            video_id=str(data.get("id") or video_id or "") or None,
            title=title,
            author=MediaAuthor(nickname=author_name, fallback_name="YouTube"),
            duration=safe_int(data.get("duration")),
            supports_audio_extraction=True,
            music_title=title[:64] if title else "YouTube Audio",
            music_author=author_name or "YouTube",
            cover_url=data.get("thumbnail"),
            play_count=safe_int(data.get("view_count")),
            like_count=safe_int(data.get("like_count")),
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
        assert self.worker_url is not None
        out_path = dest_dir / f"yt_worker_{uuid.uuid4().hex}.mp4"
        hd_flag = "1" if prefer_hd else "0"
        dl_url = f"{self.worker_url}/video?url={quote(media.source_url, safe='')}&hd={hd_flag}"
        size_bytes = await stream_url_to_file(
            session,
            dl_url,
            out_path,
            max_bytes=self.max_telegram_file_bytes,
            timeout_seconds=self.download_timeout_seconds,
            headers=self._headers(),
            media=media,
        )
        thumb_path = await download_thumbnail(session, media.cover_url, dest_dir)
        return DownloadedVideo(
            file_path=out_path,
            media=media,
            is_hd=prefer_hd,
            size_bytes=size_bytes,
            thumbnail_path=thumb_path,
            quality_label="HD" if prefer_hd else "SD",
        )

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
        if not self.is_configured() or not self.worker_url:
            return None
        safe_title = (title or "YouTube Audio").strip()
        safe_performer = (performer or "YouTube").strip()
        out_path = dest_dir / f"{sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}.mp3"
        dl_url = f"{self.worker_url}/audio?url={quote(source_url, safe='')}"
        size_bytes = await stream_url_to_file(
            session,
            dl_url,
            out_path,
            max_bytes=self.max_telegram_file_bytes,
            timeout_seconds=self.download_timeout_seconds,
            headers=self._headers(),
        )
        return DownloadedAudio(
            file_path=out_path,
            title=safe_title[:64],
            performer=safe_performer[:64],
            size_bytes=size_bytes,
        )
