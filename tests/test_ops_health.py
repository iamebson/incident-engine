"""M8: worker liveness. An API that says "ok" while its worker is dead is lying."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from incident_engine import __version__
from incident_engine.services.heartbeat import beat, worker_health


async def write_heartbeat(worker_id: str, *, age_seconds: float = 0.0) -> None:
    from incident_engine.db import get_session_factory

    moment = datetime.now(UTC) - timedelta(seconds=age_seconds)
    async with get_session_factory()() as session:
        await beat(
            session,
            worker_id=worker_id,
            hostname="host-1",
            version=__version__,
            started_at=moment - timedelta(hours=1),
            stats={"claimed": 4},
            now=moment,
        )
        await session.commit()


async def read_health(stale_after: int = 120):
    from incident_engine.db import get_session_factory

    async with get_session_factory()() as session:
        return await worker_health(session, stale_after_seconds=stale_after)


# ── the heartbeat row ───────────────────────────────────────────────────────


@pytest.mark.integration
async def test_a_worker_beats_once_and_updates_in_place(db_engine: None) -> None:
    from sqlalchemy import func, select

    from incident_engine.db import get_session_factory
    from incident_engine.models import WorkerHeartbeat

    await write_heartbeat("worker-a", age_seconds=30)
    await write_heartbeat("worker-a", age_seconds=0)

    async with get_session_factory()() as session:
        count = await session.scalar(select(func.count()).select_from(WorkerHeartbeat))
        row = await session.scalar(select(WorkerHeartbeat))

    assert count == 1, "an upsert, not an append: one row per worker"
    assert row is not None
    assert row.last_seen_at > datetime.now(UTC) - timedelta(seconds=5)
    assert row.stats == {"claimed": 4}


# ── reading health ──────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_a_fresh_heartbeat_is_healthy(db_engine: None) -> None:
    await write_heartbeat("worker-a")
    health = await read_health(stale_after=120)

    assert health.healthy is True
    assert health.workers == 1
    assert health.newest_age_seconds is not None
    assert health.newest_age_seconds < 5


@pytest.mark.integration
async def test_a_stale_heartbeat_is_not_healthy(db_engine: None) -> None:
    await write_heartbeat("worker-a", age_seconds=600)
    health = await read_health(stale_after=120)

    assert health.healthy is False
    assert health.workers == 1, "the row is there; it is simply too old"
    assert health.newest_age_seconds is not None
    assert health.newest_age_seconds > 120


@pytest.mark.integration
async def test_no_heartbeat_at_all_is_not_healthy(db_engine: None) -> None:
    """A fresh deployment with no worker yet: degraded, and it says why."""
    health = await read_health(stale_after=120)

    assert health.healthy is False
    assert health.workers == 0
    assert health.newest_age_seconds is None


@pytest.mark.integration
async def test_one_live_worker_is_enough_for_the_pool_to_be_healthy(db_engine: None) -> None:
    """A killed replica is a capacity problem, not an outage."""
    await write_heartbeat("worker-dead", age_seconds=900)
    await write_heartbeat("worker-alive")

    health = await read_health(stale_after=120)
    assert health.healthy is True
    assert health.workers == 2


# ── the endpoint ────────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_deep_health_is_503_without_a_live_worker(client) -> None:
    response = await client.get("/api/v1/ops/health")

    assert response.status_code == 503, "the API works, but nothing is being probed"
    body = response.json()
    assert body["status"] == "degraded"
    assert body["database"]["ok"] is True
    assert body["worker"]["healthy"] is False


@pytest.mark.integration
async def test_deep_health_is_200_with_a_live_worker(client, db_engine: None) -> None:
    await write_heartbeat("worker-a")
    response = await client.get("/api/v1/ops/health")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert body["worker"] == {
        "healthy": True,
        "count": 1,
        "newest_heartbeat_age_seconds": pytest.approx(0, abs=5),
        "stale_after_seconds": 120,
    }
    assert set(body["queues"]) == {"outbox_pending", "alerts_pending"}
    assert body["version"] == __version__


@pytest.mark.integration
async def test_deep_health_does_not_leak_identities(client, db_engine: None) -> None:
    """It is unauthenticated: counts and ages, never hostnames or worker ids."""
    await write_heartbeat("worker-secret-name")
    response = await client.get("/api/v1/ops/health")

    assert "worker-secret-name" not in response.text
    assert "host-1" not in response.text


@pytest.mark.integration
async def test_the_cheap_probe_stays_cheap(client) -> None:
    """Platform health checks must not depend on the worker: that would restart
    a healthy API because a worker is restarting."""
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


# ── the container healthcheck ───────────────────────────────────────────────


@pytest.mark.integration
async def test_cli_health_exit_codes(db_engine: None) -> None:
    """`python -m incident_engine.cli health` is the worker container's healthcheck.

    Exit 1 when nothing has heartbeated, exit 0 when something has. A healthcheck
    that always succeeds is decoration; one that always fails gets the container
    killed on a loop.
    """
    from incident_engine.cli import _health

    assert await _health(None) == 1, "no heartbeat yet"

    await write_heartbeat("worker-a")
    assert await _health(None) == 0, "a fresh heartbeat"

    # A zero-second threshold makes any real age stale, without sleeping.
    assert await _health(0) == 1
