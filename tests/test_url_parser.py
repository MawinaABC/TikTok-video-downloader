from app.services.models import Platform
from app.services.url_parser import (
    ParsedMediaUrl,
    detect_unsupported_platform_url,
    extract_instagram_shortcode,
    extract_media_urls,
    extract_tiktok_urls,
    extract_youtube_video_id,
    has_any_tiktok_domain,
)


def test_extracts_standard_and_short_tiktok_links():
    assert extract_tiktok_urls(
        "https://www.tiktok.com/@creator_name/video/7345678901234567890"
    ) == ["https://www.tiktok.com/@creator_name/video/7345678901234567890"]

    assert extract_tiktok_urls(
        "https://www.tiktok.com/@creator_name/photo/7345678901234567891?is_from_webapp=1"
    ) == ["https://www.tiktok.com/@creator_name/photo/7345678901234567891?is_from_webapp=1"]

    assert extract_tiktok_urls("https://vm.tiktok.com/ZM8abc123/") == [
        "https://vm.tiktok.com/ZM8abc123/"
    ]
    assert extract_tiktok_urls("https://vt.tiktok.com/ZS8xyz999/") == [
        "https://vt.tiktok.com/ZS8xyz999/"
    ]
    assert extract_tiktok_urls("https://www.tiktok.com/t/ZT8def456/") == [
        "https://www.tiktok.com/t/ZT8def456/"
    ]
    assert extract_tiktok_urls("https://m.tiktok.com/v/7345678901234567890.html") == [
        "https://m.tiktok.com/v/7345678901234567890.html"
    ]


def test_extracts_links_from_share_text_and_without_scheme():
    text = "Смотри крутой ролик: vm.tiktok.com/ZM8abc123/! Огонь!"
    assert extract_tiktok_urls(text) == ["https://vm.tiktok.com/ZM8abc123/"]


def test_extracts_from_entities_and_deduplicates_with_cap():
    text = (
        "https://vm.tiktok.com/ZM8aaa111/ "
        "https://vm.tiktok.com/ZM8aaa111 "
        "https://vt.tiktok.com/ZS8bbb222/"
    )
    entity_urls = [
        "https://www.tiktok.com/@user/video/7000000000000000001",
        "https://www.tiktok.com/@user/video/7000000000000000002",
    ]
    urls = extract_tiktok_urls(text, entity_urls=entity_urls, max_links=3)
    assert urls == [
        "https://vm.tiktok.com/ZM8aaa111/",
        "https://vt.tiktok.com/ZS8bbb222/",
        "https://www.tiktok.com/@user/video/7000000000000000001",
    ]


def test_ignores_profile_and_homepage_links_but_detects_domain():
    assert extract_tiktok_urls("https://www.tiktok.com/@someuser") == []
    assert extract_tiktok_urls("https://www.tiktok.com/") == []
    assert extract_tiktok_urls("https://example.com/video/123") == []

    assert has_any_tiktok_domain("https://www.tiktok.com/@someuser") is True
    assert has_any_tiktok_domain("https://example.com/video/123") is False


def test_extracts_instagram_links_and_shortcodes():
    cases = [
        ("https://www.instagram.com/reel/C9abcDEF123/?igsh=xyz", "C9abcDEF123"),
        ("https://www.instagram.com/reels/C9abcDEF124/", "C9abcDEF124"),
        ("https://instagram.com/p/C9post12345/", "C9post12345"),
        ("https://www.instagram.com/some.user/reel/C9userReel1/", "C9userReel1"),
        ("https://instagr.am/p/C9short1234/", "C9short1234"),
        ("https://www.instagram.com/tv/C9igtv12345/", "C9igtv12345"),
    ]
    for url, expected_code in cases:
        extracted = extract_media_urls(url)
        assert len(extracted) == 1
        assert extracted[0].platform is Platform.INSTAGRAM
        assert extract_instagram_shortcode(extracted[0].url) == expected_code

    share = extract_media_urls("Зацени instagram.com/share/reel/BAc12345678!")
    assert share == [
        ParsedMediaUrl(
            platform=Platform.INSTAGRAM,
            url="https://instagram.com/share/reel/BAc12345678",
        )
    ]

    assert extract_media_urls("https://www.instagram.com/natgeo/") == []
    assert detect_unsupported_platform_url("https://www.instagram.com/natgeo/") is Platform.INSTAGRAM


def test_extracts_youtube_links_and_deduplicates_by_video_id():
    urls = [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
        "https://youtu.be/dQw4w9WgXcQ?si=abcdef",
        "https://youtube.com/shorts/abcdefghijk?feature=share",
        "https://music.youtube.com/watch?v=1234567890A",
    ]
    extracted = extract_media_urls(" ".join(urls), max_links=3)
    assert [e.platform for e in extracted] == [
        Platform.YOUTUBE,
        Platform.YOUTUBE,
        Platform.YOUTUBE,
    ]
    assert [extract_youtube_video_id(e.url) for e in extracted] == [
        "dQw4w9WgXcQ",
        "abcdefghijk",
        "1234567890A",
    ]

    assert extract_media_urls("https://www.youtube.com/@MrBeast") == []
    assert detect_unsupported_platform_url("https://www.youtube.com/@MrBeast") is Platform.YOUTUBE


def test_extracts_mixed_platforms_preserving_order():
    msg = (
        "1) https://youtu.be/dQw4w9WgXcQ "
        "2) https://www.instagram.com/reel/C9abcDEF123/ "
        "3) https://vm.tiktok.com/ZM8abc123/"
    )
    extracted = extract_media_urls(msg, max_links=3)
    assert [item.platform for item in extracted] == [
        Platform.YOUTUBE,
        Platform.INSTAGRAM,
        Platform.TIKTOK,
    ]
