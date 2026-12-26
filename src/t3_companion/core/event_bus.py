"""Lightweight asynchronous in-process pub/sub EventBus."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable

from t3_companion.core.types import Event

EventHandler = Callable[[Event], Awaitable[None]]

logger = logging.getLogger(__name__)


class EventBus:
    """Dispatches typed internal events to subscribed handlers with failure isolation."""

    def __init__(self) -> None:
        self._subscribers: dict[str, list[EventHandler]] = defaultdict(list)

    def subscribe(self, topic: str, handler: EventHandler) -> None:
        """Subscribe handler to a topic name or '*' wildcard."""
        if handler not in self._subscribers[topic]:
            self._subscribers[topic].append(handler)

    def unsubscribe(self, topic: str, handler: EventHandler) -> None:
        handlers = self._subscribers.get(topic)
        if handlers and handler in handlers:
            handlers.remove(handler)

    async def publish(self, event: Event) -> None:
        """Deliver an event to matching subscribers without letting one failure block others."""
        targets = list(self._subscribers.get(event.topic, ())) + list(
            self._subscribers.get("*", ())
        )
        if not targets:
            return
        results = await asyncio.gather(
            *(handler(event) for handler in targets),
            return_exceptions=True,
        )
        for res in results:
            if isinstance(res, Exception):
                logger.error("Event handler error on topic '%s': %s", event.topic, res)
