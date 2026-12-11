from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import yt_dlp

from app.services.cookies import (
    detect_js_runtimes,
    resolve_ffmpeg_location,
    temporary_cookiefile,
)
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
from app.services.url_parser import extract_youtube_video_id

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

MAX_THUMB_BYTES = 200 * 1024
CHUNK_SIZE = 64 * 1024
CONTAINER_OVERHEAD_RATIO = 1.05


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else None
    except (TypeError, ValueError):
        return None


def _sanitize_filename(name: str, fallback: str = "youtube_audio") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "", name).strip(" .")
    return cleaned[:64] if cleaned else fallback


def _estimate_format_bytes(fmt: dict[str, Any], duration: int | None) -> int | None:
    exact = _safe_int(fmt.get("filesize"))
    if exact and exact > 0:
        return exact
    approx = _safe_int(fmt.get("filesize_approx"))
    if approx and approx > 0:
        return approx
    tbr = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if tbr and duration and duration > 0:
        try:
            est = int((float(tbr) * 1000.0 / 8.0) * duration)
            return est if est > 0 else None
        except (TypeError, ValueError):
            return None
    return None


def _is_h264(fmt: dict[str, Any]) -> bool:
    vcodec = str(fmt.get("vcodec") or "").lower()
    return "avc" in vcodec or "h264" in vcodec


def _is_aac(fmt: dict[str, Any]) -> bool:
    acodec = str(fmt.get("acodec") or "").lower()
    ext = str(fmt.get("ext") or "").lower()
    return "mp4a" in acodec or "aac" in acodec or ext == "m4a"


@dataclass(frozen=True)
class SelectedYouTubeFormat:
    format_selector: str
    height: int | None
    estimated_bytes: int | None
    is_hd: bool
    used_quality_fallback: bool
    requires_merge: bool


def select_youtube_format(
    formats: list[dict[str, Any]],
    *,
    duration: int | None,
    max_bytes: int,
    prefer_hd: bool = True,
    has_ffmpeg: bool = True,
) -> SelectedYouTubeFormat | None:
    """Pick the best MP4-compatible YouTube format estimated to fit within `max_bytes`.

    Prioritizes H.264 + AAC so FFmpeg performs zero-transcode stream copy (minimal CPU/RAM).
    Returns None if even the smallest usable video stream clearly exceeds `max_bytes`.
    """
    progressive: list[dict[str, Any]] = []
    video_only: list[dict[str, Any]] = []
    audio_only: list[dict[str, Any]] = []

    for fmt in formats:
        fmt_id = fmt.get("format_id")
        if not fmt_id:
            continue
        proto = str(fmt.get("protocol") or "").lower()
        if "m3u8" in proto or "dash" in proto and not fmt.get("url"):
            # Skip unplayable manifest-only stubs when direct HTTP streams exist
            pass

        vcodec = str(fmt.get("vcodec") or "none").lower()
        acodec = str(fmt.get("acodec") or "none").lower()
        ext = str(fmt.get("ext") or "").lower()

        has_v = vcodec != "none"
        has_a = acodec != "none"

        if has_v and has_a:
            if ext in {"mp4", "mov", ""}:
                progressive.append(fmt)
        elif has_v and not has_a:
            if ext in {"mp4", "webm", ""}:
                video_only.append(fmt)
        elif has_a and not has_v:
            audio_only.append(fmt)

    max_height_target = 1080 if prefer_hd else 480
    any_known_oversized = False

    # 1. Try adaptive DASH (video + audio) when ffmpeg is available
    if has_ffmpeg and video_only and audio_only:
        aac_audios = [a for a in audio_only if _is_aac(a)]
        audio_pool = aac_audios if aac_audios else audio_only

        # Prefer modest bitrate AAC (<= 160 kbps) to leave maximum budget for video quality
        def audio_sort_key(a: dict[str, Any]) -> tuple[int, float]:
            abr = float(a.get("abr") or a.get("tbr") or 0.0)
            within_sweet_spot = 1 if 48 <= abr <= 160 else 0
            return (within_sweet_spot, -abs(abr - 128.0))

        # Keep both preferred and smallest audio candidates
        preferred_audio = max(audio_pool, key=audio_sort_key)
        smallest_audio = min(
            audio_pool,
            key=lambda a: _estimate_format_bytes(a, duration) or int(float(a.get("abr") or a.get("tbr") or 128) * 1000),
        )
        audio_choices = [preferred_audio]
        if smallest_audio.get("format_id") != preferred_audio.get("format_id"):
            audio_choices.append(smallest_audio)

        # Rank video candidates: highest height <= target, preferring H.264 MP4
        eligible_videos = [
            v for v in video_only if (_safe_int(v.get("height")) or 0) <= max_height_target
        ]
        if not eligible_videos:
            eligible_videos = video_only

        eligible_videos.sort(
            key=lambda v: (
                _safe_int(v.get("height")) or 0,
                1 if _is_h264(v) else 0,
                1 if str(v.get("ext") or "").lower() == "mp4" else 0,
                float(v.get("tbr") or v.get("vbr") or 0.0),
            ),
            reverse=True,
        )

        highest_available_hd = any(
            (_safe_int(v.get("height")) or 0) >= 720 for v in eligible_videos
        )

        for vid in eligible_videos:
            vid_bytes = _estimate_format_bytes(vid, duration)
            vid_height = _safe_int(vid.get("height")) or 0

            for aud in audio_choices:
                aud_bytes = _estimate_format_bytes(aud, duration)
                if vid_bytes is not None and aud_bytes is not None:
                    est_total = int((vid_bytes + aud_bytes) * CONTAINER_OVERHEAD_RATIO)
                    if est_total > max_bytes:
                        any_known_oversized = True
                        continue
                else:
                    est_total = None

                is_hd = vid_height >= 720
                used_fallback = bool(prefer_hd and highest_available_hd and not is_hd and any_known_oversized)
                return SelectedYouTubeFormat(
                    format_selector=f"{vid['format_id']}+{aud['format_id']}",
                    height=vid_height or None,
                    estimated_bytes=est_total,
                    is_hd=is_hd,
                    used_quality_fallback=used_fallback,
                    requires_merge=True,
                )

    # 2. Fallback to progressive (single-stream muxed MP4) — works even without ffmpeg
    if progressive:
        progressive.sort(
            key=lambda p: (
                1 if (_safe_int(p.get("height")) or 0) <= max_height_target else 0,
                _safe_int(p.get("height")) or 0,
                1 if _is_h264(p) else 0,
                float(p.get("tbr") or 0.0),
            ),
            reverse=True,
        )
        for prog in progressive:
            est = _estimate_format_bytes(prog, duration)
            if est is not None and est > max_bytes:
                any_known_oversized = True
                continue
            height = _safe_int(prog.get("height")) or 0
            is_hd = height >= 720
            return SelectedYouTubeFormat(
                format_selector=str(prog["format_id"]),
                height=height or None,
                estimated_bytes=est,
                is_hd=is_hd,
                used_quality_fallback=bool(prefer_hd and not is_hd and any_known_oversized),
                requires_merge=False,
            )

    if any_known_oversized:
        return None

    # No format metadata had sizes (rare); let yt-dlp enforce max_filesize safely
    fallback_sel = (
        f"bestvideo[ext=mp4][vcodec^=avc1][height<={max_height_target}]+bestaudio[ext=m4a]/"
        f"best[ext=mp4][height<={max_height_target}]/best[ext=mp4]/best"
        if has_ffmpeg
        else f"best[ext=mp4][height<={max_height_target}]/best[ext=mp4]/best"
    )
    return SelectedYouTubeFormat(
        format_selector=fallback_sel,
        height=None,
        estimated_bytes=None,
        is_hd=prefer_hd,
        used_quality_fallback=False,
        requires_merge=has_ffmpeg,
    )


def _classify_ytdlp_error(exc: Exception) -> Exception:
    msg = str(exc).lower()
    if any(
        token in msg
        for token in (
            "confirm you're not a bot",
            "confirm you’re not a bot",
            "sign in to confirm",
            "cookies are needed",
            "use --cookies",
        )
    ):
        return MediaAuthRequiredError(
            "YouTube временно запросил проверку антибот-защиты для этого видео. "
            "Попробуйте повторить чуть позже."
        )
    if any(
        token in msg
        for token in (
            "private video",
            "video unavailable",
            "this video has been removed",
            "account associated with this video has been terminated",
            "members-only",
            "join this channel",
            "age-restricted",
            "sign in to confirm your age",
            "premiering",
            "live event will begin",
            "is unavailable",
            "not available in your country",
        )
    ):
        return MediaUnavailableError(
            "Видео YouTube недоступно: возможно, оно приватное, удалено, с возрастным ограничением или скрыто в этом регионе."
        )
    return MediaDownloadError(
        "Не удалось загрузить видео с YouTube. Попробуйте повторить чуть позже."
    )


class YouTubeService:
    """Downloads YouTube videos, Shorts, and MP3 audio via yt-dlp + FFmpeg."""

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
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        self.max_telegram_file_bytes = max_telegram_file_bytes
        self.request_timeout_seconds = request_timeout_seconds
        self.download_timeout_seconds = download_timeout_seconds
        self.cookies_raw = cookies_raw
        self.proxy_url = proxy_url
        self._ffmpeg_location = resolve_ffmpeg_location(ffmpeg_location)
        self._js_runtimes = detect_js_runtimes()

        self._session: aiohttp.ClientSession | None = None
        self._download_semaphore = semaphore or asyncio.Semaphore(max_concurrent_downloads)

    @property
    def has_ffmpeg(self) -> bool:
        return bool(self._ffmpeg_location)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=15, ttl_dns_cache=300)
            self._session = aiohttp.ClientSession(
                connector=connector,
                headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _base_ydl_opts(self, cookie_path: Path | None) -> dict[str, Any]:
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
        return opts

    def _extract_info_sync(self, url: str) -> dict[str, Any]:
        with temporary_cookiefile(self.cookies_raw) as cookie_path:
            opts = self._base_ydl_opts(cookie_path)
            opts["skip_download"] = True
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not isinstance(info, dict):
                    raise MediaUnavailableError("Не удалось распознать видео YouTube по этой ссылке.")
                return info

    async def fetch_media_by_id(self, video_id: str) -> MediaItem:
        clean_id = video_id.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", clean_id):
            raise MediaUnavailableError("Некорректный идентификатор видео YouTube.")
        return await self.fetch_media(f"https://www.youtube.com/watch?v={clean_id}")

    async def fetch_media(self, url: str) -> MediaItem:
        try:
            info = await asyncio.to_thread(self._extract_info_sync, url)
        except (MediaUnavailableError, MediaAuthRequiredError, MediaDownloadError):
            raise
        except yt_dlp.utils.DownloadError as exc:
            raise _classify_ytdlp_error(exc) from exc
        except Exception as exc:
            raise MediaDownloadError(
                "Не удалось получить данные видео YouTube. Попробуйте чуть позже."
            ) from exc

        if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
            raise MediaUnavailableError(
                "Прямые эфиры и запланированные трансляции YouTube нельзя скачать до их завершения."
            )

        video_id = str(info.get("id") or "") or extract_youtube_video_id(url)
        channel = (info.get("channel") or info.get("uploader") or "").strip() or None
        uploader_id = str(info.get("uploader_id") or "").lstrip("@").strip() or None

        title = (info.get("title") or "").strip()
        duration = _safe_int(info.get("duration"))
        canonical_url = info.get("webpage_url") or (
            f"https://www.youtube.com/watch?v={video_id}" if video_id else url
        )

        media = MediaItem(
            source_url=canonical_url,
            media_type=MediaType.VIDEO,
            platform=Platform.YOUTUBE,
            video_id=video_id,
            title=title,
            author=MediaAuthor(
                unique_id=uploader_id,
                nickname=channel,
                fallback_name="YouTube",
            ),
            duration=duration,
            supports_audio_extraction=True,
            music_title=title[:64] if title else "YouTube Audio",
            music_author=channel or uploader_id or "YouTube",
            cover_url=info.get("thumbnail"),
            play_count=_safe_int(info.get("view_count")),
            like_count=_safe_int(info.get("like_count")),
            width=_safe_int(info.get("width")),
            height=_safe_int(info.get("height")),
            provider="yt-dlp",
        )
        # Attach extracted formats metadata on instance to avoid a redundant round-trip during download
        media._yt_formats = info.get("formats") or []  # type: ignore[attr-defined]
        return media

    async def _download_thumbnail(self, cover_url: str | None, dest_dir: Path) -> Path | None:
        if not cover_url:
            return None
        thumb_path = dest_dir / f"yt_thumb_{uuid.uuid4().hex}.jpg"
        try:
            session = await self._get_session()
            timeout = aiohttp.ClientTimeout(total=10)
            written = 0
            async with session.get(cover_url, timeout=timeout, allow_redirects=True) as resp:
                if resp.status != 200:
                    return None
                with thumb_path.open("wb") as fh:
                    async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > MAX_THUMB_BYTES:
                            thumb_path.unlink(missing_ok=True)
                            return None
                        fh.write(chunk)
            return thumb_path if written >= 512 else None
        except Exception:
            thumb_path.unlink(missing_ok=True)
            return None

    def _download_video_sync(
        self,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool,
    ) -> tuple[Path, SelectedYouTubeFormat, dict[str, Any]]:
        formats: list[dict[str, Any]] = getattr(media, "_yt_formats", None) or []
        if not formats:
            info = self._extract_info_sync(media.source_url)
            formats = info.get("formats") or []
            if media.duration is None:
                media.duration = _safe_int(info.get("duration"))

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
            opts = self._base_ydl_opts(cookie_path)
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
            # After merge_output_format="mp4", extension becomes .mp4
            mp4_candidate = prepared.with_suffix(".mp4")
            if mp4_candidate.exists():
                file_path = mp4_candidate
            else:
                matches = sorted(
                    (p for p in dest_dir.glob(f"{file_stem}.*") if p.suffix.lower() not in {".part", ".ytdl"}),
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
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        async with self._download_semaphore:
            try:
                file_path, selected, dl_info = await asyncio.to_thread(
                    self._download_video_sync,
                    media,
                    dest_dir,
                    prefer_hd=prefer_hd,
                )
            except (FileTooLargeError, MediaUnavailableError, MediaAuthRequiredError, MediaDownloadError):
                raise
            except yt_dlp.utils.DownloadError as exc:
                raise _classify_ytdlp_error(exc) from exc
            except Exception as exc:
                raise MediaDownloadError(
                    "Не удалось скачать видео с YouTube. Попробуйте чуть позже."
                ) from exc

            width = _safe_int(dl_info.get("width")) or media.width
            height = _safe_int(dl_info.get("height")) or selected.height or media.height
            media.width = width
            media.height = height
            quality_label = f"{height}p" if height else ("HD" if selected.is_hd else "SD")
            thumb_path = await self._download_thumbnail(media.cover_url, dest_dir)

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
        file_stem = f"{_sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}"
        outtmpl = str(dest_dir / f"{file_stem}.%(ext)s")

        with temporary_cookiefile(self.cookies_raw) as cookie_path:
            opts = self._base_ydl_opts(cookie_path)
            opts.update(
                {
                    "format": "bestaudio[ext=m4a]/bestaudio/best",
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
            (p for p in dest_dir.glob(f"{file_stem}.*") if p.suffix.lower() not in {".part", ".ytdl"}),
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
        source_url: str,
        dest_dir: Path,
        *,
        title: str | None = None,
        performer: str | None = None,
    ) -> DownloadedAudio:
        async with self._download_semaphore:
            try:
                return await asyncio.to_thread(
                    self._download_audio_sync,
                    source_url,
                    dest_dir,
                    title=title,
                    performer=performer,
                )
            except (FileTooLargeError, MediaUnavailableError, MediaAuthRequiredError, MediaDownloadError):
                raise
            except yt_dlp.utils.DownloadError as exc:
                raise _classify_ytdlp_error(exc) from exc
            except Exception as exc:
                raise MediaDownloadError(
                    "Не удалось извлечь аудиодорожку с YouTube. Попробуйте чуть позже."
                ) from exc
