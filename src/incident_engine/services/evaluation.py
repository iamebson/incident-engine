"""Turn per-vantage opinions into monitor status, and manage the incident lifecycle.

Separation of concerns that matters here:

* `detection.py` decides *what a set of observations means* (pure functions).
* This module decides *what to persist* as a result (incidents, events).

Concurrency: `monitor_state` is locked `FOR UPDATE` before any decision is made,
so evaluations of the same monitor are serialised. That is what makes the
"is there already an open incident?" check safe without a retry loop — and the
partial unique index on `incidents` remains as defence in depth.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.config import get_settings
from incident_engine.detection import aggregate_status, transition_kind
from incident_engine.models import (
    Incident,
    IncidentUpdate,
    Monitor,
    MonitorState,
    MonitorVantageState,
)
from incident_engine.services.alerting import cancel_for_incident, schedule_for_incident
from incident_engine.services.outbox import emit


@dataclass(frozen=True, slots=True)
class EvaluationOutcome:
    status: str
    opened_incident_id: uuid.UUID | None = None
    resolved_incident_id: uuid.UUID | None = None


def _deciding_vantage(
    rows: list[MonitorVantageState], aggregate: str
) -> MonitorVantageState | None:
    """Pick the vantage whose streak is mirrored onto `monitor_state`.

    The aggregate counters are a projection, not the source of truth; the real
    streaks live per vantage. For the single-vantage case (the default) this is
    just "that vantage", which is why the M1 semantics are unchanged.
    """
    if not rows:
        return None
    if aggregate == "down":
        candidates = [row for row in rows if row.current_status == "down"] or rows
        return max(candidates, key=lambda row: row.consecutive_failures)
    if aggregate == "up":
        candidates = [row for row in rows if row.current_status == "up"] or rows
        return max(candidates, key=lambda row: row.consecutive_successes)
    return max(rows, key=lambda row: row.consecutive_failures)


async def evaluate_monitor(
    session: AsyncSession,
    *,
    monitor: Monitor,
    now: datetime | None = None,
) -> EvaluationOutcome:
    """Recompute a monitor's aggregate status and open/resolve incidents.

    Called inside the caller's transaction. Returns what changed so callers and
    tests can assert on it without re-reading.
    """
    moment = now or datetime.now(UTC)

    rows = list(
        (
            await session.scalars(
                select(MonitorVantageState).where(MonitorVantageState.monitor_id == monitor.id)
            )
        ).all()
    )
    aggregate = aggregate_status([row.current_status for row in rows], monitor.quorum_required)

    state_row = await session.scalar(
        select(MonitorState).where(MonitorState.monitor_id == monitor.id).with_for_update()
    )
    if state_row is None:  # pragma: no cover - state is created with the monitor
        state_row = MonitorState(monitor_id=monitor.id)
        session.add(state_row)
        await session.flush()

    if aggregate is None:
        # Not enough vantages have reported to form a quorum. Leave the status
        # alone: absence of evidence is not evidence of health.
        return EvaluationOutcome(status=state_row.current_status)

    previous = state_row.current_status
    deciding = _deciding_vantage(rows, aggregate)

    state_row.current_status = aggregate
    state_row.consecutive_failures = deciding.consecutive_failures if deciding else 0
    state_row.consecutive_successes = deciding.consecutive_successes if deciding else 0

    opened: uuid.UUID | None = None
    resolved: uuid.UUID | None = None

    transition = transition_kind(previous, aggregate)
    if transition == "open":
        opened = await _open_incident(
            session,
            monitor=monitor,
            vouching=sum(1 for row in rows if row.current_status == "down"),
            reporting=len(rows),
            now=moment,
        )
    elif transition == "close":
        resolved = await _resolve_incident(session, monitor=monitor, now=moment)

    return EvaluationOutcome(
        status=aggregate,
        opened_incident_id=opened,
        resolved_incident_id=resolved,
    )


async def _open_incident(
    session: AsyncSession,
    *,
    monitor: Monitor,
    vouching: int,
    reporting: int,
    now: datetime,
) -> uuid.UUID | None:
    """Open an incident unless one is already open. Returns the new id, if any."""
    existing = await session.scalar(
        select(Incident.id).where(Incident.monitor_id == monitor.id, Incident.resolved_at.is_(None))
    )
    if existing is not None:
        return None

    settings = get_settings()
    recent = int(
        await session.scalar(
            select(func.count())
            .select_from(Incident)
            .where(
                Incident.monitor_id == monitor.id,
                Incident.opened_at >= now - timedelta(hours=settings.flap_window_hours),
            )
        )
        or 0
    )

    # Unanimous failure across every reporting vantage is more severe than a bare
    # quorum, and severity should reflect that rather than being a constant.
    unanimous = reporting > 0 and vouching >= reporting
    incident = Incident(
        monitor_id=monitor.id,
        title=f"{monitor.name} is down",
        severity="critical" if unanimous else "major",
        status="investigating",
        is_public=monitor.is_public,
        opened_at=now,
        is_flapping=recent >= settings.flap_threshold,
        created_by="system",
    )
    session.add(incident)
    await session.flush()

    body = f"{vouching} of {reporting} vantage point(s) report {monitor.name} unreachable."
    session.add(
        IncidentUpdate(
            incident_id=incident.id,
            status="investigating",
            body=body,
            author="system",
            is_public=monitor.is_public,
        )
    )
    emit(
        session,
        aggregate_type="incident",
        aggregate_id=incident.id,
        event_type="IncidentOpened",
        payload={
            "incident_id": str(incident.id),
            "monitor_id": str(monitor.id),
            "monitor_name": monitor.name,
            "title": incident.title,
            "severity": incident.severity,
            "status": incident.status,
            "opened_at": now.isoformat(),
            "is_public": monitor.is_public,
            "is_flapping": incident.is_flapping,
            "vouching": vouching,
            "reporting": reporting,
        },
    )

    # Materialise the escalation ladder as due-times. Idempotent by dedup_key, so
    # a second evaluation of the same incident cannot page twice.
    await schedule_for_incident(session, incident=incident, monitor=monitor, now=now)

    return incident.id


async def _resolve_incident(
    session: AsyncSession, *, monitor: Monitor, now: datetime
) -> uuid.UUID | None:
    """Auto-resolve the open incident, respecting the minimum dwell time."""
    incident = await session.scalar(
        select(Incident)
        .where(Incident.monitor_id == monitor.id, Incident.resolved_at.is_(None))
        .with_for_update()
    )
    if incident is None:
        return None

    # A monitor that recovers four seconds after failing is flapping, not
    # incident-worthy. Dwell keeps the timeline readable.
    if now - incident.opened_at < timedelta(seconds=monitor.min_dwell_seconds):
        return None

    incident.resolved_at = now
    incident.status = "resolved"
    incident.updated_at = now
    session.add(
        IncidentUpdate(
            incident_id=incident.id,
            status="resolved",
            body=f"{monitor.name} recovered; all reporting vantage points agree.",
            author="system",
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
            "monitor_id": str(monitor.id),
            "monitor_name": monitor.name,
            "status": "resolved",
            "resolved_at": now.isoformat(),
            "duration_seconds": int((now - incident.opened_at).total_seconds()),
            "is_public": incident.is_public,
        },
    )

    # Stop the escalation ladder. Without this, an incident that recovers in two
    # minutes still pages the secondary on-call ten minutes later.
    await cancel_for_incident(session, incident_id=incident.id, now=now)

    return incident.id
