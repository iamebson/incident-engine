"""Monitor CRUD and time-series reads."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.db import get_session
from incident_engine.deps import require_scope
from incident_engine.models import ApiKey, Monitor, MonitorState
from incident_engine.schemas import (
    BUCKET_INTERVAL,
    BUCKET_ORIGIN,
    Bucket,
    MonitorCreate,
    MonitorOut,
    MonitorStateOut,
    MonitorUpdate,
    MonitorWithState,
    SeriesOut,
    SeriesPoint,
    SeriesSummary,
)

router = APIRouter(tags=["monitors"])

MAX_SERIES_WINDOW = timedelta(days=366)
DEFAULT_SERIES_WINDOW = timedelta(hours=24)
RAW_POINT_LIMIT = 1_000


async def _get_monitor_or_404(session: AsyncSession, monitor_id: uuid.UUID) -> Monitor:
    monitor = await session.scalar(
        select(Monitor).where(Monitor.id == monitor_id, Monitor.deleted_at.is_(None))
    )
    if monitor is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="monitor not found")
    return monitor


async def _state_for(session: AsyncSession, monitor_id: uuid.UUID) -> MonitorStateOut | None:
    state = await session.scalar(select(MonitorState).where(MonitorState.monitor_id == monitor_id))
    return MonitorStateOut.model_validate(state) if state is not None else None


def _uptime_pct(ok_count: int, total: int) -> float:
    return round(100.0 * ok_count / total, 4) if total else 0.0


@router.post(
    "/monitors",
    response_model=MonitorWithState,
    status_code=status.HTTP_201_CREATED,
    summary="Create a monitor",
)
async def create_monitor(
    payload: MonitorCreate,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("admin"))],
) -> MonitorWithState:
    monitor = Monitor(**payload.model_dump())
    session.add(monitor)
    await session.flush()

    # State is created eagerly so ingest never has to race to create it, and so
    # the scheduler has a queue row to lease from the moment the monitor exists.
    state = MonitorState(monitor_id=monitor.id, next_run_at=datetime.now(UTC))
    session.add(state)
    await session.commit()
    await session.refresh(monitor)

    return MonitorWithState(
        **MonitorOut.model_validate(monitor).model_dump(),
        state=MonitorStateOut.model_validate(state),
    )


@router.get("/monitors", response_model=list[MonitorWithState], summary="List monitors")
async def list_monitors(
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
    include_inactive: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[MonitorWithState]:
    statement = (
        select(Monitor)
        .where(Monitor.deleted_at.is_(None))
        .order_by(Monitor.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    if not include_inactive:
        statement = statement.where(Monitor.is_active.is_(True))

    monitors = (await session.scalars(statement)).all()
    if not monitors:
        return []

    states = (
        await session.scalars(
            select(MonitorState).where(
                MonitorState.monitor_id.in_([monitor.id for monitor in monitors])
            )
        )
    ).all()
    by_id = {state.monitor_id: state for state in states}

    return [
        MonitorWithState(
            **MonitorOut.model_validate(monitor).model_dump(),
            state=MonitorStateOut.model_validate(by_id[monitor.id]),
        )
        for monitor in monitors
        if monitor.id in by_id
    ]


@router.get("/monitors/{monitor_id}", response_model=MonitorWithState, summary="Get a monitor")
async def get_monitor(
    monitor_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
) -> MonitorWithState:
    monitor = await _get_monitor_or_404(session, monitor_id)
    state = await _state_for(session, monitor_id)
    if state is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="monitor is missing its state row",
        )
    return MonitorWithState(**MonitorOut.model_validate(monitor).model_dump(), state=state)


@router.patch("/monitors/{monitor_id}", response_model=MonitorWithState, summary="Update a monitor")
async def update_monitor(
    monitor_id: uuid.UUID,
    payload: MonitorUpdate,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("admin"))],
) -> MonitorWithState:
    monitor = await _get_monitor_or_404(session, monitor_id)

    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        setattr(monitor, field, value)

    await session.commit()
    await session.refresh(monitor)

    state = await _state_for(session, monitor_id)
    if state is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="monitor is missing its state row",
        )
    return MonitorWithState(**MonitorOut.model_validate(monitor).model_dump(), state=state)


@router.delete(
    "/monitors/{monitor_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Soft-delete a monitor",
)
async def delete_monitor(
    monitor_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("admin"))],
) -> None:
    # Soft delete only: historical check_results and incidents must keep their
    # referential meaning, and a monitoring product must never lose its history.
    monitor = await _get_monitor_or_404(session, monitor_id)
    monitor.deleted_at = datetime.now(UTC)
    monitor.is_active = False
    await session.commit()


@router.get(
    "/monitors/{monitor_id}/state",
    response_model=MonitorStateOut,
    summary="Get current monitor state",
)
async def get_monitor_state(
    monitor_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
) -> MonitorStateOut:
    await _get_monitor_or_404(session, monitor_id)
    state = await _state_for(session, monitor_id)
    if state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="state not found")
    return state


@router.get(
    "/monitors/{monitor_id}/series",
    response_model=SeriesOut,
    summary="Read the latency/uptime time series",
)
async def get_series(
    monitor_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
    window_start: Annotated[
        datetime | None, Query(alias="from", description="ISO-8601, defaults to 24h ago")
    ] = None,
    window_end: Annotated[
        datetime | None, Query(alias="to", description="ISO-8601, defaults to now")
    ] = None,
    bucket: Bucket = "1h",
    vantage: str | None = Query(default=None, max_length=64),
) -> SeriesOut:
    await _get_monitor_or_404(session, monitor_id)

    end = window_end or datetime.now(UTC)
    start = window_start or (end - DEFAULT_SERIES_WINDOW)
    if start.tzinfo is None or end.tzinfo is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="'from' and 'to' must be timezone-aware",
        )
    if start >= end:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="'from' must precede 'to'"
        )
    if end - start > MAX_SERIES_WINDOW:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"window exceeds maximum of {MAX_SERIES_WINDOW.days} days",
        )

    filters = "monitor_id = :monitor_id AND checked_at >= :start AND checked_at < :end"
    params: dict[str, object] = {"monitor_id": monitor_id, "start": start, "end": end}
    if vantage:
        filters += " AND vantage = :vantage"
        params["vantage"] = vantage

    # Summary over the whole window (not derived from the buckets, so no
    # rounding accumulates across bucket boundaries).
    summary_row = (
        await session.execute(
            text(
                f"""
                SELECT count(*)                                   AS total,
                       count(*) FILTER (WHERE ok)                 AS ok_count,
                       avg(latency_ms)                            AS avg_latency_ms,
                       percentile_cont(0.95) WITHIN GROUP (
                           ORDER BY latency_ms
                       )                                          AS p95_latency_ms
                FROM check_results
                WHERE {filters}
                """
            ),
            params,
        )
    ).one()

    summary = SeriesSummary(
        total=int(summary_row.total),
        ok_count=int(summary_row.ok_count),
        uptime_pct=_uptime_pct(int(summary_row.ok_count), int(summary_row.total)),
        avg_latency_ms=(
            float(summary_row.avg_latency_ms) if summary_row.avg_latency_ms is not None else None
        ),
        p95_latency_ms=(
            float(summary_row.p95_latency_ms) if summary_row.p95_latency_ms is not None else None
        ),
    )

    points: list[SeriesPoint] = []
    interval = BUCKET_INTERVAL[bucket]

    if interval is None:
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT checked_at, ok, latency_ms
                    FROM check_results
                    WHERE {filters}
                    ORDER BY checked_at DESC
                    LIMIT :limit
                    """
                ),
                {**params, "limit": RAW_POINT_LIMIT},
            )
        ).all()
        # Query returns newest-first for the LIMIT; present oldest-first.
        for row in reversed(rows):
            points.append(
                SeriesPoint(
                    ts=row.checked_at,
                    total=1,
                    ok_count=1 if row.ok else 0,
                    uptime_pct=100.0 if row.ok else 0.0,
                    avg_latency_ms=float(row.latency_ms) if row.latency_ms is not None else None,
                    p95_latency_ms=float(row.latency_ms) if row.latency_ms is not None else None,
                )
            )
    else:
        # `interval` comes from a fixed Literal-keyed map, never from user input.
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT date_bin('{interval}', checked_at, '{BUCKET_ORIGIN}'::timestamptz) AS ts,
                           count(*)                                   AS total,
                           count(*) FILTER (WHERE ok)                 AS ok_count,
                           avg(latency_ms)                            AS avg_latency_ms,
                           percentile_cont(0.95) WITHIN GROUP (
                               ORDER BY latency_ms
                           )                                          AS p95_latency_ms
                    FROM check_results
                    WHERE {filters}
                    GROUP BY 1
                    ORDER BY 1
                    """
                ),
                params,
            )
        ).all()
        for row in rows:
            points.append(
                SeriesPoint(
                    ts=row.ts,
                    total=int(row.total),
                    ok_count=int(row.ok_count),
                    uptime_pct=_uptime_pct(int(row.ok_count), int(row.total)),
                    avg_latency_ms=(
                        float(row.avg_latency_ms) if row.avg_latency_ms is not None else None
                    ),
                    p95_latency_ms=(
                        float(row.p95_latency_ms) if row.p95_latency_ms is not None else None
                    ),
                )
            )

    return SeriesOut(
        monitor_id=monitor_id,
        bucket=bucket,
        window_start=start,
        window_end=end,
        points=points,
        summary=summary,
    )


@router.get(
    "/monitors/{monitor_id}/uptime",
    summary="Uptime percentage over a rolling window",
)
async def get_uptime(
    monitor_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
    days: Annotated[int, Query(ge=1, le=366)] = 90,
) -> dict[str, object]:
    await _get_monitor_or_404(session, monitor_id)
    since = datetime.now(UTC) - timedelta(days=days)
    row = (
        await session.execute(
            text(
                """
                SELECT count(*)                   AS total,
                       count(*) FILTER (WHERE ok) AS ok_count
                FROM check_results
                WHERE monitor_id = :monitor_id AND checked_at >= :since
                """
            ),
            {"monitor_id": monitor_id, "since": since},
        )
    ).one()
    total, ok_count = int(row.total), int(row.ok_count)
    return {
        "monitor_id": str(monitor_id),
        "days": days,
        "total": total,
        "ok_count": ok_count,
        "uptime_pct": _uptime_pct(ok_count, total),
    }


@router.get(
    "/monitors/{monitor_id}/checks",
    summary="Recent raw probe results",
)
async def get_recent_checks(
    monitor_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[dict[str, object]]:
    await _get_monitor_or_404(session, monitor_id)
    rows = (
        await session.execute(
            text(
                """
                SELECT checked_at, vantage, ok, status_code, latency_ms, error_class
                FROM check_results
                WHERE monitor_id = :monitor_id
                ORDER BY checked_at DESC
                LIMIT :limit
                """
            ),
            {"monitor_id": monitor_id, "limit": limit},
        )
    ).all()
    return [
        {
            "checked_at": row.checked_at,
            "vantage": row.vantage,
            "ok": row.ok,
            "status_code": row.status_code,
            "latency_ms": row.latency_ms,
            "error_class": row.error_class,
        }
        for row in rows
    ]


@router.get("/monitors/{monitor_id}/queue", summary="Scheduler view of a monitor")
async def get_queue_state(
    monitor_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
) -> dict[str, object]:
    """Exposes the lease fields the M2 worker pool will contend over."""
    await _get_monitor_or_404(session, monitor_id)
    state = await session.scalar(select(MonitorState).where(MonitorState.monitor_id == monitor_id))
    if state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="state not found")
    return {
        "monitor_id": str(monitor_id),
        "next_run_at": state.next_run_at,
        "lease_owner": state.lease_owner,
        "lease_expires_at": state.lease_expires_at,
        "is_due": state.next_run_at <= datetime.now(UTC),
    }
