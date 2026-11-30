from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import urlparse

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

# Matches any tiktok.com URL (including profiles/homepages) for helpful user feedback
_ANY_TIKTOK_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|vm\.|vt\.)?tiktok\.com(?:/[^\s<>\"'\)\]]*)?",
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


def extract_tiktok_urls(
    text: str | None,
    *,
    entity_urls: Iterable[str] | None = None,
    max_links: int = 3,
) -> list[str]:
    """Extract up to `max_links` unique TikTok video/photo URLs from text and entities."""
    candidates: list[str] = []

    if text:
        for match in _TIKTOK_CONTENT_URL_RE.finditer(text):
            candidates.append(match.group(0))

    if entity_urls:
        for raw in entity_urls:
            if not raw:
                continue
            for match in _TIKTOK_CONTENT_URL_RE.finditer(raw):
                candidates.append(match.group(0))

    unique: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        cleaned = _clean_url(raw)
        if not _is_valid_tiktok_content_url(cleaned):
            continue
        key = cleaned.rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        unique.append(cleaned)
        if len(unique) >= max_links:
            break

    return unique


def has_any_tiktok_domain(
    text: str | None,
    *,
    entity_urls: Iterable[str] | None = None,
) -> bool:
    """Return True if text or link entities mention any tiktok.com URL."""
    if text and _ANY_TIKTOK_URL_RE.search(text):
        return True
    if entity_urls:
        for url in entity_urls:
            if url and _ANY_TIKTOK_URL_RE.search(url):
                return True
    return False
