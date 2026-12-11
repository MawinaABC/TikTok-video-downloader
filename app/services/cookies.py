from __future__ import annotations

import base64
import binascii
import logging
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)


def decode_cookies_text(raw_value: str) -> str:
    """Accept raw Netscape cookies.txt text or Base64-encoded cookies text."""
    stripped = raw_value.strip()
    # Raw Netscape cookie files contain comment headers or tab-separated fields
    if "\t" in stripped or stripped.startswith("# Netscape") or "\n" in stripped:
        return stripped

    # Attempt Base64 decoding (useful when pasting multiline cookies into Render env vars)
    try:
        decoded_bytes = base64.b64decode(stripped, validate=True)
        decoded = decoded_bytes.decode("utf-8")
        if "\t" in decoded or "# Netscape" in decoded or "HTTP Cookie" in decoded:
            return decoded
    except (binascii.Error, UnicodeDecodeError, ValueError):
        pass

    return stripped


@contextmanager
def temporary_cookiefile(raw_value: str | None) -> Iterator[Path | None]:
    """Yield a readable cookie file path from a file path, raw text, or Base64 env var."""
    if not raw_value or not raw_value.strip():
        yield None
        return

    candidate = raw_value.strip()
    # Check if env var points to an existing secret file (e.g., /etc/secrets/cookies.txt)
    if "\n" not in candidate and "\t" not in candidate and len(candidate) <= 512:
        path = Path(candidate)
        if path.is_file():
            yield path
            return

    content = decode_cookies_text(candidate)
    fd, tmp_name = tempfile.mkstemp(prefix="ttbot_cookies_", suffix=".txt")
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            if not content.endswith("\n"):
                fh.write("\n")
        yield tmp_path
    finally:
        tmp_path.unlink(missing_ok=True)


def resolve_ffmpeg_location(configured: str | None = None) -> str | None:
    """Resolve an available ffmpeg executable path (explicit config, PATH, or imageio-ffmpeg)."""
    if configured:
        cfg_path = Path(configured)
        if cfg_path.exists():
            return str(cfg_path)
        found = shutil.which(configured)
        if found:
            return found

    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass

    return None


def detect_js_runtimes() -> dict[str, dict[str, str]] | None:
    """Return yt-dlp js_runtimes config for bundled PyPI Deno or system Deno/Node."""
    runtimes: dict[str, dict[str, str]] = {}

    deno_path: str | None = None
    try:
        import deno  # type: ignore[import-not-found]

        bundled = deno.find_deno_bin()
        if bundled and Path(bundled).is_file():
            deno_path = str(bundled)
    except Exception:
        pass

    if not deno_path:
        deno_path = shutil.which("deno")

    if deno_path:
        runtimes["deno"] = {"path": deno_path}

    node_path = shutil.which("node")
    if node_path:
        runtimes["node"] = {"path": node_path}

    return runtimes or None


def runtime_capabilities(ffmpeg_location: str | None = None) -> dict[str, bool]:
    """Return non-sensitive runtime binary availability for /health diagnostics."""
    runtimes = detect_js_runtimes() or {}
    return {
        "ffmpeg": bool(resolve_ffmpeg_location(ffmpeg_location)),
        "deno": "deno" in runtimes,
        "node": "node" in runtimes,
    }
