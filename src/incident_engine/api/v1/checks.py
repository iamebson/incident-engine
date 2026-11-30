"""Ingest API — accepts batched probe results from any vantage point.

This route is now a thin HTTP shell over `services.ingest.record_checks`, which
the background worker also calls. It owns exactly three things the worker does
not: authentication, per-item rejection (unknown monitors), and idempotency
replay.

Idempotency design, unchanged from M1: the natural-key unique index
`(monitor_id, vantage, checked_at)` is the correctness mechanism, applied with
`ON CONFLICT DO NOTHING`. The `Idempotency-Key` ledger is an optimisation that
replays the original response to a retrying client. Because correctness does not
depend on the ledger, no two-phase claim is needed: racing transactions converge
on the same row set.
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.config import get_settings
from incident_engine.db import get_session
from incident_engine.deps import require_scope
from incident_engine.models import ApiKey, CheckResult, IngestRequest, Monitor
from incident_engine.schemas import CheckBatchIn, CheckIn, IngestResult, RejectedCheck
from incident_engine.services.ingest import record_checks

router = APIRouter(tags=["ingest"])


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

    stats = await record_checks(session, usable, monitors=monitors)

    outcome = IngestResult(accepted=stats.accepted, duplicates=stats.duplicates, rejected=rejected)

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
