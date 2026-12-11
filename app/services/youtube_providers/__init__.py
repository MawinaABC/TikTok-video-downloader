"""Pluggable YouTube extraction providers."""

from app.services.youtube_providers.base import (
    SelectedYouTubeFormat,
    YouTubeOEmbed,
    YouTubeProvider,
    build_ffmpeg_mux_args,
    classify_youtube_error,
    fetch_youtube_oembed,
    is_ip_block_error,
    select_youtube_format,
)
from app.services.youtube_providers.cobalt import CobaltYouTubeProvider
from app.services.youtube_providers.invidious import InvidiousYouTubeProvider
from app.services.youtube_providers.rapidapi import (
    DEFAULT_RAPIDAPI_YOUTUBE_HOST,
    RapidAPIYouTubeProvider,
)
from app.services.youtube_providers.remote_worker import RemoteWorkerYouTubeProvider
from app.services.youtube_providers.ytdlp_provider import YtDlpYouTubeProvider

__all__ = [
    "CobaltYouTubeProvider",
    "DEFAULT_RAPIDAPI_YOUTUBE_HOST",
    "InvidiousYouTubeProvider",
    "RapidAPIYouTubeProvider",
    "RemoteWorkerYouTubeProvider",
    "SelectedYouTubeFormat",
    "YouTubeOEmbed",
    "YouTubeProvider",
    "YtDlpYouTubeProvider",
    "build_ffmpeg_mux_args",
    "classify_youtube_error",
    "fetch_youtube_oembed",
    "is_ip_block_error",
    "select_youtube_format",
]
