"""Worker and scheduler behaviour against a real PostgreSQL.

The two tests that matter most here:

* `test_concurrent_claims_are_exclusive` — two workers, one monitor, exactly one
  wins. This is the claim that the queue is correct, and it can only be tested
  with real concurrent connections.
* `test_probe_failure_is_recorded_not_retried` — a failing target produces a
  check result and no retry, while a crash in our own code produces a retry.
  Getting these backwards would double-count failures and open incidents early.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text

from tests.conftest import auth, create_monitor

DEFAULT_INTERVAL = 60


# ── helpers ─────────────────────────────────────────────────────────────────


async def claim(owner: str, *, batch_size: int = 10, grace: int = 5) -> list:
    from incident_engine.db import get_session_factory
    from incident_engine.worker.scheduling import claim_due_monitors

    async with get_session_factory()() as session:
        claims = await claim_due_monitors(
            session, owner=owner, batch_size=batch_size, lease_grace_seconds=grace
        )
        await session.commit()
        return claims


async def state_of(monitor_id: str | uuid.UUID) -> dict[str, object]:
    from incident_engine.db import get_session_factory
    from incident_engine.models import MonitorState

    async with get_session_factory()() as session:
        row = await session.scalar(
            select(MonitorState).where(MonitorState.monitor_id == uuid.UUID(str(monitor_id)))
        )
        assert row is not None
        return {
            "current_status": row.current_status,
            "consecutive_failures": row.consecutive_failures,
            "consecutive_successes": row.consecutive_successes,
            "next_run_at": row.next_run_at,
            "lease_owner": row.lease_owner,
            "lease_expires_at": row.lease_expires_at,
            "lease_attempts": row.lease_attempts,
            "last_error": row.last_error,
        }


async def db_now() -> datetime:
    from incident_engine.db import get_session_factory

    async with get_session_factory()() as session:
        return await session.scalar(text("SELECT now()"))


async def count_rows(table: str) -> int:
    from incident_engine.db import get_session_factory

    async with get_session_factory()() as session:
        return int(await session.scalar(text(f"SELECT count(*) FROM {table}")) or 0)


# ── claiming ────────────────────────────────────────────────────────────────


@pytest.mark.integration
async def test_claim_takes_a_due_monitor(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    claims = await claim("worker-a")

    assert len(claims) == 1
    assert str(claims[0].monitor.id) == monitor["id"]
    assert claims[0].attempts == 0

    state = await state_of(monitor["id"])
    assert state["lease_owner"] == "worker-a"
    assert state["lease_expires_at"] is not None


@pytest.mark.integration
async def test_claimed_monitor_is_not_claimable_again(client, api_key: str) -> None:
    await create_monitor(client, api_key)

    first = await claim("worker-a")
    second = await claim("worker-b")

    assert len(first) == 1
    assert second == [], "a live lease must hide the monitor from other workers"


@pytest.mark.integration
async def test_concurrent_claims_are_exclusive(client, api_key: str) -> None:
    """Two workers racing for one monitor: exactly one gets it, never both.

    This is what `FOR UPDATE SKIP LOCKED` buys us. Each worker uses its own
    connection, so this is genuine database-level contention, not a simulated
    interleaving.
    """
    await create_monitor(client, api_key)

    first, second = await asyncio.gather(claim("worker-a"), claim("worker-b"))

    assert len(first) + len(second) == 1, f"double claim: {len(first)} + {len(second)}"


@pytest.mark.integration
async def test_expired_lease_is_reclaimed(client, api_key: str) -> None:
    """A worker that dies mid-probe must not strand its monitor."""
    from incident_engine.db import get_session_factory

    monitor = await create_monitor(client, api_key)
    await claim("worker-a")

    # Simulate the worker being SIGKILLed: the lease is never released, so it has
    # to expire on its own.
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE monitor_state SET lease_expires_at = now() - interval '1 second' "
                "WHERE monitor_id = :monitor_id"
            ),
            {"monitor_id": monitor["id"]},
        )
        await session.commit()

    reclaimed = await claim("worker-b")
    assert len(reclaimed) == 1
    assert (await state_of(monitor["id"]))["lease_owner"] == "worker-b"


@pytest.mark.integration
async def test_lease_always_outlives_the_probe_timeout(client, api_key: str) -> None:
    """A fixed lease shorter than the timeout would let a second worker steal a
    monitor that is still being probed, recording the sample twice."""
    monitor = await create_monitor(client, api_key, timeout_ms=5_000)
    grace = 10
    await claim("worker-a", grace=grace)

    state = await state_of(monitor["id"])
    lease_seconds = (state["lease_expires_at"] - await db_now()).total_seconds()  # type: ignore[operator]

    assert lease_seconds >= 5 + grace - 1, f"lease is only {lease_seconds:.1f}s"


@pytest.mark.integration
async def test_claim_ignores_inactive_and_deleted_monitors(client, api_key: str) -> None:
    await create_monitor(client, api_key, name="Paused", is_active=False)
    removed = await create_monitor(client, api_key, name="Removed")
    await client.delete(f"/api/v1/monitors/{removed['id']}", headers=auth(api_key))

    assert await claim("worker-a") == []


@pytest.mark.integration
async def test_claim_batch_size_is_respected(client, api_key: str) -> None:
    for index in range(5):
        await create_monitor(client, api_key, name=f"M{index}")

    claims = await claim("worker-a", batch_size=2)
    assert len(claims) == 2


# ── completing a probe ──────────────────────────────────────────────────────


@pytest.mark.integration
async def test_complete_probe_records_result_and_advances_schedule(client, api_key: str) -> None:
    from incident_engine.db import get_session_factory
    from incident_engine.worker.prober import ProbeOutcome
    from incident_engine.worker.scheduling import complete_probe

    monitor = await create_monitor(client, api_key)
    (claimed,) = await claim("worker-a")

    async with get_session_factory()() as session:
        await complete_probe(
            session,
            claim=claimed,
            outcome=ProbeOutcome(ok=True, status_code=200, latency_ms=42, error_class=None),
            vantage="test",
        )
        await session.commit()

    state = await state_of(monitor["id"])
    assert state["current_status"] == "up"
    assert state["consecutive_successes"] == 1
    assert state["lease_owner"] is None, "the lease must be released"
    assert state["lease_expires_at"] is None
    assert state["lease_attempts"] == 0
    assert state["last_error"] is None

    expected = claimed.scheduled_due + timedelta(seconds=DEFAULT_INTERVAL)
    assert abs((state["next_run_at"] - expected).total_seconds()) < 2  # type: ignore[operator]
    assert await count_rows("check_results") == 1


@pytest.mark.integration
async def test_complete_probe_snaps_forward_when_badly_late(client, api_key: str) -> None:
    """An hour of downtime must not enqueue an hour of catch-up probes."""
    from incident_engine.db import get_session_factory
    from incident_engine.worker.prober import ProbeOutcome
    from incident_engine.worker.scheduling import complete_probe

    monitor = await create_monitor(client, api_key)

    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE monitor_state SET next_run_at = now() - interval '1 hour' "
                "WHERE monitor_id = :monitor_id"
            ),
            {"monitor_id": monitor["id"]},
        )
        await session.commit()

    (claimed,) = await claim("worker-a")
    assert claimed.scheduled_due < await db_now() - timedelta(minutes=50)

    async with get_session_factory()() as session:
        await complete_probe(
            session,
            claim=claimed,
            outcome=ProbeOutcome(ok=True, status_code=200, latency_ms=5, error_class=None),
            vantage="test",
        )
        await session.commit()

    state = await state_of(monitor["id"])
    ahead = (state["next_run_at"] - await db_now()).total_seconds()  # type: ignore[operator]
    assert 0 < ahead <= DEFAULT_INTERVAL + 2, f"next run is {ahead:.1f}s ahead"


@pytest.mark.integration
async def test_failed_probe_resets_attempts_and_counts_toward_incident(
    client, api_key: str
) -> None:
    """A target that answers badly is data, not a retryable failure."""
    from incident_engine.db import get_session_factory
    from incident_engine.worker.prober import ProbeOutcome
    from incident_engine.worker.scheduling import complete_probe

    monitor = await create_monitor(client, api_key)
    (claimed,) = await claim("worker-a")

    async with get_session_factory()() as session:
        await complete_probe(
            session,
            claim=claimed,
            outcome=ProbeOutcome(
                ok=False, status_code=503, latency_ms=8, error_class="UnexpectedStatus(503)"
            ),
            vantage="test",
        )
        await session.commit()

    state = await state_of(monitor["id"])
    assert state["current_status"] == "degraded"
    assert state["consecutive_failures"] == 1
    assert state["lease_attempts"] == 0, "a probe that completed is not an execution failure"
    assert await count_rows("dead_letters") == 0


# ── execution failures ──────────────────────────────────────────────────────


@pytest.mark.integration
async def test_execution_failure_schedules_a_jittered_retry(client, api_key: str) -> None:
    from incident_engine.config import get_settings
    from incident_engine.db import get_session_factory
    from incident_engine.worker.scheduling import record_execution_failure

    monitor = await create_monitor(client, api_key)
    (claimed,) = await claim("worker-a")
    settings = get_settings()

    async with get_session_factory()() as session:
        dead = await record_execution_failure(
            session, claim=claimed, error="RuntimeError: boom", settings=settings
        )
        await session.commit()

    assert dead is False
    state = await state_of(monitor["id"])
    assert state["lease_attempts"] == 1
    assert state["last_error"] == "RuntimeError: boom"
    assert state["lease_owner"] is None

    delay = (state["next_run_at"] - await db_now()).total_seconds()  # type: ignore[operator]
    # Equal jitter on a 2s base: somewhere in [1s, 2s].
    assert 0.5 <= delay <= 3.0, f"retry delay is {delay:.2f}s"


@pytest.mark.integration
async def test_exhausted_retries_produce_a_dead_letter_and_park(client, api_key: str) -> None:
    from incident_engine.config import get_settings
    from incident_engine.db import get_session_factory
    from incident_engine.worker.scheduling import record_execution_failure

    settings = get_settings()
    monitor = await create_monitor(client, api_key)

    # Pretend the monitor has already failed max-1 times.
    async with get_session_factory()() as session:
        await session.execute(
            text(
                "UPDATE monitor_state SET lease_attempts = :attempts WHERE monitor_id = :monitor_id"
            ),
            {"attempts": settings.probe_max_attempts - 1, "monitor_id": monitor["id"]},
        )
        await session.commit()

    (claimed,) = await claim("worker-a")
    assert claimed.attempts == settings.probe_max_attempts - 1

    async with get_session_factory()() as session:
        dead = await record_execution_failure(
            session, claim=claimed, error="ValueError: bad url", settings=settings
        )
        await session.commit()

    assert dead is True
    assert await count_rows("dead_letters") == 1

    state = await state_of(monitor["id"])
    assert state["lease_attempts"] == 0, "counter resets so the monitor can be retried later"
    assert state["last_error"] == "ValueError: bad url"

    parked = (state["next_run_at"] - await db_now()).total_seconds()  # type: ignore[operator]
    assert parked >= settings.dead_letter_park_seconds - 5


@pytest.mark.integration
async def test_dead_letter_records_context(client, api_key: str) -> None:
    from incident_engine.db import get_session_factory
    from incident_engine.models import DeadLetter

    monitor = await create_monitor(client, api_key)
    async with get_session_factory()() as session:
        session.add(
            DeadLetter(
                monitor_id=uuid.UUID(monitor["id"]),
                attempts=3,
                error="BoomError: detail",
                context={"vantage": "test"},
            )
        )
        await session.commit()

    async with get_session_factory()() as session:
        row = (await session.scalars(select(DeadLetter))).one()
        assert row.attempts == 3
        assert row.context == {"vantage": "test"}
        assert row.replayed_at is None


# ── the worker as an orchestrated whole ─────────────────────────────────────


def worker_with(response: httpx.Response | None = None, exc: Exception | None = None):
    from incident_engine.worker.runner import Worker

    def handler(request: httpx.Request) -> httpx.Response:
        if exc is not None:
            raise exc
        assert response is not None
        return response

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Worker(owner="test-worker", client=client)


@pytest.mark.integration
async def test_worker_run_once_records_a_successful_probe(client, api_key: str) -> None:
    monitor = await create_monitor(client, api_key)
    worker = worker_with(httpx.Response(200))

    processed = await worker.run_once()

    assert processed == 1
    assert worker.stats["completed"] == 1
    assert worker.stats["failed"] == 0
    assert (await state_of(monitor["id"]))["current_status"] == "up"
    assert await count_rows("check_results") == 1


@pytest.mark.integration
async def test_worker_does_not_retry_a_probe_that_completed(client, api_key: str) -> None:
    """A connection refused is a check result, not a bug in our worker."""
    monitor = await create_monitor(client, api_key)
    worker = worker_with(exc=httpx.ConnectError("refused"))

    processed = await worker.run_once()

    assert processed == 1
    assert worker.stats["completed"] == 1, "recorded as a completed probe"
    assert worker.stats["failed"] == 0
    assert worker.stats["dead_lettered"] == 0

    state = await state_of(monitor["id"])
    assert state["consecutive_failures"] == 1
    assert state["lease_attempts"] == 0
    assert await count_rows("check_results") == 1


@pytest.mark.integration
async def test_worker_retries_when_our_own_code_breaks(client, api_key: str) -> None:
    """An unexpected exception is ours to fix, so it is retried, not recorded."""
    monitor = await create_monitor(client, api_key)
    worker = worker_with(exc=RuntimeError("bug in the prober"))

    processed = await worker.run_once()

    assert processed == 1
    assert worker.stats["failed"] == 1
    assert worker.stats["completed"] == 0

    state = await state_of(monitor["id"])
    assert state["lease_attempts"] == 1
    assert "bug in the prober" in str(state["last_error"])
    assert await count_rows("check_results") == 0, "no sample invented from our own bug"


@pytest.mark.integration
async def test_worker_processes_a_batch_concurrently(client, api_key: str) -> None:
    for index in range(4):
        await create_monitor(client, api_key, name=f"M{index}")

    worker = worker_with(httpx.Response(200))
    processed = await worker.run_once()

    assert processed == 4
    assert worker.stats["completed"] == 4
    assert await count_rows("check_results") == 4


@pytest.mark.integration
async def test_worker_idles_when_nothing_is_due(client, api_key: str) -> None:
    worker = worker_with(httpx.Response(200))
    assert await worker.run_once() == 0


@pytest.mark.integration
async def test_graceful_stop_exits_the_loop_promptly(client) -> None:
    from incident_engine.worker.runner import Worker

    worker = Worker(owner="test-worker", client=httpx.AsyncClient())
    worker.request_stop()

    # `run` should observe the pre-set stop event and return without hanging.
    await asyncio.wait_for(worker.run(), timeout=5)
