from __future__ import annotations

import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass

from app.services.models import Platform


@dataclass
class UserSettings:
    prefer_hd: bool = True
    show_caption: bool = True
    show_audio_button: bool = True


@dataclass(frozen=True)
class AudioTrackRef:
    music_url: str | None
    title: str
    performer: str
    video_id: str | None = None
    platform: Platform = Platform.TIKTOK
    source_url: str = ""


class UserSettingsStore:
    """Bounded in-memory user preferences store."""

    def __init__(self, max_users: int = 10_000) -> None:
        self._max_users = max_users
        self._store: OrderedDict[int, UserSettings] = OrderedDict()

    def get(self, user_id: int) -> UserSettings:
        settings = self._store.get(user_id)
        if settings is None:
            settings = UserSettings()
            self._store[user_id] = settings
            self._evict_if_needed()
        else:
            self._store.move_to_end(user_id)
        return settings

    def toggle_hd(self, user_id: int) -> UserSettings:
        settings = self.get(user_id)
        settings.prefer_hd = not settings.prefer_hd
        return settings

    def toggle_caption(self, user_id: int) -> UserSettings:
        settings = self.get(user_id)
        settings.show_caption = not settings.show_caption
        return settings

    def toggle_audio_button(self, user_id: int) -> UserSettings:
        settings = self.get(user_id)
        settings.show_audio_button = not settings.show_audio_button
        return settings

    def _evict_if_needed(self) -> None:
        while len(self._store) > self._max_users:
            self._store.popitem(last=False)


class AudioCache:
    """Bounded TTL cache for TikTok, Instagram, and YouTube audio track refs behind inline buttons."""

    def __init__(self, max_items: int = 2_000, ttl_seconds: float = 86_400.0) -> None:
        self._max_items = max_items
        self._ttl = ttl_seconds
        self._entries: OrderedDict[str, tuple[float, AudioTrackRef]] = OrderedDict()

    def put(self, ref: AudioTrackRef) -> str:
        """Store audio track reference and return a compact callback key (<= 50 bytes)."""
        self._purge_expired()
        key = self._build_key(ref)

        self._entries[key] = (time.monotonic() + self._ttl, ref)
        self._entries.move_to_end(key)

        while len(self._entries) > self._max_items:
            self._entries.popitem(last=False)

        return key

    @staticmethod
    def _build_key(ref: AudioTrackRef) -> str:
        vid = (ref.video_id or "").strip()
        if ref.platform is Platform.TIKTOK and vid.isdigit() and len(vid) <= 32:
            return f"tt:{vid}"
        if ref.platform is Platform.YOUTUBE and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            return f"yt:{vid}"
        if ref.platform is Platform.INSTAGRAM and re.fullmatch(r"[A-Za-z0-9_-]{5,40}", vid):
            return f"ig:{vid}"
        return f"k:{secrets.token_hex(6)}"

    def get(self, key: str) -> AudioTrackRef | None:
        item = self._entries.get(key)
        if item is None:
            return None
        expires_at, ref = item
        if time.monotonic() > expires_at:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return ref

    def _purge_expired(self) -> None:
        now = time.monotonic()
        expired = [k for k, (exp, _) in self._entries.items() if now > exp]
        for k in expired:
            self._entries.pop(k, None)


class CooldownTracker:
    """Per-user rate limiter for download actions."""

    def __init__(self, cooldown_seconds: float = 3.0, max_users: int = 10_000) -> None:
        self._cooldown = max(0.0, cooldown_seconds)
        self._max_users = max_users
        self._last_seen: OrderedDict[int, float] = OrderedDict()

    def check_and_touch(self, user_id: int) -> float:
        """Return remaining cooldown seconds (0.0 if allowed)."""
        if self._cooldown <= 0:
            return 0.0

        now = time.monotonic()
        last = self._last_seen.get(user_id)
        if last is not None:
            remaining = self._cooldown - (now - last)
            if remaining > 0:
                return remaining

        self._last_seen[user_id] = now
        self._last_seen.move_to_end(user_id)
        while len(self._last_seen) > self._max_users:
            self._last_seen.popitem(last=False)
        return 0.0
