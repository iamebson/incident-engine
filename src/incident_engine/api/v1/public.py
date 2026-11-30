"""Unauthenticated public status endpoints.

Everything here is safe to serve to anonymous visitors: no monitor credentials,
no internal error detail, no per-vantage data (which could hint at our internal
topology).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.db import get_session
from incident_engine.schemas import (
    PublicIncident,
    PublicIncidentDetail,
    PublicIncidentUpdate,
    PublicMonitorStatus,
    PublicStatusOut,
    PublicUptimeDay,
    PublicUptimeOut,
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


async def _require_public_monitor(session: AsyncSession, monitor_id: uuid.UUID) -> None:
    """404 unless the monitor is one an anonymous visitor is allowed to see.

    A monitor that exists but is private is reported as missing rather than
    forbidden: "403" would confirm it exists, which is the whole thing the flag
    is meant to hide.
    """
    visible = await session.scalar(
        text(
            """
            SELECT 1 FROM monitors
            WHERE id = :monitor_id AND is_public AND is_active AND deleted_at IS NULL
            """
        ),
        {"monitor_id": monitor_id},
    )
    if visible is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="monitor not found")


@router.get(
    "/public/monitors/{monitor_id}/uptime",
    response_model=PublicUptimeOut,
    summary="Daily uptime series for one public monitor",
)
async def public_uptime(
    monitor_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    days: Annotated[int, Query(ge=1, le=90)] = 90,
) -> PublicUptimeOut:
    """One value per calendar day, in UTC, with gaps preserved as nulls.

    Days are bucketed in UTC explicitly rather than by casting to a date, because
    the cast would resolve against the session's time zone and silently move
    samples across midnight on a server that is not running UTC.
    """
    await _require_public_monitor(session, monitor_id)

    today = datetime.now(UTC).date()
    window_start = today - timedelta(days=days - 1)
    since = datetime.combine(window_start, datetime.min.time(), tzinfo=UTC)

    rows = (
        await session.execute(
            text(
                """
                SELECT (checked_at AT TIME ZONE 'UTC')::date AS day,
                       count(*)                            AS total,
                       count(*) FILTER (WHERE ok)          AS ok_count
                FROM check_results
                WHERE monitor_id = :monitor_id
                  AND checked_at >= :since
                GROUP BY 1
                """
            ),
            {"monitor_id": monitor_id, "since": since},
        )
    ).all()
    by_day = {row.day: (int(row.total), int(row.ok_count)) for row in rows}

    series: list[PublicUptimeDay] = []
    total_all = ok_all = 0
    for offset in range(days):
        day: date = window_start + timedelta(days=offset)
        total, ok_count = by_day.get(day, (0, 0))
        total_all += total
        ok_all += ok_count
        series.append(
            PublicUptimeDay(
                date=day,
                total=total,
                ok_count=ok_count,
                uptime_pct=round(100.0 * ok_count / total, 4) if total else None,
            )
        )

    return PublicUptimeOut(
        monitor_id=monitor_id,
        days=days,
        window_start=window_start,
        window_end=today,
        uptime_pct=round(100.0 * ok_all / total_all, 4) if total_all else None,
        series=series,
    )


@router.get(
    "/public/incidents",
    response_model=list[PublicIncidentDetail],
    summary="Public incident history, with public updates",
)
async def public_incident_history(
    session: Annotated[AsyncSession, Depends(get_session)],
    days: Annotated[int, Query(ge=1, le=365)] = 90,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[PublicIncidentDetail]:
    """Active and resolved public incidents, newest first.

    Only `is_public` timeline entries are returned. Internal notes live in the same
    table, so the filter is a WHERE clause rather than a promise.
    """
    since = datetime.now(UTC) - timedelta(days=days)
    rows = (
        await session.execute(
            text(
                """
                SELECT i.id, i.title, i.severity, i.status, i.impact,
                       i.opened_at, i.resolved_at, m.name AS monitor_name
                FROM incidents i
                LEFT JOIN monitors m ON m.id = i.monitor_id
                WHERE i.is_public
                  AND i.opened_at >= :since
                ORDER BY i.opened_at DESC
                LIMIT :limit
                """
            ),
            {"since": since, "limit": limit},
        )
    ).all()

    updates = (
        await session.execute(
            text(
                """
                SELECT iu.id, iu.incident_id, iu.status, iu.body, iu.created_at
                FROM incident_updates iu
                WHERE iu.is_public
                  AND iu.incident_id IN (
                      SELECT i.id FROM incidents i
                      WHERE i.is_public AND i.opened_at >= :since
                      ORDER BY i.opened_at DESC
                      LIMIT :limit
                  )
                ORDER BY iu.created_at
                """
            ),
            {"since": since, "limit": limit},
        )
    ).all()

    by_incident: dict[uuid.UUID, list[PublicIncidentUpdate]] = {}
    for row in updates:
        by_incident.setdefault(row.incident_id, []).append(
            PublicIncidentUpdate(
                id=row.id,
                status=row.status,
                body=row.body,
                created_at=row.created_at,
            )
        )

    return [
        PublicIncidentDetail(
            id=row.id,
            title=row.title,
            severity=row.severity,
            status=row.status,
            impact=row.impact,
            opened_at=row.opened_at,
            resolved_at=row.resolved_at,
            monitor_name=row.monitor_name,
            updates=by_incident.get(row.id, []),
        )
        for row in rows
    ]
