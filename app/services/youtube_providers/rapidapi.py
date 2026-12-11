from __future__ import annotations

import asyncio
import logging
import re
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
    MediaUnavailableError,
    Platform,
)
from app.services.youtube_providers.base import (
    YouTubeProvider,
    build_ffmpeg_mux_args,
    download_thumbnail,
    fetch_youtube_oembed,
    is_aac,
    parse_height,
    run_ffmpeg_sync,
    safe_int,
    sanitize_filename,
    select_youtube_format,
    stream_url_to_file,
    transcode_audio_to_mp3,
)

logger = logging.getLogger(__name__)

# Default RapidAPI host ("Download All in One!" / FastSaver): returns proxied CDN URLs
# (non-googlevideo.com) with ready-muxed MP4 & MP3 so datacenter IPs (e.g. Render) never hit 403.
DEFAULT_RAPIDAPI_YOUTUBE_HOST = (
    "instagram-downloader-download-instagram-videos-stories1.p.rapidapi.com"
)

_UNAVAILABLE_TOKENS = (
    "private",
    "unavailable",
    "removed",
    "not found",
    "deleted",
    "copyright",
    "age",
    "members-only",
)
_LIVE_TOKENS = ("live", "livestream", "upcoming", "premiering")
_FORMAT_RETRY_TOKENS = ("format", "quality", "resolution", "not available")


def _parse_fastsaver_filename(filename: str) -> tuple[str, str | None]:
    """Parse 'Video Title - Channel Name (720p, h264).mp4' into (title, author)."""
    stem = re.sub(r"\.(mp4|mp3|webm|m4a)$", "", filename.strip(), flags=re.IGNORECASE)
    stem = re.sub(r"\s*\(\d{3,4}p[^)]*\)\s*$", "", stem, flags=re.IGNORECASE).strip()
    if " - " in stem:
        title_part, author_part = stem.rsplit(" - ", 1)
        return title_part.strip(), author_part.strip() or None
    return stem, None


class RapidAPIYouTubeProvider(YouTubeProvider):
    """External RapidAPI YouTube provider supporting proxied CDN APIs (FastSaver) and YTStream."""

    name = "rapidapi"

    def __init__(
        self,
        *,
        api_key: str | None,
        api_host: str = DEFAULT_RAPIDAPI_YOUTUBE_HOST,
        max_telegram_file_bytes: int = int(49.5 * 1024 * 1024),
        request_timeout_seconds: int = 90,
        download_timeout_seconds: int = 120,
        ffmpeg_location: str | None = None,
        proxy_url: str | None = None,
        base_url: str | None = None,
    ) -> None:
        self.api_key = (api_key or "").strip() or None
        self.api_host = api_host.strip()
        self.max_telegram_file_bytes = max_telegram_file_bytes
        self.request_timeout_seconds = request_timeout_seconds
        self.download_timeout_seconds = download_timeout_seconds
        self._ffmpeg_location = ffmpeg_location
        self._proxy_url = (proxy_url or "").strip() or None
        self._custom_base_url = (base_url or "").strip().rstrip("/") or None

    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_host)

    @property
    def _is_ytstream_host(self) -> bool:
        return "ytstream" in self.api_host.lower()

    @property
    def _base_url(self) -> str:
        if self._custom_base_url:
            return self._custom_base_url
        return f"https://{self.api_host}"

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "x-rapidapi-key": self.api_key or "",
            "x-rapidapi-host": self.api_host,
            "Accept": "application/json",
        }

    # ------------------------------------------------------------------
    # FastSaver ("Download All in One!") — proxied CDN MP4 & MP3 mode
    # ------------------------------------------------------------------

    async def _request_fastsaver_download(
        self,
        session: aiohttp.ClientSession,
        canonical_url: str,
        fmt: str,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Request proxied MP4/MP3 download link. Returns (payload, should_retry_lower_format)."""
        endpoint = f"{self._base_url}/youtube/download"
        timeout = aiohttp.ClientTimeout(total=max(self.request_timeout_seconds, 90))
        headers = {**self._headers, "Content-Type": "application/json"}
        try:
            async with session.post(
                endpoint,
                json={"url": canonical_url, "format": fmt},
                headers=headers,
                timeout=timeout,
            ) as resp:
                status = resp.status
                try:
                    data = await resp.json(content_type=None)
                except Exception:
                    data = None
        except Exception as exc:
            logger.warning(
                "RapidAPI FastSaver /youtube/download (%s) request failed for %s: %s",
                fmt,
                canonical_url,
                exc,
            )
            return None, False

        err_msg = ""
        if isinstance(data, dict):
            err_msg = str(
                data.get("detail") or data.get("error") or data.get("message") or ""
            ).lower()

        if status in {401, 403, 429}:
            logger.warning(
                "RapidAPI FastSaver /youtube/download (%s) returned HTTP %d: %s",
                fmt,
                status,
                err_msg or "auth/quota error",
            )
            return None, False

        if any(tok in err_msg for tok in _LIVE_TOKENS):
            raise MediaUnavailableError(
                "Прямые эфиры и запланированные трансляции YouTube нельзя скачать до их завершения."
            )
        if any(tok in err_msg for tok in _UNAVAILABLE_TOKENS):
            raise MediaUnavailableError(
                "Видео YouTube недоступно: возможно, оно приватное, удалено или с возрастным ограничением."
            )

        if (
            status != 200
            or not isinstance(data, dict)
            or not data.get("ok")
            or not data.get("download_url")
        ):
            logger.warning(
                "RapidAPI FastSaver /youtube/download (%s) failed: HTTP %d detail=%s",
                fmt,
                status,
                err_msg or "invalid response",
            )
            retry_fmt = any(tok in err_msg for tok in _FORMAT_RETRY_TOKENS)
            return None, retry_fmt

        return data, False

    def _enrich_media_from_fastsaver(self, media: MediaItem, data: dict[str, Any]) -> None:
        dur = safe_int(data.get("duration"))
        if dur and media.duration is None:
            media.duration = dur

        filename = str(data.get("filename") or "").strip()
        if filename and (not media.title or media.author.nickname is None):
            parsed_title, parsed_author = _parse_fastsaver_filename(filename)
            if not media.title and parsed_title:
                media.title = parsed_title
                media.music_title = parsed_title[:64]
            if media.author.nickname is None and parsed_author:
                media.author = MediaAuthor(nickname=parsed_author, fallback_name="YouTube")
                media.music_author = parsed_author

        thumbs = data.get("thumbnails")
        if not media.cover_url and isinstance(thumbs, dict):
            cover = thumbs.get("low") or thumbs.get("max")
            if isinstance(cover, str) and cover.strip():
                media.cover_url = cover.strip()

    async def _fetch_media_fastsaver(
        self,
        session: aiohttp.ClientSession,
        video_id: str,
        canonical_url: str,
    ) -> MediaItem:
        # Use free official YouTube oEmbed (0 RapidAPI credits, never 429-blocked on Render)
        oembed = await fetch_youtube_oembed(session, canonical_url)
        title = oembed.title if oembed else ""
        author_name = oembed.author_name if oembed else None
        cover = (
            oembed.thumbnail_url
            if oembed and oembed.thumbnail_url
            else f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        )
        return MediaItem(
            source_url=canonical_url,
            media_type=MediaType.VIDEO,
            platform=Platform.YOUTUBE,
            video_id=video_id,
            title=title,
            author=MediaAuthor(nickname=author_name, fallback_name="YouTube"),
            supports_audio_extraction=True,
            music_title=title[:64] if title else "YouTube Audio",
            music_author=author_name or "YouTube",
            cover_url=cover,
            provider=self.name,
        )

    async def _download_video_fastsaver(
        self,
        session: aiohttp.ClientSession,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool,
    ) -> DownloadedVideo:
        quality_order = (
            [("720p", True), ("480p", False), ("360p", False)]
            if prefer_hd
            else [("480p", False), ("360p", False)]
        )
        last_large_err: FileTooLargeError | None = None
        used_fallback = False

        for fmt_label, is_hd in quality_order:
            data, retry_fmt = await self._request_fastsaver_download(
                session, media.source_url, fmt_label
            )
            if data is None:
                if retry_fmt:
                    used_fallback = True
                    continue
                break

            self._enrich_media_from_fastsaver(media, data)
            out_path = dest_dir / f"yt_rapi_{uuid.uuid4().hex}.mp4"
            try:
                size_bytes = await stream_url_to_file(
                    session,
                    str(data["download_url"]),
                    out_path,
                    max_bytes=self.max_telegram_file_bytes,
                    timeout_seconds=self.download_timeout_seconds,
                    media=media,
                )
            except FileTooLargeError as exc:
                last_large_err = exc
                used_fallback = True
                continue

            if size_bytes > self.max_telegram_file_bytes:
                out_path.unlink(missing_ok=True)
                last_large_err = FileTooLargeError(
                    "Видео YouTube превышает лимит Telegram (50 МБ).",
                    direct_url=media.source_url,
                    size_bytes=size_bytes,
                    media=media,
                    can_fallback_audio=True,
                )
                used_fallback = True
                continue

            thumb_path = await download_thumbnail(session, media.cover_url, dest_dir)
            return DownloadedVideo(
                file_path=out_path,
                media=media,
                is_hd=is_hd,
                size_bytes=size_bytes,
                thumbnail_path=thumb_path,
                used_quality_fallback=used_fallback,
                quality_label=fmt_label,
            )

        if last_large_err is not None:
            raise last_large_err
        raise MediaDownloadError("Не удалось скачать видео через RapidAPI.")

    async def _download_audio_fastsaver(
        self,
        session: aiohttp.ClientSession,
        source_url: str,
        dest_dir: Path,
        *,
        title: str | None,
        performer: str | None,
    ) -> DownloadedAudio | None:
        data, _ = await self._request_fastsaver_download(session, source_url, "mp3")
        if data is None:
            return None

        parsed_title, parsed_author = _parse_fastsaver_filename(
            str(data.get("filename") or "")
        )
        safe_title = (title or parsed_title or "YouTube Audio").strip()
        safe_performer = (performer or parsed_author or "YouTube").strip()
        out_path = dest_dir / f"{sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}.mp3"

        size_bytes = await stream_url_to_file(
            session,
            str(data["download_url"]),
            out_path,
            max_bytes=self.max_telegram_file_bytes,
            timeout_seconds=self.download_timeout_seconds,
        )
        if size_bytes > self.max_telegram_file_bytes:
            out_path.unlink(missing_ok=True)
            raise FileTooLargeError(
                "Аудиофайл превышает ограничение Telegram (50 МБ).",
                direct_url=source_url,
                size_bytes=size_bytes,
            )
        return DownloadedAudio(
            file_path=out_path,
            title=safe_title[:64],
            performer=safe_performer[:64],
            size_bytes=size_bytes,
        )

    # ------------------------------------------------------------------
    # Legacy YTStream mode (ytstream-download-youtube-videos.p.rapidapi.com)
    # ------------------------------------------------------------------

    def _parse_formats(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        formats: list[dict[str, Any]] = []

        for idx, st in enumerate(payload.get("formats") or []):
            if not isinstance(st, dict) or not st.get("url"):
                continue
            mime = str(st.get("mimeType") or "").lower()
            formats.append(
                {
                    "format_id": f"rapi_p_{idx}",
                    "url": st["url"],
                    "protocol": "https",
                    "ext": "mp4" if "mp4" in mime or not mime else "webm",
                    "vcodec": "avc1" if "avc" in mime or "mp4" in mime else "vp9",
                    "acodec": "mp4a.40.2",
                    "height": parse_height(st.get("height") or st.get("qualityLabel")),
                    "tbr": (float(st.get("bitrate") or 0) / 1000.0) or None,
                    "filesize": safe_int(st.get("contentLength")),
                }
            )

        for idx, st in enumerate(payload.get("adaptiveFormats") or []):
            if not isinstance(st, dict) or not st.get("url"):
                continue
            mime = str(st.get("mimeType") or "").lower()
            if mime.startswith("video/"):
                formats.append(
                    {
                        "format_id": f"rapi_v_{idx}",
                        "url": st["url"],
                        "protocol": "https",
                        "ext": "mp4" if "mp4" in mime else "webm",
                        "vcodec": (
                            "avc1"
                            if "avc" in mime
                            else ("av01" if "av01" in mime else "vp9")
                        ),
                        "acodec": "none",
                        "height": parse_height(st.get("height") or st.get("qualityLabel")),
                        "tbr": (float(st.get("bitrate") or 0) / 1000.0) or None,
                        "filesize": safe_int(st.get("contentLength")),
                    }
                )
            elif mime.startswith("audio/"):
                formats.append(
                    {
                        "format_id": f"rapi_a_{idx}",
                        "url": st["url"],
                        "protocol": "https",
                        "ext": "m4a" if "mp4" in mime else "webm",
                        "vcodec": "none",
                        "acodec": "mp4a.40.2" if "mp4" in mime else "opus",
                        "abr": (float(st.get("bitrate") or 0) / 1000.0) or None,
                        "filesize": safe_int(st.get("contentLength")),
                    }
                )
        return formats

    async def _fetch_media_ytstream(
        self,
        session: aiohttp.ClientSession,
        video_id: str,
        canonical_url: str,
    ) -> MediaItem | None:
        endpoint = f"{self._base_url}/dl"
        timeout = aiohttp.ClientTimeout(total=min(self.request_timeout_seconds, 25))
        try:
            async with session.get(
                endpoint,
                params={"id": video_id},
                headers=self._headers,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    logger.warning(
                        "RapidAPI YTStream returned HTTP %d for %s", resp.status, video_id
                    )
                    return None
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.warning("RapidAPI YTStream request failed for %s: %s", video_id, exc)
            return None

        if not isinstance(data, dict):
            return None
        status = str(data.get("status") or "OK").upper()
        if status not in {"OK", "SUCCESS"}:
            err_msg = str(data.get("error") or data.get("msg") or "").lower()
            if any(t in err_msg for t in ("private", "unavailable", "removed")):
                raise MediaUnavailableError(
                    "Видео YouTube недоступно: возможно, оно приватное или удалено."
                )
            logger.warning("RapidAPI YTStream status=%s msg=%s for %s", status, err_msg, video_id)
            return None

        if data.get("isLiveContent") and data.get("isLive"):
            raise MediaUnavailableError(
                "Прямые эфиры YouTube нельзя скачать до их завершения."
            )

        formats = self._parse_formats(data)
        if not formats:
            logger.warning("RapidAPI YTStream returned 0 playable formats for %s", video_id)
            return None

        title = str(data.get("title") or "").strip()
        channel = str(data.get("channelTitle") or data.get("author") or "").strip() or None
        thumbs = data.get("thumbnail") or []
        cover = None
        if isinstance(thumbs, list) and thumbs:
            last_thumb = thumbs[-1]
            if isinstance(last_thumb, dict):
                cover = last_thumb.get("url")
        elif isinstance(thumbs, str):
            cover = thumbs

        media = MediaItem(
            source_url=canonical_url,
            media_type=MediaType.VIDEO,
            platform=Platform.YOUTUBE,
            video_id=video_id,
            title=title,
            author=MediaAuthor(nickname=channel, fallback_name="YouTube"),
            duration=safe_int(data.get("lengthSeconds")),
            supports_audio_extraction=True,
            music_title=title[:64] if title else "YouTube Audio",
            music_author=channel or "YouTube",
            cover_url=cover,
            play_count=safe_int(data.get("viewCount")),
            provider=self.name,
        )
        media._provider_formats = formats  # type: ignore[attr-defined]
        return media

    async def _download_video_ytstream(
        self,
        session: aiohttp.ClientSession,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool,
    ) -> DownloadedVideo:
        formats: list[dict[str, Any]] = getattr(media, "_provider_formats", None) or []
        selected = select_youtube_format(
            formats,
            duration=media.duration,
            max_bytes=self.max_telegram_file_bytes,
            prefer_hd=prefer_hd,
            has_ffmpeg=bool(self._ffmpeg_location),
        )
        if selected is None:
            raise FileTooLargeError(
                "Видео YouTube превышает лимит Telegram (50 МБ) даже в минимальном качестве.",
                direct_url=media.source_url,
                media=media,
                can_fallback_audio=True,
            )

        by_id = {str(f["format_id"]): f for f in formats if f.get("format_id")}
        out_path = dest_dir / f"yt_rapi_{uuid.uuid4().hex}.mp4"

        if "+" in selected.format_selector:
            vid_id, aud_id = selected.format_selector.split("+", 1)
            vid_fmt = by_id.get(vid_id)
            aud_fmt = by_id.get(aud_id)
            if not vid_fmt or not aud_fmt:
                raise MediaDownloadError("Не удалось получить URL потоков от RapidAPI.")
            v_tmp = dest_dir / f"rv_{uuid.uuid4().hex}.{vid_fmt.get('ext') or 'mp4'}"
            a_tmp = dest_dir / f"ra_{uuid.uuid4().hex}.{aud_fmt.get('ext') or 'm4a'}"
            try:
                await asyncio.gather(
                    stream_url_to_file(
                        session,
                        vid_fmt["url"],
                        v_tmp,
                        max_bytes=self.max_telegram_file_bytes,
                        timeout_seconds=self.download_timeout_seconds,
                        media=media,
                        proxy=self._proxy_url,
                    ),
                    stream_url_to_file(
                        session,
                        aud_fmt["url"],
                        a_tmp,
                        max_bytes=self.max_telegram_file_bytes,
                        timeout_seconds=self.download_timeout_seconds,
                        media=media,
                        proxy=self._proxy_url,
                    ),
                )
                mux_args = build_ffmpeg_mux_args(
                    v_tmp, a_tmp, out_path, audio_is_aac=selected.audio_is_aac
                )
                await asyncio.to_thread(run_ffmpeg_sync, self._ffmpeg_location, mux_args)
            finally:
                v_tmp.unlink(missing_ok=True)
                a_tmp.unlink(missing_ok=True)
        else:
            prog_fmt = by_id.get(selected.format_selector)
            if not prog_fmt:
                raise MediaDownloadError("Не удалось получить URL видеопотока от RapidAPI.")
            await stream_url_to_file(
                session,
                prog_fmt["url"],
                out_path,
                max_bytes=self.max_telegram_file_bytes,
                timeout_seconds=self.download_timeout_seconds,
                media=media,
                proxy=self._proxy_url,
            )

        size_bytes = out_path.stat().st_size
        if size_bytes > self.max_telegram_file_bytes:
            out_path.unlink(missing_ok=True)
            raise FileTooLargeError(
                "Видео YouTube превышает лимит Telegram (50 МБ).",
                direct_url=media.source_url,
                size_bytes=size_bytes,
                media=media,
                can_fallback_audio=True,
            )

        thumb_path = await download_thumbnail(session, media.cover_url, dest_dir)
        quality_label = (
            f"{selected.height}p" if selected.height else ("HD" if selected.is_hd else "SD")
        )
        return DownloadedVideo(
            file_path=out_path,
            media=media,
            is_hd=selected.is_hd,
            size_bytes=size_bytes,
            thumbnail_path=thumb_path,
            used_quality_fallback=selected.used_quality_fallback,
            quality_label=quality_label,
        )

    async def _download_audio_ytstream(
        self,
        session: aiohttp.ClientSession,
        video_id: str,
        source_url: str,
        dest_dir: Path,
        *,
        title: str | None,
        performer: str | None,
    ) -> DownloadedAudio | None:
        media = await self._fetch_media_ytstream(session, video_id, source_url)
        if media is None:
            return None
        formats: list[dict[str, Any]] = getattr(media, "_provider_formats", None) or []
        audios = [
            f
            for f in formats
            if f.get("url")
            and str(f.get("vcodec") or "none").lower() == "none"
            and str(f.get("acodec") or "none").lower() != "none"
        ]
        if not audios:
            return None
        audios.sort(
            key=lambda a: (1 if is_aac(a) else 0, float(a.get("abr") or 0.0)),
            reverse=True,
        )
        chosen = audios[0]
        safe_title = (title or media.music_title or "YouTube Audio").strip()
        safe_performer = (performer or media.music_author or "YouTube").strip()
        raw_path = (
            dest_dir
            / f"{sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}.{chosen.get('ext') or 'm4a'}"
        )
        await stream_url_to_file(
            session,
            chosen["url"],
            raw_path,
            max_bytes=self.max_telegram_file_bytes,
            timeout_seconds=self.download_timeout_seconds,
            media=media,
            proxy=self._proxy_url,
        )
        final_path = await transcode_audio_to_mp3(self._ffmpeg_location, raw_path)
        size_bytes = final_path.stat().st_size
        if size_bytes > self.max_telegram_file_bytes:
            final_path.unlink(missing_ok=True)
            raise FileTooLargeError(
                "Аудиофайл превышает ограничение Telegram (50 МБ).",
                direct_url=source_url,
                size_bytes=size_bytes,
            )
        return DownloadedAudio(
            file_path=final_path,
            title=safe_title[:64],
            performer=safe_performer[:64],
            size_bytes=size_bytes,
        )

    # ------------------------------------------------------------------
    # Public YouTubeProvider interface
    # ------------------------------------------------------------------

    async def fetch_media(
        self,
        session: aiohttp.ClientSession,
        video_id: str | None,
        canonical_url: str,
    ) -> MediaItem | None:
        if not self.is_configured() or not video_id:
            return None
        if self._is_ytstream_host:
            return await self._fetch_media_ytstream(session, video_id, canonical_url)
        return await self._fetch_media_fastsaver(session, video_id, canonical_url)

    async def download_video(
        self,
        session: aiohttp.ClientSession,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        if self._is_ytstream_host:
            return await self._download_video_ytstream(
                session, media, dest_dir, prefer_hd=prefer_hd
            )
        return await self._download_video_fastsaver(
            session, media, dest_dir, prefer_hd=prefer_hd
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
        if not self.is_configured() or not video_id:
            return None
        if self._is_ytstream_host:
            return await self._download_audio_ytstream(
                session,
                video_id,
                source_url,
                dest_dir,
                title=title,
                performer=performer,
            )
        return await self._download_audio_fastsaver(
            session,
            source_url,
            dest_dir,
            title=title,
            performer=performer,
        )
