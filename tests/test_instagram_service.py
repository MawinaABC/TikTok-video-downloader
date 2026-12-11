import json
from pathlib import Path

import pytest

from app.services.instagram import (
    InstagramService,
    _classify_instagram_error,
    parse_instagram_embed_html,
)
from app.services.models import (
    CarouselSlide,
    MediaAuthRequiredError,
    MediaAuthor,
    MediaItem,
    MediaType,
    MediaUnavailableError,
    Platform,
)


def test_instagram_error_classification():
    assert isinstance(
        _classify_instagram_error(RuntimeError("Instagram: Login required to view this post")),
        MediaAuthRequiredError,
    )
    assert isinstance(
        _classify_instagram_error(RuntimeError("HTTP Error 404: Not Found")),
        MediaUnavailableError,
    )


@pytest.mark.asyncio
async def test_instagram_falls_back_to_instaloader_for_photo_and_mixed_carousel(
    monkeypatch, tmp_path: Path
):
    svc = InstagramService()

    def ytdlp_no_video(_url: str):
        raise RuntimeError("ERROR: [Instagram] C9photo1234: There is no video in this post")

    def fake_instaloader(_url: str, shortcode: str) -> MediaItem:
        return MediaItem(
            source_url=f"https://www.instagram.com/p/{shortcode}/",
            media_type=MediaType.MIXED_CAROUSEL,
            platform=Platform.INSTAGRAM,
            video_id=shortcode,
            title="Mixed carousel",
            author=MediaAuthor(unique_id="creator", fallback_name="Instagram"),
            carousel_slides=[
                CarouselSlide(url="https://cdn.example.com/1.jpg", is_video=False),
                CarouselSlide(url="https://cdn.example.com/2.mp4", is_video=True),
            ],
            provider="instaloader",
        )

    monkeypatch.setattr(svc, "_extract_ytdlp_info_sync", ytdlp_no_video)
    monkeypatch.setattr(svc, "_fetch_via_embed", _async_none)
    monkeypatch.setattr(svc, "_fetch_instaloader_sync", fake_instaloader)

    media = await svc.fetch_media("https://www.instagram.com/p/C9photo1234/")
    assert media.platform is Platform.INSTAGRAM
    assert media.media_type is MediaType.MIXED_CAROUSEL
    assert len(media.carousel_slides) == 2

    async def fake_stream(url: str, dest_path: Path, **_kwargs) -> int:
        dest_path.write_bytes(b"X" * 2048)
        return 2048

    monkeypatch.setattr(svc, "_stream_download_file", fake_stream)
    carousel = await svc.download_carousel(media, tmp_path)
    assert len(carousel.items) == 2
    assert carousel.items[0].is_video is False
    assert carousel.items[1].is_video is True
    assert all(item.file_path.exists() for item in carousel.items)
    await svc.close()


@pytest.mark.asyncio
async def test_instagram_single_reel_uses_ytdlp(monkeypatch):
    svc = InstagramService()

    monkeypatch.setattr(
        svc,
        "_extract_ytdlp_info_sync",
        lambda _url: {
            "id": "C9reel12345",
            "webpage_url": "https://www.instagram.com/reel/C9reel12345/",
            "description": "Cool reel #test",
            "uploader": "Alice",
            "uploader_id": "alice_ig",
            "duration": 22,
            "width": 1080,
            "height": 1920,
            "like_count": 500,
        },
    )

    media = await svc.fetch_media("https://www.instagram.com/reel/C9reel12345/")
    assert media.platform is Platform.INSTAGRAM
    assert media.media_type is MediaType.VIDEO
    assert media.video_id == "C9reel12345"
    assert media.has_audio is True
    assert media.author.display_name == "Alice (@alice_ig)"
    await svc.close()


async def _async_none(*_args, **_kwargs):
    return None


def test_parse_instagram_embed_html_video_and_carousel():
    reel_payload = {
        "gql_data": {
            "shortcode_media": {
                "is_video": True,
                "video_url": "https://cdn.example.com/reel.mp4?a=1\\u0026b=2",
                "display_url": "https://cdn.example.com/cover.jpg",
                "video_duration": 15,
                "video_view_count": 9000,
                "edge_media_preview_like": {"count": 420},
                "owner": {"username": "reel_maker", "full_name": "Maker"},
                "edge_media_to_caption": {"edges": [{"node": {"text": "Hello reel"}}]},
            }
        }
    }
    encoded = json.dumps(json.dumps(reel_payload))
    html = f'<script>window.__data = {{"contextJSON": {encoded}}};</script>'

    media = parse_instagram_embed_html(
        html, "C9reel12345", "https://www.instagram.com/p/C9reel12345/"
    )
    assert media is not None
    assert media.media_type is MediaType.VIDEO
    assert media.provider == "ig_embed"
    assert media.hd_video_url == "https://cdn.example.com/reel.mp4?a=1&b=2"
    assert media.author.unique_id == "reel_maker"

    carousel_payload = {
        "gql_data": {
            "shortcode_media": {
                "is_video": False,
                "display_url": "https://cdn.example.com/1.jpg",
                "owner": {"username": "album_user"},
                "edge_sidecar_to_children": {
                    "edges": [
                        {"node": {"is_video": False, "display_url": "https://cdn.example.com/1.jpg"}},
                        {
                            "node": {
                                "is_video": True,
                                "video_url": "https://cdn.example.com/2.mp4",
                                "display_url": "https://cdn.example.com/2.jpg",
                            }
                        },
                    ]
                },
            }
        }
    }
    encoded_car = json.dumps(json.dumps(carousel_payload))
    html_car = f'<script>{{"contextJSON": {encoded_car}}}</script>'
    car_media = parse_instagram_embed_html(
        html_car, "C9car123456", "https://www.instagram.com/p/C9car123456/"
    )
    assert car_media is not None
    assert car_media.media_type is MediaType.MIXED_CAROUSEL
    assert len(car_media.carousel_slides) == 2
    assert car_media.carousel_slides[0].is_video is False
    assert car_media.carousel_slides[1].is_video is True
