from __future__ import annotations

import asyncio
import logging
import uuid
from pathlib import Path
from typing import Any

import aiohttp
import yt_dlp

from app.services.cookies import detect_js_runtimes, temporary_cookiefile
from app.services.models import (
    DownloadedAudio,
    DownloadedVideo,
    FileTooLargeError,
    MediaAuthRequiredError,
    MediaAuthor,
    MediaDownloadError,
    MediaItem,
    MediaType,
    MediaUnavailableError,
    Platform,
)
from app.services.youtube_providers.base import (
    USER_AGENT,
    SelectedYouTubeFormat,
    YouTubeProvider,
    classify_youtube_error,
    download_thumbnail,
    is_ip_block_error,
    safe_int,
    sanitize_filename,
    select_youtube_format,
)

logger = logging.getLogger(__name__)

_YTDLP_CLIENT_PROFILES: tuple[list[str] | None, ...] = (
    None,
    ["tv", "mweb"],
)


class YtDlpYouTubeProvider(YouTubeProvider):
    """Direct yt-dlp provider (ideal on residential IPs, with PROXY_URL, or with YOUTUBE_COOKIES)."""

    name = "yt-dlp"

    def __init__(
        self,
        *,
        max_telegram_file_bytes: int = int(49.5 * 1024 * 1024),
        request_timeout_seconds: int = 25,
        cookies_raw: str | None = None,
        proxy_url: str | None = None,
        ffmpeg_location: str | None = None,
    ) -> None:
        self.max_telegram_file_bytes = max_telegram_file_bytes
        self.request_timeout_seconds = request_timeout_seconds
        self.cookies_raw = cookies_raw
        self.proxy_url = proxy_url
        self._ffmpeg_location = ffmpeg_location
        self._js_runtimes = detect_js_runtimes()

    @property
    def has_ffmpeg(self) -> bool:
        return bool(self._ffmpeg_location)

    @property
    def has_clean_routing(self) -> bool:
        return bool(self.cookies_raw or self.proxy_url)

    def is_configured(self) -> bool:
        return True

    def _base_ydl_opts(
        self,
        cookie_path: Path | None,
        *,
        player_clients: list[str] | None = None,
    ) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "socket_timeout": self.request_timeout_seconds,
            "http_headers": {"User-Agent": USER_AGENT},
        }
        if self._ffmpeg_location:
            opts["ffmpeg_location"] = self._ffmpeg_location
        if self._js_runtimes:
            opts["js_runtimes"] = self._js_runtimes
        if self.proxy_url:
            opts["proxy"] = self.proxy_url
        if cookie_path is not None:
            opts["cookiefile"] = str(cookie_path)
        if player_clients:
            opts["extractor_args"] = {"youtube": {"player_client": player_clients}}
        return opts

    def _extract_info_sync(
        self,
        url: str,
        *,
        player_clients: list[str] | None = None,
    ) -> dict[str, Any]:
        with temporary_cookiefile(self.cookies_raw) as cookie_path:
            opts = self._base_ydl_opts(cookie_path, player_clients=player_clients)
            opts["skip_download"] = True
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not isinstance(info, dict):
                    raise MediaUnavailableError("Не удалось распознать видео YouTube по этой ссылке.")
                return info

    def _extract_with_cascade_sync(
        self, url: str
    ) -> tuple[dict[str, Any], list[str] | None]:
        profiles: tuple[list[str] | None, ...] = (
            (None,) if self.cookies_raw else _YTDLP_CLIENT_PROFILES
        )
        last_exc: Exception | None = None
        bot_wall_exc: Exception | None = None

        for clients in profiles:
            try:
                info = self._extract_info_sync(url, player_clients=clients)
                if info.get("formats") or info.get("url") or info.get("is_live"):
                    return info, clients
            except MediaUnavailableError:
                raise
            except Exception as exc:
                last_exc = exc
                classified = classify_youtube_error(exc)
                if isinstance(classified, MediaUnavailableError):
                    raise classified from exc
                if isinstance(classified, MediaAuthRequiredError) and bot_wall_exc is None:
                    bot_wall_exc = exc
                logger.warning(
                    "yt-dlp YouTube fetch (%s) failed for %s: %s",
                    clients or "default",
                    url,
                    exc,
                )
                if is_ip_block_error(exc):
                    break

        raise bot_wall_exc or last_exc or MediaDownloadError("yt-dlp extraction failed")

    async def fetch_media(
        self,
        session: aiohttp.ClientSession,
        video_id: str | None,
        canonical_url: str,
    ) -> MediaItem | None:
        info, winning_clients = await asyncio.to_thread(
            self._extract_with_cascade_sync, canonical_url
        )
        if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
            raise MediaUnavailableError(
                "Прямые эфиры и запланированные трансляции YouTube нельзя скачать до их завершения."
            )

        vid = str(info.get("id") or "") or video_id
        channel = (info.get("channel") or info.get("uploader") or "").strip() or None
        uploader_id = str(info.get("uploader_id") or "").lstrip("@").strip() or None
        title = (info.get("title") or "").strip()
        webpage = info.get("webpage_url") or canonical_url

        media = MediaItem(
            source_url=webpage,
            media_type=MediaType.VIDEO,
            platform=Platform.YOUTUBE,
            video_id=vid,
            title=title,
            author=MediaAuthor(
                unique_id=uploader_id,
                nickname=channel,
                fallback_name="YouTube",
            ),
            duration=safe_int(info.get("duration")),
            supports_audio_extraction=True,
            music_title=title[:64] if title else "YouTube Audio",
            music_author=channel or uploader_id or "YouTube",
            cover_url=info.get("thumbnail"),
            play_count=safe_int(info.get("view_count")),
            like_count=safe_int(info.get("like_count")),
            width=safe_int(info.get("width")),
            height=safe_int(info.get("height")),
            provider=self.name,
        )
        media._provider_formats = info.get("formats") or []  # type: ignore[attr-defined]
        media._yt_client_profile = winning_clients  # type: ignore[attr-defined]
        return media

    def _download_video_sync(
        self,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool,
    ) -> tuple[Path, SelectedYouTubeFormat, dict[str, Any]]:
        formats: list[dict[str, Any]] = getattr(media, "_provider_formats", None) or []
        client_profile: list[str] | None = getattr(media, "_yt_client_profile", None)
        if not formats:
            info, client_profile = self._extract_with_cascade_sync(media.source_url)
            formats = info.get("formats") or []
            if media.duration is None:
                media.duration = safe_int(info.get("duration"))

        selected = select_youtube_format(
            formats,
            duration=media.duration,
            max_bytes=self.max_telegram_file_bytes,
            prefer_hd=prefer_hd,
            has_ffmpeg=self.has_ffmpeg,
        )
        if selected is None:
            raise FileTooLargeError(
                "Видео YouTube превышает лимит Telegram (50 МБ) даже в минимальном качестве.",
                direct_url=media.source_url,
                media=media,
                can_fallback_audio=True,
            )

        file_stem = f"yt_{uuid.uuid4().hex}"
        outtmpl = str(dest_dir / f"{file_stem}.%(ext)s")

        with temporary_cookiefile(self.cookies_raw) as cookie_path:
            opts = self._base_ydl_opts(cookie_path, player_clients=client_profile)
            opts.update(
                {
                    "format": selected.format_selector,
                    "outtmpl": outtmpl,
                    "max_filesize": self.max_telegram_file_bytes,
                }
            )
            if self.has_ffmpeg:
                opts["merge_output_format"] = "mp4"

            with yt_dlp.YoutubeDL(opts) as ydl:
                dl_info = ydl.extract_info(media.source_url, download=True)
                prepared = Path(ydl.prepare_filename(dl_info))

        file_path = prepared
        if not file_path.exists():
            mp4_candidate = prepared.with_suffix(".mp4")
            if mp4_candidate.exists():
                file_path = mp4_candidate
            else:
                matches = sorted(
                    (
                        p
                        for p in dest_dir.glob(f"{file_stem}.*")
                        if p.suffix.lower() not in {".part", ".ytdl"}
                    ),
                    key=lambda p: p.stat().st_size,
                    reverse=True,
                )
                if not matches:
                    raise FileTooLargeError(
                        "Видео YouTube превышает лимит Telegram (50 МБ).",
                        direct_url=media.source_url,
                        media=media,
                        can_fallback_audio=True,
                    )
                file_path = matches[0]

        size_bytes = file_path.stat().st_size
        if size_bytes > self.max_telegram_file_bytes:
            file_path.unlink(missing_ok=True)
            raise FileTooLargeError(
                "Видео YouTube превышает лимит Telegram (50 МБ).",
                direct_url=media.source_url,
                size_bytes=size_bytes,
                media=media,
                can_fallback_audio=True,
            )
        return file_path, selected, dl_info if isinstance(dl_info, dict) else {}

    async def download_video(
        self,
        session: aiohttp.ClientSession,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        file_path, selected, dl_info = await asyncio.to_thread(
            self._download_video_sync, media, dest_dir, prefer_hd=prefer_hd
        )
        width = safe_int(dl_info.get("width")) or media.width
        height = safe_int(dl_info.get("height")) or selected.height or media.height
        media.width = width
        media.height = height
        quality_label = f"{height}p" if height else ("HD" if selected.is_hd else "SD")
        thumb_path = await download_thumbnail(session, media.cover_url, dest_dir)
        return DownloadedVideo(
            file_path=file_path,
            media=media,
            is_hd=selected.is_hd,
            size_bytes=file_path.stat().st_size,
            thumbnail_path=thumb_path,
            used_quality_fallback=selected.used_quality_fallback,
            quality_label=quality_label,
        )

    def _download_audio_sync(
        self,
        source_url: str,
        dest_dir: Path,
        *,
        title: str | None,
        performer: str | None,
    ) -> DownloadedAudio:
        safe_title = (title or "YouTube Audio").strip()
        safe_performer = (performer or "YouTube").strip()
        file_stem = f"{sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}"
        outtmpl = str(dest_dir / f"{file_stem}.%(ext)s")

        with temporary_cookiefile(self.cookies_raw) as cookie_path:
            opts = self._base_ydl_opts(cookie_path)
            opts.update(
                {
                    "format": "bestaudio[protocol^=http][protocol!*=m3u8][ext=m4a]/bestaudio[protocol^=http]/bestaudio/best",
                    "outtmpl": outtmpl,
                    "max_filesize": self.max_telegram_file_bytes,
                }
            )
            if self.has_ffmpeg:
                opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ]

            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(source_url, download=True)

        if isinstance(info, dict):
            if not title and info.get("title"):
                safe_title = str(info["title"]).strip()
            if not performer and (info.get("channel") or info.get("uploader")):
                safe_performer = str(info.get("channel") or info.get("uploader")).strip()

        matches = sorted(
            (
                p
                for p in dest_dir.glob(f"{file_stem}.*")
                if p.suffix.lower() not in {".part", ".ytdl"}
            ),
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        if not matches:
            raise FileTooLargeError(
                "Аудиофайл превышает ограничение Telegram (50 МБ).",
                direct_url=source_url,
            )

        audio_path = matches[0]
        size_bytes = audio_path.stat().st_size
        if size_bytes > self.max_telegram_file_bytes:
            audio_path.unlink(missing_ok=True)
            raise FileTooLargeError(
                "Аудиофайл превышает ограничение Telegram (50 МБ).",
                direct_url=source_url,
                size_bytes=size_bytes,
            )

        return DownloadedAudio(
            file_path=audio_path,
            title=safe_title[:64],
            performer=safe_performer[:64],
            size_bytes=size_bytes,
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
        return await asyncio.to_thread(
            self._download_audio_sync,
            source_url,
            dest_dir,
            title=title,
            performer=performer,
        )
