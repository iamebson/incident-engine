"""Scheduling policy and lease-based claiming.

Everything in the first half of this file is a pure function — retry backoff and
drift correction are the two places where an off-by-one becomes a production
incident (literally), so they are testable without a database.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.config import Settings
from incident_engine.models import DeadLetter, Monitor, MonitorState
from incident_engine.schemas import CheckIn
from incident_engine.services.ingest import record_checks
from incident_engine.worker.prober import ProbeOutcome

# Postgres rejects a longer text value in `last_error`? No — it is TEXT. But
# storing a megabyte of traceback in a row is rude; trim to something readable.
_MAX_ERROR_LEN = 2000


@dataclass(frozen=True, slots=True)
class ClaimedMonitor:
    """A monitor this worker has leased and is now responsible for probing."""

    monitor: Monitor
    scheduled_due: datetime
    attempts: int


def backoff_delay(
    attempts: int,
    *,
    base_seconds: float,
    cap_seconds: float,
    rng: random.Random | None = None,
) -> float:
    """Exponential backoff with "equal jitter".

    `attempts` is 1-based (the first retry is 1). The jittered value is always
    between half and all of the nominal delay, which:
      * guarantees forward progress (never a near-zero sleep), and
      * spreads a herd of monitors that failed together across a window, instead
        of retrying in lockstep and re-creating the spike that caused the failure.
    """
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    if base_seconds <= 0:
        raise ValueError("base_seconds must be > 0")
    if cap_seconds < base_seconds:
        raise ValueError("cap_seconds must be >= base_seconds")

    # Bound the exponent before it is used: the delay is capped anyway, and this
    # keeps a pathological attempt count from computing 2**10000. The float base
    # is deliberate — `int ** int` is typed `Any` (it may return a float for a
    # negative exponent), which would silently propagate `Any` through the whole
    # calculation.
    exponent = min(attempts - 1, 32)
    nominal = min(base_seconds * (2.0**exponent), cap_seconds)
    half = nominal / 2.0
    # Split rather than `rng or random`: the module and a Random instance have
    # the same method but not the same type, and the union defeats type checking.
    if rng is not None:
        return half + rng.uniform(0.0, half)
    return half + random.uniform(0.0, half)


def next_run_after(
    scheduled_due: datetime,
    interval_seconds: int,
    now: datetime,
) -> datetime:
    """Compute the next scheduled run, without a catch-up storm.

    On time, we advance from the *scheduled* time, not from the completion time —
    otherwise a probe that takes 300ms quietly turns a 60s monitor into a 60.3s
    monitor, and the drift compounds forever.

    If the worker was down and the computed time is already in the past, we snap
    forward to `now + interval`. The alternative — firing every missed slot
    immediately — produces a thundering herd against a target that may be down
    precisely because it is overloaded.
    """
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be > 0")

    candidate = scheduled_due + timedelta(seconds=interval_seconds)
    if candidate <= now:
        return now + timedelta(seconds=interval_seconds)
    return candidate


_CLAIM_SQL = text(
    """
    WITH due AS (
        SELECT s.monitor_id, m.timeout_ms
        FROM monitor_state s
        JOIN monitors m ON m.id = s.monitor_id
        WHERE s.next_run_at <= now()
          AND (s.lease_owner IS NULL OR s.lease_expires_at < now())
          AND m.is_active
          AND m.deleted_at IS NULL
        ORDER BY s.next_run_at
        -- Skip rows another worker has already locked, rather than blocking.
        -- Locks only monitor_state, never monitors, so claiming never blocks a
        -- monitor edit.
        FOR UPDATE OF s SKIP LOCKED
        LIMIT :batch_size
    )
    UPDATE monitor_state s
    SET lease_owner = :owner,
        -- The lease is derived from the worst-case probe duration plus grace.
        -- A fixed lease shorter than a monitor's timeout lets a second worker
        -- reclaim a monitor that is still being probed, recording it twice.
        lease_expires_at = now() + (
            CAST(due.timeout_ms AS double precision) / 1000.0
            + CAST(:grace AS double precision)
        ) * interval '1 second',
        updated_at = now()
    FROM due
    WHERE s.monitor_id = due.monitor_id
    RETURNING s.monitor_id AS monitor_id,
              s.lease_attempts AS attempts,
              s.next_run_at AS scheduled_due
    """
)


async def claim_due_monitors(
    session: AsyncSession,
    *,
    owner: str,
    batch_size: int,
    lease_grace_seconds: int,
) -> list[ClaimedMonitor]:
    """Lease up to `batch_size` due monitors for `owner`.

    The caller must commit. Until that commit lands the leases are invisible to
    other workers, which is correct: an uncommitted claim is a claim that never
    happened, and the row becomes claimable again immediately.
    """
    rows = (
        await session.execute(
            _CLAIM_SQL,
            {
                "owner": owner,
                "batch_size": batch_size,
                "grace": float(lease_grace_seconds),
            },
        )
    ).all()
    if not rows:
        return []

    wanted = [row.monitor_id for row in rows]
    monitors = {
        monitor.id: monitor
        for monitor in (await session.scalars(select(Monitor).where(Monitor.id.in_(wanted)))).all()
    }

    claims = [
        ClaimedMonitor(
            monitor=monitors[row.monitor_id],
            scheduled_due=row.scheduled_due,
            attempts=int(row.attempts),
        )
        for row in rows
        if row.monitor_id in monitors
    ]
    # Order by due time so the oldest backlog is probed first within a batch.
    claims.sort(key=lambda claim: claim.scheduled_due)
    return claims


async def release_lease(session: AsyncSession, monitor_id: uuid.UUID) -> None:
    """Drop a lease without recording anything (used on graceful shutdown)."""
    await session.execute(
        update(MonitorState)
        .where(MonitorState.monitor_id == monitor_id)
        .values(lease_owner=None, lease_expires_at=None)
    )


async def complete_probe(
    session: AsyncSession,
    *,
    claim: ClaimedMonitor,
    outcome: ProbeOutcome,
    vantage: str,
    now: datetime | None = None,
) -> None:
    """Record a completed probe and hand the monitor back to the schedule.

    Any completed probe — success, timeout, connection refusal — is recorded and
    resets the execution-retry counter. It is *data*, and the detection layer
    decides what it means.
    """
    moment = now or datetime.now(UTC)
    monitor = claim.monitor

    check = CheckIn(
        monitor_id=monitor.id,
        vantage=vantage,
        checked_at=moment,
        ok=outcome.ok,
        status_code=outcome.status_code,
        latency_ms=outcome.latency_ms,
        error_class=outcome.error_class,
    )

    await record_checks(
        session,
        [check],
        monitors={monitor.id: monitor},
        next_run_at=next_run_after(claim.scheduled_due, monitor.interval_seconds, moment),
    )

    await session.execute(
        update(MonitorState)
        .where(MonitorState.monitor_id == monitor.id)
        .values(
            lease_owner=None,
            lease_expires_at=None,
            lease_attempts=0,
            last_error=None,
        )
    )


async def record_execution_failure(
    session: AsyncSession,
    *,
    claim: ClaimedMonitor,
    error: str,
    settings: Settings,
    now: datetime | None = None,
) -> bool:
    """Record that *we* failed to execute this probe. Returns True if dead-lettered.

    Not to be confused with a failed probe. This path is for bugs, misconfiguration,
    and broken infrastructure — the cases where retrying is the correct response.
    """
    moment = now or datetime.now(UTC)
    attempts = claim.attempts + 1
    message = error[:_MAX_ERROR_LEN]

    values: dict[str, object] = {
        "lease_owner": None,
        "lease_expires_at": None,
        "last_error": message,
    }

    dead_lettered = attempts >= settings.probe_max_attempts
    if dead_lettered:
        session.add(
            DeadLetter(
                monitor_id=claim.monitor.id,
                attempts=attempts,
                error=message,
                context={
                    "vantage": settings.worker_vantage,
                    "scheduled_due": claim.scheduled_due.isoformat(),
                },
            )
        )
        # Park it. A persistent misconfiguration would otherwise generate a dead
        # letter every interval forever; hourly is enough for a human to notice.
        values["lease_attempts"] = 0
        values["next_run_at"] = moment + timedelta(seconds=settings.dead_letter_park_seconds)
    else:
        delay = backoff_delay(
            attempts,
            base_seconds=settings.backoff_base_seconds,
            cap_seconds=settings.backoff_cap_seconds,
        )
        values["lease_attempts"] = attempts
        values["next_run_at"] = moment + timedelta(seconds=delay)

    await session.execute(
        update(MonitorState).where(MonitorState.monitor_id == claim.monitor.id).values(**values)
    )
    return dead_lettered
