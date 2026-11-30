import pytest
from aiogram.types import Update

from app.bot.handlers import TELEGRAM_CAPTION_LIMIT, build_caption, format_count, format_duration
from app.bot.middlewares import UpdateDeduplicationMiddleware
from app.bot.storage import AudioCache, AudioTrackRef, CooldownTracker, UserSettingsStore
from app.config import Config
from app.services.models import MediaType, TikTokAuthor, TikTokMedia


def test_user_settings_toggles_and_eviction():
    store = UserSettingsStore(max_users=2)
    s1 = store.get(1)
    assert s1.prefer_hd is True
    assert s1.show_caption is True
    assert s1.show_audio_button is True

    store.toggle_hd(1)
    store.toggle_caption(1)
    store.toggle_audio_button(1)
    assert s1.prefer_hd is False
    assert s1.show_caption is False
    assert s1.show_audio_button is False

    store.get(2)
    store.get(3)  # evicts user 1
    assert store.get(1).prefer_hd is True


def test_audio_cache_keys_fit_telegram_callback_limit():
    cache = AudioCache()
    key = cache.put(
        AudioTrackRef(
            music_url="https://cdn.example.com/audio.mp3",
            title="Track",
            performer="Artist",
            video_id="7345678901234567890",
        )
    )
    assert key == "id:7345678901234567890"
    assert len(f"aud:{key}".encode("utf-8")) <= 64
    assert cache.get(key) is not None

    anon_key = cache.put(
        AudioTrackRef(
            music_url="https://cdn.example.com/audio2.mp3",
            title="Track 2",
            performer="Artist 2",
            video_id=None,
        )
    )
    assert anon_key.startswith("k:")
    assert len(f"aud:{anon_key}".encode("utf-8")) <= 64


def test_cooldown_tracker():
    tracker = CooldownTracker(cooldown_seconds=5.0)
    assert tracker.check_and_touch(42) == 0.0
    remaining = tracker.check_and_touch(42)
    assert 0.0 < remaining <= 5.0
    assert tracker.check_and_touch(99) == 0.0


def test_caption_escaping_and_truncation():
    media = TikTokMedia(
        source_url="https://vm.tiktok.com/ZM8abc123/",
        media_type=MediaType.VIDEO,
        title="<script>alert('xss') & test</script> " + ("A&B " * 400),
        author=TikTokAuthor(unique_id="user_1", nickname="Name <One>"),
        duration=125,
        play_count=1_250_000,
        like_count=45_300,
    )
    caption = build_caption(media, show_caption=True, is_hd=True)
    assert caption is not None
    assert len(caption) <= TELEGRAM_CAPTION_LIMIT
    assert "<script>" not in caption
    assert "&lt;script&gt;" in caption
    assert "Name &lt;One&gt;" in caption
    assert "2:05" in caption
    assert "1.2M" in caption or "1.3M" in caption
    assert "45.3K" in caption

    assert build_caption(media, show_caption=False) is None
    assert format_count(999) == "999"
    assert format_duration(65) == "1:05"


@pytest.mark.asyncio
async def test_update_deduplication_middleware():
    mw = UpdateDeduplicationMiddleware()
    calls = 0

    async def handler(_event, _data):
        nonlocal calls
        calls += 1
        return "ok"

    upd = Update(update_id=123456)
    assert await mw(handler, upd, {}) == "ok"
    assert await mw(handler, upd, {}) is None
    assert calls == 1


def test_config_render_auto_mode(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456:ABCDEF_TEST_TOKEN")
    monkeypatch.setenv("BOT_MODE", "auto")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://ttbot.onrender.com/")
    monkeypatch.delenv("WEBHOOK_URL", raising=False)
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)

    cfg1 = Config.from_env()
    cfg2 = Config.from_env()
    assert cfg1.use_webhook is True
    assert cfg1.full_webhook_url == "https://ttbot.onrender.com/webhook"
    assert cfg1.webhook_secret == cfg2.webhook_secret
    assert len(cfg1.webhook_secret) == 48

    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    cfg_local = Config.from_env()
    assert cfg_local.use_webhook is False
