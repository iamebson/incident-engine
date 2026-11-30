"""Transactional outbox: emit events in-transaction, publish them afterwards.

The problem this solves: a domain change (incident opened) and its notification
live in different systems, and you cannot commit to both atomically. Publish
first and the change may roll back — a phantom event. Commit first and the
publish may fail — a lost event.

The outbox closes that gap by making the event part of the *same* transaction as
the domain change. Publishing becomes a separate, retryable step that can safely
run twice, because consumers deduplicate.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.models import Outbox, ProcessedEvent, StreamEvent

CONSUMER_EVENT_LOG = "event_log"


def emit(
    session: AsyncSession,
    *,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
) -> Outbox:
    """Stage an outbox row in the caller's transaction. Caller commits."""
    event = Outbox(
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        event_type=event_type,
        payload=payload,
    )
    session.add(event)
    return event


async def _consume_event_log(session: AsyncSession, event: Outbox) -> dict[str, Any] | None:
    """Append the event to the durable stream log.

    Returns the payload to publish live, or None if this event was already
    handled. Idempotent: the `processed_events` insert is the dedup claim. If
    another pass already handled this event, the insert returns nothing and we
    skip the write.
    """
    claimed = await session.scalar(
        pg_insert(ProcessedEvent)
        .values(consumer=CONSUMER_EVENT_LOG, event_id=event.id)
        .on_conflict_do_nothing()
        .returning(ProcessedEvent.event_id)
    )
    if claimed is None:
        return None

    stream_event = StreamEvent(
        channel="status",
        type=event.event_type,
        data={**event.payload, "aggregate_id": str(event.aggregate_id)},
    )
    session.add(stream_event)
    # Flush to populate `seq`; that value is the SSE event id subscribers resume from.
    await session.flush()
    return {"seq": stream_event.seq, "type": stream_event.type, "data": stream_event.data}


_CONSUMERS = {CONSUMER_EVENT_LOG: _consume_event_log}


@dataclass(frozen=True, slots=True)
class RelayOutcome:
    """What a relay pass published.

    `payloads` is returned rather than published in-place because live fan-out
    must happen **after** the transaction commits. Publishing before the commit
    would tell subscribers about an event that might still roll back — which is
    exactly the phantom-event failure the outbox exists to prevent.
    """

    published: int
    payloads: list[dict[str, Any]]


async def relay_once(session: AsyncSession, *, limit: int = 100) -> RelayOutcome:
    """Publish up to `limit` unpublished events.

    `FOR UPDATE SKIP LOCKED` lets several relays run concurrently without
    publishing the same event twice and without blocking each other.

    The caller commits, then publishes `outcome.payloads` to the backplane.
    """
    rows = (
        await session.execute(
            text(
                """
                SELECT id
                FROM outbox
                WHERE published_at IS NULL
                ORDER BY id
                FOR UPDATE SKIP LOCKED
                LIMIT :limit
                """
            ),
            {"limit": limit},
        )
    ).all()

    payloads: list[dict[str, Any]] = []
    for row in rows:
        event = await session.get(Outbox, row.id)
        if event is None:  # pragma: no cover - deleted between select and get
            continue

        for consume in _CONSUMERS.values():
            payload = await consume(session, event)
            if payload is not None:
                payloads.append(payload)

        await session.execute(
            update(Outbox)
            .where(Outbox.id == event.id, Outbox.published_at.is_(None))
            .values(published_at=datetime.now(UTC))
        )

    return RelayOutcome(published=len(rows), payloads=payloads)


async def pending_count(session: AsyncSession) -> int:
    """How many events are waiting to be published (an operator health signal)."""
    total = await session.scalar(
        select(func.count()).select_from(Outbox).where(Outbox.published_at.is_(None))
    )
    return int(total or 0)
