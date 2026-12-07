"""The public stream must carry public events only.

Found while building M7: `_consume_event_log` wrote every outbox event to the
`status` channel, and the public SSE stream replays that channel to anyone. A
private incident (`is_public=False`) or an internal-only timeline note was
therefore published to anonymous subscribers — a leak that no existing test
covered, because the tests asserted that public things *appear*, never that
private things *do not*.

These tests assert the negative, at the log level, where the decision is made.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from tests.conftest import auth


async def outbox_events(session, incident_id: str) -> list[tuple[str, str]]:
    """(channel, type) for every stream event mentioning this incident."""
    rows = (
        await session.execute(
            text(
                """
                SELECT channel, type
                FROM stream_events
                WHERE data->>'incident_id' = :incident_id
                ORDER BY seq
                """
            ),
            {"incident_id": incident_id},
        )
    ).all()
    return [(row.channel, row.type) for row in rows]


@pytest.fixture()
async def published(db_engine: None) -> None:
    """Nothing to do: the API commits, the relay publishes."""
    return None


@pytest.mark.integration
async def test_a_private_incident_never_reaches_the_public_channel(client, api_key: str) -> None:
    from incident_engine.db import get_session_factory
    from incident_engine.services.outbox import relay_once

    created = await client.post(
        "/api/v1/incidents",
        json={"title": "Internal disk pressure", "is_public": False},
        headers=auth(api_key),
    )
    assert created.status_code == 201, created.text
    incident_id = created.json()["id"]

    await client.post(
        f"/api/v1/incidents/{incident_id}/updates",
        json={"status": "investigating", "body": "internal note", "is_public": False},
        headers=auth(api_key),
    )

    async with get_session_factory()() as session:
        outcome = await relay_once(session, limit=100)
        assert outcome.published > 0
        await session.commit()
        events = await outbox_events(session, incident_id)

    channels = {channel for channel, _ in events}
    assert "status" not in channels, (
        "a private incident was published to the public stream: " + str(events)
    )
    assert "internal" in channels, "the war room still needs to see it"


@pytest.mark.integration
async def test_a_public_incident_reaches_both_channels(client, api_key: str) -> None:
    from incident_engine.db import get_session_factory
    from incident_engine.services.outbox import relay_once

    created = await client.post(
        "/api/v1/incidents",
        json={"title": "Public outage", "is_public": True},
        headers=auth(api_key),
    )
    incident_id = created.json()["id"]

    async with get_session_factory()() as session:
        await relay_once(session, limit=100)
        await session.commit()
        events = await outbox_events(session, incident_id)

    channels = {channel for channel, _ in events}
    assert channels == {"status", "internal"}, events


@pytest.mark.integration
async def test_the_public_replay_query_returns_only_public_events(client, api_key: str) -> None:
    """Belt and braces: even if a row were mislabelled, the reader is bounded."""
    from incident_engine.api.v1.stream import PUBLIC_CHANNEL, load_events_after
    from incident_engine.db import get_session_factory
    from incident_engine.services.outbox import relay_once

    await client.post(
        "/api/v1/incidents",
        json={"title": "Private thing", "is_public": False},
        headers=auth(api_key),
    )

    async with get_session_factory()() as session:
        await relay_once(session, limit=100)
        await session.commit()

    replayed = await load_events_after(0, 500)
    assert all(event["channel"] == PUBLIC_CHANNEL for event in replayed)
    assert all("Private thing" not in str(event["data"]) for event in replayed), (
        "a private incident title appeared in the public replay"
    )
