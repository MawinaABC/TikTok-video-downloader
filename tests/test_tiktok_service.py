from pathlib import Path

import pytest

from app.services.models import FileTooLargeError, MediaType, TikTokMedia
from app.services.tiktok import (
    TikTokService,
    _is_watermarked_format,
    _normalize_tikwm_url,
    _pick_best_ytdlp_format_id,
)


def test_normalize_tikwm_url():
    assert _normalize_tikwm_url("/video/media/play/123.mp4") == (
        "https://www.tikwm.com/video/media/play/123.mp4"
    )
    assert _normalize_tikwm_url("//cdn.example.com/a.mp4") == "https://cdn.example.com/a.mp4"
    assert _normalize_tikwm_url("https://cdn.example.com/a.mp4") == "https://cdn.example.com/a.mp4"
    assert _normalize_tikwm_url("") is None


def test_ytdlp_format_picker_never_chooses_watermarked():
    formats = [
        {
            "format_id": "download_addr",
            "format_note": "watermarked",
            "ext": "mp4",
            "vcodec": "h264",
            "acodec": "aac",
            "height": 1080,
            "filesize": 10_000_000,
        },
        {
            "format_id": "h264_540p_0",
            "format_note": "Direct video",
            "ext": "mp4",
            "vcodec": "avc1.64001f",
            "acodec": "mp4a.40.2",
            "height": 540,
            "tbr": 1200,
            "filesize": 6_000_000,
        },
        {
            "format_id": "bytevc1_1080p",
            "format_note": "Direct video",
            "ext": "mp4",
            "vcodec": "hvc1",
            "acodec": "mp4a.40.2",
            "height": 1080,
            "tbr": 2400,
            "filesize": 8_000_000,
        },
    ]

    assert _is_watermarked_format(formats[0]) is True
    assert _is_watermarked_format({"format_id": "download_addr-0", "format_note": ""}) is True
    assert _is_watermarked_format(formats[1]) is False
    # Prefers H.264 non-watermarked within Telegram limit
    assert _pick_best_ytdlp_format_id(formats, 50 * 1024 * 1024) == "h264_540p_0"


@pytest.mark.asyncio
async def test_fetch_via_tikwm_video_and_slideshow(monkeypatch):
    service = TikTokService(tikwm_min_interval=0.0)

    async def fake_video_api(_url: str):
        return {
            "id": "7345678901234567890",
            "title": "Cool test video",
            "duration": 18,
            "play": "/video/media/play/123.mp4",
            "hdplay": "/video/media/hdplay/123.mp4",
            "wmplay": "/video/media/wmplay/123.mp4",
            "size": 5_000_000,
            "hd_size": 12_000_000,
            "music": "/music/123.mp3",
            "music_info": {"title": "Track Name", "author": "Artist"},
            "author": {"unique_id": "alice", "nickname": "Alice"},
            "play_count": 15000,
            "digg_count": 1200,
        }

    monkeypatch.setattr(service, "_call_tikwm_api", fake_video_api)
    media = await service.fetch_media("https://vm.tiktok.com/ZM8abc123/")
    assert media.media_type == MediaType.VIDEO
    assert media.hd_video_url == "https://www.tikwm.com/video/media/hdplay/123.mp4"
    assert media.sd_video_url == "https://www.tikwm.com/video/media/play/123.mp4"
    assert media.music_url == "https://www.tikwm.com/music/123.mp3"
    assert media.author.unique_id == "alice"

    async def fake_photo_api(_url: str):
        return {
            "id": "7345678901234567891",
            "title": "Photo carousel",
            "images": ["https://cdn.example.com/1.jpg", "https://cdn.example.com/2.jpg"],
            "music": "https://cdn.example.com/sound.mp3",
            "author": {"unique_id": "bob", "nickname": "Bob"},
        }

    monkeypatch.setattr(service, "_call_tikwm_api", fake_photo_api)
    photo_media = await service.fetch_media("https://www.tiktok.com/@bob/photo/7345678901234567891")
    assert photo_media.media_type == MediaType.PHOTO_SLIDESHOW
    assert len(photo_media.images) == 2
    await service.close()


@pytest.mark.asyncio
async def test_download_video_falls_back_from_oversized_hd_to_sd(monkeypatch, tmp_path: Path):
    service = TikTokService(max_telegram_file_bytes=10 * 1024 * 1024)
    media = TikTokMedia(
        source_url="https://vm.tiktok.com/ZM8abc123/",
        media_type=MediaType.VIDEO,
        hd_video_url="https://cdn.example.com/hd.mp4",
        sd_video_url="https://cdn.example.com/sd.mp4",
        hd_size_bytes=60 * 1024 * 1024,
        sd_size_bytes=4 * 1024 * 1024,
        provider="tikwm",
    )

    called_urls: list[str] = []

    async def fake_stream(url: str, dest_path: Path, **_kwargs) -> int:
        called_urls.append(url)
        dest_path.write_bytes(b"0" * 4096)
        return 4096

    monkeypatch.setattr(service, "_stream_download_file", fake_stream)
    result = await service.download_video(media, tmp_path, prefer_hd=True)
    assert called_urls == ["https://cdn.example.com/sd.mp4"]
    assert result.is_hd is False
    assert result.used_quality_fallback is True
    assert result.file_path.exists()
    await service.close()


@pytest.mark.asyncio
async def test_download_video_raises_file_too_large_when_all_streams_exceed_limit(tmp_path: Path):
    service = TikTokService(max_telegram_file_bytes=10 * 1024 * 1024)
    media = TikTokMedia(
        source_url="https://vm.tiktok.com/ZM8abc123/",
        media_type=MediaType.VIDEO,
        hd_video_url="https://cdn.example.com/hd.mp4",
        sd_video_url="https://cdn.example.com/sd.mp4",
        hd_size_bytes=80 * 1024 * 1024,
        sd_size_bytes=55 * 1024 * 1024,
        provider="tikwm",
    )

    with pytest.raises(FileTooLargeError) as exc_info:
        await service.download_video(media, tmp_path, prefer_hd=True)

    assert exc_info.value.direct_url == "https://cdn.example.com/sd.mp4"
    await service.close()


@pytest.mark.asyncio
async def test_fetch_media_falls_back_to_ytdlp_when_tikwm_fails(monkeypatch):
    service = TikTokService(tikwm_min_interval=0.0)

    async def broken_tikwm(_url: str):
        raise RuntimeError("TikWM temporarily down")

    async def ok_ytdlp(url: str):
        return TikTokMedia(
            source_url=url,
            media_type=MediaType.VIDEO,
            video_id="7000000000000000001",
            hd_video_url="https://cdn.example.com/fallback.mp4",
            sd_video_url="https://cdn.example.com/fallback.mp4",
            provider="yt-dlp",
        )

    monkeypatch.setattr(service, "_fetch_via_tikwm", broken_tikwm)
    monkeypatch.setattr(service, "_fetch_via_ytdlp", ok_ytdlp)

    media = await service.fetch_media("https://vm.tiktok.com/ZM8abc123/")
    assert media.provider == "yt-dlp"
    assert media.video_id == "7000000000000000001"
    await service.close()
