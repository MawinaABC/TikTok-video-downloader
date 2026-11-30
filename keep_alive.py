from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse


def _load_env_value(key: str) -> str | None:
    val = os.getenv(key, "").strip()
    if val:
        return val

    env_path = Path(".env")
    if not env_path.is_file():
        return None

    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            if k.strip() == key:
                cleaned = v.strip().strip("\"'")
                if cleaned:
                    return cleaned
    except OSError:
        return None
    return None


def normalize_health_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url:
        raise ValueError("URL не может быть пустым.")
    if not url.lower().startswith(("http://", "https://")):
        url = f"https://{url}"

    parsed = urlparse(url)
    if not parsed.netloc:
        raise ValueError(f"Некорректный URL: {raw_url}")

    path = parsed.path.rstrip("/")
    if not path:
        return f"{parsed.scheme}://{parsed.netloc}/health"
    return url


def ping_once(url: str, timeout: float = 30.0) -> tuple[bool, int | None, str]:
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "User-Agent": "TTBot-KeepAlive/1.0",
            "Accept": "application/json, text/plain, */*",
        },
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            elapsed = time.monotonic() - started
            return True, resp.status, f"OK ({resp.status}) за {elapsed:.2f}с"
    except urllib.error.HTTPError as exc:
        elapsed = time.monotonic() - started
        return False, exc.code, f"HTTP {exc.code} за {elapsed:.2f}с"
    except Exception as exc:
        elapsed = time.monotonic() - started
        return False, None, f"Ошибка ({exc}) за {elapsed:.2f}с"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Keep-alive скрипт: периодически пингует /health бота на Render, чтобы сервис не засыпал."
    )
    parser.add_argument(
        "--url",
        help="URL сервиса на Render (например, https://tiktok-video-downloader-bot.onrender.com)",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.getenv("KEEP_ALIVE_INTERVAL", "600")),
        help="Интервал между запросами в секундах (по умолчанию: 600 = 10 минут)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Таймаут одного запроса в секундах (по умолчанию: 30)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Выполнить один запрос и сразу завершиться",
    )

    args = parser.parse_args(argv)

    raw_url = (
        args.url
        or _load_env_value("KEEP_ALIVE_URL")
        or _load_env_value("RENDER_EXTERNAL_URL")
        or _load_env_value("WEBHOOK_URL")
    )
    if not raw_url:
        print(
            "Укажите URL сервиса через --url https://your-app.onrender.com "
            "или переменную окружения KEEP_ALIVE_URL.",
            file=sys.stderr,
        )
        return 2

    try:
        target_url = normalize_health_url(raw_url)
    except ValueError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2

    interval = max(30, args.interval)
    print(f"[keep-alive] Цель: {target_url} | Интервал: {interval} сек.", flush=True)

    try:
        while True:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ok, _status, detail = ping_once(target_url, timeout=args.timeout)
            marker = "OK" if ok else "WARN"
            print(f"[{now_str}] [{marker}] {detail}", flush=True)

            if args.once:
                return 0 if ok else 1

            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n[keep-alive] Остановлено пользователем.", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
