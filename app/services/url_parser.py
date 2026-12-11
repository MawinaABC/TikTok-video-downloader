from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from app.services.models import Platform


@dataclass(frozen=True)
class ParsedMediaUrl:
    platform: Platform
    url: str


# Matches full, mobile, embed, photo, and short TikTok content links
_TIKTOK_CONTENT_URL_RE = re.compile(
    r"(?:https?://)?"
    r"(?:"
    r"(?:vm|vt)\.tiktok\.com/[A-Za-z0-9_-]+/?"
    r"|"
    r"(?:www\.|m\.)?tiktok\.com/"
    r"(?:"
    r"t/[A-Za-z0-9_-]+/?"
    r"|@[^/\s?#]+/(?:video|photo)/\d+"
    r"|v/\d+(?:\.html)?"
    r"|embed(?:/v2)?/\d+"
    r"|share/video/\d+"
    r"|[^/\s?#]+/(?:video|photo)/\d+"
    r")"
    r")"
    r"(?:\?[^\s<>\"'\)\]]*)?",
    re.IGNORECASE,
)

# Matches Instagram Reels, Posts, IGTV, username-prefixed posts, and share links
_INSTAGRAM_CONTENT_URL_RE = re.compile(
    r"(?:https?://)?"
    r"(?:www\.|m\.)?(?:instagram\.com|instagr\.am)/"
    r"(?:"
    r"(?:[A-Za-z0-9._]+/)?(?:reel|reels|p|tv)/[A-Za-z0-9_-]+/?"
    r"|share/(?:(?:reel|p)/)?[A-Za-z0-9_-]+/?"
    r")"
    r"(?:\?[^\s<>\"'\)\]]*)?",
    re.IGNORECASE,
)

# Matches YouTube watch, Shorts, youtu.be, embed, live, and YouTube Music links
_YOUTUBE_CONTENT_URL_RE = re.compile(
    r"(?:https?://)?"
    r"(?:"
    r"(?:www\.|m\.|music\.)?youtube\.com/"
    r"(?:"
    r"watch\?(?:[^\s<>\"'\)\]]*&)?v=[A-Za-z0-9_-]{11}[^\s<>\"'\)\]]*"
    r"|(?:shorts|embed|live)/[A-Za-z0-9_-]{11}/?(?:\?[^\s<>\"'\)\]]*)?"
    r")"
    r"|"
    r"(?:www\.)?youtu\.be/[A-Za-z0-9_-]{11}/?(?:\?[^\s<>\"'\)\]]*)?"
    r")",
    re.IGNORECASE,
)

# Combined pattern preserving match order across platforms
_ANY_MEDIA_CONTENT_RE = re.compile(
    rf"(?P<tiktok>{_TIKTOK_CONTENT_URL_RE.pattern})"
    rf"|(?P<instagram>{_INSTAGRAM_CONTENT_URL_RE.pattern})"
    rf"|(?P<youtube>{_YOUTUBE_CONTENT_URL_RE.pattern})",
    re.IGNORECASE,
)

# Matches any domain URL (including profiles/channels/homepages) for helpful user feedback
_ANY_TIKTOK_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|vm\.|vt\.)?tiktok\.com(?:/[^\s<>\"'\)\]]*)?",
    re.IGNORECASE,
)
_ANY_INSTAGRAM_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?(?:instagram\.com|instagr\.am)(?:/[^\s<>\"'\)\]]*)?",
    re.IGNORECASE,
)
_ANY_YOUTUBE_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www\.|m\.|music\.)?youtube\.com|(?:www\.)?youtu\.be)(?:/[^\s<>\"'\)\]]*)?",
    re.IGNORECASE,
)

_TRAILING_PUNCTUATION = ".,;:!?)]}>\"'"


def _clean_url(raw_url: str) -> str:
    url = raw_url.strip()
    while url and url[-1] in _TRAILING_PUNCTUATION:
        # Preserve balanced closing parens if ever inside a query value
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    if not url.lower().startswith(("http://", "https://")):
        url = f"https://{url}"
    return url


def _is_valid_tiktok_content_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    if host in {"vm.tiktok.com", "vt.tiktok.com"}:
        return len(path.strip("/")) >= 4

    if host in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}:
        return bool(
            re.match(
                r"^/(?:"
                r"t/[A-Za-z0-9_-]{4,}/?$"
                r"|@[^/]+/(?:video|photo)/\d+/?$"
                r"|v/\d+(?:\.html)?/?$"
                r"|embed(?:/v2)?/\d+/?$"
                r"|share/video/\d+/?$"
                r"|[^/]+/(?:video|photo)/\d+/?$"
                r")",
                path,
                re.IGNORECASE,
            )
        )
    return False


def extract_instagram_shortcode(url: str) -> str | None:
    parsed = urlparse(_clean_url(url))
    host = (parsed.hostname or "").lower()
    if host not in {
        "instagram.com",
        "www.instagram.com",
        "m.instagram.com",
        "instagr.am",
        "www.instagr.am",
    }:
        return None
    path = parsed.path or ""
    match = re.match(
        r"^/(?:[A-Za-z0-9._]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]{5,})/?$",
        path,
        re.IGNORECASE,
    )
    if match:
        return match.group(1)
    return None


def _is_valid_instagram_content_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in {
        "instagram.com",
        "www.instagram.com",
        "m.instagram.com",
        "instagr.am",
        "www.instagr.am",
    }:
        return False
    path = parsed.path or ""
    if extract_instagram_shortcode(url):
        return True
    return bool(
        re.match(
            r"^/share/(?:(?:reel|p)/)?[A-Za-z0-9_-]{5,}/?$",
            path,
            re.IGNORECASE,
        )
    )


def extract_youtube_video_id(url: str) -> str | None:
    parsed = urlparse(_clean_url(url))
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    if host in {"youtu.be", "www.youtu.be"}:
        seg = path.strip("/").split("/")[0] if path.strip("/") else ""
        return seg if re.fullmatch(r"[A-Za-z0-9_-]{11}", seg) else None

    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        if path.rstrip("/") == "/watch":
            qs = parse_qs(parsed.query)
            v_vals = qs.get("v") or []
            if v_vals and re.fullmatch(r"[A-Za-z0-9_-]{11}", v_vals[0]):
                return v_vals[0]
            return None

        match = re.match(
            r"^/(?:shorts|embed|live)/([A-Za-z0-9_-]{11})(?:/.*)?$",
            path,
            re.IGNORECASE,
        )
        if match:
            return match.group(1)

    return None


def _is_valid_youtube_content_url(url: str) -> bool:
    return extract_youtube_video_id(url) is not None


def _dedupe_key(platform: Platform, url: str) -> str:
    if platform is Platform.YOUTUBE:
        vid = extract_youtube_video_id(url)
        if vid:
            return f"yt:{vid}"
    elif platform is Platform.INSTAGRAM:
        code = extract_instagram_shortcode(url)
        if code:
            return f"ig:{code}"
    return f"{platform.value}:{url.rstrip('/')}"


def extract_media_urls(
    text: str | None,
    *,
    entity_urls: Iterable[str] | None = None,
    max_links: int = 3,
) -> list[ParsedMediaUrl]:
    """Extract up to `max_links` unique TikTok, Instagram, or YouTube URLs preserving order."""
    candidates: list[tuple[Platform, str]] = []

    sources: list[str] = []
    if text:
        sources.append(text)
    if entity_urls:
        sources.extend(u for u in entity_urls if u)

    for chunk in sources:
        for match in _ANY_MEDIA_CONTENT_RE.finditer(chunk):
            if match.group("tiktok"):
                candidates.append((Platform.TIKTOK, match.group("tiktok")))
            elif match.group("instagram"):
                candidates.append((Platform.INSTAGRAM, match.group("instagram")))
            elif match.group("youtube"):
                candidates.append((Platform.YOUTUBE, match.group("youtube")))

    unique: list[ParsedMediaUrl] = []
    seen: set[str] = set()
    for platform, raw in candidates:
        cleaned = _clean_url(raw)
        if platform is Platform.TIKTOK and not _is_valid_tiktok_content_url(cleaned):
            continue
        if platform is Platform.INSTAGRAM and not _is_valid_instagram_content_url(cleaned):
            continue
        if platform is Platform.YOUTUBE and not _is_valid_youtube_content_url(cleaned):
            continue

        key = _dedupe_key(platform, cleaned)
        if key in seen:
            continue
        seen.add(key)
        unique.append(ParsedMediaUrl(platform=platform, url=cleaned))
        if len(unique) >= max_links:
            break

    return unique


def extract_tiktok_urls(
    text: str | None,
    *,
    entity_urls: Iterable[str] | None = None,
    max_links: int = 3,
) -> list[str]:
    """Backward-compatible helper returning only TikTok URLs."""
    return [
        item.url
        for item in extract_media_urls(text, entity_urls=entity_urls, max_links=max_links)
        if item.platform is Platform.TIKTOK
    ]


def detect_unsupported_platform_url(
    text: str | None,
    *,
    entity_urls: Iterable[str] | None = None,
) -> Platform | None:
    """Detect if text/entities reference TikTok/Instagram/YouTube without a supported media path."""
    sources: list[str] = []
    if text:
        sources.append(text)
    if entity_urls:
        sources.extend(u for u in entity_urls if u)

    for chunk in sources:
        if _ANY_TIKTOK_URL_RE.search(chunk):
            return Platform.TIKTOK
        if _ANY_INSTAGRAM_URL_RE.search(chunk):
            return Platform.INSTAGRAM
        if _ANY_YOUTUBE_URL_RE.search(chunk):
            return Platform.YOUTUBE
    return None


def has_any_tiktok_domain(
    text: str | None,
    *,
    entity_urls: Iterable[str] | None = None,
) -> bool:
    """Return True if text or link entities mention any tiktok.com URL."""
    return detect_unsupported_platform_url(text, entity_urls=entity_urls) is Platform.TIKTOK
