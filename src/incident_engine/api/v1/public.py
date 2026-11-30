"""Unauthenticated public status endpoints.

Everything here is safe to serve to anonymous visitors: no monitor credentials,
no internal error detail, no per-vantage data (which could hint at our internal
topology).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.db import get_session
from incident_engine.schemas import (
    PublicIncident,
    PublicMonitorStatus,
    PublicStatusOut,
)

router = APIRouter(tags=["public"])

# Higher number = worse. Overall status is the worst individual status.
_SEVERITY = {"up": 0, "unknown": 1, "degraded": 2, "down": 3}
UPTIME_WINDOW = timedelta(days=90)


@router.get(
    "/public/status",
    response_model=PublicStatusOut,
    summary="Public status page payload",
)
async def public_status(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PublicStatusOut:
    monitors = (
        await session.execute(
            text(
                """
                SELECT m.id,
                       m.name,
                       m.url,
                       coalesce(s.current_status, 'unknown') AS current_status,
                       s.last_check_at
                FROM monitors m
                LEFT JOIN monitor_state s ON s.monitor_id = m.id
                WHERE m.is_public
                  AND m.is_active
                  AND m.deleted_at IS NULL
                ORDER BY m.name
                """
            )
        )
    ).all()

    since = datetime.now(UTC) - UPTIME_WINDOW
    uptime_rows = (
        await session.execute(
            text(
                """
                SELECT cr.monitor_id,
                       count(*)                   AS total,
                       count(*) FILTER (WHERE ok) AS ok_count
                FROM check_results cr
                JOIN monitors m ON m.id = cr.monitor_id
                WHERE cr.checked_at >= :since
                  AND m.is_public
                  AND m.is_active
                  AND m.deleted_at IS NULL
                GROUP BY cr.monitor_id
                """
            ),
            {"since": since},
        )
    ).all()
    uptime = {
        row.monitor_id: round(100.0 * int(row.ok_count) / int(row.total), 4)
        for row in uptime_rows
        if int(row.total)
    }

    payload = [
        PublicMonitorStatus(
            id=row.id,
            name=row.name,
            url=row.url,
            status=row.current_status,
            uptime_90d_pct=uptime.get(row.id),
            last_check_at=row.last_check_at,
        )
        for row in monitors
    ]

    overall = "up"
    for monitor in payload:
        if _SEVERITY.get(monitor.status, 1) > _SEVERITY[overall]:
            overall = monitor.status
    if not payload:
        overall = "unknown"

    # An unresolved public incident is the loudest thing on a status page, and it
    # can exist with no monitor attached (a manual declaration).
    incident_rows = (
        await session.execute(
            text(
                """
                SELECT i.id, i.title, i.severity, i.status, i.impact,
                       i.opened_at, i.resolved_at, m.name AS monitor_name
                FROM incidents i
                LEFT JOIN monitors m ON m.id = i.monitor_id
                WHERE i.is_public
                  AND i.resolved_at IS NULL
                ORDER BY i.opened_at DESC
                LIMIT 50
                """
            )
        )
    ).all()
    active_incidents = [
        PublicIncident(
            id=row.id,
            title=row.title,
            severity=row.severity,
            status=row.status,
            impact=row.impact,
            opened_at=row.opened_at,
            resolved_at=row.resolved_at,
            monitor_name=row.monitor_name,
        )
        for row in incident_rows
    ]

    return PublicStatusOut(
        generated_at=datetime.now(UTC),
        overall_status=overall,
        monitors=payload,
        active_incidents=active_incidents,
    )
