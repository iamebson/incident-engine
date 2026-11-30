"""Redis pub/sub backplane, for more than one replica.

Pub/sub is fire-and-forget: a message published while no replica is subscribed is
gone. That is acceptable *only* because `stream_events` is the durable log and SSE
replay reads from it. Redis carries the live path; PostgreSQL carries the
recovery path. They do different jobs and neither replaces the other.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

from incident_engine.realtime import RESYNC


class RedisSubscription:
    def __init__(self, queue: asyncio.Queue[Any], pubsub: Any, task: asyncio.Task[None]) -> None:
        self.queue = queue
        self._pubsub = pubsub
        self._task = task

    async def close(self) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        with contextlib.suppress(Exception):
            await self._pubsub.unsubscribe()
        with contextlib.suppress(Exception):
            await self._pubsub.aclose()


class RedisBackplane:
    def __init__(self, url: str, *, queue_size: int = 256) -> None:
        self._url = url
        self._queue_size = queue_size
        self._client: Any = None
        self.published = 0

    async def _client_or_connect(self) -> Any:
        if self._client is None:
            import redis.asyncio as aioredis

            self._client = aioredis.from_url(self._url, decode_responses=True)
        return self._client

    async def publish(self, channel: str, payload: dict[str, Any]) -> int:
        client = await self._client_or_connect()
        receivers = await client.publish(channel, json.dumps(payload))
        self.published += 1
        return int(receivers or 0)

    async def subscribe(self, channel: str) -> RedisSubscription:
        client = await self._client_or_connect()
        pubsub = client.pubsub(ignore_subscribe_messages=True)
        await pubsub.subscribe(channel)
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=self._queue_size)
        task = asyncio.create_task(self._pump(pubsub, queue))
        return RedisSubscription(queue=queue, pubsub=pubsub, task=task)

    async def _pump(self, pubsub: Any, queue: asyncio.Queue[Any]) -> None:
        async for message in pubsub.listen():
            if message is None:
                continue
            data = message.get("data")
            if not isinstance(data, str):
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                continue
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                    queue.put_nowait(RESYNC)
                except (asyncio.QueueEmpty, asyncio.QueueFull):  # pragma: no cover
                    pass

    async def close(self) -> None:
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None
