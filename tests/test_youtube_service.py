import logging
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.bot.keyboards import build_youtube_fallback_keyboard
from app.services.cookies import (
    detect_js_runtimes,
    resolve_ffmpeg_location,
    runtime_capabilities,
)
from app.services.models import (
    FileTooLargeError,
    MediaAuthRequiredError,
    MediaItem,
    MediaType,
    MediaUnavailableError,
    Platform,
    YouTubeFallbackCardError,
)
from app.services.youtube import (
    YouTubeService,
    _classify_ytdlp_error,
    build_ffmpeg_mux_args,
    select_youtube_format,
)
from app.services.youtube_providers import (
    DEFAULT_RAPIDAPI_YOUTUBE_HOST,
    CobaltYouTubeProvider,
    InvidiousYouTubeProvider,
    RapidAPIYouTubeProvider,
    RemoteWorkerYouTubeProvider,
    YouTubeOEmbed,
)


def test_select_youtube_format_picks_best_fitting_h264_with_ffmpeg():
    formats = [
        {
            "format_id": "140",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "abr": 128,
            "filesize": 3 * 1024 * 1024,
        },
        {
            "format_id": "137",
            "ext": "mp4",
            "vcodec": "avc1.640028",
            "acodec": "none",
            "height": 1080,
            "filesize": 65 * 1024 * 1024,  # Too big for 50 MB
        },
        {
            "format_id": "136",
            "ext": "mp4",
            "vcodec": "avc1.4d401f",
            "acodec": "none",
            "height": 720,
            "filesize": 28 * 1024 * 1024,  # Fits nicely
        },
        {
            "format_id": "18",
            "ext": "mp4",
            "vcodec": "avc1.42001E",
            "acodec": "mp4a.40.2",
            "height": 360,
            "filesize": 12 * 1024 * 1024,
        },
    ]

    selected = select_youtube_format(
        formats,
        duration=180,
        max_bytes=int(49.5 * 1024 * 1024),
        prefer_hd=True,
        has_ffmpeg=True,
    )
    assert selected is not None
    assert selected.format_selector == "136+140"
    assert selected.height == 720
    assert selected.is_hd is True
    assert selected.requires_merge is True


def test_select_youtube_format_falls_back_to_sd_or_returns_none_if_oversized():
    formats_sd_fits = [
        {
            "format_id": "140",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "filesize": 4 * 1024 * 1024,
        },
        {
            "format_id": "136",
            "ext": "mp4",
            "vcodec": "avc1.4d401f",
            "acodec": "none",
            "height": 720,
            "filesize": 60 * 1024 * 1024,
        },
        {
            "format_id": "135",
            "ext": "mp4",
            "vcodec": "avc1.4d401e",
            "acodec": "none",
            "height": 480,
            "filesize": 25 * 1024 * 1024,
        },
    ]
    selected = select_youtube_format(
        formats_sd_fits,
        duration=300,
        max_bytes=int(49.5 * 1024 * 1024),
        prefer_hd=True,
        has_ffmpeg=True,
    )
    assert selected is not None
    assert selected.format_selector == "135+140"
    assert selected.is_hd is False
    assert selected.used_quality_fallback is True

    # Without ffmpeg, picks progressive format
    prog_formats = [
        {
            "format_id": "18",
            "ext": "mp4",
            "vcodec": "avc1.42001E",
            "acodec": "mp4a.40.2",
            "height": 360,
            "filesize": 15 * 1024 * 1024,
        }
    ]
    prog_sel = select_youtube_format(
        prog_formats,
        duration=120,
        max_bytes=int(49.5 * 1024 * 1024),
        prefer_hd=True,
        has_ffmpeg=False,
    )
    assert prog_sel is not None
    assert prog_sel.format_selector == "18"
    assert prog_sel.requires_merge is False

    # Huge 2-hour video -> returns None so caller triggers FileTooLargeError with audio fallback
    huge_formats = [
        {
            "format_id": "18",
            "ext": "mp4",
            "vcodec": "avc1.42001E",
            "acodec": "mp4a.40.2",
            "height": 360,
            "filesize": 150 * 1024 * 1024,
        }
    ]
    assert (
        select_youtube_format(
            huge_formats,
            duration=7200,
            max_bytes=int(49.5 * 1024 * 1024),
            prefer_hd=True,
            has_ffmpeg=True,
        )
        is None
    )


def test_select_youtube_format_avoids_m3u8_av1_and_drc():
    formats = [
        {
            "format_id": "614",
            "protocol": "m3u8_native",
            "ext": "mp4",
            "vcodec": "vp09.00.40.08",
            "acodec": "none",
            "height": 1080,
            "tbr": 1700,
        },
        {
            "format_id": "398",
            "protocol": "https",
            "ext": "mp4",
            "vcodec": "av01.0.05M.08",
            "acodec": "none",
            "height": 720,
            "filesize": 18 * 1024 * 1024,
        },
        {
            "format_id": "136",
            "protocol": "https",
            "ext": "mp4",
            "vcodec": "avc1.4d401f",
            "acodec": "none",
            "height": 720,
            "filesize": 24 * 1024 * 1024,
        },
        {
            "format_id": "140-drc",
            "protocol": "https",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "abr": 129,
            "filesize": 3 * 1024 * 1024,
        },
        {
            "format_id": "140",
            "protocol": "https",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "abr": 128,
            "filesize": 3 * 1024 * 1024,
        },
    ]

    selected = select_youtube_format(
        formats,
        duration=213,
        max_bytes=int(49.5 * 1024 * 1024),
        prefer_hd=True,
        has_ffmpeg=True,
    )
    assert selected is not None
    assert selected.format_selector == "136+140"
    assert selected.audio_is_aac is True


def test_build_ffmpeg_mux_args_handles_aac_and_opus(tmp_path: Path):
    v = tmp_path / "v.mp4"
    a = tmp_path / "a.webm"
    out = tmp_path / "out.mp4"

    aac_args = build_ffmpeg_mux_args(v, a, out, audio_is_aac=True)
    assert "-c" in aac_args and "copy" in aac_args

    opus_args = build_ffmpeg_mux_args(v, a, out, audio_is_aac=False)
    assert "-c:v" in opus_args and "-c:a" in opus_args and "aac" in opus_args


def test_youtube_error_classification():
    assert isinstance(
        _classify_ytdlp_error(RuntimeError("ERROR: Sign in to confirm you're not a bot")),
        MediaAuthRequiredError,
    )
    assert isinstance(
        _classify_ytdlp_error(
            RuntimeError("ERROR: Private video. Sign in if you've been granted access")
        ),
        MediaUnavailableError,
    )


def test_bundled_ffmpeg_and_deno_auto_detected():
    assert resolve_ffmpeg_location() is not None
    runtimes = detect_js_runtimes()
    assert runtimes is not None
    assert "deno" in runtimes
    caps = runtime_capabilities()
    assert caps["ffmpeg"] is True
    assert caps["deno"] is True
    assert isinstance(caps["node"], bool)
    assert "pytubefix" not in caps


@pytest.mark.asyncio
async def test_youtube_rejects_live_streams_and_raises_audio_fallback_on_oversized(
    monkeypatch, tmp_path: Path
):
    svc = YouTubeService()

    monkeypatch.setattr(
        svc.ytdlp,
        "_extract_info_sync",
        lambda _url, **_kw: {"id": "dQw4w9WgXcQ", "title": "Live Stream", "is_live": True},
    )
    with pytest.raises(MediaUnavailableError):
        await svc.fetch_media("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    monkeypatch.setattr(
        svc.ytdlp,
        "_extract_info_sync",
        lambda _url, **_kw: {
            "id": "dQw4w9WgXcQ",
            "title": "Very Long Video",
            "channel": "Demo",
            "duration": 7200,
            "formats": [
                {
                    "format_id": "18",
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "height": 360,
                    "filesize": 200 * 1024 * 1024,
                }
            ],
        },
    )
    media = await svc.fetch_media("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert media.platform is Platform.YOUTUBE
    assert media.provider == "yt-dlp"
    assert media.has_audio is True

    with pytest.raises(FileTooLargeError) as exc_info:
        await svc.download_video(media, tmp_path, prefer_hd=True)
    assert exc_info.value.can_fallback_audio is True
    await svc.close()


@pytest.mark.asyncio
async def test_rapidapi_provider_parses_formats_and_runs_before_ytdlp(monkeypatch):
    svc = YouTubeService(rapidapi_key="demo-rapidapi-key")
    assert svc.active_provider_names == ["rapidapi", "yt-dlp", "invidious"]

    # Parse formats test
    payload = {
        "status": "OK",
        "title": "RapidAPI Demo",
        "channelTitle": "Test Channel",
        "lengthSeconds": "42",
        "formats": [
            {
                "url": "https://cdn.example/360.mp4",
                "mimeType": 'video/mp4; codecs="avc1.42001E, mp4a.40.2"',
                "qualityLabel": "360p",
                "bitrate": 500000,
                "contentLength": "3000000",
            }
        ],
        "adaptiveFormats": [
            {
                "url": "https://cdn.example/720.mp4",
                "mimeType": 'video/mp4; codecs="avc1.4d401f"',
                "height": 720,
                "bitrate": 1500000,
                "contentLength": "9000000",
            },
            {
                "url": "https://cdn.example/audio.m4a",
                "mimeType": 'audio/mp4; codecs="mp4a.40.2"',
                "bitrate": 128000,
                "contentLength": "1000000",
            },
        ],
    }
    parsed_formats = svc.rapidapi._parse_formats(payload)
    assert len(parsed_formats) == 3

    ytdlp_called = False

    async def fail_if_called(*_a, **_kw):
        nonlocal ytdlp_called
        ytdlp_called = True
        return None

    async def fake_rapidapi_fetch(_session, video_id, canonical_url):
        return MediaItem(
            source_url=canonical_url,
            media_type=MediaType.VIDEO,
            platform=Platform.YOUTUBE,
            video_id=video_id,
            title="RapidAPI Demo",
            provider="rapidapi",
            supports_audio_extraction=True,
        )

    monkeypatch.setattr(svc.rapidapi, "fetch_media", fake_rapidapi_fetch)
    monkeypatch.setattr(svc.ytdlp, "fetch_media", fail_if_called)

    media = await svc.fetch_media("https://youtu.be/dQw4w9WgXcQ")
    assert media.provider == "rapidapi"
    assert ytdlp_called is False
    await svc.close()


@pytest.mark.asyncio
async def test_cobalt_and_remote_worker_providers_with_mock_http_server(monkeypatch):
    seen_cobalt_auth: list[str | None] = []
    seen_worker_auth: list[str | None] = []

    async def cobalt_handler(request: web.Request) -> web.Response:
        seen_cobalt_auth.append(request.headers.get("Authorization"))
        body = await request.json()
        assert body["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        return web.json_response(
            {"status": "tunnel", "url": "https://cobalt.example/stream.mp4"}
        )

    async def worker_info_handler(request: web.Request) -> web.Response:
        seen_worker_auth.append(request.headers.get("Authorization"))
        if request.query.get("url", "").endswith("MISSING0000"):
            return web.Response(status=404)
        return web.json_response(
            {
                "id": "dQw4w9WgXcQ",
                "title": "Worker Video",
                "author": "Worker Channel",
                "duration": 65,
                "thumbnail": "https://img.example/thumb.jpg",
            }
        )

    app = web.Application()
    app.router.add_post("/cobalt", cobalt_handler)
    app.router.add_get("/worker/info", worker_info_handler)

    async def fake_oembed(_session, _url):
        return YouTubeOEmbed(
            title="Cobalt Title",
            author_name="Cobalt Author",
            thumbnail_url="https://img.example/cobalt.jpg",
        )

    monkeypatch.setattr("app.services.youtube_providers.cobalt.fetch_youtube_oembed", fake_oembed)

    async with TestServer(app) as server:
        base = str(server.make_url("")).rstrip("/")
        async with aiohttp.ClientSession() as session:
            cobalt = CobaltYouTubeProvider(
                api_url=f"{base}/cobalt",
                api_key="my-cobalt-key",
            )
            media_c = await cobalt.fetch_media(
                session, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            )
            assert media_c is not None
            assert media_c.provider == "cobalt"
            assert media_c.hd_video_url == "https://cobalt.example/stream.mp4"
            assert media_c.title == "Cobalt Title"
            assert seen_cobalt_auth == ["Api-Key my-cobalt-key"]

            worker = RemoteWorkerYouTubeProvider(
                worker_url=f"{base}/worker",
                worker_token="secret-bearer",
            )
            media_w = await worker.fetch_media(
                session, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            )
            assert media_w is not None
            assert media_w.provider == "remote_worker"
            assert media_w.title == "Worker Video"
            assert seen_worker_auth == ["Bearer secret-bearer"]

            with pytest.raises(MediaUnavailableError):
                await worker.fetch_media(
                    session, "MISSING0000", "https://www.youtube.com/watch?v=MISSING0000"
                )


@pytest.mark.asyncio
async def test_invidious_logs_warning_on_non_200_response(caplog):
    async def blocked_invidious(_request: web.Request) -> web.Response:
        return web.Response(status=403, text="Forbidden")

    app = web.Application()
    app.router.add_get("/api/v1/videos/{vid}", blocked_invidious)

    provider = InvidiousYouTubeProvider()
    async with TestServer(app) as server:
        base = str(server.make_url("")).rstrip("/")
        async with aiohttp.ClientSession() as session:
            with caplog.at_level(logging.WARNING):
                result = await provider._probe_one(
                    session,
                    base,
                    "vC-zP9_Yh2c",
                    "https://www.youtube.com/watch?v=vC-zP9_Yh2c",
                )
    assert result is None
    assert any("HTTP 403" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_orchestrator_circuit_breaker_and_oembed_fallback_card(monkeypatch):
    svc = YouTubeService()

    def ip_blocked(_url: str, **_kw):
        raise RuntimeError(
            "ERROR: [youtube] vC-zP9_Yh2c: Failed to extract any player response"
        )

    async def invidious_none(*_a, **_kw):
        return None

    async def fake_oembed(_session, _url):
        return YouTubeOEmbed(
            title="Test Shorts Video",
            author_name="Demo Creator",
            thumbnail_url="https://i.ytimg.com/vi/vC-zP9_Yh2c/hqdefault.jpg",
        )

    monkeypatch.setattr(svc.ytdlp, "_extract_info_sync", ip_blocked)
    monkeypatch.setattr(svc.invidious, "fetch_media", invidious_none)
    monkeypatch.setattr("app.services.youtube.fetch_youtube_oembed", fake_oembed)

    with pytest.raises(YouTubeFallbackCardError) as exc_info:
        await svc.fetch_media("https://youtube.com/shorts/vC-zP9_Yh2c?si=test")

    err = exc_info.value
    assert err.video_id == "vC-zP9_Yh2c"
    assert err.video_url == "https://www.youtube.com/watch?v=vC-zP9_Yh2c"
    assert err.title == "Test Shorts Video"
    assert err.author_name == "Demo Creator"
    assert err.thumbnail_url == "https://i.ytimg.com/vi/vC-zP9_Yh2c/hqdefault.jpg"

    # Circuit breaker must now be active and skip blocked direct yt-dlp on subsequent requests
    assert svc._prefer_mirrors_first is True
    assert [p.name for p in svc._ordered_providers()] == ["invidious"]
    await svc.close()


def test_youtube_fallback_keyboard_buttons():
    kb = build_youtube_fallback_keyboard("https://www.youtube.com/watch?v=vC-zP9_Yh2c")
    assert len(kb.inline_keyboard) == 2
    assert kb.inline_keyboard[0][0].url == "https://www.youtube.com/watch?v=vC-zP9_Yh2c"
    assert kb.inline_keyboard[1][0].url == "https://cobalt.tools/"


@pytest.mark.asyncio
async def test_rapidapi_fastsaver_video_audio_and_quality_fallback(monkeypatch, tmp_path: Path):
    seen_formats: list[str] = []
    seen_hosts: list[str | None] = []
    seen_keys: list[str | None] = []

    mp4_payload = b"\x00\x00\x00\x24ftypisom" + (b"\x00" * 2048)
    oversized_payload = b"\x00\x00\x00\x24ftypisom" + (b"\x01" * 10000)
    mp3_payload = b"ID3\x04\x00\x00\x00\x00\x01\x05" + (b"\xff" * 2048)

    async def download_handler(request: web.Request) -> web.Response:
        seen_hosts.append(request.headers.get("x-rapidapi-host"))
        seen_keys.append(request.headers.get("x-rapidapi-key"))
        body = await request.json()
        fmt = body["format"]
        seen_formats.append(fmt)
        base = f"http://{request.host}"
        if "PRIVATE0000" in body["url"]:
            return web.json_response({"ok": False, "detail": "Video is private"}, status=400)
        if fmt == "720p":
            return web.json_response(
                {
                    "ok": True,
                    "video_id": "vC-zP9_Yh2c",
                    "duration": 57,
                    "filename": "Chess Demo - ChessMaster (720p, h264).mp4",
                    "download_url": f"{base}/cdn/big.mp4",
                }
            )
        if fmt == "480p":
            return web.json_response(
                {
                    "ok": True,
                    "video_id": "vC-zP9_Yh2c",
                    "duration": 57,
                    "filename": "Chess Demo - ChessMaster (480p, h264).mp4",
                    "download_url": f"{base}/cdn/small.mp4",
                }
            )
        if fmt == "mp3":
            return web.json_response(
                {
                    "ok": True,
                    "video_id": "vC-zP9_Yh2c",
                    "duration": 57,
                    "filename": "Chess Demo - ChessMaster.mp3",
                    "download_url": f"{base}/cdn/audio.mp3",
                }
            )
        return web.json_response({"ok": False, "detail": "unsupported"}, status=400)

    async def big_file_handler(_request: web.Request) -> web.Response:
        # Simulate tunnel response without Content-Type or Content-Length
        return web.Response(body=oversized_payload)

    async def small_file_handler(_request: web.Request) -> web.Response:
        return web.Response(body=mp4_payload)

    async def mp3_file_handler(_request: web.Request) -> web.Response:
        return web.Response(body=mp3_payload, content_type="application/octet-stream")

    app = web.Application()
    app.router.add_post("/youtube/download", download_handler)
    app.router.add_get("/cdn/big.mp4", big_file_handler)
    app.router.add_get("/cdn/small.mp4", small_file_handler)
    app.router.add_get("/cdn/audio.mp3", mp3_file_handler)

    async def fake_oembed(_session, _url):
        return YouTubeOEmbed(
            title="Chess Demo",
            author_name="ChessMaster",
            thumbnail_url=None,
        )

    monkeypatch.setattr(
        "app.services.youtube_providers.rapidapi.fetch_youtube_oembed", fake_oembed
    )

    async with TestServer(app) as server:
        base = str(server.make_url("")).rstrip("/")
        provider = RapidAPIYouTubeProvider(
            api_key="test-key-123",
            api_host=DEFAULT_RAPIDAPI_YOUTUBE_HOST,
            max_telegram_file_bytes=4096,
            base_url=base,
        )
        assert provider.is_configured() is True
        assert provider._is_ytstream_host is False

        async with aiohttp.ClientSession() as session:
            media = await provider.fetch_media(
                session, "vC-zP9_Yh2c", "https://www.youtube.com/watch?v=vC-zP9_Yh2c"
            )
            assert media is not None
            assert media.provider == "rapidapi"
            assert media.title == "Chess Demo"
            assert media.author.display_name == "ChessMaster"
            assert seen_formats == []  # 0 RapidAPI credits spent during fetch_media

            # 720p exceeds 4096-byte cap -> automatically falls back to 480p
            video = await provider.download_video(session, media, tmp_path, prefer_hd=True)
            assert video.file_path.exists()
            assert video.size_bytes == len(mp4_payload)
            assert video.quality_label == "480p"
            assert video.used_quality_fallback is True
            assert video.is_hd is False
            assert media.duration == 57
            assert seen_formats == ["720p", "480p"]

            # Direct MP3 download without ffmpeg transcode
            audio = await provider.download_audio(
                session,
                "vC-zP9_Yh2c",
                "https://www.youtube.com/watch?v=vC-zP9_Yh2c",
                tmp_path,
                title="Chess Demo",
                performer="ChessMaster",
            )
            assert audio is not None
            assert audio.file_path.suffix == ".mp3"
            assert audio.size_bytes == len(mp3_payload)
            assert seen_formats == ["720p", "480p", "mp3"]
            assert all(h == DEFAULT_RAPIDAPI_YOUTUBE_HOST for h in seen_hosts)
            assert all(k == "test-key-123" for k in seen_keys)

            # Private video raises MediaUnavailableError immediately
            private_media = MediaItem(
                source_url="https://www.youtube.com/watch?v=PRIVATE0000",
                media_type=MediaType.VIDEO,
                platform=Platform.YOUTUBE,
                video_id="PRIVATE0000",
                provider="rapidapi",
            )
            with pytest.raises(MediaUnavailableError):
                await provider.download_video(session, private_media, tmp_path, prefer_hd=True)
