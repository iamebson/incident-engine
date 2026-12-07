"""Deploy webhook ingestion and deploy history.

Two ways in, because two kinds of caller exist:

* **A signature**, for a CI workflow that should not hold an API key. Two formats
  are accepted: the timestamped `X-Incident-Timestamp` + `X-Incident-Signature`
  this project documents (replay-protected), and GitHub's own
  `X-Hub-Signature-256`, so a workflow can pass a GitHub webhook secret straight
  through without a translation step.
* **An API key** with the `ingest` scope, for callers that already have one.

Signed requests are checked before anything is written, and a stale timestamp is
rejected: without that window a captured request is valid forever.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select

from incident_engine.alerts import sign_payload
from incident_engine.config import Settings, get_settings
from incident_engine.deps import SessionDep, get_current_api_key, require_scope
from incident_engine.models import ApiKey, Deploy
from incident_engine.schemas import DeployIn, DeployIngestResult, DeployOut
from incident_engine.services.deploys import record_deploy

router = APIRouter(tags=["deploys"])


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "ApiKey"},
    )


def verify_signature(
    settings: Settings,
    body: bytes,
    *,
    timestamp: str | None,
    signature: str | None,
    hub_signature: str | None,
    now: datetime | None = None,
) -> None:
    """Raise 401 unless the request is signed with the configured secret."""
    secret = settings.deploy_webhook_secret
    if not secret:  # pragma: no cover - callers check this first
        raise _unauthorized("deploy webhooks are not configured")

    if hub_signature is not None:
        expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(hub_signature, expected):
            raise _unauthorized("invalid deploy signature")
        return

    if signature is None or timestamp is None:
        raise _unauthorized("missing X-Incident-Signature or X-Incident-Timestamp")

    try:
        stamp = int(timestamp)
    except ValueError:
        raise _unauthorized("invalid X-Incident-Timestamp") from None

    moment = now or datetime.now(UTC)
    if abs(int(moment.timestamp()) - stamp) > settings.deploy_signature_tolerance_seconds:
        # Replay protection. A captured request must not be usable tomorrow.
        raise _unauthorized("deploy signature is out of date; check the sender's clock")

    expected = "sha256=" + sign_payload(secret, stamp, body)
    if not hmac.compare_digest(signature, expected):
        raise _unauthorized("invalid deploy signature")


async def authorize_deploy(request: Request, session: SessionDep) -> None:
    """Accept a signed request, or an API key with the `ingest` scope."""
    settings = get_settings()
    body = await request.body()

    hub_signature = request.headers.get("X-Hub-Signature-256")
    timestamp = request.headers.get("X-Incident-Timestamp")
    signature = request.headers.get("X-Incident-Signature")

    if settings.deploy_webhook_secret and (hub_signature or signature):
        verify_signature(
            settings,
            body,
            timestamp=timestamp,
            signature=signature,
            hub_signature=hub_signature,
        )
        return

    api_key: ApiKey = await get_current_api_key(session, request.headers.get("X-API-Key"))
    if "ingest" not in api_key.scopes:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="deploy ingestion requires the 'ingest' scope",
        )


@router.post(
    "/deploys",
    response_model=DeployIngestResult,
    status_code=status.HTTP_201_CREATED,
    summary="Record a deployment event",
)
async def ingest_deploy(
    payload: DeployIn,
    session: SessionDep,
    response: Response,
    _: Annotated[None, Depends(authorize_deploy)],
) -> DeployIngestResult:
    outcome = await record_deploy(session, payload)
    await session.commit()

    # 201 for a new deploy, 200 when this run_id already existed: the workflow may
    # post "started" and then "succeeded" for the same deploy, and neither is an
    # error.
    response.status_code = status.HTTP_201_CREATED if outcome.created else status.HTTP_200_OK

    return DeployIngestResult(
        deploy=DeployOut.model_validate(outcome.deploy),
        created=outcome.created,
        incident_id=outcome.incident.id if outcome.incident is not None else None,
        incident_opened=outcome.incident_opened,
    )


@router.get("/deploys", response_model=list[DeployOut], summary="List deploys")
async def list_deploys(
    session: SessionDep,
    _: Annotated[ApiKey, Depends(require_scope("read"))],
    service: str | None = None,
    environment: str | None = None,
    incident_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[DeployOut]:
    statement = select(Deploy).order_by(Deploy.created_at.desc()).limit(limit)
    if service is not None:
        statement = statement.where(Deploy.service == service)
    if environment is not None:
        statement = statement.where(Deploy.environment == environment)
    if incident_id is not None:
        statement = statement.where(Deploy.incident_id == incident_id)

    rows = (await session.scalars(statement)).all()
    return [DeployOut.model_validate(row) for row in rows]


@router.get("/deploys/{deploy_id}", response_model=DeployOut, summary="Get one deploy")
async def get_deploy(
    deploy_id: uuid.UUID,
    session: SessionDep,
    _: Annotated[ApiKey, Depends(require_scope("read"))],
) -> DeployOut:
    deploy = await session.get(Deploy, deploy_id)
    if deploy is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="deploy not found")
    return DeployOut.model_validate(deploy)
