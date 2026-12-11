from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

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
MIN_MEDIA_BYTES = 1024
CONTAINER_OVERHEAD_RATIO = 1.05

# Level 1 (yt-dlp) player-client cascade without manual cookies:
# Kept concise so an IP-blocked cloud server fails over in seconds instead of wasting 80+ seconds
_YTDLP_CLIENT_PROFILES: tuple[list[str] | None, ...] = (
    None,
    ["tv", "mweb"],
)

# Level 2 (pytubefix) client cascade (ANDROID_VR needs no PO token; TV fallback)
_PYTUBEFIX_CLIENTS: tuple[str, ...] = (
    "ANDROID_VR",
    "TV",
)

_PIPED_MIRRORS: tuple[str, ...] = (
    "https://pipedapi.kavin.rocks",
    "https://api.piped.private.coffee",
)

_INVIDIOUS_REGISTRY_URL = "https://api.invidious.io/instances.json?sort_by=health"
_DEFAULT_INVIDIOUS_MIRRORS: tuple[str, ...] = (
    "https://yt.chocolatemoo53.com",
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
)

_DIRECT_BLOCK_COOLDOWN_SECONDS = 900.0  # 15 min circuit breaker when server IP gets 429/IP-blocked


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


def _is_hls_or_segmented(fmt: dict[str, Any]) -> bool:
    proto = str(fmt.get("protocol") or "").lower()
    return "m3u8" in proto or "dash" in proto


def _is_h264(fmt: dict[str, Any]) -> bool:
    vcodec = str(fmt.get("vcodec") or "").lower()
    return "avc" in vcodec or "h264" in vcodec


def _is_aac(fmt: dict[str, Any]) -> bool:
    acodec = str(fmt.get("acodec") or "").lower()
    ext = str(fmt.get("ext") or "").lower()
    return "mp4a" in acodec or "aac" in acodec or ext == "m4a"


def _is_drc_audio(fmt: dict[str, Any]) -> bool:
    fmt_id = str(fmt.get("format_id") or "").lower()
    note = str(fmt.get("format_note") or "").lower()
    return "-drc" in fmt_id or "drc" in note


def _is_original_audio(fmt: dict[str, Any]) -> bool:
    lang_pref = fmt.get("language_preference")
    if isinstance(lang_pref, (int, float)):
        return lang_pref >= 0
    note = str(fmt.get("format_note") or "").lower()
    if "dubbed" in note and "original" not in note:
        return False
    return True


def _parse_height(value: Any) -> int | None:
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        m = re.search(r"(\d{3,4})p", value.lower())
        if m:
            return int(m.group(1))
    return _safe_int(value)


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
    """Order audio candidates preferring direct HTTPS, AAC/M4A, original track, non-DRC."""
    direct_audios = [a for a in audio_only if not _is_hls_or_segmented(a)]
    base_pool = direct_audios if direct_audios else audio_only

    aac_audios = [a for a in base_pool if _is_aac(a)]
    pool = aac_audios if aac_audios else base_pool

    def audio_sort_key(a: dict[str, Any]) -> tuple[int, int, int, float]:
        abr = float(a.get("abr") or a.get("tbr") or 0.0)
        within_sweet_spot = 1 if 48 <= abr <= 160 else 0
        return (
            1 if _is_original_audio(a) else 0,
            0 if _is_drc_audio(a) else 1,
            within_sweet_spot,
            -abs(abr - 128.0),
        )

    preferred = max(pool, key=audio_sort_key)
    smallest = min(
        pool,
        key=lambda a: (
            0 if _is_original_audio(a) else 1,
            1 if _is_drc_audio(a) else 0,
            _estimate_format_bytes(a, duration)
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
) -> SelectedYouTubeFormat | None:
    """Pick the best direct-HTTPS MP4/H.264+AAC YouTube format estimated to fit within `max_bytes`.

    Strictly avoids fragile HLS (m3u8_native) and prefers H.264 (avc1) + clean non-DRC AAC
    for reliable zero-transcode remuxing and universal Telegram client playback.
    """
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
    any_known_oversized = False

    # 1. Adaptive DASH (video + audio) when ffmpeg is available
    if has_ffmpeg and video_only and audio_only:
        audio_choices = _pick_audio_choices(audio_only, duration)

        # Prefer direct HTTPS streams first; only touch HLS m3u8 if ZERO direct HTTPS streams exist
        direct_videos = [v for v in video_only if not _is_hls_or_segmented(v)]
        vpool = direct_videos if direct_videos else video_only

        eligible_videos = [
            v for v in vpool if (_safe_int(v.get("height")) or 0) <= max_height_target
        ]
        if not eligible_videos:
            eligible_videos = vpool

        # Rank H.264 MP4 strictly ahead of AV1/VP9 (universal Telegram playback + fast -c copy)
        h264_videos = [v for v in eligible_videos if _is_h264(v)]
        other_videos = [v for v in eligible_videos if not _is_h264(v)]

        def _vid_sort_key(v: dict[str, Any]) -> tuple[int, int, float]:
            return (
                _safe_int(v.get("height")) or 0,
                1 if str(v.get("ext") or "").lower() == "mp4" else 0,
                float(v.get("tbr") or v.get("vbr") or 0.0),
            )

        h264_videos.sort(key=_vid_sort_key, reverse=True)
        other_videos.sort(key=_vid_sort_key, reverse=True)
        ordered_videos = h264_videos + other_videos

        highest_available_hd = any(
            (_safe_int(v.get("height")) or 0) >= 720 for v in ordered_videos
        )

        for vid in ordered_videos:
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
                    audio_is_aac=_is_aac(aud),
                )

    # 2. Progressive (single-stream muxed MP4) — works even without ffmpeg
    if progressive:
        direct_prog = [p for p in progressive if not _is_hls_or_segmented(p)]
        prog_pool = direct_prog if direct_prog else progressive
        prog_pool.sort(
            key=lambda p: (
                1 if (_safe_int(p.get("height")) or 0) <= max_height_target else 0,
                1 if _is_h264(p) else 0,
                _safe_int(p.get("height")) or 0,
                float(p.get("tbr") or 0.0),
            ),
            reverse=True,
        )
        for prog in prog_pool:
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


def _is_ip_block_error(exc: Exception) -> bool:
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
            "videoprivate",
            "videounavailable",
            "agerestricted",
        )
    ):
        return MediaUnavailableError(
            "Видео YouTube недоступно: возможно, оно приватное, удалено, с возрастным ограничением или скрыто в этом регионе."
        )
    return MediaDownloadError(
        "Не удалось загрузить видео с YouTube. Попробуйте повторить чуть позже."
    )


class YouTubeService:
    """3-tier YouTube downloader: yt-dlp (Deno/Node) -> pytubefix (auto PO-token) -> public mirrors."""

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
        self._invidious_cache: tuple[float, list[str]] = (0.0, [])
        self._direct_blocked_until: float = 0.0

    @property
    def _prefer_mirrors_first(self) -> bool:
        return (
            not self.cookies_raw
            and not self.proxy_url
            and time.monotonic() < self._direct_blocked_until
        )

    def _mark_direct_ip_blocked(self) -> None:
        if not self.cookies_raw and not self.proxy_url:
            self._direct_blocked_until = time.monotonic() + _DIRECT_BLOCK_COOLDOWN_SECONDS
            logger.warning(
                "YouTube direct server IP appears rate-limited; prioritizing external mirrors for %.0fs.",
                _DIRECT_BLOCK_COOLDOWN_SECONDS,
            )

    @property
    def has_ffmpeg(self) -> bool:
        return bool(self._ffmpeg_location)

    def _pytubefix_proxies(self) -> dict[str, str] | None:
        if not self.proxy_url:
            return None
        return {"http": self.proxy_url, "https": self.proxy_url}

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

    def _extract_info_with_cascade_sync(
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
                classified = _classify_ytdlp_error(exc)
                if isinstance(classified, MediaUnavailableError):
                    raise classified from exc
                if isinstance(classified, MediaAuthRequiredError) and bot_wall_exc is None:
                    bot_wall_exc = exc
                logger.warning(
                    "YouTube yt-dlp fetch profile %s failed for %s: %s",
                    clients or "default",
                    url,
                    exc,
                )
                # Fast failover on cloud IP hard block instead of burning 60-80s on redundant profiles
                if _is_ip_block_error(exc):
                    break

        raise bot_wall_exc or last_exc or MediaDownloadError("yt-dlp extraction failed")

    # ------------------------------------------------------------------
    # Level 2: pytubefix (ANDROID_VR / WEB auto BotGuard PO-token / TV)
    # ------------------------------------------------------------------
    def _fetch_via_pytubefix_sync(self, url: str) -> MediaItem | None:
        try:
            from pytubefix import YouTube as PyTube  # type: ignore[import-not-found]
        except Exception:
            return None

        proxies = self._pytubefix_proxies()
        for client_name in _PYTUBEFIX_CLIENTS:
            try:
                yt = PyTube(url, client=client_name, proxies=proxies)
                # Touch streams to ensure extraction actually succeeds
                streams = yt.streams
                if not streams:
                    continue
                if getattr(yt, "vid_info", {}).get("videoDetails", {}).get("isLiveContent"):
                    if getattr(yt, "vid_info", {}).get("videoDetails", {}).get("isLive"):
                        raise MediaUnavailableError(
                            "Прямые эфиры YouTube нельзя скачать до их завершения."
                        )

                video_id = yt.video_id or extract_youtube_video_id(url)
                canonical_url = (
                    f"https://www.youtube.com/watch?v={video_id}" if video_id else url
                )
                title = (yt.title or "").strip()
                author_name = (yt.author or "").strip() or None
                media = MediaItem(
                    source_url=canonical_url,
                    media_type=MediaType.VIDEO,
                    platform=Platform.YOUTUBE,
                    video_id=video_id,
                    title=title,
                    author=MediaAuthor(nickname=author_name, fallback_name="YouTube"),
                    duration=_safe_int(yt.length),
                    supports_audio_extraction=True,
                    music_title=title[:64] if title else "YouTube Audio",
                    music_author=author_name or "YouTube",
                    cover_url=yt.thumbnail_url,
                    play_count=_safe_int(yt.views),
                    provider="pytubefix",
                )
                media._pytubefix_client = client_name  # type: ignore[attr-defined]
                return media
            except MediaUnavailableError:
                raise
            except Exception as exc:
                classified = _classify_ytdlp_error(exc)
                if isinstance(classified, MediaUnavailableError):
                    raise classified from exc
                logger.warning(
                    "YouTube pytubefix fetch (%s) failed for %s: %s",
                    client_name,
                    url,
                    exc,
                )
        return None

    def _download_video_via_pytubefix_sync(
        self,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool,
    ) -> DownloadedVideo:
        try:
            from pytubefix import YouTube as PyTube  # type: ignore[import-not-found]
        except Exception as exc:
            raise MediaDownloadError("pytubefix недоступен.") from exc

        preferred_client = getattr(media, "_pytubefix_client", None)
        clients: list[str] = []
        if preferred_client:
            clients.append(preferred_client)
        for c in _PYTUBEFIX_CLIENTS:
            if c not in clients:
                clients.append(c)

        max_height = 1080 if prefer_hd else 480
        proxies = self._pytubefix_proxies()
        last_exc: Exception | None = None

        for client_name in clients:
            try:
                yt = PyTube(media.source_url, client=client_name, proxies=proxies)
                streams = yt.streams
                if not streams:
                    continue

                any_oversized = False

                # 1. Try adaptive H.264 MP4 + M4A audio when ffmpeg is available
                if self.has_ffmpeg:
                    audio_stream = (
                        streams.filter(only_audio=True, mime_type="audio/mp4")
                        .order_by("abr")
                        .desc()
                        .first()
                        or streams.filter(only_audio=True).order_by("abr").desc().first()
                    )
                    if audio_stream is not None:
                        aud_size = _safe_int(audio_stream.filesize) or 0
                        vid_streams = list(
                            streams.filter(only_video=True, mime_type="video/mp4")
                        )
                        h264_vids = [
                            s
                            for s in vid_streams
                            if "avc" in str(getattr(s, "video_codec", "") or "").lower()
                        ]
                        other_vids = [s for s in vid_streams if s not in h264_vids]
                        h264_vids.sort(
                            key=lambda s: (_parse_height(s.resolution) or 0, s.bitrate or 0),
                            reverse=True,
                        )
                        other_vids.sort(
                            key=lambda s: (_parse_height(s.resolution) or 0, s.bitrate or 0),
                            reverse=True,
                        )
                        ordered = [
                            s
                            for s in (h264_vids + other_vids)
                            if (_parse_height(s.resolution) or 0) <= max_height
                        ] or (h264_vids + other_vids)

                        for vs in ordered:
                            v_size = _safe_int(vs.filesize) or 0
                            if v_size and aud_size:
                                est = int((v_size + aud_size) * CONTAINER_OVERHEAD_RATIO)
                                if est > self.max_telegram_file_bytes:
                                    any_oversized = True
                                    continue

                            v_name = f"pt_v_{uuid.uuid4().hex}.mp4"
                            a_ext = "m4a" if "mp4" in str(audio_stream.mime_type or "") else "webm"
                            a_name = f"pt_a_{uuid.uuid4().hex}.{a_ext}"
                            out_path = dest_dir / f"pt_{uuid.uuid4().hex}.mp4"
                            v_path = Path(vs.download(output_path=str(dest_dir), filename=v_name))
                            a_path = Path(
                                audio_stream.download(output_path=str(dest_dir), filename=a_name)
                            )
                            try:
                                audio_is_aac = "mp4" in str(audio_stream.mime_type or "").lower()
                                self._run_ffmpeg_sync(
                                    build_ffmpeg_mux_args(
                                        v_path, a_path, out_path, audio_is_aac=audio_is_aac
                                    )
                                )
                            finally:
                                v_path.unlink(missing_ok=True)
                                a_path.unlink(missing_ok=True)

                            size_bytes = out_path.stat().st_size
                            if size_bytes > self.max_telegram_file_bytes:
                                out_path.unlink(missing_ok=True)
                                any_oversized = True
                                continue

                            h = _parse_height(vs.resolution)
                            media.height = h or media.height
                            is_hd = (h or 0) >= 720
                            return DownloadedVideo(
                                file_path=out_path,
                                media=media,
                                is_hd=is_hd,
                                size_bytes=size_bytes,
                                used_quality_fallback=bool(prefer_hd and not is_hd and any_oversized),
                                quality_label=f"{h}p" if h else ("HD" if is_hd else "SD"),
                            )

                # 2. Progressive MP4 stream
                prog_streams = sorted(
                    streams.filter(progressive=True, file_extension="mp4"),
                    key=lambda s: _parse_height(s.resolution) or 0,
                    reverse=True,
                )
                for ps in prog_streams:
                    p_size = _safe_int(ps.filesize) or 0
                    if p_size and p_size > self.max_telegram_file_bytes:
                        any_oversized = True
                        continue
                    out_name = f"pt_prog_{uuid.uuid4().hex}.mp4"
                    out_path = Path(ps.download(output_path=str(dest_dir), filename=out_name))
                    size_bytes = out_path.stat().st_size
                    if size_bytes > self.max_telegram_file_bytes:
                        out_path.unlink(missing_ok=True)
                        any_oversized = True
                        continue
                    h = _parse_height(ps.resolution)
                    media.height = h or media.height
                    is_hd = (h or 0) >= 720
                    return DownloadedVideo(
                        file_path=out_path,
                        media=media,
                        is_hd=is_hd,
                        size_bytes=size_bytes,
                        used_quality_fallback=bool(prefer_hd and not is_hd and any_oversized),
                        quality_label=f"{h}p" if h else ("HD" if is_hd else "SD"),
                    )

                if any_oversized:
                    raise FileTooLargeError(
                        "Видео YouTube превышает лимит Telegram (50 МБ) даже в минимальном качестве.",
                        direct_url=media.source_url,
                        media=media,
                        can_fallback_audio=True,
                    )
            except (FileTooLargeError, MediaUnavailableError):
                raise
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "YouTube pytubefix download (%s) failed for %s: %s",
                    client_name,
                    media.source_url,
                    exc,
                )

        raise last_exc or MediaDownloadError("pytubefix download failed")

    def _download_audio_via_pytubefix_sync(
        self,
        source_url: str,
        dest_dir: Path,
        *,
        title: str | None,
        performer: str | None,
    ) -> DownloadedAudio | None:
        try:
            from pytubefix import YouTube as PyTube  # type: ignore[import-not-found]
        except Exception:
            return None

        proxies = self._pytubefix_proxies()
        for client_name in _PYTUBEFIX_CLIENTS:
            try:
                yt = PyTube(source_url, client=client_name, proxies=proxies)
                stream = (
                    yt.streams.filter(only_audio=True, mime_type="audio/mp4")
                    .order_by("abr")
                    .desc()
                    .first()
                    or yt.streams.get_audio_only()
                )
                if stream is None:
                    continue
                if stream.filesize and stream.filesize > self.max_telegram_file_bytes:
                    raise FileTooLargeError(
                        "Аудиофайл превышает ограничение Telegram (50 МБ).",
                        direct_url=source_url,
                        size_bytes=stream.filesize,
                    )

                safe_title = (title or yt.title or "YouTube Audio").strip()
                safe_performer = (performer or yt.author or "YouTube").strip()
                ext = "m4a" if "mp4" in str(stream.mime_type or "") else "webm"
                raw_name = f"{_sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}.{ext}"
                raw_path = Path(stream.download(output_path=str(dest_dir), filename=raw_name))

                final_path = raw_path
                if self.has_ffmpeg:
                    mp3_path = raw_path.with_suffix(".mp3")
                    try:
                        self._run_ffmpeg_sync(
                            [
                                "-i",
                                str(raw_path),
                                "-vn",
                                "-c:a",
                                "libmp3lame",
                                "-b:a",
                                "192k",
                                str(mp3_path),
                            ]
                        )
                        raw_path.unlink(missing_ok=True)
                        final_path = mp3_path
                    except Exception as ff_exc:
                        logger.warning("pytubefix MP3 transcode failed (%s); sending raw audio.", ff_exc)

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
            except FileTooLargeError:
                raise
            except Exception as exc:
                logger.warning(
                    "YouTube pytubefix audio (%s) failed for %s: %s",
                    client_name,
                    source_url,
                    exc,
                )
        return None

    # ------------------------------------------------------------------
    # Level 3: Concurrent Public Mirrors (Invidious + Piped)
    # ------------------------------------------------------------------
    async def _get_invidious_mirrors(self) -> list[str]:
        now = time.monotonic()
        cached_at, cached = self._invidious_cache
        if cached and now - cached_at < 1800:
            return cached

        mirrors: list[str] = []
        try:
            session = await self._get_session()
            timeout = aiohttp.ClientTimeout(total=10)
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
                                if uri.startswith("https://"):
                                    mirrors.append(uri)
                                if len(mirrors) >= 4:
                                    break
        except Exception as exc:
            logger.debug("Could not refresh Invidious instance list: %s", exc)

        for fallback in _DEFAULT_INVIDIOUS_MIRRORS:
            if fallback not in mirrors:
                mirrors.append(fallback)

        self._invidious_cache = (now, mirrors)
        return mirrors

    async def _probe_single_piped(
        self, base: str, video_id: str, canonical_url: str
    ) -> MediaItem | None:
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=12)
        try:
            async with session.get(f"{base}/streams/{video_id}", timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
                if not isinstance(data, dict) or data.get("error"):
                    return None
                if data.get("livestream"):
                    raise MediaUnavailableError(
                        "Прямые эфиры YouTube нельзя скачать до их завершения."
                    )

                formats: list[dict[str, Any]] = []
                for idx, st in enumerate(data.get("videoStreams") or []):
                    if not isinstance(st, dict) or not st.get("url"):
                        continue
                    mime = str(st.get("mimeType") or "").lower()
                    ext = "mp4" if "mp4" in mime else ("webm" if "webm" in mime else "")
                    vcodec = str(st.get("codec") or ("avc1" if ext == "mp4" else "vp9"))
                    video_only = bool(st.get("videoOnly", True))
                    formats.append(
                        {
                            "format_id": f"piped_v_{idx}",
                            "url": st["url"],
                            "protocol": "https",
                            "ext": ext or "mp4",
                            "vcodec": vcodec,
                            "acodec": "none" if video_only else "mp4a.40.2",
                            "height": _parse_height(st.get("quality")),
                            "tbr": (float(st.get("bitrate") or 0) / 1000.0) or None,
                            "filesize": _safe_int(st.get("contentLength")),
                        }
                    )
                for idx, st in enumerate(data.get("audioStreams") or []):
                    if not isinstance(st, dict) or not st.get("url"):
                        continue
                    mime = str(st.get("mimeType") or "").lower()
                    ext = "m4a" if ("mp4" in mime or "m4a" in mime) else "webm"
                    formats.append(
                        {
                            "format_id": f"piped_a_{idx}",
                            "url": st["url"],
                            "protocol": "https",
                            "ext": ext,
                            "vcodec": "none",
                            "acodec": str(
                                st.get("codec") or ("mp4a.40.2" if ext == "m4a" else "opus")
                            ),
                            "abr": (float(st.get("bitrate") or 0) / 1000.0) or None,
                            "filesize": _safe_int(st.get("contentLength")),
                        }
                    )
                if not formats:
                    return None

                title = str(data.get("title") or "").strip()
                uploader = str(data.get("uploader") or "").strip() or None
                media = MediaItem(
                    source_url=canonical_url,
                    media_type=MediaType.VIDEO,
                    platform=Platform.YOUTUBE,
                    video_id=video_id,
                    title=title,
                    author=MediaAuthor(nickname=uploader, fallback_name="YouTube"),
                    duration=_safe_int(data.get("duration")),
                    supports_audio_extraction=True,
                    music_title=title[:64] if title else "YouTube Audio",
                    music_author=uploader or "YouTube",
                    cover_url=data.get("thumbnailUrl"),
                    play_count=_safe_int(data.get("views")),
                    like_count=_safe_int(data.get("likes")),
                    provider="public_mirror",
                )
                media._yt_formats = formats  # type: ignore[attr-defined]
                media._mirror_base = base  # type: ignore[attr-defined]
                return media
        except MediaUnavailableError:
            raise
        except Exception as exc:
            logger.debug("Piped mirror %s failed for %s: %s", base, video_id, exc)
            return None

    async def _probe_single_invidious(
        self, base: str, video_id: str, canonical_url: str
    ) -> MediaItem | None:
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=16)
        try:
            async with session.get(f"{base}/api/v1/videos/{video_id}", timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
                if not isinstance(data, dict) or data.get("error"):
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
                            "height": _parse_height(st.get("qualityLabel") or st.get("quality")),
                            "tbr": (float(st.get("bitrate") or 0) / 1000.0) or None,
                            "filesize": _safe_int(st.get("clen")),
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
                                "height": _parse_height(
                                    st.get("qualityLabel") or st.get("resolution")
                                ),
                                "tbr": (float(st.get("bitrate") or 0) / 1000.0) or None,
                                "filesize": _safe_int(st.get("clen")),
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
                                "filesize": _safe_int(st.get("clen")),
                            }
                        )

                if not formats:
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
                    duration=_safe_int(data.get("lengthSeconds")),
                    supports_audio_extraction=True,
                    music_title=title[:64] if title else "YouTube Audio",
                    music_author=author_name or "YouTube",
                    cover_url=cover,
                    play_count=_safe_int(data.get("viewCount")),
                    like_count=_safe_int(data.get("likeCount")),
                    provider="public_mirror",
                )
                media._yt_formats = formats  # type: ignore[attr-defined]
                media._mirror_base = base  # type: ignore[attr-defined]
                return media
        except MediaUnavailableError:
            raise
        except Exception as exc:
            logger.warning("Invidious mirror %s failed for %s: %s", base, video_id, exc)
            return None

    async def _fetch_via_piped(self, video_id: str, canonical_url: str) -> MediaItem | None:
        results = await asyncio.gather(
            *(self._probe_single_piped(b, video_id, canonical_url) for b in _PIPED_MIRRORS),
            return_exceptions=True,
        )
        for item in results:
            if isinstance(item, MediaUnavailableError):
                raise item
            if isinstance(item, MediaItem):
                return item
        return None

    async def _fetch_via_invidious(self, video_id: str, canonical_url: str) -> MediaItem | None:
        mirrors = await self._get_invidious_mirrors()
        results = await asyncio.gather(
            *(self._probe_single_invidious(b, video_id, canonical_url) for b in mirrors[:3]),
            return_exceptions=True,
        )
        for item in results:
            if isinstance(item, MediaUnavailableError):
                raise item
            if isinstance(item, MediaItem):
                return item
        return None

    async def _fetch_via_public_mirrors(self, video_id: str, canonical_url: str) -> MediaItem | None:
        mirrors = await self._get_invidious_mirrors()
        coros = [
            *(self._probe_single_invidious(b, video_id, canonical_url) for b in mirrors[:4]),
            *(self._probe_single_piped(b, video_id, canonical_url) for b in _PIPED_MIRRORS),
        ]
        tasks = [asyncio.create_task(c) for c in coros]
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

    async def fetch_media_by_id(self, video_id: str) -> MediaItem:
        clean_id = video_id.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", clean_id):
            raise MediaUnavailableError("Некорректный идентификатор видео YouTube.")
        return await self.fetch_media(f"https://www.youtube.com/watch?v={clean_id}")

    async def fetch_media(self, url: str) -> MediaItem:
        video_id_hint = extract_youtube_video_id(url)
        canonical_hint = (
            f"https://www.youtube.com/watch?v={video_id_hint}" if video_id_hint else url
        )

        # If server IP recently hit YouTube 429/IP-block, go straight to external mirrors first (~8s)
        tried_mirrors = False
        if self._prefer_mirrors_first and video_id_hint:
            tried_mirrors = True
            mirror_media = await self._fetch_via_public_mirrors(video_id_hint, canonical_hint)
            if mirror_media is not None:
                logger.info(
                    "YouTube mirror fast-path succeeded for %s via %s",
                    video_id_hint,
                    getattr(mirror_media, "_mirror_base", "mirror"),
                )
                return mirror_media

        # Level 1: yt-dlp with bundled Deno/Node EJS + client cascade (using canonical /watch URL)
        ytdlp_error: Exception | None = None
        try:
            info, winning_clients = await asyncio.to_thread(
                self._extract_info_with_cascade_sync, canonical_hint
            )
            if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
                raise MediaUnavailableError(
                    "Прямые эфиры и запланированные трансляции YouTube нельзя скачать до их завершения."
                )

            video_id = str(info.get("id") or "") or video_id_hint
            channel = (info.get("channel") or info.get("uploader") or "").strip() or None
            uploader_id = str(info.get("uploader_id") or "").lstrip("@").strip() or None
            title = (info.get("title") or "").strip()
            duration = _safe_int(info.get("duration"))
            canonical_url = info.get("webpage_url") or (
                f"https://www.youtube.com/watch?v={video_id}" if video_id else canonical_hint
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
            media._yt_formats = info.get("formats") or []  # type: ignore[attr-defined]
            media._yt_client_profile = winning_clients  # type: ignore[attr-defined]
            return media
        except MediaUnavailableError:
            raise
        except Exception as exc:
            ytdlp_error = exc
            logger.warning("YouTube Level 1 (yt-dlp) failed for %s: %s", canonical_hint, exc)

        # Level 2: pytubefix (ANDROID_VR / TV)
        pt_blocked = False
        try:
            pt_media = await asyncio.to_thread(self._fetch_via_pytubefix_sync, canonical_hint)
            if pt_media is not None:
                logger.info("YouTube Level 2 (pytubefix) succeeded for %s", canonical_hint)
                return pt_media
        except MediaUnavailableError:
            raise
        except Exception as pt_exc:
            pt_blocked = _is_ip_block_error(pt_exc)
            logger.warning("YouTube Level 2 (pytubefix) failed for %s: %s", canonical_hint, pt_exc)

        if (ytdlp_error is not None and _is_ip_block_error(ytdlp_error)) or pt_blocked:
            self._mark_direct_ip_blocked()

        # Level 3: Public Invidious / Piped mirrors (bypass server IP via external instance + PO token)
        if video_id_hint and not tried_mirrors:
            mirror_media = await self._fetch_via_public_mirrors(video_id_hint, canonical_hint)
            if mirror_media is not None:
                logger.info(
                    "YouTube Level 3 (mirror) succeeded for %s via %s",
                    video_id_hint,
                    getattr(mirror_media, "_mirror_base", "mirror"),
                )
                return mirror_media

        if isinstance(ytdlp_error, (MediaAuthRequiredError, MediaDownloadError)):
            raise ytdlp_error
        if ytdlp_error is not None:
            raise _classify_ytdlp_error(ytdlp_error) from ytdlp_error
        raise MediaDownloadError(
            "Не удалось получить данные видео YouTube. Попробуйте чуть позже."
        )

    async def _stream_url_to_file(
        self,
        url: str,
        dest_path: Path,
        *,
        max_bytes: int,
        timeout_seconds: int | None = None,
        media: MediaItem | None = None,
        mirror_base: str | None = None,
        itag: Any = None,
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

        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=timeout_seconds or self.download_timeout_seconds)
        last_exc: Exception | None = None

        for cand_url in candidates:
            written = 0
            try:
                async with session.get(cand_url, timeout=timeout, allow_redirects=True) as resp:
                    if resp.status not in (200, 206):
                        raise MediaDownloadError(f"Ошибка загрузки потока (HTTP {resp.status}).")
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "text/html" in ctype:
                        raise MediaDownloadError(f"Зеркало вернуло HTML вместо медиа ({ctype}).")
                    clen = _safe_int(resp.headers.get("Content-Length"))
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

    def _run_ffmpeg_sync(self, args: list[str]) -> None:
        if not self._ffmpeg_location:
            raise MediaDownloadError("FFmpeg недоступен в текущем окружении.")
        cmd = [self._ffmpeg_location, "-y", "-loglevel", "error", *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise MediaDownloadError(f"FFmpeg error: {proc.stderr.strip()[:200]}")

    async def _download_thumbnail(self, cover_url: str | None, dest_dir: Path) -> Path | None:
        if not cover_url:
            return None
        thumb_path = dest_dir / f"yt_thumb_{uuid.uuid4().hex}.jpg"
        try:
            await self._stream_url_to_file(
                cover_url,
                thumb_path,
                max_bytes=MAX_THUMB_BYTES,
                timeout_seconds=10,
            )
            return thumb_path
        except Exception:
            thumb_path.unlink(missing_ok=True)
            return None

    async def _download_video_via_mirror(
        self,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool,
    ) -> DownloadedVideo:
        formats: list[dict[str, Any]] = getattr(media, "_yt_formats", None) or []
        mirror_base: str | None = getattr(media, "_mirror_base", None)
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

        by_id = {str(f["format_id"]): f for f in formats if f.get("format_id")}
        out_path = dest_dir / f"yt_mirror_{uuid.uuid4().hex}.mp4"

        if "+" in selected.format_selector:
            vid_id, aud_id = selected.format_selector.split("+", 1)
            vid_fmt = by_id.get(vid_id)
            aud_fmt = by_id.get(aud_id)
            if not vid_fmt or not aud_fmt or not vid_fmt.get("url") or not aud_fmt.get("url"):
                raise MediaDownloadError("Не удалось получить URL потоков YouTube.")
            v_ext = vid_fmt.get("ext") or "mp4"
            a_ext = aud_fmt.get("ext") or "m4a"
            v_tmp = dest_dir / f"v_{uuid.uuid4().hex}.{v_ext}"
            a_tmp = dest_dir / f"a_{uuid.uuid4().hex}.{a_ext}"
            try:
                await asyncio.gather(
                    self._stream_url_to_file(
                        vid_fmt["url"],
                        v_tmp,
                        max_bytes=self.max_telegram_file_bytes,
                        media=media,
                        mirror_base=mirror_base,
                        itag=vid_fmt.get("itag"),
                    ),
                    self._stream_url_to_file(
                        aud_fmt["url"],
                        a_tmp,
                        max_bytes=self.max_telegram_file_bytes,
                        media=media,
                        mirror_base=mirror_base,
                        itag=aud_fmt.get("itag"),
                    ),
                )
                mux_args = build_ffmpeg_mux_args(
                    v_tmp, a_tmp, out_path, audio_is_aac=selected.audio_is_aac
                )
                await asyncio.to_thread(self._run_ffmpeg_sync, mux_args)
            finally:
                v_tmp.unlink(missing_ok=True)
                a_tmp.unlink(missing_ok=True)
        else:
            prog_fmt = by_id.get(selected.format_selector)
            if not prog_fmt or not prog_fmt.get("url"):
                raise MediaDownloadError("Не удалось получить URL видеопотока YouTube.")
            await self._stream_url_to_file(
                prog_fmt["url"],
                out_path,
                max_bytes=self.max_telegram_file_bytes,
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

        thumb_path = await self._download_thumbnail(media.cover_url, dest_dir)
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

    def _download_video_sync(
        self,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool,
    ) -> tuple[Path, SelectedYouTubeFormat, dict[str, Any]]:
        initial_formats: list[dict[str, Any]] = getattr(media, "_yt_formats", None) or []
        initial_profile: list[str] | None = getattr(media, "_yt_client_profile", None)

        profiles_to_try: list[tuple[list[str] | None, list[dict[str, Any]]]] = []
        if initial_formats:
            profiles_to_try.append((initial_profile, initial_formats))
        for prof in ((None,) if self.cookies_raw else _YTDLP_CLIENT_PROFILES):
            if not any(p == prof for p, _ in profiles_to_try):
                profiles_to_try.append((prof, []))

        last_exc: Exception | None = None
        bot_wall_exc: Exception | None = None

        for client_profile, cached_formats in profiles_to_try:
            try:
                formats = cached_formats
                if not formats:
                    info = self._extract_info_sync(
                        media.source_url, player_clients=client_profile
                    )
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
            except (FileTooLargeError, MediaUnavailableError):
                raise
            except Exception as exc:
                last_exc = exc
                classified = _classify_ytdlp_error(exc)
                if isinstance(classified, MediaUnavailableError):
                    raise classified from exc
                if isinstance(classified, MediaAuthRequiredError) and bot_wall_exc is None:
                    bot_wall_exc = exc
                logger.warning(
                    "YouTube yt-dlp download profile %s failed for %s: %s",
                    client_profile or "default",
                    media.source_url,
                    exc,
                )

        raise bot_wall_exc or last_exc or MediaDownloadError("yt-dlp download failed")

    async def download_video(
        self,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        async with self._download_semaphore:
            if media.provider == "pytubefix":
                dl = await asyncio.to_thread(
                    self._download_video_via_pytubefix_sync,
                    media,
                    dest_dir,
                    prefer_hd=prefer_hd,
                )
                dl.thumbnail_path = await self._download_thumbnail(media.cover_url, dest_dir)
                return dl

            if media.provider == "public_mirror":
                return await self._download_video_via_mirror(
                    media, dest_dir, prefer_hd=prefer_hd
                )

            # Level 1: yt-dlp
            try:
                file_path, selected, dl_info = await asyncio.to_thread(
                    self._download_video_sync,
                    media,
                    dest_dir,
                    prefer_hd=prefer_hd,
                )
                width = _safe_int(dl_info.get("width")) or media.width
                height = _safe_int(dl_info.get("height")) or selected.height or media.height
                media.width = width
                media.height = height
                quality_label = (
                    f"{height}p" if height else ("HD" if selected.is_hd else "SD")
                )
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
            except (FileTooLargeError, MediaUnavailableError):
                raise
            except Exception as yt_exc:
                logger.warning(
                    "YouTube Level 1 download failed for %s (%s); trying Level 2 (pytubefix).",
                    media.source_url,
                    yt_exc,
                )

                # Level 2: pytubefix
                try:
                    pt_dl = await asyncio.to_thread(
                        self._download_video_via_pytubefix_sync,
                        media,
                        dest_dir,
                        prefer_hd=prefer_hd,
                    )
                    pt_dl.thumbnail_path = await self._download_thumbnail(
                        media.cover_url, dest_dir
                    )
                    return pt_dl
                except (FileTooLargeError, MediaUnavailableError):
                    raise
                except Exception as pt_exc:
                    logger.warning(
                        "YouTube Level 2 download failed for %s (%s); trying Level 3 (mirrors).",
                        media.source_url,
                        pt_exc,
                    )

                # Level 3: public mirrors
                if media.video_id:
                    mirror_media = await self._fetch_via_public_mirrors(
                        media.video_id, media.source_url
                    )
                    if mirror_media is not None:
                        try:
                            return await self._download_video_via_mirror(
                                mirror_media, dest_dir, prefer_hd=prefer_hd
                            )
                        except (FileTooLargeError, MediaUnavailableError):
                            raise
                        except Exception as m_exc:
                            logger.warning(
                                "YouTube Level 3 mirror download failed for %s: %s",
                                media.video_id,
                                m_exc,
                            )

                if isinstance(yt_exc, (MediaAuthRequiredError, MediaDownloadError)):
                    raise yt_exc
                raise _classify_ytdlp_error(yt_exc) from yt_exc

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

        profiles: tuple[list[str] | None, ...] = (
            (None,) if self.cookies_raw else _YTDLP_CLIENT_PROFILES
        )
        last_exc: Exception | None = None
        bot_wall_exc: Exception | None = None
        info: Any = None

        for clients in profiles:
            try:
                with temporary_cookiefile(self.cookies_raw) as cookie_path:
                    opts = self._base_ydl_opts(cookie_path, player_clients=clients)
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
                last_exc = None
                bot_wall_exc = None
                break
            except Exception as exc:
                last_exc = exc
                classified = _classify_ytdlp_error(exc)
                if isinstance(classified, MediaUnavailableError):
                    raise classified from exc
                if isinstance(classified, MediaAuthRequiredError) and bot_wall_exc is None:
                    bot_wall_exc = exc
                logger.warning(
                    "YouTube yt-dlp audio profile %s failed for %s: %s",
                    clients or "default",
                    source_url,
                    exc,
                )

        if last_exc is not None:
            raise bot_wall_exc or last_exc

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

    async def _download_audio_via_mirror(
        self,
        video_id: str,
        source_url: str,
        dest_dir: Path,
        *,
        title: str | None,
        performer: str | None,
    ) -> DownloadedAudio | None:
        mirror_media = await self._fetch_via_public_mirrors(video_id, source_url)
        if mirror_media is None:
            return None
        formats: list[dict[str, Any]] = getattr(mirror_media, "_yt_formats", None) or []
        mirror_base: str | None = getattr(mirror_media, "_mirror_base", None)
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
            key=lambda a: (1 if _is_aac(a) else 0, float(a.get("abr") or 0.0)),
            reverse=True,
        )
        chosen = audios[0]
        safe_title = (title or mirror_media.music_title or "YouTube Audio").strip()
        safe_performer = (performer or mirror_media.music_author or "YouTube").strip()
        raw_path = (
            dest_dir
            / f"{_sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}.{chosen.get('ext') or 'm4a'}"
        )

        await self._stream_url_to_file(
            chosen["url"],
            raw_path,
            max_bytes=self.max_telegram_file_bytes,
            media=mirror_media,
            mirror_base=mirror_base,
            itag=chosen.get("itag"),
        )

        final_path = raw_path
        if self.has_ffmpeg:
            mp3_path = raw_path.with_suffix(".mp3")
            try:
                await asyncio.to_thread(
                    self._run_ffmpeg_sync,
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
                final_path = mp3_path
            except Exception as exc:
                logger.warning(
                    "FFmpeg MP3 transcode from mirror failed (%s); sending raw audio.", exc
                )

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

    async def download_audio(
        self,
        source_url: str,
        dest_dir: Path,
        *,
        title: str | None = None,
        performer: str | None = None,
    ) -> DownloadedAudio:
        async with self._download_semaphore:
            video_id = extract_youtube_video_id(source_url)
            if self._prefer_mirrors_first and video_id:
                try:
                    mirror_audio = await self._download_audio_via_mirror(
                        video_id, source_url, dest_dir, title=title, performer=performer
                    )
                    if mirror_audio is not None:
                        return mirror_audio
                except FileTooLargeError:
                    raise
                except Exception as m_exc:
                    logger.warning("YouTube mirror audio fast-path failed: %s", m_exc)

            try:
                return await asyncio.to_thread(
                    self._download_audio_sync,
                    source_url,
                    dest_dir,
                    title=title,
                    performer=performer,
                )
            except (FileTooLargeError, MediaUnavailableError):
                raise
            except Exception as yt_exc:
                # Level 2: pytubefix audio
                try:
                    pt_audio = await asyncio.to_thread(
                        self._download_audio_via_pytubefix_sync,
                        source_url,
                        dest_dir,
                        title=title,
                        performer=performer,
                    )
                    if pt_audio is not None:
                        return pt_audio
                except FileTooLargeError:
                    raise
                except Exception as pt_exc:
                    logger.warning("YouTube pytubefix audio fallback failed: %s", pt_exc)

                if _is_ip_block_error(yt_exc):
                    self._mark_direct_ip_blocked()

                # Level 3: mirrors
                if video_id:
                    try:
                        mirror_audio = await self._download_audio_via_mirror(
                            video_id, source_url, dest_dir, title=title, performer=performer
                        )
                        if mirror_audio is not None:
                            return mirror_audio
                    except FileTooLargeError:
                        raise
                    except Exception as m_exc:
                        logger.warning("YouTube mirror audio fallback failed: %s", m_exc)

                if isinstance(yt_exc, (MediaAuthRequiredError, MediaDownloadError)):
                    raise yt_exc
                raise _classify_ytdlp_error(yt_exc) from yt_exc
