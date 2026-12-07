"""M4: SSE replay/live delivery, the backplane, and WS auth.

The SSE tests drive `_event_source` directly rather than going through an HTTP
client. That is deliberate: `httpx.ASGITransport` buffers the whole response body
before returning, so an infinite stream never completes and the test hangs forever
(it did, for 7 minutes). Driving the async generator tests every behaviour that
matters — replay, resume, live delivery, duplicate suppression, heartbeats — with
no transport in the way. The HTTP framing itself is exercised by the smoke test,
which runs a real uvicorn process.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import text

from tests.conftest import auth, check_payload, create_monitor

FRAME_TIMEOUT = 5.0


@pytest.fixture(autouse=True)
async def _fresh_backplane():
    """Each test gets an empty hub, so subscriber counts and overflows are local."""
    from incident_engine.realtime import shutdown_backplane

    await shutdown_backplane()
    yield
    await shutdown_backplane()


async def _next_frame(stream, budget: float = FRAME_TIMEOUT) -> str:
    # Named `budget` rather than `timeout` because passing `timeout=` into an
    # async function that manages its own cancellation is a footgun (ASYNC109).
    return await asyncio.wait_for(stream.__anext__(), timeout=budget)


async def _trigger_incident(client, api_key: str) -> dict:
    """Create a monitor, take it down in one probe, and relay the event."""
    from incident_engine.db import get_session_factory
    from incident_engine.services.outbox import relay_once

    monitor = await create_monitor(
        client, api_key, min_dwell_seconds=0, consecutive_failures_to_open=1
    )
    response = await client.post(
        "/api/v1/checks",
        json={"checks": [check_payload(monitor["id"], ok=False, vantage="v1")]},
        headers=auth(api_key),
    )
    assert response.status_code == 202, response.text

    async with get_session_factory()() as session:
        outcome = await relay_once(session, limit=10)
        await session.commit()

    assert outcome.published == 1
    return monitor


async def _max_seq() -> int:
    """Highest sequence number on the *public* channel.

    Since M7 a public event is written twice — once to `internal` for the war
    room, once to `status` for anonymous subscribers — and `seq` is a single
    global sequence. A public subscriber therefore resumes from the sequence of
    its own `status` row, not from the global maximum, which is why this filters.
    """
    from incident_engine.db import get_session_factory
    from incident_engine.realtime import PUBLIC_CHANNEL

    async with get_session_factory()() as session:
        return int(
            await session.scalar(
                text("SELECT coalesce(max(seq), 0) FROM stream_events WHERE channel = :channel"),
                {"channel": PUBLIC_CHANNEL},
            )
        )


# ── pure helpers ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), ("", None), ("   ", None), ("0", 0), ("42", 42), ("abc", None), ("-3", None)],
)
def test_parse_last_event_id(raw: str | None, expected: int | None) -> None:
    """Garbage must degrade to a clean live stream, never a wrong replay."""
    from incident_engine.api.v1.stream import parse_last_event_id

    assert parse_last_event_id(raw) == expected


def test_sse_frame_shape() -> None:
    from incident_engine.api.v1.stream import sse_frame

    frame = sse_frame({"seq": 7, "type": "IncidentOpened", "data": {"a": 1}})
    assert frame.startswith("id: 7\n")
    assert "event: IncidentOpened\n" in frame
    assert 'data: {"a":1}\n' in frame
    assert frame.endswith("\n\n")


# ── backplane ───────────────────────────────────────────────────────────────


async def test_backplane_delivers_to_subscribers() -> None:
    from incident_engine.realtime import InProcessBackplane

    backplane = InProcessBackplane(queue_size=8)
    first = await backplane.subscribe("status")
    second = await backplane.subscribe("status")

    delivered = await backplane.publish("status", {"seq": 1})

    assert delivered == 2
    assert first.queue.get_nowait() == {"seq": 1}
    assert second.queue.get_nowait() == {"seq": 1}
    await first.close()
    await second.close()


async def test_slow_subscriber_is_dropped_to_resync_not_unbounded_memory() -> None:
    """A stalled client must not grow memory without limit.

    Dropping is safe precisely because of replay: the client reconnects with
    Last-Event-ID and receives what it missed.
    """
    from incident_engine.realtime import RESYNC, InProcessBackplane

    backplane = InProcessBackplane(queue_size=2)
    subscription = await backplane.subscribe("status")

    for seq in range(1, 6):  # five events into a two-slot buffer
        await backplane.publish("status", {"seq": seq})

    items = [subscription.queue.get_nowait() for _ in range(subscription.queue.qsize())]
    assert RESYNC in items
    assert backplane.overflows >= 1


async def test_closing_a_subscription_unregisters_it() -> None:
    """Otherwise every disconnected client leaves a queue that still 'delivers'."""
    from incident_engine.realtime import InProcessBackplane

    backplane = InProcessBackplane(queue_size=4)
    subscription = await backplane.subscribe("status")
    assert backplane.subscriber_count == 1

    await subscription.close()

    assert backplane.subscriber_count == 0
    assert await backplane.publish("status", {"seq": 1}) == 0


# ── SSE ─────────────────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_stream_starts_live_when_no_last_event_id(client, api_key: str) -> None:
    from incident_engine.api.v1.stream import _event_source

    await _trigger_incident(client, api_key)

    stream = _event_source(None)
    try:
        first = await _next_frame(stream)
        assert ": connected" in first, (
            "no Last-Event-ID means no replay; a fresh visitor starts from now"
        )
    finally:
        await stream.aclose()


@pytest.mark.integration
async def test_stream_replays_events_after_last_event_id(client, api_key: str) -> None:
    from incident_engine.api.v1.stream import _event_source

    await _trigger_incident(client, api_key)
    seq = await _max_seq()
    assert seq >= 1

    stream = _event_source("0")
    try:
        replayed = await _next_frame(stream)
        assert replayed.startswith(f"id: {seq}\n")
        assert "event: IncidentOpened" in replayed

        data_line = next(line for line in replayed.splitlines() if line.startswith("data: "))
        payload = json.loads(data_line[len("data: ") :])
        assert payload["incident_id"]

        assert ": connected" in await _next_frame(stream)
    finally:
        await stream.aclose()


@pytest.mark.integration
async def test_stream_replay_resumes_after_the_given_sequence(client, api_key: str) -> None:
    """Resuming from the newest event must replay nothing already seen."""
    from incident_engine.api.v1.stream import _event_source

    await _trigger_incident(client, api_key)
    seq = await _max_seq()

    stream = _event_source(str(seq))
    try:
        assert ": connected" in await _next_frame(stream)
    finally:
        await stream.aclose()


@pytest.mark.integration
async def test_stream_delivers_live_events(client, api_key: str) -> None:
    """The core loop: subscribe, publish, receive — without reconnecting."""
    from incident_engine.api.v1.stream import _event_source
    from incident_engine.realtime import get_backplane

    await _trigger_incident(client, api_key)
    resume_from = await _max_seq()

    stream = _event_source(str(resume_from))
    try:
        assert ": connected" in await _next_frame(stream)

        await get_backplane().publish(
            "status",
            {"seq": resume_from + 1, "type": "IncidentUpdated", "data": {"live": True}},
        )

        frame = await _next_frame(stream)
        assert f"id: {resume_from + 1}" in frame
        assert "event: IncidentUpdated" in frame
    finally:
        await stream.aclose()


@pytest.mark.integration
async def test_stream_skips_live_duplicates_of_replayed_events(client, api_key: str) -> None:
    """An event can arrive in both the replay and the live feed; send it once.

    This is the gap-free handoff: we subscribe before replaying, so a small number
    of duplicates is expected — and dropped by sequence number.
    """
    from incident_engine.api.v1.stream import _event_source
    from incident_engine.realtime import get_backplane

    await _trigger_incident(client, api_key)
    seq = await _max_seq()

    stream = _event_source("0")
    try:
        assert f"id: {seq}" in await _next_frame(stream)  # replayed
        assert ": connected" in await _next_frame(stream)

        # The same sequence the replay already delivered...
        await get_backplane().publish("status", {"seq": seq, "type": "Duplicate", "data": {}})
        # ...followed by a genuinely new one, which must get through.
        await get_backplane().publish("status", {"seq": seq + 1, "type": "Fresh", "data": {}})

        frame = await _next_frame(stream)
        assert "event: Fresh" in frame
        assert "Duplicate" not in frame
    finally:
        await stream.aclose()


@pytest.mark.integration
async def test_stream_emits_keepalives_when_idle(client, api_key: str) -> None:
    """Comment frames stop proxies reaping an idle connection.

    The heartbeat interval is monkeypatched down so the test does not wait 15s.
    """
    from incident_engine.api.v1.stream import _event_source
    from incident_engine.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()
    original = settings.sse_heartbeat_seconds
    object.__setattr__(settings, "sse_heartbeat_seconds", 0.05)
    try:
        stream = _event_source(None)
        try:
            assert ": connected" in await _next_frame(stream)
            assert "keepalive" in await _next_frame(stream)
        finally:
            await stream.aclose()
    finally:
        object.__setattr__(settings, "sse_heartbeat_seconds", original)


@pytest.mark.integration
async def test_stream_stats_reports_the_backplane(client) -> None:
    response = await client.get("/api/v1/stream/stats")
    assert response.status_code == 200
    body = response.json()
    assert body["backplane"] == "InProcessBackplane"
    assert body["subscribers"] == 0


# ── WebSocket authentication ────────────────────────────────────────────────


@pytest.mark.integration
async def test_websocket_rejects_missing_key(client, api_key: str) -> None:
    from incident_engine.api.v1.stream import _valid_api_key

    assert await _valid_api_key(None) is False
    assert await _valid_api_key("") is False


@pytest.mark.integration
async def test_websocket_rejects_unknown_key(client, api_key: str) -> None:
    from incident_engine.api.v1.stream import _valid_api_key

    assert await _valid_api_key("ie_not-a-real-key") is False


@pytest.mark.integration
async def test_websocket_accepts_a_live_key(client, api_key: str) -> None:
    from incident_engine.api.v1.stream import _valid_api_key

    assert await _valid_api_key(api_key) is True


@pytest.mark.integration
async def test_websocket_rejects_a_revoked_key(client, make_api_key) -> None:
    from incident_engine.api.v1.stream import _valid_api_key

    revoked = await make_api_key(revoked=True)
    assert await _valid_api_key(revoked) is False
