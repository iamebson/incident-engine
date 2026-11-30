"""Alert channel and escalation policy configuration.

Channel `config` is write-only over the API: it carries webhook URLs and signing
secrets, and echoing those back on a list endpoint is how they end up in a
screenshot.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.db import get_session
from incident_engine.deps import require_scope
from incident_engine.models import (
    AlertChannel,
    AlertDelivery,
    ApiKey,
    EscalationPolicy,
    EscalationStep,
    Monitor,
)
from incident_engine.schemas import (
    AlertChannelCreate,
    AlertChannelOut,
    AlertDeliveryOut,
    EscalationPolicyCreate,
    EscalationPolicyOut,
    EscalationStepOut,
)

router = APIRouter(tags=["alerting"])


@router.post(
    "/alert-channels",
    response_model=AlertChannelOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create an alert channel",
)
async def create_channel(
    payload: AlertChannelCreate,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("admin"))],
) -> AlertChannelOut:
    channel = AlertChannel(name=payload.name, kind=payload.kind, config=payload.config)
    session.add(channel)
    await session.commit()
    await session.refresh(channel)
    return AlertChannelOut.model_validate(channel)


@router.get("/alert-channels", response_model=list[AlertChannelOut], summary="List alert channels")
async def list_channels(
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
) -> list[AlertChannelOut]:
    channels = (await session.scalars(select(AlertChannel).order_by(AlertChannel.name))).all()
    return [AlertChannelOut.model_validate(channel) for channel in channels]


@router.delete(
    "/alert-channels/{channel_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an alert channel",
)
async def delete_channel(
    channel_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("admin"))],
) -> None:
    channel = await session.get(AlertChannel, channel_id)
    if channel is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="channel not found")
    await session.delete(channel)
    await session.commit()


async def _policy_with_steps(
    session: AsyncSession, policy: EscalationPolicy
) -> EscalationPolicyOut:
    steps = (
        await session.scalars(
            select(EscalationStep)
            .where(EscalationStep.policy_id == policy.id)
            .order_by(EscalationStep.step_index)
        )
    ).all()
    return EscalationPolicyOut(
        id=policy.id,
        name=policy.name,
        monitor_id=policy.monitor_id,
        is_active=policy.is_active,
        steps=[EscalationStepOut.model_validate(step) for step in steps],
    )


@router.post(
    "/escalation-policies",
    response_model=EscalationPolicyOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create an escalation policy",
)
async def create_policy(
    payload: EscalationPolicyCreate,
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("admin"))],
) -> EscalationPolicyOut:
    if payload.monitor_id is not None:
        monitor = await session.get(Monitor, payload.monitor_id)
        if monitor is None or monitor.deleted_at is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="monitor_id does not refer to a live monitor",
            )

    channel_ids = {step.channel_id for step in payload.steps}
    known = set(
        (
            await session.scalars(select(AlertChannel.id).where(AlertChannel.id.in_(channel_ids)))
        ).all()
    )
    unknown = channel_ids - known
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"unknown channel id(s): {', '.join(str(item) for item in sorted(unknown))}",
        )

    policy = EscalationPolicy(name=payload.name, monitor_id=payload.monitor_id)
    session.add(policy)
    await session.flush()

    for index, step in enumerate(payload.steps):
        session.add(
            EscalationStep(
                policy_id=policy.id,
                step_index=index,
                delay_seconds=step.delay_seconds,
                channel_id=step.channel_id,
            )
        )

    await session.commit()
    await session.refresh(policy)
    return await _policy_with_steps(session, policy)


@router.get(
    "/escalation-policies",
    response_model=list[EscalationPolicyOut],
    summary="List escalation policies",
)
async def list_policies(
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
) -> list[EscalationPolicyOut]:
    policies = (
        await session.scalars(select(EscalationPolicy).order_by(EscalationPolicy.created_at))
    ).all()
    return [await _policy_with_steps(session, policy) for policy in policies]


@router.get(
    "/alert-deliveries",
    response_model=list[AlertDeliveryOut],
    summary="Inspect the delivery ledger",
)
async def list_deliveries(
    session: Annotated[AsyncSession, Depends(get_session)],
    _: Annotated[ApiKey, Depends(require_scope("read"))],
    incident_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[AlertDeliveryOut]:
    statement = select(AlertDelivery).order_by(AlertDelivery.id.desc()).limit(limit)
    if incident_id is not None:
        statement = statement.where(AlertDelivery.incident_id == incident_id)
    deliveries = (await session.scalars(statement)).all()
    return [AlertDeliveryOut.model_validate(delivery) for delivery in deliveries]
