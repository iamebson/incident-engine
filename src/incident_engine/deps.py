"""FastAPI dependencies: database session and API-key authentication."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from incident_engine.config import get_settings
from incident_engine.db import get_session
from incident_engine.models import ApiKey
from incident_engine.security import hash_api_key

SessionDep = Annotated[AsyncSession, Depends(get_session)]

_UNAUTHORIZED_HEADERS = {"WWW-Authenticate": "ApiKey"}

# Refreshing last_used_at on literally every request would turn a read-heavy API
# into a write-heavy one. Throttle the touch to once a minute per key.
_LAST_USED_RESOLUTION = timedelta(minutes=1)


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers=_UNAUTHORIZED_HEADERS,
    )


async def get_current_api_key(
    session: SessionDep,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> ApiKey:
    """Resolve and validate the caller's API key.

    Authentication is a single indexed lookup on the keyed digest, so an invalid
    key costs one index probe — there is no scan over stored keys.
    """
    if not x_api_key:
        raise _unauthorized("missing X-API-Key header")

    digest = hash_api_key(x_api_key.strip(), get_settings().api_key_pepper)
    api_key = await session.scalar(select(ApiKey).where(ApiKey.key_hash == digest))
    if api_key is None or not api_key.is_usable:
        # Deliberately identical message for "no such key" and "revoked key":
        # don't help an attacker distinguish the two.
        raise _unauthorized("invalid or revoked API key")

    now = datetime.now(UTC)
    if api_key.last_used_at is None or now - api_key.last_used_at > _LAST_USED_RESOLUTION:
        await session.execute(
            update(ApiKey)
            .where(
                ApiKey.id == api_key.id,
                (ApiKey.last_used_at.is_(None))
                | (ApiKey.last_used_at < now - _LAST_USED_RESOLUTION),
            )
            .values(last_used_at=now)
        )
        # Commit here, deliberately. This touch is a side effect of the
        # dependency, not of the request: a read-only route (GET /monitors)
        # never commits, so leaving it uncommitted would silently discard it.
        # Committing now is safe because dependencies resolve before the route
        # body runs, so no other pending work can be swept up by accident.
        await session.commit()
        api_key.last_used_at = now

    return api_key


def require_scope(scope: str) -> object:
    """Build a dependency that also enforces one scope on the presented key."""

    async def _dependency(api_key: ApiKey = Depends(get_current_api_key)) -> ApiKey:
        if scope not in api_key.scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"API key is missing the required scope '{scope}'",
            )
        return api_key

    return _dependency


CurrentApiKey = Annotated[ApiKey, Depends(get_current_api_key)]
