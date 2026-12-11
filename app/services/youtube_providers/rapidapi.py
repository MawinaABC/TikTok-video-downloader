from __future__ import annotations

import asyncio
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
    MediaUnavailableError,
    Platform,
)
from app.services.youtube_providers.base import (
    YouTubeProvider,
    build_ffmpeg_mux_args,
    download_thumbnail,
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


class RapidAPIYouTubeProvider(YouTubeProvider):
    """External RapidAPI YouTube extractor (zero direct requests from Render IP to YouTube)."""

    name = "rapidapi"

    def __init__(
        self,
        *,
        api_key: str | None,
        api_host: str = "ytstream-download-youtube-videos.p.rapidapi.com",
        max_telegram_file_bytes: int = int(49.5 * 1024 * 1024),
        request_timeout_seconds: int = 20,
        download_timeout_seconds: int = 120,
        ffmpeg_location: str | None = None,
    ) -> None:
        self.api_key = (api_key or "").strip() or None
        self.api_host = api_host.strip()
        self.max_telegram_file_bytes = max_telegram_file_bytes
        self.request_timeout_seconds = request_timeout_seconds
        self.download_timeout_seconds = download_timeout_seconds
        self._ffmpeg_location = ffmpeg_location

    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_host)

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "x-rapidapi-key": self.api_key or "",
            "x-rapidapi-host": self.api_host,
            "Accept": "application/json",
        }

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

    async def fetch_media(
        self,
        session: aiohttp.ClientSession,
        video_id: str | None,
        canonical_url: str,
    ) -> MediaItem | None:
        if not self.is_configured() or not video_id:
            return None

        endpoint = f"https://{self.api_host}/dl"
        timeout = aiohttp.ClientTimeout(total=self.request_timeout_seconds)
        try:
            async with session.get(
                endpoint,
                params={"id": video_id},
                headers=self._headers,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    logger.warning(
                        "RapidAPI YouTube returned HTTP %d for %s", resp.status, video_id
                    )
                    return None
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.warning("RapidAPI YouTube request failed for %s: %s", video_id, exc)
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
            logger.warning("RapidAPI YouTube status=%s msg=%s for %s", status, err_msg, video_id)
            return None

        if data.get("isLiveContent") and data.get("isLive"):
            raise MediaUnavailableError(
                "Прямые эфиры YouTube нельзя скачать до их завершения."
            )

        formats = self._parse_formats(data)
        if not formats:
            logger.warning("RapidAPI YouTube returned 0 playable formats for %s", video_id)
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

    async def download_video(
        self,
        session: aiohttp.ClientSession,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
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
                    ),
                    stream_url_to_file(
                        session,
                        aud_fmt["url"],
                        a_tmp,
                        max_bytes=self.max_telegram_file_bytes,
                        timeout_seconds=self.download_timeout_seconds,
                        media=media,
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
        media = await self.fetch_media(session, video_id, source_url)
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
