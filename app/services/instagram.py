from __future__ import annotations

import asyncio
import html as html_lib
import http.cookiejar
import json
import logging
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

import aiohttp
import instaloader
import yt_dlp

from app.services.cookies import resolve_ffmpeg_location, temporary_cookiefile
from app.services.models import (
    CarouselSlide,
    DownloadedAudio,
    DownloadedCarousel,
    DownloadedCarouselItem,
    DownloadedPhotos,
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
from app.services.url_parser import extract_instagram_shortcode

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

CHUNK_SIZE = 64 * 1024
MIN_MEDIA_BYTES = 1024
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_THUMB_BYTES = 200 * 1024


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else None
    except (TypeError, ValueError):
        return None


def _sanitize_filename(name: str, fallback: str = "instagram_audio") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "", name).strip(" .")
    return cleaned[:64] if cleaned else fallback


def _classify_instagram_error(exc: Exception) -> Exception:
    msg = str(exc).lower()
    if any(
        token in msg
        for token in (
            "login required",
            "rate-limit",
            "rate limit",
            "401 unauthorized",
            "429",
            "please wait a few minutes",
            "checkpoint",
            "cookies",
            "empty media response",
            "requested content is not available",
        )
    ):
        return MediaAuthRequiredError(
            "Instagram временно ограничил доступ или запросил авторизацию для этой публикации. "
            "Попробуйте чуть позже."
        )
    if any(
        token in msg
        for token in (
            "not found",
            "404",
            "private",
            "deleted",
            "does not exist",
            "unavailable",
            "restricted",
        )
    ):
        return MediaUnavailableError(
            "Публикация Instagram недоступна: возможно, аккаунт закрыт, пост удалён или ссылка некорректна."
        )
    return MediaDownloadError(
        "Не удалось загрузить публикацию из Instagram. Попробуйте повторить чуть позже."
    )


def _is_no_video_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "no video in this post" in msg or "there is no video" in msg


def _unescape_ig_url(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = (
        html_lib.unescape(raw)
        .replace("\\u0026", "&")
        .replace("\\/", "/")
        .strip()
    )
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    return None


def parse_instagram_embed_html(
    html_text: str,
    shortcode: str,
    canonical_url: str,
) -> MediaItem | None:
    """Extract video, photo, or carousel metadata from Instagram's public /embed/captioned/ HTML."""
    shortcode_media: dict[str, Any] | None = None

    # 1. Try structured JSON embedded inside contextJSON / gql_data
    ctx_match = re.search(r'"contextJSON"\s*:\s*"((?:\\.|[^"\\])+)"', html_text)
    if ctx_match:
        try:
            ctx_raw = json.loads(f'"{ctx_match.group(1)}"')
            ctx_data = json.loads(ctx_raw)
            gql = ctx_data.get("gql_data") if isinstance(ctx_data, dict) else None
            if isinstance(gql, dict) and isinstance(gql.get("shortcode_media"), dict):
                shortcode_media = gql["shortcode_media"]
        except Exception:
            pass

    if shortcode_media is None:
        sm_match = re.search(r'"shortcode_media"\s*:\s*(\{.+?\})\s*,\s*"extensions"', html_text)
        if sm_match:
            try:
                shortcode_media = json.loads(sm_match.group(1))
            except Exception:
                pass

    if isinstance(shortcode_media, dict):
        owner = shortcode_media.get("owner") if isinstance(shortcode_media.get("owner"), dict) else {}
        username = owner.get("username") or None
        full_name = owner.get("full_name") or None
        author = MediaAuthor(unique_id=username, nickname=full_name, fallback_name="Instagram")

        caption_edges = (
            (shortcode_media.get("edge_media_to_caption") or {}).get("edges") or []
        )
        caption = ""
        if caption_edges and isinstance(caption_edges[0], dict):
            caption = str((caption_edges[0].get("node") or {}).get("text") or "").strip()

        likes = _safe_int(
            (shortcode_media.get("edge_media_preview_like") or {}).get("count")
        )
        views = _safe_int(shortcode_media.get("video_view_count"))
        duration = _safe_int(shortcode_media.get("video_duration"))
        cover_url = _unescape_ig_url(shortcode_media.get("display_url"))

        sidecar = shortcode_media.get("edge_sidecar_to_children")
        if isinstance(sidecar, dict) and isinstance(sidecar.get("edges"), list):
            slides: list[CarouselSlide] = []
            for edge in sidecar["edges"]:
                node = edge.get("node") if isinstance(edge, dict) else None
                if not isinstance(node, dict):
                    continue
                is_vid = bool(node.get("is_video"))
                vid_url = _unescape_ig_url(node.get("video_url"))
                img_url = _unescape_ig_url(node.get("display_url"))
                if is_vid and vid_url:
                    slides.append(
                        CarouselSlide(url=vid_url, is_video=True, thumbnail_url=img_url)
                    )
                elif img_url:
                    slides.append(CarouselSlide(url=img_url, is_video=False))

            if slides:
                if not any(s.is_video for s in slides):
                    return MediaItem(
                        source_url=canonical_url,
                        media_type=MediaType.PHOTO_SLIDESHOW,
                        platform=Platform.INSTAGRAM,
                        video_id=shortcode,
                        title=caption,
                        author=author,
                        images=[s.url for s in slides],
                        cover_url=cover_url,
                        like_count=likes,
                        provider="ig_embed",
                    )
                return MediaItem(
                    source_url=canonical_url,
                    media_type=MediaType.MIXED_CAROUSEL,
                    platform=Platform.INSTAGRAM,
                    video_id=shortcode,
                    title=caption,
                    author=author,
                    carousel_slides=slides,
                    cover_url=cover_url,
                    like_count=likes,
                    provider="ig_embed",
                )

        video_url = _unescape_ig_url(shortcode_media.get("video_url"))
        if shortcode_media.get("is_video") and video_url:
            return MediaItem(
                source_url=canonical_url,
                media_type=MediaType.VIDEO,
                platform=Platform.INSTAGRAM,
                video_id=shortcode,
                title=caption,
                author=author,
                duration=duration,
                hd_video_url=video_url,
                sd_video_url=video_url,
                supports_audio_extraction=True,
                music_title=caption[:60] or f"Instagram {shortcode}",
                music_author=author.display_name,
                cover_url=cover_url,
                play_count=views,
                like_count=likes,
                provider="ig_embed",
            )

        if cover_url:
            return MediaItem(
                source_url=canonical_url,
                media_type=MediaType.PHOTO_SLIDESHOW,
                platform=Platform.INSTAGRAM,
                video_id=shortcode,
                title=caption,
                author=author,
                images=[cover_url],
                cover_url=cover_url,
                like_count=likes,
                provider="ig_embed",
            )

    # 2. Direct regex fallback for video_url or EmbeddedMediaImage inside embed HTML
    vid_match = re.search(r'"video_url"\s*:\s*"(https?:[^"]+)"', html_text)
    if vid_match:
        video_url = _unescape_ig_url(vid_match.group(1))
        if video_url:
            return MediaItem(
                source_url=canonical_url,
                media_type=MediaType.VIDEO,
                platform=Platform.INSTAGRAM,
                video_id=shortcode,
                author=MediaAuthor(fallback_name="Instagram"),
                hd_video_url=video_url,
                sd_video_url=video_url,
                supports_audio_extraction=True,
                music_title=f"Instagram {shortcode}",
                music_author="Instagram",
                provider="ig_embed",
            )

    img_match = re.search(
        r'<img[^>]+class="[^"]*EmbeddedMediaImage[^"]*"[^>]+src="(https?:[^"]+)"',
        html_text,
        re.IGNORECASE,
    )
    if img_match:
        img_url = _unescape_ig_url(img_match.group(1))
        if img_url:
            return MediaItem(
                source_url=canonical_url,
                media_type=MediaType.PHOTO_SLIDESHOW,
                platform=Platform.INSTAGRAM,
                video_id=shortcode,
                author=MediaAuthor(fallback_name="Instagram"),
                images=[img_url],
                cover_url=img_url,
                provider="ig_embed",
            )

    return None


def _apply_netscape_cookies_to_instaloader(
    loader: instaloader.Instaloader, cookie_path: Path | None
) -> None:
    if cookie_path is None:
        return
    jar = http.cookiejar.MozillaCookieJar(str(cookie_path))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception as exc:
        logger.warning("Failed to parse Instagram cookies for instaloader: %s", exc)
        return

    for cookie in jar:
        if "instagram.com" in (cookie.domain or "").lower():
            loader.context._session.cookies.set(
                cookie.name,
                cookie.value,
                domain=cookie.domain,
                path=cookie.path,
            )


class InstagramService:
    """Downloads Instagram Reels, videos, photo posts, mixed carousels, and MP3 audio."""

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

        self._session: aiohttp.ClientSession | None = None
        self._download_semaphore = semaphore or asyncio.Semaphore(max_concurrent_downloads)

    @property
    def has_ffmpeg(self) -> bool:
        return bool(self._ffmpeg_location)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=20, ttl_dns_cache=300)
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
            "socket_timeout": self.request_timeout_seconds,
            "http_headers": {"User-Agent": USER_AGENT},
        }
        if self._ffmpeg_location:
            opts["ffmpeg_location"] = self._ffmpeg_location
        if self.proxy_url:
            opts["proxy"] = self.proxy_url
        if cookie_path is not None:
            opts["cookiefile"] = str(cookie_path)
        return opts

    async def _resolve_share_url(self, url: str) -> str:
        if "/share/" not in url.lower():
            return url
        try:
            session = await self._get_session()
            timeout = aiohttp.ClientTimeout(total=15)
            async with session.get(url, timeout=timeout, allow_redirects=True) as resp:
                resolved = str(resp.url)
                if extract_instagram_shortcode(resolved):
                    return resolved
        except Exception as exc:
            logger.debug("Could not pre-resolve Instagram share URL %s: %s", url, exc)
        return url

    def _extract_ytdlp_info_sync(self, url: str) -> dict[str, Any]:
        with temporary_cookiefile(self.cookies_raw) as cookie_path:
            opts = self._base_ydl_opts(cookie_path)
            opts["skip_download"] = True
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not isinstance(info, dict):
                    raise MediaUnavailableError("Не удалось распознать публикацию Instagram.")
                return info

    def _fetch_instaloader_sync(self, url: str, shortcode: str) -> MediaItem:
        with temporary_cookiefile(self.cookies_raw) as cookie_path:
            loader = instaloader.Instaloader(
                download_pictures=False,
                download_videos=False,
                download_video_thumbnails=False,
                download_geotags=False,
                download_comments=False,
                save_metadata=False,
                compress_json=False,
                quiet=True,
                max_connection_attempts=2,
            )
            if self.proxy_url:
                loader.context._session.proxies = {
                    "http": self.proxy_url,
                    "https": self.proxy_url,
                }
            _apply_netscape_cookies_to_instaloader(loader, cookie_path)

            try:
                post = instaloader.Post.from_shortcode(loader.context, shortcode)
            except instaloader.exceptions.BadResponseException as exc:
                raise MediaUnavailableError(
                    "Публикация Instagram не найдена или скрыта настройками приватности."
                ) from exc
            except Exception as exc:
                raise _classify_instagram_error(exc) from exc

            owner_username = getattr(post, "owner_username", None) or None
            caption = (getattr(post, "caption", None) or "").strip()
            likes = _safe_int(getattr(post, "likes", None))
            views = _safe_int(getattr(post, "video_view_count", None))
            duration = _safe_int(getattr(post, "video_duration", None))
            cover_url = getattr(post, "url", None)

            author = MediaAuthor(
                unique_id=owner_username,
                nickname=None,
                fallback_name="Instagram",
            )
            canonical_url = f"https://www.instagram.com/p/{shortcode}/"

            typename = getattr(post, "typename", "")
            if typename == "GraphSidecar":
                slides: list[CarouselSlide] = []
                for node in post.get_sidecar_nodes():
                    if node.is_video and node.video_url:
                        slides.append(
                            CarouselSlide(
                                url=node.video_url,
                                is_video=True,
                                thumbnail_url=node.display_url,
                            )
                        )
                    elif node.display_url:
                        slides.append(
                            CarouselSlide(
                                url=node.display_url,
                                is_video=False,
                            )
                        )

                if not slides:
                    raise MediaUnavailableError("В карусели Instagram не найдено медиафайлов.")

                has_video = any(s.is_video for s in slides)
                if not has_video:
                    return MediaItem(
                        source_url=canonical_url,
                        media_type=MediaType.PHOTO_SLIDESHOW,
                        platform=Platform.INSTAGRAM,
                        video_id=shortcode,
                        title=caption,
                        author=author,
                        images=[s.url for s in slides],
                        cover_url=cover_url,
                        like_count=likes,
                        provider="instaloader",
                    )

                if len(slides) == 1 and slides[0].is_video:
                    return MediaItem(
                        source_url=canonical_url,
                        media_type=MediaType.VIDEO,
                        platform=Platform.INSTAGRAM,
                        video_id=shortcode,
                        title=caption,
                        author=author,
                        duration=duration,
                        hd_video_url=slides[0].url,
                        sd_video_url=slides[0].url,
                        supports_audio_extraction=True,
                        music_title=caption[:60] or f"Instagram {shortcode}",
                        music_author=author.display_name,
                        cover_url=slides[0].thumbnail_url or cover_url,
                        play_count=views,
                        like_count=likes,
                        provider="instaloader",
                    )

                return MediaItem(
                    source_url=canonical_url,
                    media_type=MediaType.MIXED_CAROUSEL,
                    platform=Platform.INSTAGRAM,
                    video_id=shortcode,
                    title=caption,
                    author=author,
                    carousel_slides=slides,
                    cover_url=cover_url,
                    like_count=likes,
                    provider="instaloader",
                )

            if post.is_video and post.video_url:
                return MediaItem(
                    source_url=canonical_url,
                    media_type=MediaType.VIDEO,
                    platform=Platform.INSTAGRAM,
                    video_id=shortcode,
                    title=caption,
                    author=author,
                    duration=duration,
                    hd_video_url=post.video_url,
                    sd_video_url=post.video_url,
                    supports_audio_extraction=True,
                    music_title=caption[:60] or f"Instagram {shortcode}",
                    music_author=author.display_name,
                    cover_url=cover_url,
                    play_count=views,
                    like_count=likes,
                    provider="instaloader",
                )

            if cover_url:
                return MediaItem(
                    source_url=canonical_url,
                    media_type=MediaType.PHOTO_SLIDESHOW,
                    platform=Platform.INSTAGRAM,
                    video_id=shortcode,
                    title=caption,
                    author=author,
                    images=[cover_url],
                    cover_url=cover_url,
                    like_count=likes,
                    provider="instaloader",
                )

            raise MediaUnavailableError("Не удалось извлечь медиа из этой публикации Instagram.")

    def _build_media_from_ytdlp_info(self, url: str, info: dict[str, Any]) -> MediaItem:
        shortcode = extract_instagram_shortcode(url) or str(info.get("id") or "") or None
        entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]

        if entries:
            slides: list[CarouselSlide] = []
            for entry in entries:
                entry_url = entry.get("url")
                if not entry_url and entry.get("formats"):
                    mp4_fmts = [
                        f for f in entry["formats"]
                        if f.get("url") and str(f.get("vcodec") or "none") != "none"
                    ]
                    if mp4_fmts:
                        entry_url = mp4_fmts[-1]["url"]
                if entry_url:
                    slides.append(
                        CarouselSlide(
                            url=entry_url,
                            is_video=True,
                            width=_safe_int(entry.get("width")),
                            height=_safe_int(entry.get("height")),
                            duration=_safe_int(entry.get("duration")),
                            thumbnail_url=entry.get("thumbnail"),
                        )
                    )
            if slides:
                first = entries[0]
                uploader_id = (
                    first.get("channel") or first.get("uploader_id") or info.get("uploader_id") or None
                )
                nickname = first.get("uploader") or info.get("uploader") or None
                title = (info.get("description") or first.get("description") or info.get("title") or "").strip()
                return MediaItem(
                    source_url=info.get("webpage_url") or url,
                    media_type=MediaType.MIXED_CAROUSEL,
                    platform=Platform.INSTAGRAM,
                    video_id=shortcode,
                    title=title,
                    author=MediaAuthor(
                        unique_id=str(uploader_id).lstrip("@") if uploader_id else None,
                        nickname=nickname,
                        fallback_name="Instagram",
                    ),
                    carousel_slides=slides,
                    cover_url=first.get("thumbnail"),
                    like_count=_safe_int(first.get("like_count") or info.get("like_count")),
                    provider="yt-dlp",
                )

        uploader_id = info.get("channel") or info.get("uploader_id") or None
        nickname = info.get("uploader") or None
        title = (info.get("description") or info.get("title") or "").strip()
        author = MediaAuthor(
            unique_id=str(uploader_id).lstrip("@") if uploader_id else None,
            nickname=nickname,
            fallback_name="Instagram",
        )
        return MediaItem(
            source_url=info.get("webpage_url") or url,
            media_type=MediaType.VIDEO,
            platform=Platform.INSTAGRAM,
            video_id=shortcode,
            title=title,
            author=author,
            duration=_safe_int(info.get("duration")),
            supports_audio_extraction=True,
            music_title=title[:60] or (f"Instagram {shortcode}" if shortcode else "Instagram Audio"),
            music_author=author.display_name,
            cover_url=info.get("thumbnail"),
            play_count=_safe_int(info.get("view_count")),
            like_count=_safe_int(info.get("like_count")),
            width=_safe_int(info.get("width")),
            height=_safe_int(info.get("height")),
            provider="yt-dlp",
        )

    async def fetch_media_by_shortcode(self, shortcode: str) -> MediaItem:
        clean = re.sub(r"[^A-Za-z0-9_-]+", "", shortcode)
        if not clean:
            raise MediaUnavailableError("Некорректный идентификатор публикации Instagram.")
        return await self.fetch_media(f"https://www.instagram.com/reel/{clean}/")

    async def _fetch_via_embed(self, shortcode: str, canonical_url: str) -> MediaItem | None:
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=15)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Mode": "navigate",
        }
        for kind in ("reel", "p"):
            embed_url = f"https://www.instagram.com/{kind}/{shortcode}/embed/captioned/"
            try:
                async with session.get(
                    embed_url, headers=headers, timeout=timeout, allow_redirects=True
                ) as resp:
                    if resp.status != 200:
                        continue
                    html_text = await resp.text(errors="ignore")
                parsed = parse_instagram_embed_html(html_text, shortcode, canonical_url)
                if parsed is not None:
                    return parsed
            except Exception as exc:
                logger.debug("Instagram embed fetch failed for %s: %s", embed_url, exc)
        return None

    async def fetch_media(self, url: str) -> MediaItem:
        resolved_url = await self._resolve_share_url(url)
        shortcode = extract_instagram_shortcode(resolved_url)
        canonical_url = f"https://www.instagram.com/p/{shortcode}/" if shortcode else resolved_url
        is_post_url = "/p/" in resolved_url.lower()

        ytdlp_info: dict[str, Any] | None = None
        ytdlp_error: Exception | None = None

        try:
            ytdlp_info = await asyncio.to_thread(self._extract_ytdlp_info_sync, resolved_url)
        except Exception as exc:
            ytdlp_error = exc
            logger.info("Instagram yt-dlp fetch failed for %s: %s", resolved_url, exc)

        # If yt-dlp returned a single video (and not a multi-item /p/ playlist), use it directly
        if ytdlp_info is not None:
            entries = ytdlp_info.get("entries")
            if not entries:
                return self._build_media_from_ytdlp_info(resolved_url, ytdlp_info)

            # Carousel detected on /p/ — try embed & instaloader first so we don't miss photo slides!
            if shortcode and is_post_url:
                embed_media = await self._fetch_via_embed(shortcode, canonical_url)
                if embed_media is not None:
                    return embed_media
                try:
                    return await asyncio.to_thread(
                        self._fetch_instaloader_sync, resolved_url, shortcode
                    )
                except Exception as ig_exc:
                    logger.warning(
                        "Instaloader carousel fetch failed for %s (%s); using yt-dlp video entries.",
                        shortcode,
                        ig_exc,
                    )
            return self._build_media_from_ytdlp_info(resolved_url, ytdlp_info)

        # Zero-cookie Layer 2: public Instagram /embed/captioned/ page
        if shortcode:
            embed_media = await self._fetch_via_embed(shortcode, canonical_url)
            if embed_media is not None:
                logger.info("Instagram embed fallback succeeded for %s", shortcode)
                return embed_media

        # Zero-cookie Layer 3: instaloader (photo posts & mixed carousels)
        if shortcode:
            try:
                return await asyncio.to_thread(
                    self._fetch_instaloader_sync, resolved_url, shortcode
                )
            except Exception as ig_exc:
                logger.warning("Instaloader fallback failed for %s: %s", shortcode, ig_exc)
                if ytdlp_error is not None and not _is_no_video_error(ytdlp_error):
                    raise _classify_instagram_error(ytdlp_error) from ig_exc
                if isinstance(ig_exc, (MediaUnavailableError, MediaAuthRequiredError, MediaDownloadError)):
                    raise
                raise _classify_instagram_error(ig_exc) from ig_exc

        if ytdlp_error is not None:
            raise _classify_instagram_error(ytdlp_error) from ytdlp_error
        raise MediaDownloadError("Не удалось обработать ссылку Instagram.")

    async def _stream_download_file(
        self,
        url: str,
        dest_path: Path,
        *,
        max_bytes: int,
        timeout_seconds: int | None = None,
        media: MediaItem | None = None,
    ) -> int:
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=timeout_seconds or self.download_timeout_seconds)
        written = 0
        try:
            async with session.get(url, timeout=timeout, allow_redirects=True) as response:
                if response.status not in (200, 206):
                    raise MediaDownloadError(f"Ошибка загрузки файла (HTTP {response.status}).")

                content_type = (response.headers.get("Content-Type") or "").lower()
                if any(bad in content_type for bad in ("text/html", "application/json", "text/plain")):
                    raise MediaDownloadError(f"Некорректный тип ответа: {content_type}")

                content_length = _safe_int(response.headers.get("Content-Length"))
                if content_length is not None and content_length > max_bytes:
                    raise FileTooLargeError(
                        "Файл превышает лимит Telegram (50 МБ).",
                        direct_url=url,
                        size_bytes=content_length,
                        media=media,
                    )

                with dest_path.open("wb") as fh:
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
                        fh.write(chunk)
        except Exception:
            dest_path.unlink(missing_ok=True)
            raise

        if written < MIN_MEDIA_BYTES:
            dest_path.unlink(missing_ok=True)
            raise MediaDownloadError("Скачанный файл оказался пустым.")
        return written

    async def _download_thumbnail(self, cover_url: str | None, dest_dir: Path) -> Path | None:
        if not cover_url:
            return None
        thumb_path = dest_dir / f"ig_thumb_{uuid.uuid4().hex}.jpg"
        try:
            await self._stream_download_file(
                cover_url,
                thumb_path,
                max_bytes=MAX_THUMB_BYTES,
                timeout_seconds=10,
            )
            return thumb_path
        except Exception:
            thumb_path.unlink(missing_ok=True)
            return None

    def _download_video_ytdlp_sync(
        self, url: str, dest_dir: Path, *, prefer_hd: bool
    ) -> tuple[Path, dict[str, Any]]:
        file_stem = f"ig_{uuid.uuid4().hex}"
        outtmpl = str(dest_dir / f"{file_stem}.%(ext)s")

        if self.has_ffmpeg:
            fmt = (
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
                if prefer_hd
                else "bestvideo[ext=mp4][height<=720]+bestaudio[ext=m4a]/best[ext=mp4][height<=720]/best[ext=mp4]/best"
            )
        else:
            fmt = "best[ext=mp4]/best"

        with temporary_cookiefile(self.cookies_raw) as cookie_path:
            opts = self._base_ydl_opts(cookie_path)
            opts.update(
                {
                    "format": fmt,
                    "outtmpl": outtmpl,
                    "noplaylist": True,
                    "max_filesize": self.max_telegram_file_bytes,
                }
            )
            if self.has_ffmpeg:
                opts["merge_output_format"] = "mp4"

            with yt_dlp.YoutubeDL(opts) as ydl:
                dl_info = ydl.extract_info(url, download=True)
                prepared = Path(ydl.prepare_filename(dl_info))

        file_path = prepared
        if not file_path.exists():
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
                        "Видео Instagram превышает лимит Telegram (50 МБ).",
                        direct_url=url,
                        can_fallback_audio=True,
                    )
                file_path = matches[0]

        size_bytes = file_path.stat().st_size
        if size_bytes > self.max_telegram_file_bytes:
            file_path.unlink(missing_ok=True)
            raise FileTooLargeError(
                "Видео Instagram превышает лимит Telegram (50 МБ).",
                direct_url=url,
                size_bytes=size_bytes,
                can_fallback_audio=True,
            )
        return file_path, dl_info if isinstance(dl_info, dict) else {}

    async def download_video(
        self,
        media: MediaItem,
        dest_dir: Path,
        *,
        prefer_hd: bool = True,
    ) -> DownloadedVideo:
        async with self._download_semaphore:
            if media.provider in {"instaloader", "ig_embed"} and media.hd_video_url:
                video_path = dest_dir / f"ig_{uuid.uuid4().hex}.mp4"
                size_bytes = await self._stream_download_file(
                    media.hd_video_url,
                    video_path,
                    max_bytes=self.max_telegram_file_bytes,
                    media=media,
                )
                thumb_path = await self._download_thumbnail(media.cover_url, dest_dir)
                return DownloadedVideo(
                    file_path=video_path,
                    media=media,
                    is_hd=True,
                    size_bytes=size_bytes,
                    thumbnail_path=thumb_path,
                    quality_label="HD",
                )

            try:
                file_path, dl_info = await asyncio.to_thread(
                    self._download_video_ytdlp_sync,
                    media.source_url,
                    dest_dir,
                    prefer_hd=prefer_hd,
                )
            except (FileTooLargeError, MediaUnavailableError):
                raise
            except Exception as exc:
                shortcode = media.video_id or extract_instagram_shortcode(media.source_url)
                if shortcode:
                    embed_media = await self._fetch_via_embed(shortcode, media.source_url)
                    if embed_media and embed_media.hd_video_url:
                        video_path = dest_dir / f"ig_{uuid.uuid4().hex}.mp4"
                        size_bytes = await self._stream_download_file(
                            embed_media.hd_video_url,
                            video_path,
                            max_bytes=self.max_telegram_file_bytes,
                            media=embed_media,
                        )
                        thumb_path = await self._download_thumbnail(
                            embed_media.cover_url or media.cover_url, dest_dir
                        )
                        return DownloadedVideo(
                            file_path=video_path,
                            media=media,
                            is_hd=True,
                            size_bytes=size_bytes,
                            thumbnail_path=thumb_path,
                            quality_label="HD",
                        )
                if isinstance(exc, (MediaAuthRequiredError, MediaDownloadError)):
                    raise
                if isinstance(exc, yt_dlp.utils.DownloadError):
                    raise _classify_instagram_error(exc) from exc
                raise MediaDownloadError(
                    "Не удалось скачать видео из Instagram. Попробуйте чуть позже."
                ) from exc

            width = _safe_int(dl_info.get("width")) or media.width
            height = _safe_int(dl_info.get("height")) or media.height
            media.width = width
            media.height = height
            is_hd = (height or 0) >= 720
            quality_label = f"{height}p" if height else ("HD" if is_hd else "SD")
            thumb_path = await self._download_thumbnail(media.cover_url, dest_dir)

            return DownloadedVideo(
                file_path=file_path,
                media=media,
                is_hd=is_hd,
                size_bytes=file_path.stat().st_size,
                thumbnail_path=thumb_path,
                quality_label=quality_label,
            )

    async def download_photos(self, media: MediaItem, dest_dir: Path) -> DownloadedPhotos:
        if not media.images:
            raise MediaUnavailableError("В этой публикации Instagram не найдены изображения.")

        async with self._download_semaphore:
            photo_sem = asyncio.Semaphore(4)

            async def _fetch_one(index: int, img_url: str) -> Path | None:
                async with photo_sem:
                    path = dest_dir / f"ig_photo_{index:02d}_{uuid.uuid4().hex[:8]}.jpg"
                    try:
                        await self._stream_download_file(
                            img_url,
                            path,
                            max_bytes=MAX_PHOTO_BYTES,
                            timeout_seconds=30,
                        )
                        return path
                    except Exception as exc:
                        logger.warning("Failed to download Instagram photo #%d: %s", index + 1, exc)
                        path.unlink(missing_ok=True)
                        return None

            results = await asyncio.gather(
                *(_fetch_one(i, u) for i, u in enumerate(media.images))
            )
            paths = [p for p in results if p is not None]
            if not paths:
                raise MediaDownloadError("Не удалось скачать фотографии из публикации Instagram.")
            return DownloadedPhotos(file_paths=paths, media=media)

    async def download_carousel(self, media: MediaItem, dest_dir: Path) -> DownloadedCarousel:
        if not media.carousel_slides:
            raise MediaUnavailableError("В этой карусели Instagram не найдены медиафайлы.")

        async with self._download_semaphore:
            slide_sem = asyncio.Semaphore(3)

            async def _fetch_slide(index: int, slide: CarouselSlide) -> DownloadedCarouselItem | None:
                async with slide_sem:
                    ext = "mp4" if slide.is_video else "jpg"
                    max_size = self.max_telegram_file_bytes if slide.is_video else MAX_PHOTO_BYTES
                    path = dest_dir / f"ig_slide_{index:02d}_{uuid.uuid4().hex[:8]}.{ext}"
                    try:
                        await self._stream_download_file(
                            slide.url,
                            path,
                            max_bytes=max_size,
                            timeout_seconds=90 if slide.is_video else 30,
                        )
                        thumb = (
                            await self._download_thumbnail(slide.thumbnail_url, dest_dir)
                            if slide.is_video and slide.thumbnail_url
                            else None
                        )
                        return DownloadedCarouselItem(
                            file_path=path,
                            is_video=slide.is_video,
                            width=slide.width,
                            height=slide.height,
                            duration=slide.duration,
                            thumbnail_path=thumb,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Failed to download Instagram carousel slide #%d: %s", index + 1, exc
                        )
                        path.unlink(missing_ok=True)
                        return None

            results = await asyncio.gather(
                *(_fetch_slide(i, s) for i, s in enumerate(media.carousel_slides))
            )
            items = [item for item in results if item is not None]
            if not items:
                raise MediaDownloadError("Не удалось скачать медиафайлы из карусели Instagram.")
            return DownloadedCarousel(items=items, media=media)

    def _download_audio_sync(
        self,
        source_url: str,
        dest_dir: Path,
        *,
        title: str | None,
        performer: str | None,
    ) -> DownloadedAudio:
        safe_title = (title or "Instagram Audio").strip()
        safe_performer = (performer or "Instagram").strip()
        file_stem = f"{_sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}"
        outtmpl = str(dest_dir / f"{file_stem}.%(ext)s")

        with temporary_cookiefile(self.cookies_raw) as cookie_path:
            opts = self._base_ydl_opts(cookie_path)
            opts.update(
                {
                    "format": "bestaudio/best",
                    "noplaylist": True,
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
                ydl.extract_info(source_url, download=True)

        matches = sorted(
            (p for p in dest_dir.glob(f"{file_stem}.*") if p.suffix.lower() not in {".part", ".ytdl"}),
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        if not matches:
            raise MediaDownloadError("Не удалось извлечь аудиодорожку из публикации Instagram.")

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

    def _extract_mp3_with_ffmpeg_sync(self, video_path: Path, mp3_path: Path) -> None:
        if not self._ffmpeg_location:
            raise MediaDownloadError("FFmpeg недоступен для извлечения MP3.")
        cmd = [
            self._ffmpeg_location,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-vn",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            str(mp3_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if proc.returncode != 0 or not mp3_path.exists():
            raise MediaDownloadError(f"FFmpeg MP3 error: {proc.stderr.strip()[:200]}")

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
            except (FileTooLargeError, MediaUnavailableError):
                raise
            except Exception as exc:
                # Zero-cookie fallback: download Reel video via embed + extract MP3 locally with ffmpeg
                shortcode = extract_instagram_shortcode(source_url)
                if shortcode and self.has_ffmpeg:
                    embed_media = await self._fetch_via_embed(shortcode, source_url)
                    if embed_media and embed_media.hd_video_url:
                        safe_title = (title or embed_media.music_title or "Instagram Audio").strip()
                        safe_performer = (performer or embed_media.music_author or "Instagram").strip()
                        tmp_mp4 = dest_dir / f"ig_aud_src_{uuid.uuid4().hex}.mp4"
                        out_mp3 = dest_dir / f"{_sanitize_filename(safe_title)}_{uuid.uuid4().hex[:6]}.mp3"
                        try:
                            await self._stream_url_to_mp4(embed_media.hd_video_url, tmp_mp4)
                            await asyncio.to_thread(
                                self._extract_mp3_with_ffmpeg_sync, tmp_mp4, out_mp3
                            )
                            size_bytes = out_mp3.stat().st_size
                            if size_bytes <= self.max_telegram_file_bytes:
                                return DownloadedAudio(
                                    file_path=out_mp3,
                                    title=safe_title[:64],
                                    performer=safe_performer[:64],
                                    size_bytes=size_bytes,
                                )
                        except Exception as fb_exc:
                            logger.warning("Instagram embed->ffmpeg MP3 fallback failed: %s", fb_exc)
                            out_mp3.unlink(missing_ok=True)
                        finally:
                            tmp_mp4.unlink(missing_ok=True)

                if isinstance(exc, (MediaAuthRequiredError, MediaDownloadError)):
                    raise
                if isinstance(exc, yt_dlp.utils.DownloadError):
                    raise _classify_instagram_error(exc) from exc
                raise MediaDownloadError(
                    "Не удалось извлечь аудио из Instagram. Попробуйте чуть позже."
                ) from exc

    async def _stream_url_to_mp4(self, url: str, dest_path: Path) -> int:
        return await self._stream_download_file(
            url, dest_path, max_bytes=self.max_telegram_file_bytes
        )
