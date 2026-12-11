from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp
import yt_dlp

from app.services.models import (
    DownloadedAudio,
    DownloadedPhotos,
    DownloadedVideo,
    FileTooLargeError,
    MediaType,
    TikTokAuthor,
    TikTokDownloadError,
    TikTokMedia,
    TikTokUnavailableError,
)

logger = logging.getLogger(__name__)

TIKWM_API_URL = "https://www.tikwm.com/api/"
TIKWM_BASE_URL = "https://www.tikwm.com"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

CHUNK_SIZE = 64 * 1024  # 64 KB chunks to keep RAM footprint tiny on Render
MIN_MEDIA_BYTES = 1024
MAX_PHOTO_BYTES = 10 * 1024 * 1024  # Telegram photo limit: 10 MB
MAX_THUMB_BYTES = 200 * 1024  # Telegram video thumbnail limit: 200 KB


def _normalize_tikwm_url(raw: Any) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url:
        return None
    if url.startswith("//"):
        return f"https:{url}"
    if url.startswith("/"):
        return f"{TIKWM_BASE_URL}{url}"
    if url.startswith(("http://", "https://")):
        return url
    return None


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else None
    except (TypeError, ValueError):
        return None


def _sanitize_filename(name: str, fallback: str = "tiktok_audio") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "", name).strip(" .")
    if not cleaned:
        return fallback
    return cleaned[:64]


def _is_watermarked_format(fmt: dict[str, Any]) -> bool:
    note = str(fmt.get("format_note") or "").lower()
    fmt_id = str(fmt.get("format_id") or "").lower()
    # yt-dlp marks TikTok watermarked formats with "watermarked" in format_note or "download*" id
    if "watermark" in note or "watermark" in fmt_id:
        return True
    if fmt_id.startswith("download"):
        return True
    return False


def _pick_best_ytdlp_format_id(formats: list[dict[str, Any]], max_bytes: int) -> str | None:
    """Pick highest-quality non-watermarked MP4 video format with audio."""
    candidates: list[dict[str, Any]] = []
    for fmt in formats:
        if _is_watermarked_format(fmt):
            continue
        if fmt.get("vcodec") in (None, "none"):
            continue
        if fmt.get("acodec") == "none":
            continue
        ext = str(fmt.get("ext") or "").lower()
        if ext and ext not in {"mp4", "mov"}:
            continue
        candidates.append(fmt)

    if not candidates:
        return None

    # Prefer formats known to fit within Telegram's upload limit
    fitting = [
        f
        for f in candidates
        if (f.get("filesize") or f.get("filesize_approx") or 0) <= max_bytes
    ]
    pool = fitting if fitting else candidates

    # Prefer H.264 (avc1) over HEVC/bytevc1 for maximum Telegram client compatibility, then resolution/bitrate
    def sort_key(f: dict[str, Any]) -> tuple[int, int, float, int]:
        vcodec = str(f.get("vcodec") or "").lower()
        is_h264 = 1 if ("avc" in vcodec or "h264" in vcodec) else 0
        height = int(f.get("height") or 0)
        tbr = float(f.get("tbr") or 0.0)
        size = int(f.get("filesize") or f.get("filesize_approx") or 0)
        return (is_h264, height, tbr, size)

    best = max(pool, key=sort_key)
    return str(best["format_id"]) if best.get("format_id") else None


class TikTokService:
    """Resilient TikTok downloader using TikWM API (primary) and yt-dlp (fallback)."""

    def __init__(
        self,
        *,
        max_telegram_file_bytes: int = int(49.5 * 1024 * 1024),
        max_concurrent_downloads: int = 4,
        request_timeout_seconds: int = 25,
        download_timeout_seconds: int = 120,
        tikwm_min_interval: float = 1.05,
        proxy_url: str | None = None,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        self.max_telegram_file_bytes = max_telegram_file_bytes
        self.request_timeout_seconds = request_timeout_seconds
        self.download_timeout_seconds = download_timeout_seconds
        self.proxy_url = proxy_url
        self._tikwm_min_interval = tikwm_min_interval

        self._session: aiohttp.ClientSession | None = None
        self._download_semaphore = semaphore or asyncio.Semaphore(max_concurrent_downloads)
        self._tikwm_lock = asyncio.Lock()
        self._last_tikwm_call: float = 0.0

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=30, ttl_dns_cache=300)
            self._session = aiohttp.ClientSession(
                connector=connector,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "*/*",
                },
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def fetch_media_by_id(self, video_id: str) -> TikTokMedia:
        clean_id = re.sub(r"\D+", "", video_id)
        if not clean_id:
            raise TikTokUnavailableError("Некорректный идентификатор ролика.")
        return await self.fetch_media(f"https://www.tiktok.com/@i/video/{clean_id}")

    async def fetch_media(self, url: str) -> TikTokMedia:
        """Fetch TikTok metadata without watermark via TikWM, falling back to yt-dlp."""
        tikwm_error: Exception | None = None

        try:
            return await self._fetch_via_tikwm(url)
        except Exception as exc:
            tikwm_error = exc
            logger.warning("TikWM fetch failed for %s: %s. Trying yt-dlp fallback.", url, exc)

        try:
            return await self._fetch_via_ytdlp(url)
        except TikTokUnavailableError:
            raise
        except Exception as ytdlp_exc:
            logger.error("yt-dlp fallback also failed for %s: %s", url, ytdlp_exc)
            if isinstance(tikwm_error, TikTokUnavailableError):
                raise tikwm_error from ytdlp_exc
            raise TikTokDownloadError(
                "Не удалось получить данные из TikTok. Попробуйте повторить позже."
            ) from ytdlp_exc

    async def _call_tikwm_api(self, url: str) -> dict[str, Any]:
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=self.request_timeout_seconds)

        for attempt in range(2):
            async with self._tikwm_lock:
                elapsed = time.monotonic() - self._last_tikwm_call
                if elapsed < self._tikwm_min_interval:
                    await asyncio.sleep(self._tikwm_min_interval - elapsed)
                self._last_tikwm_call = time.monotonic()

                async with session.post(
                    TIKWM_API_URL,
                    data={"url": url, "hd": "1"},
                    headers={"Accept": "application/json"},
                    timeout=timeout,
                ) as response:
                    if response.status != 200:
                        raise TikTokDownloadError(f"TikWM HTTP {response.status}")
                    payload = await response.json(content_type=None)

            if not isinstance(payload, dict):
                raise TikTokDownloadError("Invalid JSON response from TikWM")

            code = payload.get("code")
            msg = str(payload.get("msg") or "")
            if code == 0 and isinstance(payload.get("data"), dict):
                return payload["data"]

            if "limit" in msg.lower() and attempt == 0:
                await asyncio.sleep(1.2)
                continue

            lowered = msg.lower()
            if any(
                token in lowered
                for token in (
                    "not found",
                    "private",
                    "deleted",
                    "url parsing is failed",
                    "invalid",
                    "no data",
                )
            ):
                raise TikTokUnavailableError(
                    "Видео недоступно: возможно, оно удалено, скрыто настройками приватности или ссылка некорректна."
                )

            raise TikTokDownloadError(f"TikWM error (code={code}): {msg}")

        raise TikTokDownloadError("TikWM rate limit exceeded")

    async def _fetch_via_tikwm(self, url: str) -> TikTokMedia:
        data = await self._call_tikwm_api(url)

        author_raw = data.get("author") if isinstance(data.get("author"), dict) else {}
        author = TikTokAuthor(
            unique_id=author_raw.get("unique_id") or None,
            nickname=author_raw.get("nickname") or None,
        )

        music_info = (
            data.get("music_info") if isinstance(data.get("music_info"), dict) else {}
        )
        music_url = _normalize_tikwm_url(data.get("music") or music_info.get("play"))
        music_title = (music_info.get("title") or "").strip() or None
        music_author = (music_info.get("author") or "").strip() or None

        raw_images = data.get("images")
        images: list[str] = []
        if isinstance(raw_images, list):
            for item in raw_images:
                norm = _normalize_tikwm_url(item)
                if norm:
                    images.append(norm)

        hd_url = _normalize_tikwm_url(data.get("hdplay"))
        sd_url = _normalize_tikwm_url(data.get("play"))

        if images:
            media_type = MediaType.PHOTO_SLIDESHOW
        elif hd_url or sd_url:
            media_type = MediaType.VIDEO
        else:
            raise TikTokUnavailableError(
                "Не удалось найти медиа без водяного знака по этой ссылке."
            )

        return TikTokMedia(
            source_url=url,
            media_type=media_type,
            video_id=str(data.get("id")) if data.get("id") else None,
            title=(data.get("title") or "").strip(),
            author=author,
            duration=_safe_int(data.get("duration")),
            hd_video_url=hd_url,
            sd_video_url=sd_url,
            hd_size_bytes=_safe_int(data.get("hd_size")),
            sd_size_bytes=_safe_int(data.get("size")),
            images=images,
            music_url=music_url,
            music_title=music_title,
            music_author=music_author,
            cover_url=_normalize_tikwm_url(data.get("origin_cover") or data.get("cover")),
            play_count=_safe_int(data.get("play_count")),
            like_count=_safe_int(data.get("digg_count")),
            provider="tikwm",
        )

    def _extract_ytdlp_info_sync(self, url: str) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
            "noprogress": True,
            "socket_timeout": self.request_timeout_seconds,
            "http_headers": {"User-Agent": USER_AGENT},
        }
        if self.proxy_url:
            opts["proxy"] = self.proxy_url
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not isinstance(info, dict):
                raise TikTokUnavailableError("Не удалось распознать видео по этой ссылке.")
            return info

    async def _fetch_via_ytdlp(self, url: str) -> TikTokMedia:
        try:
            info = await asyncio.to_thread(self._extract_ytdlp_info_sync, url)
        except yt_dlp.utils.DownloadError as exc:
            msg = str(exc).lower()
            if any(
                token in msg
                for token in (
                    "private",
                    "deleted",
                    "not available",
                    "unable to extract",
                    "status code 404",
                    "video unavailable",
                    "login required",
                )
            ):
                raise TikTokUnavailableError(
                    "Видео недоступно: возможно, оно удалено, приватное или ограничено автором."
                ) from exc
            raise TikTokDownloadError(f"yt-dlp extraction failed: {exc}") from exc

        formats = info.get("formats") or []
        best_fmt_id = _pick_best_ytdlp_format_id(formats, self.max_telegram_file_bytes)
        selected_fmt = next(
            (f for f in formats if str(f.get("format_id")) == best_fmt_id), None
        )

        if not selected_fmt and not info.get("url"):
            raise TikTokUnavailableError(
                "Не удалось найти видеопоток без водяного знака."
            )

        direct_url = (selected_fmt or info).get("url")
        author = TikTokAuthor(
            unique_id=info.get("uploader") or info.get("uploader_id") or None,
            nickname=info.get("creator") or info.get("uploader") or None,
        )

        return TikTokMedia(
            source_url=url,
            media_type=MediaType.VIDEO,
            video_id=str(info.get("id")) if info.get("id") else None,
            title=(info.get("description") or info.get("title") or "").strip(),
            author=author,
            duration=_safe_int(info.get("duration")),
            hd_video_url=direct_url,
            sd_video_url=direct_url,
            hd_size_bytes=_safe_int(
                (selected_fmt or info).get("filesize")
                or (selected_fmt or info).get("filesize_approx")
            ),
            sd_size_bytes=_safe_int(
                (selected_fmt or info).get("filesize")
                or (selected_fmt or info).get("filesize_approx")
            ),
            cover_url=info.get("thumbnail"),
            play_count=_safe_int(info.get("view_count")),
            like_count=_safe_int(info.get("like_count")),
            width=_safe_int((selected_fmt or info).get("width") or info.get("width")),
            height=_safe_int((selected_fmt or info).get("height") or info.get("height")),
            music_title=(info.get("track") or "").strip() or None,
            music_author=(info.get("artist") or "").strip() or None,
            provider="yt-dlp",
        )

    async def _stream_download_file(
        self,
        url: str,
        dest_path: Path,
        *,
        max_bytes: int,
        timeout_seconds: int | None = None,
        reject_html: bool = True,
        media: TikTokMedia | None = None,
    ) -> int:
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=timeout_seconds or self.download_timeout_seconds)

        written = 0
        try:
            async with session.get(url, timeout=timeout, allow_redirects=True) as response:
                if response.status not in (200, 206):
                    raise TikTokDownloadError(
                        f"Ошибка загрузки файла (HTTP {response.status})."
                    )

                content_type = (response.headers.get("Content-Type") or "").lower()
                if reject_html and any(
                    bad in content_type for bad in ("text/html", "application/json", "text/plain")
                ):
                    raise TikTokDownloadError(
                        f"Источник вернул некорректный тип ответа: {content_type}"
                    )

                content_length = _safe_int(response.headers.get("Content-Length"))
                if content_length is not None and content_length > max_bytes:
                    raise FileTooLargeError(
                        "Файл превышает лимит Telegram (50 МБ).",
                        direct_url=url,
                        size_bytes=content_length,
                        media=media,
                    )

                with dest_path.open("wb") as file_obj:
                    async for chunk in response.content.iter_chunked(CHUNK_SIZE):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > max_bytes:
                            raise FileTooLargeError(
                                "Файл превышает лимит Telegram (50 МБ).",
                                direct_url=url,
                                size_bytes=written,
                                media=media,
                            )
                        file_obj.write(chunk)
        except Exception:
            dest_path.unlink(missing_ok=True)
            raise

        if written < MIN_MEDIA_BYTES:
            dest_path.unlink(missing_ok=True)
            raise TikTokDownloadError("Скачанный файл оказался пустым или повреждённым.")

        return written

    def _download_video_via_ytdlp_sync(self, url: str, dest_dir: Path) -> tuple[Path, dict[str, Any]]:
        file_stem = f"ytdlp_{uuid.uuid4().hex}"
        outtmpl = str(dest_dir / f"{file_stem}.%(ext)s")

        # First inspect formats so we strictly avoid watermarked streams
        info = self._extract_ytdlp_info_sync(url)
        formats = info.get("formats") or []
        best_fmt_id = _pick_best_ytdlp_format_id(formats, self.max_telegram_file_bytes)
        if not best_fmt_id:
            raise TikTokUnavailableError("Не удалось найти поток без водяного знака.")

        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": best_fmt_id,
            "outtmpl": outtmpl,
            "max_filesize": self.max_telegram_file_bytes,
            "noprogress": True,
            "socket_timeout": self.request_timeout_seconds,
            "http_headers": {"User-Agent": USER_AGENT},
        }
        if self.proxy_url:
            opts["proxy"] = self.proxy_url
        with yt_dlp.YoutubeDL(opts) as ydl:
            dl_info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(dl_info)

        file_path = Path(filename)
        if not file_path.exists():
            matches = list(dest_dir.glob(f"{file_stem}.*"))
            if not matches:
                raise FileTooLargeError(
                    "Видео превышает лимит Telegram (50 МБ).",
                    direct_url=(dl_info or {}).get("url"),
                )
            file_path = matches[0]

        size_bytes = file_path.stat().st_size
        if size_bytes > self.max_telegram_file_bytes:
            file_path.unlink(missing_ok=True)
            raise FileTooLargeError(
                "Видео превышает лимит Telegram (50 МБ).",
                direct_url=(dl_info or {}).get("url"),
                size_bytes=size_bytes,
            )

        return file_path, dl_info if isinstance(dl_info, dict) else info

    async def _download_thumbnail(self, cover_url: str | None, dest_dir: Path) -> Path | None:
        if not cover_url:
            return None
        thumb_path = dest_dir / f"thumb_{uuid.uuid4().hex}.jpg"
        try:
            await self._stream_download_file(
                cover_url,
                thumb_path,
                max_bytes=MAX_THUMB_BYTES,
                timeout_seconds=8,
                reject_html=True,
            )
            return thumb_path
        except Exception:
            thumb_path.unlink(missing_ok=True)
            return None

    async def download_video(
        self,
        media: TikTokMedia,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        """Download watermark-free TikTok video with automatic HD -> SD and yt-dlp fallback."""
        async with self._download_semaphore:
            if media.provider == "yt-dlp":
                file_path, info = await asyncio.to_thread(
                    self._download_video_via_ytdlp_sync, media.source_url, dest_dir
                )
                thumb_path = await self._download_thumbnail(media.cover_url, dest_dir)
                return DownloadedVideo(
                    file_path=file_path,
                    media=media,
                    is_hd=(_safe_int(info.get("height")) or 0) >= 720,
                    size_bytes=file_path.stat().st_size,
                    thumbnail_path=thumb_path,
                )

            candidates: list[tuple[str, bool, int | None]] = []
            if prefer_hd:
                if media.hd_video_url:
                    candidates.append((media.hd_video_url, True, media.hd_size_bytes))
                if media.sd_video_url and media.sd_video_url != media.hd_video_url:
                    candidates.append((media.sd_video_url, False, media.sd_size_bytes))
            else:
                if media.sd_video_url:
                    candidates.append((media.sd_video_url, False, media.sd_size_bytes))
                if media.hd_video_url and media.hd_video_url != media.sd_video_url:
                    candidates.append((media.hd_video_url, True, media.hd_size_bytes))

            if not candidates:
                raise TikTokUnavailableError("Не найдена ссылка на видео без водяного знака.")

            used_quality_fallback = False
            last_large_error: FileTooLargeError | None = None
            last_download_error: Exception | None = None

            for idx, (candidate_url, is_hd, expected_size) in enumerate(candidates):
                has_next = idx + 1 < len(candidates)

                if (
                    expected_size is not None
                    and expected_size > self.max_telegram_file_bytes
                ):
                    if has_next:
                        used_quality_fallback = True
                        logger.info(
                            "Skipping %s stream (%d bytes > limit), falling back to next quality.",
                            "HD" if is_hd else "SD",
                            expected_size,
                        )
                        continue
                    last_large_error = FileTooLargeError(
                        "Видео превышает лимит Telegram (50 МБ).",
                        direct_url=candidate_url,
                        size_bytes=expected_size,
                        media=media,
                    )
                    break

                video_path = dest_dir / f"tiktok_{uuid.uuid4().hex}.mp4"
                try:
                    size_bytes = await self._stream_download_file(
                        candidate_url,
                        video_path,
                        max_bytes=self.max_telegram_file_bytes,
                        media=media,
                    )
                    thumb_path = await self._download_thumbnail(media.cover_url, dest_dir)
                    return DownloadedVideo(
                        file_path=video_path,
                        media=media,
                        is_hd=is_hd,
                        size_bytes=size_bytes,
                        thumbnail_path=thumb_path,
                        used_quality_fallback=used_quality_fallback,
                    )
                except FileTooLargeError as exc:
                    last_large_error = exc
                    if has_next:
                        used_quality_fallback = True
                        continue
                    break
                except Exception as exc:
                    last_download_error = exc
                    logger.warning(
                        "Stream download failed (%s): %s", "HD" if is_hd else "SD", exc
                    )
                    continue

            if last_large_error is not None:
                raise last_large_error

            # Final safety net: try downloading directly via yt-dlp
            logger.info("Trying yt-dlp direct download fallback for %s", media.source_url)
            try:
                file_path, info = await asyncio.to_thread(
                    self._download_video_via_ytdlp_sync, media.source_url, dest_dir
                )
                thumb_path = await self._download_thumbnail(media.cover_url, dest_dir)
                return DownloadedVideo(
                    file_path=file_path,
                    media=media,
                    is_hd=(_safe_int(info.get("height")) or 0) >= 720,
                    size_bytes=file_path.stat().st_size,
                    thumbnail_path=thumb_path,
                )
            except FileTooLargeError:
                raise
            except Exception as exc:
                raise TikTokDownloadError(
                    "Не удалось скачать видеофайл. Попробуйте чуть позже."
                ) from (last_download_error or exc)

    async def download_photos(
        self,
        media: TikTokMedia,
        dest_dir: Path,
    ) -> DownloadedPhotos:
        """Download all images of a TikTok photo carousel preserving order."""
        if not media.images:
            raise TikTokUnavailableError("В этой публикации не найдены изображения.")

        async with self._download_semaphore:
            photo_sem = asyncio.Semaphore(5)

            async def _fetch_one(index: int, img_url: str) -> Path | None:
                async with photo_sem:
                    path = dest_dir / f"photo_{index:02d}_{uuid.uuid4().hex[:8]}.jpg"
                    try:
                        await self._stream_download_file(
                            img_url,
                            path,
                            max_bytes=MAX_PHOTO_BYTES,
                            timeout_seconds=30,
                            reject_html=True,
                        )
                        return path
                    except Exception as exc:
                        logger.warning("Failed to download photo #%d: %s", index + 1, exc)
                        path.unlink(missing_ok=True)
                        return None

            results = await asyncio.gather(
                *(_fetch_one(i, u) for i, u in enumerate(media.images))
            )
            paths = [p for p in results if p is not None]
            if not paths:
                raise TikTokDownloadError("Не удалось скачать фотографии из слайд-шоу.")

            return DownloadedPhotos(file_paths=paths, media=media)

    async def download_audio(
        self,
        music_url: str,
        dest_dir: Path,
        *,
        title: str | None = None,
        performer: str | None = None,
    ) -> DownloadedAudio:
        """Download TikTok MP3 audio track."""
        safe_title = (title or "TikTok Audio").strip()
        safe_performer = (performer or "TikTok").strip()
        filename = f"{_sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}.mp3"
        audio_path = dest_dir / filename

        async with self._download_semaphore:
            size_bytes = await self._stream_download_file(
                music_url,
                audio_path,
                max_bytes=self.max_telegram_file_bytes,
                timeout_seconds=60,
                reject_html=True,
            )

        return DownloadedAudio(
            file_path=audio_path,
            title=safe_title[:64],
            performer=safe_performer[:64],
            size_bytes=size_bytes,
        )
