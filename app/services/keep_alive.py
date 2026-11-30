from __future__ import annotations

import asyncio
import logging

import aiohttp

logger = logging.getLogger(__name__)


class SelfKeepAlive:
    """Background task that periodically pings the service's public /health URL."""

    def __init__(
        self,
        health_url: str,
        *,
        interval_seconds: float = 600.0,
        timeout_seconds: float = 25.0,
    ) -> None:
        self.health_url = health_url
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self._task: asyncio.Task[None] | None = None
        self._session: aiohttp.ClientSession | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.is_running:
            return
        logger.info(
            "Starting built-in keep-alive task -> %s every %.0fs",
            self.health_url,
            self.interval_seconds,
        )
        self._task = asyncio.create_task(self._run(), name="self-keep-alive")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def ping_once(self) -> int | None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"User-Agent": "TTBot-SelfKeepAlive/1.0"}
            )
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        try:
            async with self._session.get(self.health_url, timeout=timeout) as resp:
                logger.info(
                    "Keep-alive ping %s -> HTTP %d", self.health_url, resp.status
                )
                return resp.status
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Keep-alive ping %s failed: %s", self.health_url, exc)
            return None

    async def _run(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.interval_seconds)
                await self.ping_once()
        except asyncio.CancelledError:
            logger.debug("Built-in keep-alive task stopped.")
            raise
