from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp

from app.services.models import (
    DownloadedAudio,
    DownloadedVideo,
    FileTooLargeError,
    MediaAuthRequiredError,
    MediaDownloadError,
    MediaItem,
    MediaUnavailableError,
)

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

CHUNK_SIZE = 64 * 1024
MIN_MEDIA_BYTES = 1024
MAX_THUMB_BYTES = 200 * 1024
CONTAINER_OVERHEAD_RATIO = 1.05


def safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else None
    except (TypeError, ValueError):
        return None


def sanitize_filename(name: str, fallback: str = "youtube_audio") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "", name).strip(" .")
    return cleaned[:64] if cleaned else fallback


def parse_height(value: Any) -> int | None:
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        m = re.search(r"(\d{3,4})p", value.lower())
        if m:
            return int(m.group(1))
    return safe_int(value)


def estimate_format_bytes(fmt: dict[str, Any], duration: int | None) -> int | None:
    exact = safe_int(fmt.get("filesize"))
    if exact and exact > 0:
        return exact
    approx = safe_int(fmt.get("filesize_approx"))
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


def is_hls_or_segmented(fmt: dict[str, Any]) -> bool:
    proto = str(fmt.get("protocol") or "").lower()
    return "m3u8" in proto or "dash" in proto


def is_h264(fmt: dict[str, Any]) -> bool:
    vcodec = str(fmt.get("vcodec") or "").lower()
    return "avc" in vcodec or "h264" in vcodec


def is_aac(fmt: dict[str, Any]) -> bool:
    acodec = str(fmt.get("acodec") or "").lower()
    ext = str(fmt.get("ext") or "").lower()
    return "mp4a" in acodec or "aac" in acodec or ext == "m4a"


def is_drc_audio(fmt: dict[str, Any]) -> bool:
    fmt_id = str(fmt.get("format_id") or "").lower()
    note = str(fmt.get("format_note") or "").lower()
    return "-drc" in fmt_id or "drc" in note


def is_original_audio(fmt: dict[str, Any]) -> bool:
    lang_pref = fmt.get("language_preference")
    if isinstance(lang_pref, (int, float)):
        return lang_pref >= 0
    note = str(fmt.get("format_note") or "").lower()
    if "dubbed" in note and "original" not in note:
        return False
    return True


def is_ip_block_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "failed to extract any player response",
            "http error 429",
            "too many requests",
            "http error 403",
            "confirm you're not a bot",
            "confirm you’re not a bot",
            "sign in to confirm",
            "ip is likely being blocked",
            "botdetection",
            "bot detection",
        )
    )


def classify_youtube_error(exc: Exception) -> Exception:
    msg = str(exc).lower()
    if any(
        token in msg
        for token in (
            "confirm you're not a bot",
            "confirm you’re not a bot",
            "sign in to confirm",
            "cookies are needed",
            "use --cookies",
            "botdetection",
            "bot detection",
            "http error 429",
            "too many requests",
            "ip is likely being blocked",
        )
    ):
        return MediaAuthRequiredError(
            "YouTube временно ограничил запросы с сервера. Попробуйте повторить через минуту."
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


def build_ffmpeg_mux_args(
    video_path: Path,
    audio_path: Path,
    out_path: Path,
    *,
    audio_is_aac: bool = True,
) -> list[str]:
    """Build safe FFmpeg mux arguments for .mp4 output (copy if AAC, transcode audio if Opus/WebM)."""
    if audio_is_aac:
        return [
            "-i",
            str(video_path),
            "-i",
            str(audio_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
    return [
        "-i",
        str(video_path),
        "-i",
        str(audio_path),
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(out_path),
    ]


def run_ffmpeg_sync(ffmpeg_location: str | None, args: list[str]) -> None:
    if not ffmpeg_location:
        raise MediaDownloadError("FFmpeg недоступен в текущем окружении.")
    cmd = [ffmpeg_location, "-y", "-loglevel", "error", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise MediaDownloadError(f"FFmpeg error: {proc.stderr.strip()[:200]}")


@dataclass(frozen=True)
class SelectedYouTubeFormat:
    format_selector: str
    height: int | None
    estimated_bytes: int | None
    is_hd: bool
    used_quality_fallback: bool
    requires_merge: bool
    audio_is_aac: bool = True


def _pick_audio_choices(
    audio_only: list[dict[str, Any]], duration: int | None
) -> list[dict[str, Any]]:
    direct_audios = [a for a in audio_only if not is_hls_or_segmented(a)]
    base_pool = direct_audios if direct_audios else audio_only

    aac_audios = [a for a in base_pool if is_aac(a)]
    pool = aac_audios if aac_audios else base_pool

    def audio_sort_key(a: dict[str, Any]) -> tuple[int, int, int, float]:
        abr = float(a.get("abr") or a.get("tbr") or 0.0)
        within_sweet_spot = 1 if 48 <= abr <= 160 else 0
        return (
            1 if is_original_audio(a) else 0,
            0 if is_drc_audio(a) else 1,
            within_sweet_spot,
            -abs(abr - 128.0),
        )

    preferred = max(pool, key=audio_sort_key)
    smallest = min(
        pool,
        key=lambda a: (
            0 if is_original_audio(a) else 1,
            1 if is_drc_audio(a) else 0,
            estimate_format_bytes(a, duration)
            or int(float(a.get("abr") or a.get("tbr") or 128) * 1000),
        ),
    )
    choices = [preferred]
    if str(smallest.get("format_id")) != str(preferred.get("format_id")):
        choices.append(smallest)
    return choices


def select_youtube_format(
    formats: list[dict[str, Any]],
    *,
    duration: int | None,
    max_bytes: int,
    prefer_hd: bool = True,
    has_ffmpeg: bool = True,
    max_height_cap: int | None = None,
) -> SelectedYouTubeFormat | None:
    """Pick the best direct-HTTPS MP4/H.264+AAC format estimated to fit within `max_bytes`."""
    progressive: list[dict[str, Any]] = []
    video_only: list[dict[str, Any]] = []
    audio_only: list[dict[str, Any]] = []

    for fmt in formats:
        fmt_id = fmt.get("format_id")
        if not fmt_id:
            continue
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
    if max_height_cap is not None:
        max_height_target = min(max_height_target, max_height_cap)

    any_known_oversized = False

    # 1. Adaptive DASH (video + audio) when ffmpeg is available
    if has_ffmpeg and video_only and audio_only:
        audio_choices = _pick_audio_choices(audio_only, duration)
        direct_videos = [v for v in video_only if not is_hls_or_segmented(v)]
        vpool = direct_videos if direct_videos else video_only

        eligible_videos = [
            v for v in vpool if (safe_int(v.get("height")) or 0) <= max_height_target
        ]
        if not eligible_videos:
            eligible_videos = vpool

        h264_videos = [v for v in eligible_videos if is_h264(v)]
        other_videos = [v for v in eligible_videos if not is_h264(v)]

        def _vid_sort_key(v: dict[str, Any]) -> tuple[int, int, float]:
            return (
                safe_int(v.get("height")) or 0,
                1 if str(v.get("ext") or "").lower() == "mp4" else 0,
                float(v.get("tbr") or v.get("vbr") or 0.0),
            )

        h264_videos.sort(key=_vid_sort_key, reverse=True)
        other_videos.sort(key=_vid_sort_key, reverse=True)
        ordered_videos = h264_videos + other_videos

        highest_available_hd = any(
            (safe_int(v.get("height")) or 0) >= 720 for v in ordered_videos
        )

        for vid in ordered_videos:
            vid_bytes = estimate_format_bytes(vid, duration)
            vid_height = safe_int(vid.get("height")) or 0

            for aud in audio_choices:
                aud_bytes = estimate_format_bytes(aud, duration)
                if vid_bytes is not None and aud_bytes is not None:
                    est_total = int((vid_bytes + aud_bytes) * CONTAINER_OVERHEAD_RATIO)
                    if est_total > max_bytes:
                        any_known_oversized = True
                        continue
                else:
                    est_total = None

                is_hd = vid_height >= 720
                used_fallback = bool(
                    prefer_hd and highest_available_hd and not is_hd and any_known_oversized
                )
                return SelectedYouTubeFormat(
                    format_selector=f"{vid['format_id']}+{aud['format_id']}",
                    height=vid_height or None,
                    estimated_bytes=est_total,
                    is_hd=is_hd,
                    used_quality_fallback=used_fallback,
                    requires_merge=True,
                    audio_is_aac=is_aac(aud),
                )

    # 2. Progressive (single-stream muxed MP4) — zero FFmpeg needed
    if progressive:
        direct_prog = [p for p in progressive if not is_hls_or_segmented(p)]
        prog_pool = direct_prog if direct_prog else progressive
        prog_pool.sort(
            key=lambda p: (
                1 if (safe_int(p.get("height")) or 0) <= max_height_target else 0,
                1 if is_h264(p) else 0,
                safe_int(p.get("height")) or 0,
                float(p.get("tbr") or 0.0),
            ),
            reverse=True,
        )
        for prog in prog_pool:
            est = estimate_format_bytes(prog, duration)
            if est is not None and est > max_bytes:
                any_known_oversized = True
                continue
            height = safe_int(prog.get("height")) or 0
            is_hd = height >= 720
            return SelectedYouTubeFormat(
                format_selector=str(prog["format_id"]),
                height=height or None,
                estimated_bytes=est,
                is_hd=is_hd,
                used_quality_fallback=bool(prefer_hd and not is_hd and any_known_oversized),
                requires_merge=False,
                audio_is_aac=True,
            )

    if any_known_oversized:
        return None

    fallback_sel = (
        f"bestvideo[protocol^=http][protocol!*=m3u8][ext=mp4][vcodec^=avc1][height<={max_height_target}]+bestaudio[protocol^=http][ext=m4a]/"
        f"best[protocol^=http][ext=mp4][height<={max_height_target}]/best[ext=mp4]/best"
        if has_ffmpeg
        else f"best[protocol^=http][ext=mp4][height<={max_height_target}]/best[ext=mp4]/best"
    )
    return SelectedYouTubeFormat(
        format_selector=fallback_sel,
        height=None,
        estimated_bytes=None,
        is_hd=prefer_hd,
        used_quality_fallback=False,
        requires_merge=has_ffmpeg,
        audio_is_aac=True,
    )


async def stream_url_to_file(
    session: aiohttp.ClientSession,
    url: str,
    dest_path: Path,
    *,
    max_bytes: int,
    timeout_seconds: int = 120,
    headers: dict[str, str] | None = None,
    media: MediaItem | None = None,
    mirror_base: str | None = None,
    itag: Any = None,
    proxy: str | None = None,
) -> int:
    candidates = [url]
    if mirror_base:
        parsed = urlparse(url)
        if parsed.path and parsed.query and (parsed.hostname or "") not in mirror_base:
            candidates.append(f"{mirror_base.rstrip('/')}{parsed.path}?{parsed.query}")
        if itag and media and media.video_id:
            candidates.append(
                f"{mirror_base.rstrip('/')}/latest_version?id={media.video_id}&itag={itag}&local=true"
            )

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    last_exc: Exception | None = None

    for cand_url in candidates:
        written = 0
        try:
            async with session.get(
                cand_url,
                headers=headers,
                timeout=timeout,
                allow_redirects=True,
                proxy=proxy,
            ) as resp:
                if resp.status not in (200, 206):
                    raise MediaDownloadError(f"Ошибка загрузки потока (HTTP {resp.status}).")
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype or "application/json" in ctype:
                    raise MediaDownloadError(f"Источник вернул некорректный тип ответа ({ctype}).")
                clen = safe_int(resp.headers.get("Content-Length"))
                if clen is not None and clen > max_bytes:
                    raise FileTooLargeError(
                        "Видео YouTube превышает лимит Telegram (50 МБ).",
                        direct_url=media.source_url if media else url,
                        size_bytes=clen,
                        media=media,
                        can_fallback_audio=True,
                    )
                with dest_path.open("wb") as fh:
                    async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > max_bytes:
                            raise FileTooLargeError(
                                "Видео YouTube превышает лимит Telegram (50 МБ).",
                                direct_url=media.source_url if media else url,
                                size_bytes=written,
                                media=media,
                                can_fallback_audio=True,
                            )
                        fh.write(chunk)
            if written < MIN_MEDIA_BYTES:
                dest_path.unlink(missing_ok=True)
                raise MediaDownloadError("Скачанный файл оказался пустым.")
            return written
        except FileTooLargeError:
            dest_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            dest_path.unlink(missing_ok=True)
            last_exc = exc

    raise last_exc or MediaDownloadError("Не удалось скачать медиапоток.")


async def download_thumbnail(
    session: aiohttp.ClientSession,
    cover_url: str | None,
    dest_dir: Path,
) -> Path | None:
    if not cover_url:
        return None
    thumb_path = dest_dir / f"yt_thumb_{uuid.uuid4().hex}.jpg"
    try:
        await stream_url_to_file(
            session,
            cover_url,
            thumb_path,
            max_bytes=MAX_THUMB_BYTES,
            timeout_seconds=10,
        )
        return thumb_path
    except Exception:
        thumb_path.unlink(missing_ok=True)
        return None


async def transcode_audio_to_mp3(
    ffmpeg_location: str | None,
    raw_path: Path,
) -> Path:
    if not ffmpeg_location:
        return raw_path
    mp3_path = raw_path.with_suffix(".mp3")
    try:
        await asyncio.to_thread(
            run_ffmpeg_sync,
            ffmpeg_location,
            [
                "-i",
                str(raw_path),
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "192k",
                str(mp3_path),
            ],
        )
        raw_path.unlink(missing_ok=True)
        return mp3_path
    except Exception as exc:
        logger.warning("FFmpeg MP3 transcode failed (%s); sending original audio file.", exc)
        mp3_path.unlink(missing_ok=True)
        return raw_path


@dataclass(frozen=True)
class YouTubeOEmbed:
    title: str
    author_name: str
    thumbnail_url: str | None = None


async def fetch_youtube_oembed(
    session: aiohttp.ClientSession,
    canonical_url: str,
) -> YouTubeOEmbed | None:
    """Fast official YouTube oEmbed lookup (never 429-blocked on cloud IPs)."""
    oembed_url = f"https://www.youtube.com/oembed?url={quote(canonical_url, safe='')}&format=json"
    try:
        timeout = aiohttp.ClientTimeout(total=6)
        async with session.get(oembed_url, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
            if not isinstance(data, dict):
                return None
            return YouTubeOEmbed(
                title=str(data.get("title") or "YouTube").strip(),
                author_name=str(data.get("author_name") or "YouTube").strip(),
                thumbnail_url=str(data.get("thumbnail_url") or "").strip() or None,
            )
    except Exception as exc:
        logger.debug("YouTube oEmbed lookup failed for %s: %s", canonical_url, exc)
        return None


class YouTubeProvider(ABC):
    name: str = "base"

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if this provider is enabled in current configuration."""

    @abstractmethod
    async def fetch_media(
        self,
        session: aiohttp.ClientSession,
        video_id: str | None,
        canonical_url: str,
    ) -> MediaItem | None:
        """Fetch metadata & stream candidates, or return None if unavailable."""

    @abstractmethod
    async def download_video(
        self,
        session: aiohttp.ClientSession,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        """Download video file into `dest_dir`."""

    @abstractmethod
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
        """Download/extract MP3 audio into `dest_dir`, or return None if unsupported/failed."""
