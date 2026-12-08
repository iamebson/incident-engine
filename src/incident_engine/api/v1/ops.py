"""Operational endpoints: the deep health check an external monitor actually needs.

Public and unauthenticated on purpose — an uptime service cannot hold an API key,
and everything here is safe to reveal: no hostnames, no worker identities, no
configuration. It returns 503 when the service cannot do its job, so a monitor can
alert on the status code alone without parsing a body.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Response, status
from sqlalchemy import text

from incident_engine import __version__
from incident_engine.config import get_settings
from incident_engine.deps import SessionDep
from incident_engine.services.alerting import pending_count as alerts_pending_count
from incident_engine.services.heartbeat import worker_health
from incident_engine.services.outbox import pending_count as outbox_pending_count

router = APIRouter(tags=["ops"])


@router.get(
    "/ops/health",
    summary="Deep health: database, worker liveness, and queue depth",
)
async def ops_health(session: SessionDep, response: Response) -> dict[str, Any]:
    settings = get_settings()
    checked_at = datetime.now(UTC)

    database_ok = True
    latency_ms: float | None = None
    try:
        started = time.perf_counter()
        await session.execute(text("SELECT 1"))
        latency_ms = round((time.perf_counter() - started) * 1000, 3)
    except Exception:
        # Deliberately not surfaced: the caller is anonymous.
        database_ok = False

    payload: dict[str, Any] = {
        "status": "ok",
        "version": __version__,
        "checked_at": checked_at.isoformat(),
        "database": {"ok": database_ok, "latency_ms": latency_ms},
        "worker": None,
        "queues": None,
    }

    if not database_ok:
        payload["status"] = "degraded"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return payload

    health = await worker_health(
        session, stale_after_seconds=settings.worker_stale_after_seconds, now=checked_at
    )
    payload["worker"] = {
        "healthy": health.healthy,
        "count": health.workers,
        "newest_heartbeat_age_seconds": health.newest_age_seconds,
        "stale_after_seconds": health.stale_after_seconds,
    }
    payload["queues"] = {
        "outbox_pending": await outbox_pending_count(session),
        "alerts_pending": await alerts_pending_count(session),
    }

    # An API with no live worker is not serving its purpose: nothing is being
    # probed and no incident will ever open. That is a 503, not a warning.
    if not health.healthy:
        payload["status"] = "degraded"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return payload


__all__ = ["router"]
