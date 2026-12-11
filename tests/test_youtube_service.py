from pathlib import Path

import pytest

from app.services.cookies import detect_js_runtimes, resolve_ffmpeg_location
from app.services.models import (
    FileTooLargeError,
    MediaAuthRequiredError,
    MediaItem,
    MediaType,
    MediaUnavailableError,
    Platform,
)
from app.services.youtube import (
    YouTubeService,
    _classify_ytdlp_error,
    select_youtube_format,
)


def test_select_youtube_format_picks_best_fitting_h264_with_ffmpeg():
    formats = [
        {
            "format_id": "140",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "abr": 128,
            "filesize": 3 * 1024 * 1024,
        },
        {
            "format_id": "137",
            "ext": "mp4",
            "vcodec": "avc1.640028",
            "acodec": "none",
            "height": 1080,
            "filesize": 65 * 1024 * 1024,  # Too big for 50 MB
        },
        {
            "format_id": "136",
            "ext": "mp4",
            "vcodec": "avc1.4d401f",
            "acodec": "none",
            "height": 720,
            "filesize": 28 * 1024 * 1024,  # Fits nicely
        },
        {
            "format_id": "18",
            "ext": "mp4",
            "vcodec": "avc1.42001E",
            "acodec": "mp4a.40.2",
            "height": 360,
            "filesize": 12 * 1024 * 1024,
        },
    ]

    selected = select_youtube_format(
        formats,
        duration=180,
        max_bytes=int(49.5 * 1024 * 1024),
        prefer_hd=True,
        has_ffmpeg=True,
    )
    assert selected is not None
    assert selected.format_selector == "136+140"
    assert selected.height == 720
    assert selected.is_hd is True
    assert selected.requires_merge is True


def test_select_youtube_format_falls_back_to_sd_or_returns_none_if_oversized():
    formats_sd_fits = [
        {
            "format_id": "140",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "filesize": 4 * 1024 * 1024,
        },
        {
            "format_id": "136",
            "ext": "mp4",
            "vcodec": "avc1.4d401f",
            "acodec": "none",
            "height": 720,
            "filesize": 60 * 1024 * 1024,
        },
        {
            "format_id": "135",
            "ext": "mp4",
            "vcodec": "avc1.4d401e",
            "acodec": "none",
            "height": 480,
            "filesize": 25 * 1024 * 1024,
        },
    ]
    selected = select_youtube_format(
        formats_sd_fits,
        duration=300,
        max_bytes=int(49.5 * 1024 * 1024),
        prefer_hd=True,
        has_ffmpeg=True,
    )
    assert selected is not None
    assert selected.format_selector == "135+140"
    assert selected.is_hd is False
    assert selected.used_quality_fallback is True

    # Without ffmpeg, picks progressive format
    prog_formats = [
        {
            "format_id": "18",
            "ext": "mp4",
            "vcodec": "avc1.42001E",
            "acodec": "mp4a.40.2",
            "height": 360,
            "filesize": 15 * 1024 * 1024,
        }
    ]
    prog_sel = select_youtube_format(
        prog_formats,
        duration=120,
        max_bytes=int(49.5 * 1024 * 1024),
        prefer_hd=True,
        has_ffmpeg=False,
    )
    assert prog_sel is not None
    assert prog_sel.format_selector == "18"
    assert prog_sel.requires_merge is False

    # Huge 2-hour video -> returns None so caller triggers FileTooLargeError with audio fallback
    huge_formats = [
        {
            "format_id": "18",
            "ext": "mp4",
            "vcodec": "avc1.42001E",
            "acodec": "mp4a.40.2",
            "height": 360,
            "filesize": 150 * 1024 * 1024,
        }
    ]
    assert (
        select_youtube_format(
            huge_formats,
            duration=7200,
            max_bytes=int(49.5 * 1024 * 1024),
            prefer_hd=True,
            has_ffmpeg=True,
        )
        is None
    )


@pytest.mark.asyncio
async def test_youtube_rejects_live_streams_and_raises_audio_fallback_on_oversized(
    monkeypatch, tmp_path: Path
):
    svc = YouTubeService()

    monkeypatch.setattr(
        svc,
        "_extract_info_sync",
        lambda _url, **_kw: {"id": "dQw4w9WgXcQ", "title": "Live Stream", "is_live": True},
    )
    with pytest.raises(MediaUnavailableError):
        await svc.fetch_media("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    monkeypatch.setattr(
        svc,
        "_extract_info_sync",
        lambda _url, **_kw: {
            "id": "dQw4w9WgXcQ",
            "title": "Very Long Video",
            "channel": "Demo",
            "duration": 7200,
            "formats": [
                {
                    "format_id": "18",
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "height": 360,
                    "filesize": 200 * 1024 * 1024,
                }
            ],
        },
    )
    media = await svc.fetch_media("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert media.platform is Platform.YOUTUBE
    assert media.has_audio is True

    with pytest.raises(FileTooLargeError) as exc_info:
        await svc.download_video(media, tmp_path, prefer_hd=True)
    assert exc_info.value.can_fallback_audio is True
    await svc.close()


def test_youtube_error_classification():
    assert isinstance(
        _classify_ytdlp_error(RuntimeError("ERROR: Sign in to confirm you're not a bot")),
        MediaAuthRequiredError,
    )
    assert isinstance(
        _classify_ytdlp_error(RuntimeError("ERROR: Private video. Sign in if you've been granted access")),
        MediaUnavailableError,
    )


def test_bundled_ffmpeg_and_deno_auto_detected():
    assert resolve_ffmpeg_location() is not None
    runtimes = detect_js_runtimes()
    assert runtimes is not None
    assert "deno" in runtimes


@pytest.mark.asyncio
async def test_youtube_falls_back_to_public_mirror_when_ytdlp_hits_bot_wall(monkeypatch):
    svc = YouTubeService()

    def bot_wall(_url: str, **_kw):
        raise RuntimeError("ERROR: Sign in to confirm you're not a bot")

    async def fake_mirror(video_id: str, canonical_url: str):
        return MediaItem(
            source_url=canonical_url,
            media_type=MediaType.VIDEO,
            platform=Platform.YOUTUBE,
            video_id=video_id,
            title="Mirror video",
            provider="public_mirror",
            supports_audio_extraction=True,
        )

    monkeypatch.setattr(svc, "_extract_info_sync", bot_wall)
    monkeypatch.setattr(svc, "_fetch_via_public_mirrors", fake_mirror)

    media = await svc.fetch_media("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert media.provider == "public_mirror"
    assert media.video_id == "dQw4w9WgXcQ"
    await svc.close()
