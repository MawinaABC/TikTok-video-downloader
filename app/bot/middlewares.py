from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update

logger = logging.getLogger(__name__)


class UpdateDeduplicationMiddleware(BaseMiddleware):
    """Prevents duplicate processing if Telegram retries a webhook during cold starts."""

    def __init__(self, max_size: int = 2_000, ttl_seconds: float = 300.0) -> None:
        self._max_size = max_size
        self._ttl = ttl_seconds
        self._seen: OrderedDict[int, float] = OrderedDict()

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Update):
            now = time.monotonic()
            update_id = event.update_id

            expires_at = self._seen.get(update_id)
            if expires_at is not None and now <= expires_at:
                logger.debug("Skipping duplicate update_id=%s", update_id)
                return None

            self._seen[update_id] = now + self._ttl
            self._seen.move_to_end(update_id)
            while len(self._seen) > self._max_size:
                self._seen.popitem(last=False)

        return await handler(event, data)
