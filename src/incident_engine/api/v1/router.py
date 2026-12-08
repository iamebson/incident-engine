"""v1 router assembly."""

from __future__ import annotations

from fastapi import APIRouter

from incident_engine.api.v1 import (
    alerts,
    checks,
    deploys,
    incidents,
    monitors,
    ops,
    public,
    stream,
)

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(checks.router)
api_router.include_router(monitors.router)
api_router.include_router(incidents.router)
api_router.include_router(deploys.router)
api_router.include_router(alerts.router)
api_router.include_router(ops.router)
api_router.include_router(public.router)
api_router.include_router(stream.router)

__all__ = ["api_router"]
