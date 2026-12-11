import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.config import Config
from app.main import (
    create_bot,
    create_dispatcher,
    create_downloader,
    create_health_app,
    create_webhook_app,
)


@pytest.mark.asyncio
async def test_health_endpoints():
    app = create_health_app(mode="webhook")
    async with TestClient(TestServer(app)) as client:
        resp_root = await client.get("/")
        assert resp_root.status == 200
        data = await resp_root.json()
        assert data["status"] == "ok"
        assert data["mode"] == "webhook"
        assert set(data["platforms"]) == {"tiktok", "instagram", "youtube"}
        assert data["runtime"]["ffmpeg"] is True
        assert data["runtime"]["deno"] is True
        assert isinstance(data["runtime"]["node"], bool)
        assert "pytubefix" not in data["runtime"]
        assert data["runtime"]["youtube_providers"] == ["yt-dlp", "invidious"]

        resp_health = await client.get("/health")
        assert resp_health.status == 200

        resp_head = await client.head("/health")
        assert resp_head.status == 200


@pytest.mark.asyncio
async def test_webhook_rejects_missing_secret_and_exposes_provider_names_without_secrets(
    monkeypatch,
):
    monkeypatch.setenv("BOT_TOKEN", "123456789:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPP")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://ttbot.onrender.com")
    monkeypatch.setenv("WEBHOOK_SECRET", "super-secret-token-123")
    monkeypatch.setenv("RAPIDAPI_KEY", "secret-rapidapi-key-999")
    cfg = Config.from_env()

    downloader = create_downloader(cfg)
    bot = create_bot(cfg)
    dp = create_dispatcher(cfg, downloader)

    # Clear startup hooks so TestServer does not hit real Telegram API during unit test
    app = create_webhook_app(cfg, dp, bot, downloader)
    app.on_startup.clear()
    app.on_shutdown.clear()

    try:
        async with TestClient(TestServer(app)) as client:
            resp_ok = await client.get("/health")
            assert resp_ok.status == 200
            raw_text = await resp_ok.text()
            assert "secret-rapidapi-key-999" not in raw_text
            health_json = await resp_ok.json()
            assert health_json["runtime"]["youtube_providers"] == [
                "rapidapi",
                "yt-dlp",
                "invidious",
            ]

            resp_unauth = await client.post("/webhook", json={"update_id": 1})
            assert resp_unauth.status == 401
    finally:
        await downloader.close()
        await bot.session.close()
