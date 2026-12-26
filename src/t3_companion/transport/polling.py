"""Long Polling transport (`getUpdates`) with persisted offset and resilient backoff."""

from __future__ import annotations

import asyncio
import logging
import random

from t3_companion.core.storage import SQLiteStorage
from t3_companion.transport.base import (
    TelegramAPIError,
    UpdateHandler,
    parse_telegram_update,
)
from t3_companion.transport.telegram_api import TelegramAPIClient

logger = logging.getLogger(__name__)


class LongPollingTransport:
    """Receives Telegram updates via outbound long polling without opening inbound ports."""

    def __init__(
        self,
        client: TelegramAPIClient,
        storage: SQLiteStorage,
        *,
        poll_timeout: int = 30,
        max_concurrent_updates: int = 4,
    ) -> None:
        self._client = client
        self._storage = storage
        self._poll_timeout = poll_timeout
        self._sem = asyncio.Semaphore(max_concurrent_updates)
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._offset: int | None = None

    async def start(self, on_update: UpdateHandler) -> None:
        if self._task is not None:
            return
        self._stopping = False
        last_id = self._storage.get_last_update_id()
        if last_id > 0:
            self._offset = last_id + 1
        # Ensure no stale webhook blocks getUpdates
        try:
            await self._client.delete_webhook(drop_pending_updates=False)
        except TelegramAPIError as exc:
            logger.warning("Could not clear webhook before polling: %s", exc)
        self._task = asyncio.create_task(self._poll_loop(on_update), name="t3-telegram-polling")

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _dispatch(self, on_update: UpdateHandler, raw: dict[str, object]) -> None:
        parsed = parse_telegram_update(raw)
        if parsed is None:
            return
        async with self._sem:
            try:
                await on_update(parsed)
            except Exception as exc:
                logger.exception("Unhandled error processing update %s: %s", parsed.update_id, exc)

    async def _poll_loop(self, on_update: UpdateHandler) -> None:
        backoff = 1.0
        inflight: set[asyncio.Task[None]] = set()
        try:
            while not self._stopping:
                try:
                    updates = await self._client.get_updates(
                        offset=self._offset, timeout=self._poll_timeout
                    )
                    backoff = 1.0
                    for raw in updates:
                        uid = raw.get("update_id")
                        if isinstance(uid, int):
                            self._offset = uid + 1
                        task = asyncio.create_task(self._dispatch(on_update, raw))
                        inflight.add(task)
                        task.add_done_callback(inflight.discard)
                except asyncio.CancelledError:
                    break
                except TelegramAPIError as exc:
                    if exc.status_code == 409:
                        logger.error(
                            "Telegram 409 Conflict: another poller or webhook is active for this bot token."
                        )
                        await asyncio.sleep(min(30.0, backoff * 2))
                    elif exc.status_code == 429 and exc.retry_after:
                        await asyncio.sleep(min(60.0, exc.retry_after + 0.5))
                    else:
                        logger.warning("Polling error (%s); retrying in %.1fs", exc, backoff)
                        jitter = random.uniform(0.0, 0.5)
                        await asyncio.sleep(backoff + jitter)
                        backoff = min(60.0, backoff * 2)
                except Exception as exc:
                    logger.warning("Unexpected polling failure (%s); retrying in %.1fs", exc, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(60.0, backoff * 2)
        finally:
            if inflight:
                await asyncio.gather(*inflight, return_exceptions=True)
