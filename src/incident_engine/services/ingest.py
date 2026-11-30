"""Persistence services shared by the HTTP surface and the worker.

The point of this module is that `POST /checks` and the background prober write
probe results through *exactly the same code path*. Two independent
implementations of "insert a sample and fold it into monitor state" would drift,
and the drift would show up as a status page that disagrees with itself depending
on which vantage reported last.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.detection import CounterState, fold_sequence
from incident_engine.models import CheckResult, Monitor, MonitorState
from incident_engine.schemas import CheckIn


@dataclass(frozen=True, slots=True)
class IngestStats:
    accepted: int
    duplicates: int


async def record_checks(
    session: AsyncSession,
    checks: Sequence[CheckIn],
    *,
    monitors: Mapping[uuid.UUID, Monitor],
    next_run_at: datetime | None = None,
) -> IngestStats:
    """Insert probe results and fold them into monitor state.

    The caller is responsible for resolving `monitors` and for committing; this
    function does not commit, so the injected batch and the idempotency ledger
    entry can share one transaction.

    Args:
        checks: results whose `monitor_id` is present in `monitors`.
        monitors: the monitor rows for those checks, keyed by id.
        next_run_at: explicit scheduling decision. The worker passes a
            drift-corrected value; the HTTP ingestion path leaves it `None` so
            the next run is simply one interval after the sample we just stored.

    Edge-triggering note: counters are folded only over rows actually inserted
    (returned by `RETURNING`), never over rows the caller submitted. A replayed
    batch therefore cannot advance a failure streak and open an incident early.
    """
    if not checks:
        return IngestStats(accepted=0, duplicates=0)

    # Collapse intra-batch duplicates. Postgres tolerates them under DO NOTHING,
    # but deduplicating here keeps the counts we report honest.
    deduped: dict[tuple[uuid.UUID, str, datetime], CheckIn] = {}
    for check in checks:
        deduped[(check.monitor_id, check.vantage, check.checked_at)] = check

    rows = [
        {
            "monitor_id": check.monitor_id,
            "vantage": check.vantage,
            "checked_at": check.checked_at,
            "ok": check.ok,
            "status_code": check.status_code,
            "latency_ms": check.latency_ms,
            "error_class": check.error_class,
        }
        for check in deduped.values()
    ]

    statement = (
        pg_insert(CheckResult)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["monitor_id", "vantage", "checked_at"])
        .returning(CheckResult.monitor_id, CheckResult.checked_at, CheckResult.ok)
    )
    result = await session.execute(statement)
    inserted: list[tuple[uuid.UUID, datetime, bool]] = [
        (row[0], row[1], row[2]) for row in result.all()
    ]

    collapsed = len(checks) - len(rows)
    duplicates = collapsed + (len(rows) - len(inserted))

    grouped: dict[uuid.UUID, list[tuple[datetime, bool]]] = {}
    for monitor_id, checked_at, ok in inserted:
        grouped.setdefault(monitor_id, []).append((checked_at, ok))

    for monitor_id, samples in grouped.items():
        monitor = monitors[monitor_id]
        samples.sort(key=lambda item: item[0])

        state_row = await session.scalar(
            select(MonitorState).where(MonitorState.monitor_id == monitor_id).with_for_update()
        )
        if state_row is None:
            # Defensive: state is created alongside the monitor. A missing row
            # means the data was hand-edited; heal it rather than lose ingest.
            state_row = MonitorState(monitor_id=monitor_id)
            session.add(state_row)
            await session.flush()

        previous = CounterState(
            current_status=state_row.current_status,
            consecutive_failures=state_row.consecutive_failures,
            consecutive_successes=state_row.consecutive_successes,
        )
        updated = fold_sequence(
            previous,
            [ok for _, ok in samples],
            failures_to_open=monitor.consecutive_failures_to_open,
            successes_to_close=monitor.consecutive_successes_to_close,
        )

        state_row.current_status = updated.current_status
        state_row.consecutive_failures = updated.consecutive_failures
        state_row.consecutive_successes = updated.consecutive_successes
        state_row.last_check_at = samples[-1][0]
        state_row.next_run_at = next_run_at or (
            samples[-1][0] + timedelta(seconds=monitor.interval_seconds)
        )

    return IngestStats(accepted=len(inserted), duplicates=duplicates)
