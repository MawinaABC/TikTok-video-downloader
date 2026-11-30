from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class MediaType(str, Enum):
    VIDEO = "video"
    PHOTO_SLIDESHOW = "photo_slideshow"


@dataclass(frozen=True)
class TikTokAuthor:
    unique_id: str | None = None
    nickname: str | None = None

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
        return "TikTok"


@dataclass
class TikTokMedia:
    source_url: str
    media_type: MediaType
    video_id: str | None = None
    title: str = ""
    author: TikTokAuthor = field(default_factory=TikTokAuthor)
    duration: int | None = None
    hd_video_url: str | None = None
    sd_video_url: str | None = None
    hd_size_bytes: int | None = None
    sd_size_bytes: int | None = None
    images: list[str] = field(default_factory=list)
    music_url: str | None = None
    music_title: str | None = None
    music_author: str | None = None
    cover_url: str | None = None
    play_count: int | None = None
    like_count: int | None = None
    width: int | None = None
    height: int | None = None
    provider: str = "tikwm"

    @property
    def best_direct_video_url(self) -> str | None:
        return self.hd_video_url or self.sd_video_url


@dataclass
class DownloadedVideo:
    file_path: Path
    media: TikTokMedia
    is_hd: bool
    size_bytes: int
    thumbnail_path: Path | None = None
    used_quality_fallback: bool = False


@dataclass
class DownloadedAudio:
    file_path: Path
    title: str
    performer: str
    size_bytes: int


@dataclass
class DownloadedPhotos:
    file_paths: list[Path]
    media: TikTokMedia


class TikTokError(Exception):
    """Base error for TikTok processing."""


class TikTokUnavailableError(TikTokError):
    """Video or photo post is private, deleted, region-locked, or invalid."""


class TikTokDownloadError(TikTokError):
    """Temporary error fetching metadata or downloading media."""


class FileTooLargeError(TikTokError):
    """Media exceeds Telegram's upload size limit."""

    def __init__(
        self,
        message: str,
        *,
        direct_url: str | None = None,
        size_bytes: int | None = None,
        media: TikTokMedia | None = None,
    ) -> None:
        super().__init__(message)
        self.direct_url = direct_url
        self.size_bytes = size_bytes
        self.media = media
