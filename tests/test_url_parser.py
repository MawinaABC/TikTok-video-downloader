from app.services.url_parser import extract_tiktok_urls, has_any_tiktok_domain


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
