"""M3: incident lifecycle, quorum, and the transactional outbox (integration)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from tests.conftest import auth, check_payload, create_monitor

N = 3  # default consecutive_failures_to_open
M = 2  # default consecutive_successes_to_close


async def ingest(client, api_key: str, monitor_id: str, *, vantage: str, oks: list[bool]):
    base = datetime.now(UTC) - timedelta(seconds=10 * (len(oks) + 1))
    checks = [
        check_payload(
            monitor_id,
            ok=ok,
            vantage=vantage,
            checked_at=(base + timedelta(seconds=10 * index)).isoformat(),
        )
        for index, ok in enumerate(oks)
    ]
    response = await client.post("/api/v1/checks", json={"checks": checks}, headers=auth(api_key))
    assert response.status_code == 202, response.text
    return response.json()


async def state_of(client, api_key: str, monitor_id: str) -> dict:
    response = await client.get(f"/api/v1/monitors/{monitor_id}/state", headers=auth(api_key))
    assert response.status_code == 200, response.text
    return dict(response.json())


async def active_incidents(client, api_key: str) -> list[dict]:
    response = await client.get(
        "/api/v1/incidents", params={"active_only": True}, headers=auth(api_key)
    )
    assert response.status_code == 200, response.text
    return list(response.json())


async def count(table: str) -> int:
    from incident_engine.db import get_session_factory

    async with get_session_factory()() as session:
        return int(await session.scalar(text(f"SELECT count(*) FROM {table}")) or 0)


# ── automatic incidents ─────────────────────────────────────────────────────


@pytest.mark.integration
async def test_going_down_opens_an_incident(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, min_dwell_seconds=0)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)

    assert (await state_of(client, api_key, monitor["id"]))["current_status"] == "down"

    incidents = await active_incidents(client, api_key)
    assert len(incidents) == 1
    incident = incidents[0]
    # Unanimous: the only reporting vantage says down.
    assert incident["severity"] == "critical"
    assert incident["status"] == "investigating"
    assert incident["resolved_at"] is None
    assert incident["is_flapping"] is False

    detail = await client.get(f"/api/v1/incidents/{incident['id']}", headers=auth(api_key))
    assert detail.status_code == 200
    updates = detail.json()["updates"]
    assert len(updates) == 1
    assert "1 of 1 vantage point(s)" in updates[0]["body"]


@pytest.mark.integration
async def test_staying_down_does_not_open_a_second_incident(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, min_dwell_seconds=0)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)
    assert len(await active_incidents(client, api_key)) == 1

    # More failures, still down: the transition already happened.
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)
    assert (await state_of(client, api_key, monitor["id"]))["current_status"] == "down"
    assert len(await active_incidents(client, api_key)) == 1


@pytest.mark.integration
async def test_recovery_resolves_the_incident(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, min_dwell_seconds=0)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)
    (incident,) = await active_incidents(client, api_key)

    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[True] * M)

    assert (await state_of(client, api_key, monitor["id"]))["current_status"] == "up"
    assert await active_incidents(client, api_key) == []

    resolved = await client.get(f"/api/v1/incidents/{incident['id']}", headers=auth(api_key))
    body = resolved.json()
    assert body["resolved_at"] is not None
    assert body["status"] == "resolved"
    assert len(body["updates"]) == 2  # opened + resolved


@pytest.mark.integration
async def test_min_dwell_blocks_premature_resolution(client, api_key: str) -> None:
    """A monitor that recovers in seconds is flapping, not incident-worthy."""
    monitor = await create_monitor(client, api_key, min_dwell_seconds=3_600)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)
    assert len(await active_incidents(client, api_key)) == 1

    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[True] * M)

    # Status is healthy again, but the incident stays open until the dwell passes.
    assert (await state_of(client, api_key, monitor["id"]))["current_status"] == "up"
    assert len(await active_incidents(client, api_key)) == 1


@pytest.mark.integration
async def test_degraded_never_opens_an_incident(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, min_dwell_seconds=0)
    # One failure: below the threshold, so DEGRADED.
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False])

    assert (await state_of(client, api_key, monitor["id"]))["current_status"] == "degraded"
    assert await active_incidents(client, api_key) == []


@pytest.mark.integration
async def test_database_refuses_two_open_incidents_for_one_monitor(client, api_key: str) -> None:
    """The invariant is enforced by a partial unique index, not by convention."""
    from incident_engine.db import get_session_factory
    from incident_engine.models import Incident

    monitor = await create_monitor(client, api_key)
    monitor_id = uuid.UUID(monitor["id"])

    async with get_session_factory()() as session:
        session.add(Incident(monitor_id=monitor_id, title="first", created_by="test"))
        await session.commit()

    async with get_session_factory()() as session:
        session.add(Incident(monitor_id=monitor_id, title="second", created_by="test"))
        with pytest.raises(IntegrityError):
            await session.commit()


@pytest.mark.integration
async def test_flapping_monitor_is_flagged(client, api_key: str) -> None:
    """A monitor opening many incidents recently is marked, not just unlucky."""
    from incident_engine.config import get_settings
    from incident_engine.db import get_session_factory
    from incident_engine.models import Incident

    monitor = await create_monitor(client, api_key, min_dwell_seconds=0)
    monitor_id = uuid.UUID(monitor["id"])
    now = datetime.now(UTC)
    settings = get_settings()

    async with get_session_factory()() as session:
        for index in range(settings.flap_threshold):
            past = now - timedelta(minutes=30 + index)
            session.add(
                Incident(
                    monitor_id=monitor_id,
                    title=f"previous {index}",
                    opened_at=past,
                    resolved_at=past + timedelta(minutes=1),
                    status="resolved",
                    created_by="test",
                )
            )
        await session.commit()

    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)

    (incident,) = await active_incidents(client, api_key)
    assert incident["is_flapping"] is True


# ── quorum ──────────────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_quorum_needs_agreement_before_going_down(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, quorum_required=2, min_dwell_seconds=0)

    # Only one vantage has reported: no quorum, so no verdict.
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)
    assert (await state_of(client, api_key, monitor["id"]))["current_status"] == "unknown"
    assert await active_incidents(client, api_key) == []

    # Second vantage agrees.
    await ingest(client, api_key, monitor["id"], vantage="v2", oks=[False] * N)
    assert (await state_of(client, api_key, monitor["id"]))["current_status"] == "down"
    assert len(await active_incidents(client, api_key)) == 1


@pytest.mark.integration
async def test_quorum_disagreement_is_degraded_not_down(client, api_key: str) -> None:
    """One vantage cannot open an incident when two are required."""
    monitor = await create_monitor(client, api_key, quorum_required=2, min_dwell_seconds=0)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)
    await ingest(client, api_key, monitor["id"], vantage="v2", oks=[True] * M)

    assert (await state_of(client, api_key, monitor["id"]))["current_status"] == "degraded"
    assert await active_incidents(client, api_key) == []


@pytest.mark.integration
async def test_one_vantage_cannot_take_a_quorum_two_monitor_down(client, api_key: str) -> None:
    """The whole point: a single vantage's network problem must not page anyone."""
    monitor = await create_monitor(client, api_key, quorum_required=2, min_dwell_seconds=0)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * (N * 2))

    assert (await state_of(client, api_key, monitor["id"]))["current_status"] == "unknown"
    assert await active_incidents(client, api_key) == []


# ── manual incident lifecycle ───────────────────────────────────────────────


@pytest.mark.integration
async def test_manual_incident_lifecycle(client, api_key: str) -> None:
    created = await client.post(
        "/api/v1/incidents",
        json={"title": "Database migration in progress", "severity": "minor", "impact": "Slow"},
        headers=auth(api_key),
    )
    assert created.status_code == 201, created.text
    incident = created.json()
    assert incident["status"] == "investigating"
    assert incident["monitor_id"] is None
    assert len(incident["updates"]) == 1

    updated = await client.post(
        f"/api/v1/incidents/{incident['id']}/updates",
        json={"status": "monitoring", "body": "Migration applied, watching."},
        headers=auth(api_key),
    )
    assert updated.status_code == 201, updated.text
    assert updated.json()["status"] == "monitoring"
    assert len(updated.json()["updates"]) == 2

    acknowledged = await client.post(
        f"/api/v1/incidents/{incident['id']}/acknowledge", headers=auth(api_key)
    )
    assert acknowledged.status_code == 200
    assert acknowledged.json()["acknowledged_at"] is not None

    resolved = await client.post(
        f"/api/v1/incidents/{incident['id']}/resolve", headers=auth(api_key)
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "resolved"
    assert resolved.json()["resolved_at"] is not None

    # A resolved incident is history; it cannot be reopened by an update.
    rejected = await client.post(
        f"/api/v1/incidents/{incident['id']}/updates",
        json={"status": "investigating", "body": "reopening"},
        headers=auth(api_key),
    )
    assert rejected.status_code == 409


@pytest.mark.integration
async def test_incident_mutations_require_admin_scope(client, make_api_key, api_key: str) -> None:
    read_only = await make_api_key(scopes=["read"])
    response = await client.post(
        "/api/v1/incidents", json={"title": "nope"}, headers=auth(read_only)
    )
    assert response.status_code == 403


@pytest.mark.integration
async def test_public_status_lists_active_public_incidents(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, min_dwell_seconds=0, is_public=True)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)

    response = await client.get("/api/v1/public/status")
    assert response.status_code == 200
    body = response.json()
    assert len(body["active_incidents"]) == 1
    assert body["active_incidents"][0]["monitor_name"] == monitor["name"]
    assert body["overall_status"] == "down"


@pytest.mark.integration
async def test_private_incident_is_not_public(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, min_dwell_seconds=0, is_public=False)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)

    assert len(await active_incidents(client, api_key)) == 1
    body = (await client.get("/api/v1/public/status")).json()
    assert body["active_incidents"] == []


# ── transactional outbox ────────────────────────────────────────────────────


@pytest.mark.integration
async def test_incident_emits_an_outbox_event(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key, min_dwell_seconds=0)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)

    from incident_engine.db import get_session_factory
    from incident_engine.models import Outbox
    from incident_engine.services.outbox import pending_count

    async with get_session_factory()() as session:
        assert await pending_count(session) == 1
        event = (await session.scalars(select(Outbox))).one()
        assert event.event_type == "IncidentOpened"
        assert event.aggregate_type == "incident"
        assert event.published_at is None


@pytest.mark.integration
async def test_relay_publishes_to_the_stream_log_exactly_once(client, api_key: str) -> None:
    from incident_engine.db import get_session_factory
    from incident_engine.services.outbox import pending_count, relay_once

    monitor = await create_monitor(client, api_key, min_dwell_seconds=0)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)

    async with get_session_factory()() as session:
        outcome = await relay_once(session, limit=100)
        await session.commit()
    assert outcome.published == 1
    # One outbox event, two stream rows: `internal` always, `status` because this
    # incident is public. See the channel split in tests/test_stream_visibility.py.
    assert len(outcome.payloads) == 2
    assert await count("stream_events") == 2
    assert await count("processed_events") == 1

    # A second pass publishes nothing and duplicates nothing: at-least-once
    # delivery with an idempotent consumer.
    async with get_session_factory()() as session:
        again = await relay_once(session, limit=100)
        await session.commit()
        assert await pending_count(session) == 0
    assert again.published == 0
    assert await count("stream_events") == 2


@pytest.mark.integration
async def test_consumer_is_idempotent_when_an_event_is_replayed(client, api_key: str) -> None:
    """Force the replay by clearing published_at: the consumer must not duplicate."""
    from sqlalchemy import update

    from incident_engine.db import get_session_factory
    from incident_engine.models import Outbox
    from incident_engine.services.outbox import relay_once

    monitor = await create_monitor(client, api_key, min_dwell_seconds=0)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)

    async with get_session_factory()() as session:
        await relay_once(session, limit=100)
        await session.commit()
    # Two rows for one public event: `internal` for the war room, `status` for
    # anonymous subscribers.
    assert await count("stream_events") == 2

    # Simulate a relay crash after dispatch but before the publish mark.
    async with get_session_factory()() as session:
        await session.execute(update(Outbox).values(published_at=None))
        await session.commit()

    async with get_session_factory()() as session:
        await relay_once(session, limit=100)
        await session.commit()

    assert await count("stream_events") == 2, "the consumer must dedupe the replay"
    assert await count("processed_events") == 1


@pytest.mark.integration
async def test_resolution_emits_a_second_event(client, api_key: str) -> None:
    from incident_engine.db import get_session_factory
    from incident_engine.models import Outbox
    from incident_engine.services.outbox import pending_count

    monitor = await create_monitor(client, api_key, min_dwell_seconds=0)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[False] * N)
    await ingest(client, api_key, monitor["id"], vantage="v1", oks=[True] * M)

    async with get_session_factory()() as session:
        assert await pending_count(session) == 2
        types = sorted(event.event_type for event in (await session.scalars(select(Outbox))).all())
    assert types == ["IncidentOpened", "IncidentResolved"]
