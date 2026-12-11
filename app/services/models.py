from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class Platform(str, Enum):
    TIKTOK = "tiktok"
    INSTAGRAM = "instagram"
    YOUTUBE = "youtube"

    @property
    def label(self) -> str:
        if self is Platform.TIKTOK:
            return "TikTok"
        if self is Platform.INSTAGRAM:
            return "Instagram"
        return "YouTube"


class MediaType(str, Enum):
    VIDEO = "video"
    PHOTO_SLIDESHOW = "photo_slideshow"
    MIXED_CAROUSEL = "mixed_carousel"


@dataclass(frozen=True)
class MediaAuthor:
    unique_id: str | None = None
    nickname: str | None = None
    fallback_name: str = "TikTok"

    @property
    def display_name(self) -> str:
        if self.nickname and self.unique_id:
            if self.nickname.lower() == self.unique_id.lower():
                return f"@{self.unique_id}"
            return f"{self.nickname} (@{self.unique_id})"
        if self.unique_id:
            return f"@{self.unique_id}"
        if self.nickname:
            return self.nickname
        return self.fallback_name


# Backward-compatible alias
TikTokAuthor = MediaAuthor


@dataclass(frozen=True)
class CarouselSlide:
    url: str
    is_video: bool
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    thumbnail_url: str | None = None


@dataclass
class MediaItem:
    source_url: str
    media_type: MediaType
    platform: Platform = Platform.TIKTOK
    video_id: str | None = None
    title: str = ""
    author: MediaAuthor = field(default_factory=MediaAuthor)
    duration: int | None = None
    hd_video_url: str | None = None
    sd_video_url: str | None = None
    hd_size_bytes: int | None = None
    sd_size_bytes: int | None = None
    images: list[str] = field(default_factory=list)
    carousel_slides: list[CarouselSlide] = field(default_factory=list)
    music_url: str | None = None
    music_title: str | None = None
    music_author: str | None = None
    supports_audio_extraction: bool = False
    cover_url: str | None = None
    play_count: int | None = None
    like_count: int | None = None
    width: int | None = None
    height: int | None = None
    quality_label: str | None = None
    provider: str = "tikwm"

    @property
    def best_direct_video_url(self) -> str | None:
        return self.hd_video_url or self.sd_video_url

    @property
    def has_audio(self) -> bool:
        return bool(self.music_url or self.supports_audio_extraction)


# Backward-compatible alias
TikTokMedia = MediaItem


@dataclass
class DownloadedVideo:
    file_path: Path
    media: MediaItem
    is_hd: bool
    size_bytes: int
    thumbnail_path: Path | None = None
    used_quality_fallback: bool = False
    quality_label: str | None = None


@dataclass
class DownloadedAudio:
    file_path: Path
    title: str
    performer: str
    size_bytes: int


@dataclass
class DownloadedPhotos:
    file_paths: list[Path]
    media: MediaItem


@dataclass
class DownloadedCarouselItem:
    file_path: Path
    is_video: bool
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    thumbnail_path: Path | None = None


@dataclass
class DownloadedCarousel:
    items: list[DownloadedCarouselItem]
    media: MediaItem


class MediaError(Exception):
    """Base error for media processing across all platforms."""


class MediaUnavailableError(MediaError):
    """Content is private, deleted, region-locked, live-only, or invalid."""


class MediaAuthRequiredError(MediaError):
    """Platform requested login or anti-bot verification on the server IP."""


class MediaDownloadError(MediaError):
    """Temporary error fetching metadata or downloading media."""


class FileTooLargeError(MediaError):
    """Media exceeds Telegram's upload size limit."""

    def __init__(
        self,
        message: str,
        *,
        direct_url: str | None = None,
        size_bytes: int | None = None,
        media: MediaItem | None = None,
        can_fallback_audio: bool = False,
    ) -> None:
        super().__init__(message)
        self.direct_url = direct_url
        self.size_bytes = size_bytes
        self.media = media
        self.can_fallback_audio = can_fallback_audio


class YouTubeFallbackCardError(MediaError):
    """Raised when server-side YouTube extraction is blocked, carrying oEmbed card metadata."""

    def __init__(
        self,
        message: str,
        *,
        video_url: str,
        video_id: str | None = None,
        title: str = "YouTube",
        author_name: str = "YouTube",
        thumbnail_url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.video_url = video_url
        self.video_id = video_id
        self.title = title
        self.author_name = author_name
        self.thumbnail_url = thumbnail_url


# Backward-compatible exception aliases
TikTokError = MediaError
TikTokUnavailableError = MediaUnavailableError
TikTokDownloadError = MediaDownloadError
