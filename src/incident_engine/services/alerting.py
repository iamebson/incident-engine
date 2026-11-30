"""Escalation scheduling and alert dispatch.

Two design points worth reading before changing anything here.

**Escalation is data, not timers.** A policy's steps become `alert_deliveries`
rows with a `due_at`. An in-memory timer would page nobody after a restart, and a
restart is exactly what happens during the incident you want to be paged about.

**Claim before you send.** The dispatcher sets `status='sending'` and pushes
`due_at` forward in one short transaction, commits, and only then does network
I/O. Sending inside the transaction would hold row locks for up to the channel's
timeout — the same mistake the probe worker avoids with leases. A crash mid-send
leaves a row that becomes claimable again instead of one stuck forever.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
import structlog
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.alerts import AlertMessage, ChannelError, deliver
from incident_engine.backoff import backoff_delay
from incident_engine.config import Settings, get_settings
from incident_engine.db import get_session_factory
from incident_engine.models import (
    AlertChannel,
    AlertDelivery,
    EscalationPolicy,
    EscalationStep,
    Incident,
    Monitor,
)

log = structlog.get_logger("incident_engine.alerting")

_MAX_ERROR_LEN = 2000


@dataclass(frozen=True, slots=True)
class ClaimedDelivery:
    id: int
    incident_id: uuid.UUID
    channel_id: uuid.UUID
    step_index: int
    attempts: int


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    claimed: int = 0
    sent: int = 0
    retrying: int = 0
    dead: int = 0
    skipped: int = 0


def dedup_key(incident_id: uuid.UUID, step_index: int, channel_id: uuid.UUID) -> str:
    """Stable identity of "this step of this incident on this channel"."""
    return f"{incident_id}:{step_index}:{channel_id}"


async def policy_for(
    session: AsyncSession, monitor_id: uuid.UUID | None
) -> EscalationPolicy | None:
    """The monitor's own policy, else the default one (monitor_id IS NULL)."""
    if monitor_id is not None:
        policy = await session.scalar(
            select(EscalationPolicy)
            .where(
                EscalationPolicy.monitor_id == monitor_id,
                EscalationPolicy.is_active.is_(True),
            )
            .order_by(EscalationPolicy.created_at.desc())
            .limit(1)
        )
        if policy is not None:
            return policy
    return await session.scalar(
        select(EscalationPolicy)
        .where(EscalationPolicy.monitor_id.is_(None), EscalationPolicy.is_active.is_(True))
        .order_by(EscalationPolicy.created_at)
        .limit(1)
    )


async def schedule_for_incident(
    session: AsyncSession,
    *,
    incident: Incident,
    monitor: Monitor | None,
    now: datetime | None = None,
) -> int:
    """Materialise the policy's steps as due deliveries. Idempotent.

    Idempotent because `dedup_key` is unique and the insert is
    `ON CONFLICT DO NOTHING`: evaluating the same monitor twice cannot page twice.
    """
    moment = now or datetime.now(UTC)
    policy = await policy_for(session, monitor.id if monitor is not None else None)
    if policy is None:
        return 0

    steps = (
        await session.scalars(
            select(EscalationStep)
            .where(EscalationStep.policy_id == policy.id)
            .order_by(EscalationStep.step_index)
        )
    ).all()
    if not steps:
        return 0

    created = 0
    for step in steps:
        statement = (
            pg_insert(AlertDelivery)
            .values(
                incident_id=incident.id,
                channel_id=step.channel_id,
                step_index=step.step_index,
                dedup_key=dedup_key(incident.id, step.step_index, step.channel_id),
                status="pending",
                due_at=moment + timedelta(seconds=step.delay_seconds),
            )
            .on_conflict_do_nothing(index_elements=["dedup_key"])
            .returning(AlertDelivery.id)
        )
        if (await session.execute(statement)).first() is not None:
            created += 1

    return created


async def cancel_for_incident(
    session: AsyncSession, *, incident_id: uuid.UUID, now: datetime | None = None
) -> int:
    """Cancel pending escalations.

    Without this, an incident that resolves in two minutes still pages the
    secondary on-call ten minutes later. Cancelling on recovery is the difference
    between an escalation policy and a nuisance.
    """
    moment = now or datetime.now(UTC)
    # RETURNING rather than rowcount: it is precisely typed, and it reports the
    # actual number of rows changed rather than the number matched.
    result = await session.execute(
        update(AlertDelivery)
        .where(
            AlertDelivery.incident_id == incident_id,
            AlertDelivery.status.in_(("pending", "sending")),
        )
        .values(status="cancelled", updated_at=moment)
        .returning(AlertDelivery.id)
    )
    return len(result.all())


_CLAIM_SQL = text(
    """
    UPDATE alert_deliveries d
    SET status = 'sending',
        attempts = d.attempts + 1,
        updated_at = now(),
        -- A crashed send becomes claimable again when this passes.
        due_at = now() + (CAST(:claim_seconds AS double precision) * interval '1 second')
    WHERE d.id IN (
        SELECT id
        FROM alert_deliveries
        WHERE status IN ('pending', 'sending')
          AND due_at <= now()
        ORDER BY due_at
        FOR UPDATE SKIP LOCKED
        LIMIT :batch
    )
    RETURNING d.id, d.incident_id, d.channel_id, d.step_index, d.attempts
    """
)


async def claim_due(
    session: AsyncSession, *, limit: int, claim_seconds: int
) -> list[ClaimedDelivery]:
    rows = (
        await session.execute(_CLAIM_SQL, {"batch": limit, "claim_seconds": float(claim_seconds)})
    ).all()
    return [
        ClaimedDelivery(
            id=row.id,
            incident_id=row.incident_id,
            channel_id=row.channel_id,
            step_index=row.step_index,
            attempts=int(row.attempts),
        )
        for row in rows
    ]


async def _context(
    delivery: ClaimedDelivery,
) -> tuple[AlertMessage, AlertChannel] | None:
    """Load what the adapter needs. Returns None if a row has been removed."""
    async with get_session_factory()() as session:
        row = (
            await session.execute(
                text(
                    """
                    SELECT i.id AS incident_id, i.title, i.severity, i.status, i.impact,
                           m.name AS monitor_name,
                           c.id AS channel_id, c.kind, c.config, c.is_active, c.name AS channel_name
                    FROM alert_deliveries d
                    JOIN incidents i ON i.id = d.incident_id
                    JOIN alert_channels c ON c.id = d.channel_id
                    LEFT JOIN monitors m ON m.id = i.monitor_id
                    WHERE d.id = :delivery_id
                    """
                ),
                {"delivery_id": delivery.id},
            )
        ).first()

        if row is None:
            return None

        channel = AlertChannel(
            id=row.channel_id,
            name=row.channel_name,
            kind=row.kind,
            config=row.config,
            is_active=row.is_active,
        )
        message = AlertMessage(
            incident_id=str(row.incident_id),
            title=row.title,
            severity=row.severity,
            status=row.status,
            monitor_name=row.monitor_name,
            body=row.impact or "An incident was opened.",
            step_index=delivery.step_index,
        )
        return message, channel


async def _mark_sent(delivery_id: int, now: datetime) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            update(AlertDelivery)
            .where(AlertDelivery.id == delivery_id)
            .values(status="sent", sent_at=now, updated_at=now, last_error=None)
        )
        await session.commit()


async def _mark_failed(
    delivery: ClaimedDelivery,
    error: str,
    now: datetime,
    settings: Settings,
    *,
    terminal: bool = False,
) -> str:
    """Record a failed attempt. Returns the resulting status."""
    message = error[:_MAX_ERROR_LEN]
    exhausted = terminal or delivery.attempts >= settings.alert_max_attempts

    async with get_session_factory()() as session:
        if exhausted:
            await session.execute(
                update(AlertDelivery)
                .where(AlertDelivery.id == delivery.id)
                .values(status="dead", last_error=message, updated_at=now)
            )
            status = "dead"
        else:
            delay = backoff_delay(
                max(1, delivery.attempts),
                base_seconds=settings.alert_backoff_seconds,
                cap_seconds=settings.alert_backoff_cap_seconds,
            )
            await session.execute(
                update(AlertDelivery)
                .where(AlertDelivery.id == delivery.id)
                .values(
                    status="pending",
                    last_error=message,
                    due_at=now + timedelta(seconds=delay),
                    updated_at=now,
                )
            )
            status = "pending"
        await session.commit()
    return status


async def _mark_cancelled(delivery_id: int, reason: str, now: datetime) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            update(AlertDelivery)
            .where(AlertDelivery.id == delivery_id)
            .values(status="cancelled", last_error=reason[:_MAX_ERROR_LEN], updated_at=now)
        )
        await session.commit()


async def dispatch_once(
    client: httpx.AsyncClient, *, settings: Settings | None = None
) -> DispatchOutcome:
    """Claim due deliveries, send them, record the outcome."""
    resolved = settings or get_settings()
    now = datetime.now(UTC)

    async with get_session_factory()() as session:
        claimed = await claim_due(
            session,
            limit=resolved.alert_dispatch_batch_size,
            claim_seconds=resolved.alert_claim_seconds,
        )
        # Commit the claim before any network I/O: the reservation must be visible
        # to a second dispatcher, and locks must not be held during a send.
        await session.commit()

    if not claimed:
        return DispatchOutcome()

    sent = retrying = dead = skipped = 0

    for delivery in claimed:
        context = await _context(delivery)
        if context is None:
            await _mark_cancelled(delivery.id, "incident or channel removed", now)
            skipped += 1
            continue

        message, channel = context
        if not channel.is_active:
            await _mark_cancelled(delivery.id, "channel is inactive", now)
            skipped += 1
            continue

        try:
            await deliver(client, kind=channel.kind, config=channel.config or {}, message=message)
        except ChannelError as exc:
            log.warning(
                "alert.failed",
                delivery_id=delivery.id,
                channel=channel.name,
                attempts=delivery.attempts,
                error=str(exc),
                retryable=exc.retryable,
            )
            status = await _mark_failed(
                delivery, str(exc), now, resolved, terminal=not exc.retryable
            )
            if status == "dead":
                dead += 1
                log.error(
                    "alert.dead",
                    delivery_id=delivery.id,
                    channel=channel.name,
                    attempts=delivery.attempts,
                )
            else:
                retrying += 1
        else:
            await _mark_sent(delivery.id, now)
            sent += 1
            log.info("alert.sent", delivery_id=delivery.id, channel=channel.name)

    return DispatchOutcome(
        claimed=len(claimed),
        sent=sent,
        retrying=retrying,
        dead=dead,
        skipped=skipped,
    )


async def pending_count(session: AsyncSession) -> int:
    """Deliveries still waiting — an operator health signal."""
    total = await session.scalar(
        text("SELECT count(*) FROM alert_deliveries WHERE status IN ('pending','sending')")
    )
    return int(total or 0)
