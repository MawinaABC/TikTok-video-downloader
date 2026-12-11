from __future__ import annotations

import asyncio
import logging
import time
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

_INVIDIOUS_REGISTRY_URL = "https://api.invidious.io/instances.json?sort_by=health"
_DEFAULT_INVIDIOUS_MIRRORS: tuple[str, ...] = (
    "https://yt.chocolatemoo53.com",
)


class InvidiousYouTubeProvider(YouTubeProvider):
    """Best-effort public Invidious API fallback with explicit HTTP status logging."""

    name = "invidious"

    def __init__(
        self,
        *,
        max_telegram_file_bytes: int = int(49.5 * 1024 * 1024),
        download_timeout_seconds: int = 120,
        ffmpeg_location: str | None = None,
    ) -> None:
        self.max_telegram_file_bytes = max_telegram_file_bytes
        self.download_timeout_seconds = download_timeout_seconds
        self._ffmpeg_location = ffmpeg_location
        self._registry_cache: tuple[float, list[str]] = (0.0, [])

    def is_configured(self) -> bool:
        return True

    async def _get_mirrors(self, session: aiohttp.ClientSession) -> list[str]:
        now = time.monotonic()
        cached_at, cached = self._registry_cache
        if cached and now - cached_at < 1800:
            return cached

        mirrors: list[str] = []
        try:
            timeout = aiohttp.ClientTimeout(total=8)
            async with session.get(_INVIDIOUS_REGISTRY_URL, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, list):
                        for item in data:
                            if not isinstance(item, list) or len(item) < 2:
                                continue
                            meta = item[1]
                            if not isinstance(meta, dict):
                                continue
                            if meta.get("type") == "https" and meta.get("api") and meta.get("uri"):
                                uri = str(meta["uri"]).rstrip("/")
                                if uri.startswith("https://") and uri not in mirrors:
                                    mirrors.append(uri)
                                if len(mirrors) >= 4:
                                    break
                else:
                    logger.warning("Invidious registry returned HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Could not refresh Invidious registry: %s", exc)

        for default_uri in _DEFAULT_INVIDIOUS_MIRRORS:
            if default_uri not in mirrors:
                mirrors.append(default_uri)

        self._registry_cache = (now, mirrors)
        return mirrors

    async def _probe_one(
        self,
        session: aiohttp.ClientSession,
        base: str,
        video_id: str,
        canonical_url: str,
    ) -> MediaItem | None:
        timeout = aiohttp.ClientTimeout(total=14)
        try:
            async with session.get(f"{base}/api/v1/videos/{video_id}", timeout=timeout) as resp:
                if resp.status != 200:
                    logger.warning(
                        "Invidious mirror %s returned HTTP %d for %s",
                        base,
                        resp.status,
                        video_id,
                    )
                    return None
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.warning("Invidious mirror %s failed for %s: %s", base, video_id, exc)
            return None

        if not isinstance(data, dict) or data.get("error"):
            logger.warning(
                "Invidious mirror %s API error for %s: %s",
                base,
                video_id,
                data.get("error") if isinstance(data, dict) else "invalid json",
            )
            return None

        if data.get("liveNow") or data.get("isUpcoming"):
            raise MediaUnavailableError(
                "Прямые эфиры и запланированные трансляции YouTube нельзя скачать до их завершения."
            )

        formats: list[dict[str, Any]] = []
        for idx, st in enumerate(data.get("formatStreams") or []):
            if not isinstance(st, dict) or not st.get("url"):
                continue
            ftype = str(st.get("type") or "").lower()
            formats.append(
                {
                    "format_id": f"inv_p_{idx}",
                    "url": st["url"],
                    "itag": st.get("itag"),
                    "protocol": "https",
                    "ext": "mp4" if "mp4" in ftype else "webm",
                    "vcodec": "avc1" if "avc" in ftype or "mp4" in ftype else "vp9",
                    "acodec": "mp4a.40.2",
                    "height": parse_height(st.get("qualityLabel") or st.get("quality")),
                    "tbr": (float(st.get("bitrate") or 0) / 1000.0) or None,
                    "filesize": safe_int(st.get("clen")),
                }
            )
        for idx, st in enumerate(data.get("adaptiveFormats") or []):
            if not isinstance(st, dict) or not st.get("url"):
                continue
            ftype = str(st.get("type") or "").lower()
            if ftype.startswith("video/"):
                formats.append(
                    {
                        "format_id": f"inv_v_{idx}",
                        "url": st["url"],
                        "itag": st.get("itag"),
                        "protocol": "https",
                        "ext": "mp4" if "mp4" in ftype else "webm",
                        "vcodec": (
                            "avc1"
                            if "avc" in ftype
                            else ("av01" if "av01" in ftype else "vp9")
                        ),
                        "acodec": "none",
                        "height": parse_height(st.get("qualityLabel") or st.get("resolution")),
                        "tbr": (float(st.get("bitrate") or 0) / 1000.0) or None,
                        "filesize": safe_int(st.get("clen")),
                    }
                )
            elif ftype.startswith("audio/"):
                formats.append(
                    {
                        "format_id": f"inv_a_{idx}",
                        "url": st["url"],
                        "itag": st.get("itag"),
                        "protocol": "https",
                        "ext": "m4a" if "mp4" in ftype else "webm",
                        "vcodec": "none",
                        "acodec": "mp4a.40.2" if "mp4" in ftype else "opus",
                        "abr": (float(st.get("bitrate") or 0) / 1000.0) or None,
                        "filesize": safe_int(st.get("clen")),
                    }
                )

        if not formats:
            logger.warning("Invidious mirror %s returned 0 formats for %s", base, video_id)
            return None

        title = str(data.get("title") or "").strip()
        author_name = str(data.get("author") or "").strip() or None
        thumbs = data.get("videoThumbnails") or []
        cover = thumbs[0].get("url") if thumbs and isinstance(thumbs[0], dict) else None
        media = MediaItem(
            source_url=canonical_url,
            media_type=MediaType.VIDEO,
            platform=Platform.YOUTUBE,
            video_id=video_id,
            title=title,
            author=MediaAuthor(nickname=author_name, fallback_name="YouTube"),
            duration=safe_int(data.get("lengthSeconds")),
            supports_audio_extraction=True,
            music_title=title[:64] if title else "YouTube Audio",
            music_author=author_name or "YouTube",
            cover_url=cover,
            play_count=safe_int(data.get("viewCount")),
            like_count=safe_int(data.get("likeCount")),
            provider=self.name,
        )
        media._provider_formats = formats  # type: ignore[attr-defined]
        media._mirror_base = base  # type: ignore[attr-defined]
        return media

    async def fetch_media(
        self,
        session: aiohttp.ClientSession,
        video_id: str | None,
        canonical_url: str,
    ) -> MediaItem | None:
        if not video_id:
            return None
        mirrors = await self._get_mirrors(session)
        tasks = [
            asyncio.create_task(self._probe_one(session, b, video_id, canonical_url))
            for b in mirrors[:4]
        ]
        try:
            for finished in asyncio.as_completed(tasks):
                try:
                    item = await finished
                except MediaUnavailableError:
                    raise
                except Exception:
                    continue
                if isinstance(item, MediaItem):
                    return item
            return None
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def download_video(
        self,
        session: aiohttp.ClientSession,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        formats: list[dict[str, Any]] = getattr(media, "_provider_formats", None) or []
        mirror_base: str | None = getattr(media, "_mirror_base", None)
        # Cap public mirror downloads at 720p for faster transfers on Render Free Tier
        selected = select_youtube_format(
            formats,
            duration=media.duration,
            max_bytes=self.max_telegram_file_bytes,
            prefer_hd=prefer_hd,
            has_ffmpeg=bool(self._ffmpeg_location),
            max_height_cap=720,
        )
        if selected is None:
            raise FileTooLargeError(
                "Видео YouTube превышает лимит Telegram (50 МБ) даже в минимальном качестве.",
                direct_url=media.source_url,
                media=media,
                can_fallback_audio=True,
            )

        by_id = {str(f["format_id"]): f for f in formats if f.get("format_id")}
        out_path = dest_dir / f"yt_inv_{uuid.uuid4().hex}.mp4"

        if "+" in selected.format_selector:
            vid_id, aud_id = selected.format_selector.split("+", 1)
            vid_fmt = by_id.get(vid_id)
            aud_fmt = by_id.get(aud_id)
            if not vid_fmt or not aud_fmt:
                raise MediaDownloadError("Не удалось получить URL потоков от зеркала Invidious.")
            v_tmp = dest_dir / f"iv_{uuid.uuid4().hex}.{vid_fmt.get('ext') or 'mp4'}"
            a_tmp = dest_dir / f"ia_{uuid.uuid4().hex}.{aud_fmt.get('ext') or 'm4a'}"
            try:
                await asyncio.gather(
                    stream_url_to_file(
                        session,
                        vid_fmt["url"],
                        v_tmp,
                        max_bytes=self.max_telegram_file_bytes,
                        timeout_seconds=self.download_timeout_seconds,
                        media=media,
                        mirror_base=mirror_base,
                        itag=vid_fmt.get("itag"),
                    ),
                    stream_url_to_file(
                        session,
                        aud_fmt["url"],
                        a_tmp,
                        max_bytes=self.max_telegram_file_bytes,
                        timeout_seconds=self.download_timeout_seconds,
                        media=media,
                        mirror_base=mirror_base,
                        itag=aud_fmt.get("itag"),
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
                raise MediaDownloadError("Не удалось получить URL видеопотока от зеркала Invidious.")
            await stream_url_to_file(
                session,
                prog_fmt["url"],
                out_path,
                max_bytes=self.max_telegram_file_bytes,
                timeout_seconds=self.download_timeout_seconds,
                media=media,
                mirror_base=mirror_base,
                itag=prog_fmt.get("itag"),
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
        if not video_id:
            return None
        media = await self.fetch_media(session, video_id, source_url)
        if media is None:
            return None
        formats: list[dict[str, Any]] = getattr(media, "_provider_formats", None) or []
        mirror_base: str | None = getattr(media, "_mirror_base", None)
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
            mirror_base=mirror_base,
            itag=chosen.get("itag"),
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
