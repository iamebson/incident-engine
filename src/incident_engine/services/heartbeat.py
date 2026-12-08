"""Worker liveness: write a heartbeat, read the age of the newest one.

An API that answers `/healthz` while its worker has been dead for an hour is a
status page that reports "all systems operational" during a total outage of the
thing that decides what is operational. `/healthz` stays a cheap liveness probe;
`/api/v1/ops/health` is the one that answers the harder question.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.models import WorkerHeartbeat


@dataclass(frozen=True, slots=True)
class WorkerHealth:
    healthy: bool
    workers: int
    # Seconds since the newest heartbeat, or None when there has never been one.
    newest_age_seconds: float | None
    stale_after_seconds: int


async def beat(
    session: AsyncSession,
    *,
    worker_id: str,
    hostname: str | None,
    version: str,
    started_at: datetime,
    stats: dict[str, Any],
    now: datetime | None = None,
) -> None:
    """Upsert this worker's row. Called once per loop, so it must stay cheap."""
    moment = now or datetime.now(UTC)
    await session.execute(
        pg_insert(WorkerHeartbeat)
        .values(
            worker_id=worker_id,
            hostname=hostname,
            version=version,
            started_at=started_at,
            last_seen_at=moment,
            stats=stats,
        )
        .on_conflict_do_update(
            index_elements=["worker_id"],
            set_={
                "last_seen_at": moment,
                "stats": stats,
                "version": version,
                "hostname": hostname,
            },
        )
    )


async def worker_health(
    session: AsyncSession,
    *,
    stale_after_seconds: int,
    now: datetime | None = None,
) -> WorkerHealth:
    """Health of the worker pool, judged only by heartbeat age.

    Any worker counts as the pool being alive: with two workers, one crashing is a
    degraded capacity problem, not an outage, and a health check that flapped on
    every single-worker restart would be untrustworthy.
    """
    moment = now or datetime.now(UTC)
    row = (
        await session.execute(
            select(func.count(), func.max(WorkerHeartbeat.last_seen_at)).select_from(
                WorkerHeartbeat
            )
        )
    ).one()
    workers = int(row[0] or 0)
    # Annotated rather than inferred: SQL `max()` over zero rows returns NULL, but
    # the column is NOT NULL, so the type checker believes it cannot be None.
    newest: datetime | None = row[1]

    if newest is None:
        return WorkerHealth(
            healthy=False,
            workers=0,
            newest_age_seconds=None,
            stale_after_seconds=stale_after_seconds,
        )

    # The column is TIMESTAMPTZ, so asyncpg hands back an aware datetime.
    age = (moment - newest).total_seconds()
    return WorkerHealth(
        healthy=age <= stale_after_seconds,
        workers=workers,
        newest_age_seconds=round(age, 3),
        stale_after_seconds=stale_after_seconds,
    )
