"""Deploy correlation: record what shipped, and open an incident when it breaks.

Three decisions carry the risk here.

**Identity is `(repo, sha, environment, run_id)`.** A workflow posts "started",
then "succeeded" or "failed"; those are the same deploy, and the second call
updates the first row. A table that inserted a row per POST would produce a
timeline of noise instead of a history of deploys.

**A failed deploy opens at most one incident per `(service, environment)`.**
Incidents opened by a deploy have no monitor, so the database's partial unique
index ("one open incident per monitor") does not apply. The serializer is a
transaction-scoped advisory lock: two concurrent failures queue behind it, the
first opens the incident, and the second attaches a timeline note instead of
opening a twin. Retrying CI frequently is normal; a duplicate incident is not.

**Correlation is explicit first, inferred second.** If the payload names a
monitor, that link is used. Otherwise a deploy is matched to an incident whose
`created_by` is the deploy source for the same service and environment — which is
exactly the incident a previous failure of the same service opened.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.config import Settings, get_settings
from incident_engine.models import Deploy, Incident, IncidentUpdate
from incident_engine.schemas import DeployIn
from incident_engine.services.alerting import schedule_for_incident
from incident_engine.services.outbox import emit

# Terminal deploy states. A late "started" must not overwrite one of these: a
# retried workflow step should not erase the fact that the deploy failed.
_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


@dataclass(frozen=True, slots=True)
class DeployOutcome:
    deploy: Deploy
    created: bool
    incident: Incident | None
    incident_opened: bool


def incident_source(service: str, environment: str) -> str:
    """The `created_by` value that ties deploy-opened incidents to their service."""
    return f"deploy:{service}:{environment}"[:120]


def short_sha(sha: str) -> str:
    return sha[:7]


def _duration(created: Deploy) -> int | None:
    if created.started_at is None or created.finished_at is None:
        return None
    seconds = int((created.finished_at - created.started_at).total_seconds())
    return seconds if seconds >= 0 else None


async def _advisory_lock(session: AsyncSession, key: str) -> None:
    """Serialise incident creation per (service, environment) for this transaction."""
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(key))))


async def _find_open_incident(
    session: AsyncSession,
    *,
    monitor_id: uuid.UUID | None,
    source: str,
) -> Incident | None:
    """The incident this deploy belongs to, if one is open.

    A monitor match is an explicit statement by the caller and wins. Otherwise we
    look for an incident a deploy of the same service opened.
    """
    if monitor_id is not None:
        incident = await session.scalar(
            select(Incident)
            .where(Incident.monitor_id == monitor_id, Incident.resolved_at.is_(None))
            .order_by(Incident.opened_at.desc())
            .limit(1)
        )
        if incident is not None:
            return incident

    return await session.scalar(
        select(Incident)
        .where(Incident.created_by == source, Incident.resolved_at.is_(None))
        .order_by(Incident.opened_at.desc())
        .limit(1)
    )


def _add_note(session: AsyncSession, incident: Incident, body: str, moment: datetime) -> None:
    """Attach an internal timeline note, and tell only the internal channel.

    Deploy markers are operator-facing. Emitting them with `is_public` would put
    repository names and commit SHAs on the anonymous status stream; the war room
    still sees them because every event is written to the internal channel.
    """
    session.add(
        IncidentUpdate(
            incident_id=incident.id,
            status=incident.status,
            body=body,
            author="deploy",
            is_public=False,
            created_at=moment,
        )
    )
    emit(
        session,
        aggregate_type="incident",
        aggregate_id=incident.id,
        event_type="IncidentUpdated",
        payload={
            "incident_id": str(incident.id),
            "status": incident.status,
            "body": body,
            "updated_at": moment.isoformat(),
            "is_public": False,
        },
    )


def _apply(deploy: Deploy, payload: DeployIn, moment: datetime) -> None:
    """Merge an incoming event into an existing deploy row."""
    if deploy.status in _TERMINAL and payload.status == "started":
        # A retried "started" step must not erase a terminal outcome.
        deploy.updated_at = moment
        return

    deploy.status = payload.status
    deploy.updated_at = moment
    if payload.ref is not None:
        deploy.ref = payload.ref
    if payload.actor is not None:
        deploy.actor = payload.actor
    if payload.workflow is not None:
        deploy.workflow = payload.workflow
    if payload.run_url is not None:
        deploy.run_url = payload.run_url
    if payload.monitor_id is not None:
        deploy.monitor_id = payload.monitor_id
    if payload.started_at is not None:
        deploy.started_at = payload.started_at
    if payload.finished_at is not None:
        deploy.finished_at = payload.finished_at
    deploy.duration_seconds = _duration(deploy)


async def _upsert(
    session: AsyncSession, payload: DeployIn, service: str, moment: datetime
) -> tuple[Deploy, bool]:
    run_id = payload.run_id or ""
    identity = (
        Deploy.repo == payload.repo,
        Deploy.sha == payload.sha,
        Deploy.environment == payload.environment,
        Deploy.run_id == run_id,
    )

    existing = await session.scalar(select(Deploy).where(*identity))
    if existing is not None:
        _apply(existing, payload, moment)
        return existing, False

    deploy = Deploy(
        repo=payload.repo,
        service=service,
        environment=payload.environment,
        sha=payload.sha,
        ref=payload.ref,
        status=payload.status,
        actor=payload.actor,
        workflow=payload.workflow,
        run_id=run_id,
        run_url=payload.run_url,
        monitor_id=payload.monitor_id,
        started_at=payload.started_at or (moment if payload.status == "started" else None),
        finished_at=payload.finished_at,
        created_at=moment,
        updated_at=moment,
    )
    deploy.duration_seconds = _duration(deploy)

    try:
        # A savepoint, so a concurrent insert of the same identity is recoverable:
        # the unique constraint is the real deduplicator, this only avoids a 500.
        async with session.begin_nested():
            session.add(deploy)
            await session.flush()
    except IntegrityError:
        existing = await session.scalar(select(Deploy).where(*identity))
        if existing is None:  # pragma: no cover - the conflict must be this identity
            raise
        _apply(existing, payload, moment)
        return existing, False

    return deploy, True


def _open_incident(
    session: AsyncSession,
    payload: DeployIn,
    moment: datetime,
    settings: Settings,
    source: str,
) -> Incident:
    label = f"{short_sha(payload.sha)}"
    impact = f"{payload.repo} deploy {label} failed in {payload.environment}."
    if payload.run_url:
        impact = f"{impact} Run: {payload.run_url}"

    incident = Incident(
        monitor_id=payload.monitor_id,
        title=f"Deploy {label} to {payload.environment} failed",
        severity=settings.deploy_failure_severity,
        status="investigating",
        impact=impact,
        is_public=settings.deploy_incident_is_public,
        opened_at=moment,
        created_by=source,
    )
    session.add(incident)

    return incident


async def record_deploy(
    session: AsyncSession,
    payload: DeployIn,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> DeployOutcome:
    """Record a deploy, correlate it with incidents, and page on failure."""
    resolved = settings or get_settings()
    moment = now or datetime.now(UTC)
    service = payload.service or payload.repo
    source = incident_source(service, payload.environment)

    deploy, created = await _upsert(session, payload, service, moment)
    incident: Incident | None = None
    opened = False

    if deploy.status == "failed" and resolved.deploy_failure_opens_incident:
        await _advisory_lock(session, f"deploy-incident:{source}")
        incident = await _find_open_incident(session, monitor_id=payload.monitor_id, source=source)
        if incident is None:
            incident = _open_incident(session, payload, moment, resolved, source)
            await session.flush()
            session.add(
                IncidentUpdate(
                    incident_id=incident.id,
                    status="investigating",
                    body=(
                        f"Deploy {short_sha(payload.sha)} to {payload.environment} failed."
                        + (f" Run: {payload.run_url}" if payload.run_url else "")
                    ),
                    author="deploy",
                    is_public=incident.is_public,
                    created_at=moment,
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
                    "impact": incident.impact,
                    "opened_at": moment.isoformat(),
                    "is_public": incident.is_public,
                    "source": "deploy",
                },
            )
            # A failed deploy is an incident like any other: page the on-call.
            await schedule_for_incident(session, incident=incident, monitor=None, now=moment)
            opened = True
        else:
            _add_note(
                session,
                incident,
                f"Another deploy failed: {short_sha(payload.sha)} to {payload.environment}.",
                moment,
            )
        deploy.incident_id = incident.id
    else:
        incident = await _find_open_incident(session, monitor_id=payload.monitor_id, source=source)
        if incident is not None:
            deploy.incident_id = incident.id
            if deploy.status in ("succeeded", "cancelled"):
                _add_note(
                    session,
                    incident,
                    f"Deploy {short_sha(payload.sha)} to {payload.environment} {deploy.status}.",
                    moment,
                )

    # The war room follows deploys live; the public stream must not, so this is
    # explicitly internal-only.
    emit(
        session,
        aggregate_type="deploy",
        aggregate_id=deploy.id,
        event_type="DeployRecorded",
        payload={
            "deploy_id": str(deploy.id),
            "repo": deploy.repo,
            "service": deploy.service,
            "environment": deploy.environment,
            "sha": deploy.sha,
            "status": deploy.status,
            "incident_id": str(deploy.incident_id) if deploy.incident_id else None,
            "is_public": False,
        },
    )

    await session.flush()
    return DeployOutcome(deploy=deploy, created=created, incident=incident, incident_opened=opened)


async def deploys_for_incident(session: AsyncSession, incident_id: uuid.UUID) -> list[Deploy]:
    rows = await session.scalars(
        select(Deploy)
        .where(Deploy.incident_id == incident_id)
        .order_by(Deploy.started_at.asc().nullslast(), Deploy.created_at.asc())
    )
    return list(rows.all())
