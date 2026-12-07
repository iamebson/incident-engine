"""Real-time fan-out: an in-process hub plus an optional Redis backplane.

The important constraint, and the reason this is abstracted at all: a dict of
`asyncio.Queue`s fanning out inside one process works perfectly until you run a
second replica. Then a subscriber connected to replica A never sees an event
published by replica B, and the bug is invisible in development because there is
only ever one replica.

So: the interface is a backplane from the start, `memory` is the default for a
single process, and `redis` is selected for anything larger.
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

from incident_engine.config import get_settings

# Sentinel placed on a subscriber's queue when it falls too far behind. The
# reader must treat it as "you have missed events; reconnect and replay".
RESYNC: Any = object()

# Stream channels. This split is a security boundary, not a routing preference:
# `status` is replicated to anonymous SSE subscribers, `internal` carries
# everything and backs the authenticated war room. Conflating them published
# private incidents — titles, impacts, internal notes — to anyone who opened the
# public stream.
PUBLIC_CHANNEL = "status"
INTERNAL_CHANNEL = "internal"


class Subscription(Protocol):
    """A live feed of published payloads for one channel."""

    queue: asyncio.Queue[Any]

    async def close(self) -> None: ...


class Backplane(Protocol):
    async def publish(self, channel: str, payload: dict[str, Any]) -> int: ...

    async def subscribe(self, channel: str) -> Subscription: ...

    async def close(self) -> None: ...


class InProcessSubscription:
    def __init__(
        self, queue: asyncio.Queue[Any], channel: str, backplane: InProcessBackplane
    ) -> None:
        self.queue = queue
        self.channel = channel
        self._backplane = backplane
        self._closed = False

    async def close(self) -> None:
        # Unregister, or the hub keeps a queue that nothing will ever drain and
        # every publish silently "delivers" into a dead subscriber.
        if not self._closed:
            self._closed = True
            self._backplane.unsubscribe(self)


class InProcessBackplane:
    """Fan-out within a single process. Correct for exactly one replica."""

    def __init__(self, *, queue_size: int = 256) -> None:
        self._queue_size = queue_size
        self._subscribers: dict[str, set[asyncio.Queue[Any]]] = {}
        self.published = 0
        self.delivered = 0
        self.overflows = 0

    async def subscribe(self, channel: str) -> InProcessSubscription:
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.setdefault(channel, set()).add(queue)
        return InProcessSubscription(queue=queue, channel=channel, backplane=self)

    def unsubscribe(self, subscription: InProcessSubscription) -> None:
        self._subscribers.get(subscription.channel, set()).discard(subscription.queue)

    async def publish(self, channel: str, payload: dict[str, Any]) -> int:
        self.published += 1
        delivered = 0
        for queue in list(self._subscribers.get(channel, ())):
            try:
                queue.put_nowait(payload)
                delivered += 1
            except asyncio.QueueFull:
                # Dropping a slow subscriber is SAFE here, and only because of
                # replay: it will reconnect with Last-Event-ID and receive
                # everything it missed. A bounded buffer plus a durable log turns
                # an unbounded-memory problem into a reconnect.
                self.overflows += 1
                try:
                    queue.get_nowait()
                    queue.put_nowait(RESYNC)
                except (asyncio.QueueEmpty, asyncio.QueueFull):  # pragma: no cover
                    pass
        self.delivered += delivered
        return delivered

    async def close(self) -> None:
        for queues in self._subscribers.values():
            for queue in queues:
                queue.put_nowait(RESYNC)
        self._subscribers.clear()

    @property
    def subscriber_count(self) -> int:
        return sum(len(queues) for queues in self._subscribers.values())


_backplane: Backplane | InProcessBackplane | None = None


def get_backplane() -> Backplane | InProcessBackplane:
    """Process-wide backplane, chosen by configuration."""
    global _backplane
    if _backplane is None:
        settings = get_settings()
        if settings.realtime_backplane == "redis":
            # Imported lazily so the redis package is only needed when selected.
            from incident_engine.realtime.redis_backplane import RedisBackplane

            _backplane = RedisBackplane(
                settings.redis_url,
                queue_size=settings.sse_subscriber_queue_size,
            )
        else:
            _backplane = InProcessBackplane(queue_size=settings.sse_subscriber_queue_size)
    return _backplane


async def shutdown_backplane() -> None:
    global _backplane
    if _backplane is not None:
        await _backplane.close()
    _backplane = None
