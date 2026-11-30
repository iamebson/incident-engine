"""Ingest API — accepts batched probe results from any vantage point.

This is the hottest write path in the product, so the design choices here matter:

* **One statement per batch**, not one per row.
* **Idempotent by natural key** (`monitor_id`, `vantage`, `checked_at`), applied
  with `ON CONFLICT DO NOTHING`. Replaying a batch cannot create duplicate rows,
  and `RETURNING` tells us exactly which rows we actually inserted — so the
  state counters are folded once and only once.
* **The `Idempotency-Key` ledger is an optimisation, not a correctness
  mechanism.** Correctness comes from the natural key above. The ledger exists
  so a retrying client gets its *original* response replayed instead of a
  confusing second verdict. That distinction is why this design needs no
  two-phase locking: a lost race just means both transactions converge on the
  same row set.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.config import get_settings
from incident_engine.db import get_session
from incident_engine.deps import require_scope
from incident_engine.detection import CounterState, fold_sequence
from incident_engine.models import ApiKey, CheckResult, IngestRequest, Monitor, MonitorState
from incident_engine.schemas import CheckBatchIn, CheckIn, IngestResult, RejectedCheck

router = APIRouter(tags=["ingest"])

MAX_WINDOW = timedelta(days=366)


def _canonical_request_hash(payload: CheckBatchIn) -> str:
    """Stable fingerprint of the request body, for idempotency-key reuse checks."""
    blob = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@router.post(
    "/checks",
    response_model=IngestResult,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ingest a batch of probe results",
)
async def ingest_checks(
    payload: CheckBatchIn,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    api_key: Annotated[ApiKey, Depends(require_scope("ingest"))],
    idempotency_key: Annotated[
        str | None,
        Header(alias="Idempotency-Key", max_length=200),
    ] = None,
) -> IngestResult:
    settings = get_settings()
    if len(payload.checks) > settings.max_checks_per_batch:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"batch exceeds max_checks_per_batch ({settings.max_checks_per_batch})",
        )

    request_hash = _canonical_request_hash(payload)

    # ── Replay an earlier response for this key, if any ──────────────────────
    if idempotency_key:
        existing = await session.get(
            IngestRequest,
            {"api_key_id": api_key.id, "idempotency_key": idempotency_key},
        )
        if existing is not None:
            if existing.request_hash != request_hash:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "this Idempotency-Key was already used with a different "
                        "request body; use a new key for a new batch"
                    ),
                )
            response.status_code = status.HTTP_200_OK
            replayed = IngestResult.model_validate(existing.response)
            return replayed.model_copy(update={"replayed": True})

    # ── Which monitors are real? ──────────────────────────────────────────────
    requested_ids = {check.monitor_id for check in payload.checks}
    monitor_rows = (
        await session.scalars(
            select(Monitor).where(
                Monitor.id.in_(requested_ids),
                Monitor.deleted_at.is_(None),
            )
        )
    ).all()
    monitors = {monitor.id: monitor for monitor in monitor_rows}

    rejected: list[RejectedCheck] = []
    usable: list[CheckIn] = []
    for index, check in enumerate(payload.checks):
        if check.monitor_id not in monitors:
            rejected.append(RejectedCheck(index=index, reason="unknown or deleted monitor_id"))
            continue
        usable.append(check)

    # Collapse intra-batch duplicates before the INSERT. Postgres would tolerate
    # them under DO NOTHING, but deduping here keeps the acceptance counts honest.
    deduped: dict[tuple[uuid.UUID, str, datetime], CheckIn] = {}
    for check in usable:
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
    collapsed_in_batch = len(usable) - len(rows)

    inserted: list[tuple[uuid.UUID, datetime, bool]] = []
    if rows:
        statement = (
            pg_insert(CheckResult)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["monitor_id", "vantage", "checked_at"])
            .returning(CheckResult.monitor_id, CheckResult.checked_at, CheckResult.ok)
        )
        result = await session.execute(statement)
        inserted = [(row[0], row[1], row[2]) for row in result.all()]

    already_stored = len(rows) - len(inserted)
    # Accounting invariant: accepted + duplicates + len(rejected) must equal the
    # number of checks submitted. Intra-batch collapses count as duplicates, so a
    # client that sent two identical samples is told about both of them.
    duplicates = collapsed_in_batch + already_stored

    # ── Fold only the rows we actually inserted into monitor state ────────────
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
            # means the data was hand-edited; heal it rather than crash ingest.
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
        state_row.next_run_at = samples[-1][0] + timedelta(seconds=monitor.interval_seconds)

    outcome = IngestResult(accepted=len(inserted), duplicates=duplicates, rejected=rejected)

    # ── Record the ledger entry (best effort; correctness does not need it) ───
    if idempotency_key:
        await session.execute(
            pg_insert(IngestRequest)
            .values(
                api_key_id=api_key.id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                response=outcome.model_dump(mode="json"),
            )
            .on_conflict_do_nothing()
        )

    await session.commit()
    return outcome


@router.get(
    "/checks/count",
    summary="Count stored probe results (diagnostics)",
)
async def count_checks(
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
) -> dict[str, int]:
    total = await session.scalar(select(func.count()).select_from(CheckResult))
    return {"total": int(total or 0)}
