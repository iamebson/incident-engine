"""Incident lifecycle API.

Manual operations (declare, update, acknowledge, resolve) alongside the
system-generated incidents that `services.evaluation` opens. Both write to the
same tables and both emit outbox events, so downstream consumers cannot tell —
and do not need to — which one produced a timeline entry.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.db import get_session
from incident_engine.deps import require_scope
from incident_engine.models import ApiKey, Incident, IncidentUpdate, Monitor
from incident_engine.schemas import (
    DeployOut,
    IncidentCreate,
    IncidentOut,
    IncidentUpdateCreate,
    IncidentUpdateOut,
    IncidentWithUpdates,
)
from incident_engine.services.alerting import cancel_for_incident
from incident_engine.services.deploys import deploys_for_incident
from incident_engine.services.outbox import emit

router = APIRouter(prefix="/incidents", tags=["incidents"])


async def _get_or_404(session: AsyncSession, incident_id: uuid.UUID) -> Incident:
    incident = await session.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="incident not found")
    return incident


async def _with_updates(session: AsyncSession, incident: Incident) -> IncidentWithUpdates:
    updates = (
        await session.scalars(
            select(IncidentUpdate)
            .where(IncidentUpdate.incident_id == incident.id)
            .order_by(IncidentUpdate.created_at, IncidentUpdate.id)
        )
    ).all()
    # Deploys that caused this incident or landed while it was open: usually the
    # first thing an engineer checks, so it belongs in the same response.
    correlated = await deploys_for_incident(session, incident.id)
    return IncidentWithUpdates(
        **IncidentOut.model_validate(incident).model_dump(),
        updates=[IncidentUpdateOut.model_validate(update) for update in updates],
        deploys=[DeployOut.model_validate(deploy) for deploy in correlated],
    )


@router.get("", response_model=list[IncidentOut], summary="List incidents")
async def list_incidents(
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
    active_only: bool = False,
    monitor_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[IncidentOut]:
    statement = select(Incident).order_by(Incident.opened_at.desc()).limit(limit).offset(offset)
    if active_only:
        statement = statement.where(Incident.resolved_at.is_(None))
    if monitor_id is not None:
        statement = statement.where(Incident.monitor_id == monitor_id)

    incidents = (await session.scalars(statement)).all()
    return [IncidentOut.model_validate(incident) for incident in incidents]


@router.post(
    "",
    response_model=IncidentWithUpdates,
    status_code=status.HTTP_201_CREATED,
    summary="Declare an incident manually",
)
async def create_incident(
    payload: IncidentCreate,
    session: Annotated[AsyncSession, Depends(get_session)],
    api_key: Annotated[ApiKey, Depends(require_scope("admin"))],
) -> IncidentWithUpdates:
    if payload.monitor_id is not None:
        monitor = await session.get(Monitor, payload.monitor_id)
        if monitor is None or monitor.deleted_at is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="monitor_id does not refer to a live monitor",
            )

    now = datetime.now(UTC)
    incident = Incident(
        monitor_id=payload.monitor_id,
        title=payload.title,
        severity=payload.severity,
        status=payload.status,
        impact=payload.impact,
        is_public=payload.is_public,
        opened_at=now,
        created_by=f"api:{api_key.prefix}",
        resolved_at=now if payload.status == "resolved" else None,
    )
    session.add(incident)
    await session.flush()

    session.add(
        IncidentUpdate(
            incident_id=incident.id,
            status=payload.status,
            body=payload.body,
            author=f"api:{api_key.prefix}",
            is_public=payload.is_public,
        )
    )
    emit(
        session,
        aggregate_type="incident",
        aggregate_id=incident.id,
        event_type="IncidentOpened",
        payload={
            "incident_id": str(incident.id),
            "monitor_id": str(payload.monitor_id) if payload.monitor_id else None,
            "title": incident.title,
            "severity": incident.severity,
            "status": incident.status,
            "opened_at": now.isoformat(),
            "is_public": incident.is_public,
            "source": "manual",
        },
    )

    await session.commit()
    await session.refresh(incident)
    return await _with_updates(session, incident)


@router.get("/{incident_id}", response_model=IncidentWithUpdates, summary="Get an incident")
async def get_incident(
    incident_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
) -> IncidentWithUpdates:
    return await _with_updates(session, await _get_or_404(session, incident_id))


@router.post(
    "/{incident_id}/updates",
    response_model=IncidentWithUpdates,
    status_code=status.HTTP_201_CREATED,
    summary="Post a timeline update",
)
async def post_update(
    incident_id: uuid.UUID,
    payload: IncidentUpdateCreate,
    session: Annotated[AsyncSession, Depends(get_session)],
    api_key: Annotated[ApiKey, Depends(require_scope("admin"))],
) -> IncidentWithUpdates:
    incident = await _get_or_404(session, incident_id)
    now = datetime.now(UTC)

    just_resolved = payload.status == "resolved" and incident.resolved_at is None
    incident.status = payload.status
    incident.updated_at = now
    if just_resolved:
        incident.resolved_at = now
        # A hand-resolved incident must stop paging the ladder, exactly as an
        # automatically recovered one does. Otherwise resolving from the war room
        # still wakes the secondary on-call ten minutes later.
        await cancel_for_incident(session, incident_id=incident.id, now=now)
    elif payload.status != "resolved" and incident.resolved_at is not None:
        # Re-opening a resolved incident would violate the history it is meant to
        # record, so a status change away from resolved is rejected.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="cannot change the status of a resolved incident",
        )

    session.add(
        IncidentUpdate(
            incident_id=incident.id,
            status=payload.status,
            body=payload.body,
            author=f"api:{api_key.prefix}",
            is_public=payload.is_public,
        )
    )
    emit(
        session,
        aggregate_type="incident",
        aggregate_id=incident.id,
        event_type="IncidentUpdated",
        payload={
            "incident_id": str(incident.id),
            "status": payload.status,
            "body": payload.body,
            "updated_at": now.isoformat(),
            "is_public": payload.is_public,
        },
    )

    await session.commit()
    await session.refresh(incident)
    return await _with_updates(session, incident)


@router.post(
    "/{incident_id}/acknowledge",
    response_model=IncidentOut,
    summary="Acknowledge an incident",
)
async def acknowledge_incident(
    incident_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    api_key: Annotated[ApiKey, Depends(require_scope("admin"))],
) -> IncidentOut:
    incident = await _get_or_404(session, incident_id)
    now = datetime.now(UTC)

    if incident.acknowledged_at is None:
        incident.acknowledged_at = now
        incident.updated_at = now
        session.add(
            IncidentUpdate(
                incident_id=incident.id,
                status=incident.status,
                body="Incident acknowledged by an engineer.",
                author=f"api:{api_key.prefix}",
                is_public=incident.is_public,
            )
        )
        emit(
            session,
            aggregate_type="incident",
            aggregate_id=incident.id,
            event_type="IncidentAcknowledged",
            payload={
                "incident_id": str(incident.id),
                "acknowledged_at": now.isoformat(),
            },
        )
        await session.commit()
        await session.refresh(incident)

    return IncidentOut.model_validate(incident)


@router.post(
    "/{incident_id}/resolve",
    response_model=IncidentOut,
    summary="Resolve an incident",
)
async def resolve_incident(
    incident_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    api_key: Annotated[ApiKey, Depends(require_scope("admin"))],
) -> IncidentOut:
    incident = await _get_or_404(session, incident_id)
    now = datetime.now(UTC)

    if incident.resolved_at is None:
        incident.resolved_at = now
        incident.status = "resolved"
        incident.updated_at = now
        # Resolving is resolving: stop whatever rungs of the ladder have not
        # fired yet. See services.alerting.cancel_for_incident.
        await cancel_for_incident(session, incident_id=incident.id, now=now)
        session.add(
            IncidentUpdate(
                incident_id=incident.id,
                status="resolved",
                body="Incident resolved.",
                author=f"api:{api_key.prefix}",
                is_public=incident.is_public,
            )
        )
        emit(
            session,
            aggregate_type="incident",
            aggregate_id=incident.id,
            event_type="IncidentResolved",
            payload={
                "incident_id": str(incident.id),
                "monitor_id": str(incident.monitor_id) if incident.monitor_id else None,
                "status": "resolved",
                "resolved_at": now.isoformat(),
                "duration_seconds": int((now - incident.opened_at).total_seconds()),
                "is_public": incident.is_public,
                "source": "manual",
            },
        )
        await session.commit()
        await session.refresh(incident)

    return IncidentOut.model_validate(incident)
