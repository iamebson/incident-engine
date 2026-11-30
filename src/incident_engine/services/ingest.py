"""Persistence for probe results, shared by the HTTP surface and the worker.

`POST /checks` and the background prober write through exactly the same code path.
Two independent implementations of "insert a sample and fold it into state" would
drift, and the drift would surface as a status page that disagrees with itself
depending on which vantage reported last.

M3 restructures the fold: samples now fold into **per-vantage** counters, and the
monitor's status is an aggregate of those opinions. Folding all vantages into one
counter sequence would make three simultaneous failures look like a streak of
three and open incidents three times too early.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.detection import CounterState, fold_sequence
from incident_engine.models import CheckResult, Monitor, MonitorState, MonitorVantageState
from incident_engine.schemas import CheckIn
from incident_engine.services.evaluation import EvaluationOutcome, evaluate_monitor


@dataclass(frozen=True, slots=True)
class IngestStats:
    accepted: int
    duplicates: int
    evaluations: tuple[EvaluationOutcome, ...] = ()


async def record_checks(
    session: AsyncSession,
    checks: Sequence[CheckIn],
    *,
    monitors: Mapping[uuid.UUID, Monitor],
    next_run_at: datetime | None = None,
) -> IngestStats:
    """Insert probe results, fold them per vantage, and re-evaluate monitors.

    The caller resolves `monitors` and commits; this function does not commit, so
    the samples, the state change, the incident, and the outbox event all land in
    one transaction.

    Args:
        next_run_at: explicit scheduling decision from the worker (drift
            corrected). The HTTP path leaves it `None` so the next run is one
            interval after the newest sample.
    """
    if not checks:
        return IngestStats(accepted=0, duplicates=0)

    # Collapse intra-batch duplicates. Postgres tolerates them under DO NOTHING,
    # but deduplicating here keeps the reported counts honest.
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
        .returning(
            CheckResult.monitor_id,
            CheckResult.vantage,
            CheckResult.checked_at,
            CheckResult.ok,
        )
    )
    inserted = [
        (row[0], row[1], row[2], row[3]) for row in (await session.execute(statement)).all()
    ]

    collapsed = len(checks) - len(rows)
    duplicates = collapsed + (len(rows) - len(inserted))

    # ── Fold into per-vantage counters ──────────────────────────────────────
    per_monitor: dict[uuid.UUID, list[tuple[str, datetime, bool]]] = defaultdict(list)
    for monitor_id, vantage, checked_at, ok in inserted:
        per_monitor[monitor_id].append((vantage, checked_at, ok))

    evaluations: list[EvaluationOutcome] = []

    for monitor_id, samples in per_monitor.items():
        monitor = monitors[monitor_id]
        samples.sort(key=lambda item: item[1])

        by_vantage: dict[str, list[tuple[datetime, bool]]] = defaultdict(list)
        for vantage, checked_at, ok in samples:
            by_vantage[vantage].append((checked_at, ok))

        for vantage, vantage_samples in by_vantage.items():
            # Insert-then-lock: locking a row that does not exist yet would lock
            # nothing, letting a concurrent insert race us.
            await session.execute(
                pg_insert(MonitorVantageState)
                .values(monitor_id=monitor_id, vantage=vantage)
                .on_conflict_do_nothing()
            )
            vantage_row = await session.scalar(
                select(MonitorVantageState)
                .where(
                    MonitorVantageState.monitor_id == monitor_id,
                    MonitorVantageState.vantage == vantage,
                )
                .with_for_update()
            )
            assert vantage_row is not None  # created above in this transaction

            previous = CounterState(
                current_status=vantage_row.current_status,
                consecutive_failures=vantage_row.consecutive_failures,
                consecutive_successes=vantage_row.consecutive_successes,
            )
            updated = fold_sequence(
                previous,
                [ok for _, ok in vantage_samples],
                failures_to_open=monitor.consecutive_failures_to_open,
                successes_to_close=monitor.consecutive_successes_to_close,
            )
            vantage_row.current_status = updated.current_status
            vantage_row.consecutive_failures = updated.consecutive_failures
            vantage_row.consecutive_successes = updated.consecutive_successes
            vantage_row.last_check_at = vantage_samples[-1][0]

        # Scheduling bookkeeping stays on the aggregate row.
        newest = samples[-1][1]
        await session.execute(
            update(MonitorState)
            .where(MonitorState.monitor_id == monitor_id)
            .values(
                last_check_at=newest,
                next_run_at=next_run_at or (newest + timedelta(seconds=monitor.interval_seconds)),
            )
        )

        evaluations.append(await evaluate_monitor(session, monitor=monitor))

    return IngestStats(
        accepted=len(inserted),
        duplicates=duplicates,
        evaluations=tuple(evaluations),
    )
