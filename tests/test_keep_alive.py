import asyncio

import pytest
from aiohttp.test_utils import TestServer

from app.main import create_health_app
from app.services.keep_alive import SelfKeepAlive
from keep_alive import normalize_health_url, ping_once


def test_normalize_health_url():
    assert normalize_health_url("https://my-bot.onrender.com") == (
        "https://my-bot.onrender.com/health"
    )
    assert normalize_health_url("my-bot.onrender.com/") == (
        "https://my-bot.onrender.com/health"
    )
    assert normalize_health_url("https://my-bot.onrender.com/health") == (
        "https://my-bot.onrender.com/health"
    )
    with pytest.raises(ValueError):
        normalize_health_url("   ")


@pytest.mark.asyncio
async def test_ping_once_against_local_health_server(monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(var, raising=False)
    app = create_health_app(mode="webhook")
    async with TestServer(app) as server:
        url = str(server.make_url("/health"))
        ok, status, detail = await asyncio.to_thread(ping_once, url, 5.0)
        assert ok is True, detail
        assert status == 200


@pytest.mark.asyncio
async def test_self_keep_alive_pings_health_and_stops_cleanly():
    app = create_health_app(mode="webhook")
    async with TestServer(app) as server:
        url = str(server.make_url("/health"))
        keeper = SelfKeepAlive(url, interval_seconds=1.0, timeout_seconds=5.0)
        try:
            status = await keeper.ping_once()
            assert status == 200

            keeper.start()
            assert keeper.is_running is True
        finally:
            await keeper.stop()
            assert keeper.is_running is False
