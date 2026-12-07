"""Real-time endpoints: SSE for the public page, WebSocket for the war room.

SSE and WebSocket are both implemented, deliberately, because they are genuinely
different tools:

* **SSE** (public status page) is one-way, reconnects natively, carries an
  automatic `Last-Event-ID` on resume, and needs no sticky sessions — it is plain
  HTTP. Anonymous subscribers are also where you least want a stateful protocol.
* **WebSocket** (war room) is bidirectional: presence, acknowledgements, and
  interactive updates. It costs a backplane and a resume protocol, so it is only
  used where that is actually needed.

The subtle part is the **gap-free handoff**: we subscribe to the backplane
*before* querying the replay log. If we queried first and subscribed second, an
event committed in between would be in neither the replay nor the live feed and
would be silently lost. Live duplicates of replayed events are discarded by
sequence number.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, WebSocket, WebSocketDisconnect, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select, text

from incident_engine.config import get_settings
from incident_engine.db import get_session_factory
from incident_engine.models import ApiKey
from incident_engine.realtime import (
    INTERNAL_CHANNEL,
    PUBLIC_CHANNEL,
    RESYNC,
    get_backplane,
)
from incident_engine.security import hash_api_key

router = APIRouter(tags=["realtime"])

# Re-exported for the tests that assert the public reader is bounded to it.
__all__ = [
    "INTERNAL_CHANNEL",
    "PUBLIC_CHANNEL",
    "load_events_after",
    "parse_last_event_id",
    "router",
    "sse_frame",
]


def parse_last_event_id(raw: str | None) -> int | None:
    """Parse the `Last-Event-ID` header.

    Returns None when absent (start live), and rejects anything non-numeric rather
    than guessing: a client that sends garbage should get a clean live stream, not
    a silently wrong replay.
    """
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def sse_frame(payload: dict[str, Any]) -> str:
    """Render one SSE frame. `id` is what makes replay possible."""
    data = json.dumps(payload.get("data", {}), separators=(",", ":"), default=str)
    return f"id: {payload['seq']}\nevent: {payload['type']}\ndata: {data}\n\n"


async def load_events_after(after: int, limit: int) -> list[dict[str, Any]]:
    """Read the durable log — public channel only.

    Uses its own short session, never the request's.
    """
    async with get_session_factory()() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT seq, channel, type, data
                    FROM stream_events
                    WHERE channel = :channel AND seq > :after
                    ORDER BY seq
                    LIMIT :limit
                    """
                ),
                {"channel": PUBLIC_CHANNEL, "after": after, "limit": limit},
            )
        ).all()
    return [
        {"seq": row.seq, "channel": row.channel, "type": row.type, "data": row.data} for row in rows
    ]


async def _event_source(last_event_id: str | None) -> AsyncIterator[str]:
    settings = get_settings()
    backplane = get_backplane()

    last = parse_last_event_id(last_event_id)
    highest = last or 0

    # Subscribe FIRST, replay SECOND. See the module docstring.
    subscription = await backplane.subscribe(PUBLIC_CHANNEL)
    try:
        if last is not None:
            for event in await load_events_after(last, settings.sse_replay_limit):
                highest = max(highest, int(event["seq"]))
                yield sse_frame(event)

        yield f": connected at {datetime.now(UTC).isoformat()}\n\n"

        while True:
            try:
                item = await asyncio.wait_for(
                    subscription.queue.get(), timeout=settings.sse_heartbeat_seconds
                )
            except TimeoutError:
                # Comment frame: ignored by EventSource, but it keeps proxies and
                # load balancers from treating the stream as idle and reaping it.
                yield ": keepalive\n\n"
                continue

            if item is RESYNC:
                yield "event: resync\ndata: {}\n\n"
                return

            seq = int(item.get("seq", 0))
            if seq <= highest:
                continue  # already delivered during replay
            highest = seq
            yield sse_frame(item)
    finally:
        await subscription.close()


@router.get(
    "/public/stream",
    summary="Live public status stream (Server-Sent Events)",
    response_class=StreamingResponse,
)
async def public_stream(
    last_event_id: Annotated[
        str | None,
        Header(alias="Last-Event-ID", description="Resume after this sequence number"),
    ] = None,
) -> StreamingResponse:
    return StreamingResponse(
        _event_source(last_event_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Tells nginx not to buffer the stream, which would defeat the point.
            "X-Accel-Buffering": "no",
        },
    )


async def _valid_api_key(raw: str | None) -> bool:
    if not raw:
        return False
    settings = get_settings()
    digest = hash_api_key(raw.strip(), settings.api_key_pepper)
    async with get_session_factory()() as session:
        key = await session.scalar(select(ApiKey).where(ApiKey.key_hash == digest))
    return key is not None and key.is_usable


@router.websocket("/ws")
async def war_room(
    websocket: WebSocket,
    api_key: Annotated[
        str | None, Query(description="API key (browsers cannot set headers)")
    ] = None,
) -> None:
    """Bidirectional live feed for the war room.

    The key arrives as a query parameter because the browser WebSocket API cannot
    set headers. That has a real cost — keys in URLs get logged — which is why
    production should use a short-lived ticket instead. Noted in ADR 0009.
    """
    if not await _valid_api_key(api_key):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    backplane = get_backplane()
    # The war room is authenticated and needs internal notes, so it subscribes to
    # the internal channel — which also carries every public event.
    subscription = await backplane.subscribe(INTERNAL_CHANNEL)

    await websocket.send_json(
        {"type": "hello", "at": datetime.now(UTC).isoformat(), "channel": INTERNAL_CHANNEL}
    )

    async def pump() -> None:
        while True:
            item = await subscription.queue.get()
            if item is RESYNC:
                await websocket.send_json({"type": "resync", "reason": "slow consumer; reconnect"})
                return
            await websocket.send_json(item)

    async def reader() -> None:
        while True:
            message = await websocket.receive_json()
            if message.get("type") == "ping":
                await websocket.send_json({"type": "pong"})

    tasks = [asyncio.create_task(pump()), asyncio.create_task(reader())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await subscription.close()
        with contextlib.suppress(Exception):
            await websocket.close()


@router.get("/stream/stats", summary="Realtime fan-out diagnostics")
async def stream_stats() -> dict[str, Any]:
    backplane = get_backplane()
    return {
        "backplane": type(backplane).__name__,
        "subscribers": getattr(backplane, "subscriber_count", None),
        "published": getattr(backplane, "published", 0),
        "overflows": getattr(backplane, "overflows", 0),
    }
