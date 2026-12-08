"""FastAPI application factory.

Deliberately thin: this module wires middleware and routers, nothing else. A
`create_app()` factory (with a module-level `app` for uvicorn) keeps the app
constructible inside tests with different settings.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.middleware.gzip import GZipMiddleware

from incident_engine import __version__
from incident_engine.api.v1.router import api_router
from incident_engine.config import Settings, get_settings
from incident_engine.db import dispose_engine, get_session_factory
from incident_engine.frontend import find_frontend_dir, mount_frontend
from incident_engine.logging_setup import configure_logging
from incident_engine.realtime import shutdown_backplane
from incident_engine.services.rate_limit import rate_limit_middleware, shutdown_rate_limiter

OPENAPI_TAGS = [
    {"name": "ingest", "description": "Probe result ingestion (vantage points post here)."},
    {"name": "monitors", "description": "Monitor configuration and time-series reads."},
    {"name": "public", "description": "Unauthenticated status page endpoints."},
    {"name": "ops", "description": "Health and diagnostics."},
]

# Paths whose response must never be compressed.
_STREAMING_PATHS = frozenset({"/api/v1/public/stream"})


class SelectiveGZipMiddleware(GZipMiddleware):
    """gzip everything except the SSE stream.

    Compression buffers frames into a codec's window, which destroys the whole
    point of Server-Sent Events: incremental delivery, including the keepalive
    comments that stop proxies reaping an idle connection. Starlette would happily
    compress the stream, so the exclusion is explicit rather than hopeful.
    """

    async def __call__(self, scope, receive, send) -> None:  # type: ignore[no-untyped-def]
        if scope.get("type") == "http" and scope.get("path") in _STREAMING_PATHS:
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    log = structlog.get_logger("incident_engine")
    settings.validate_for_runtime()

    # Fail fast on a misconfigured database rather than at first request.
    try:
        async with get_session_factory()() as session:
            await session.execute(text("SELECT 1"))
    except Exception as exc:
        log.error("startup.database_unreachable", error=str(exc))
        raise

    log.info(
        "startup.complete",
        version=__version__,
        environment=settings.environment,
    )

    worker = await _start_embedded_worker(settings, log)

    try:
        yield
    finally:
        if worker is not None:
            await worker.stop()
            log.info("worker.embedded_stopped")
        await shutdown_rate_limiter()
        await shutdown_backplane()
        await dispose_engine()
        log.info("shutdown.complete")


class EmbeddedWorker:
    """The worker loop running inside the API process, with a graceful stop.

    Stopping asks the loop to finish rather than cancelling it outright: a probe
    that is already in flight holds a lease, and abandoning it means waiting for
    the lease to expire before that monitor is probed again. Cancellation is the
    backstop, not the mechanism.
    """

    def __init__(self, worker: Any, task: asyncio.Task[None]) -> None:
        self.worker = worker
        self.task = task

    async def stop(self, budget: float = 10.0) -> None:
        """`budget`, not `timeout`: this method manages its own cancellation, and a
        caller passing `timeout=` into that is a footgun (see ASYNC109)."""
        self.worker.request_stop()
        try:
            async with asyncio.timeout(budget):
                await self.task
        except (TimeoutError, asyncio.CancelledError):
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task


async def _start_embedded_worker(settings: Settings, log: Any) -> EmbeddedWorker | None:
    """Run the probe/dispatch loop inside the API process, when asked.

    The free tier offers one always-on web service and no background workers, so
    "one process does both jobs" is the only topology that is actually free. The
    task is supervised: if the loop dies unexpectedly it is logged rather than
    taking the API down with it, because an API that can still serve the status
    page is more useful than one that cannot.
    """
    if not settings.embedded_worker:
        return None

    from incident_engine.worker.runner import Worker

    worker = Worker(settings)

    async def supervise() -> None:
        try:
            await worker.run()
        except asyncio.CancelledError:  # pragma: no cover - shutdown path
            raise
        except Exception:
            log.exception("worker.embedded_failed")

    task = asyncio.create_task(supervise(), name="embedded-worker")
    log.info("worker.embedded_started", owner=worker.owner)
    return EmbeddedWorker(worker, task)


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or get_settings()

    app = FastAPI(
        title="Incident Engine",
        version=__version__,
        summary="Real-time collaborative incident & deployment status engine",
        description=(
            "Ingest probe results, evaluate monitor health, and stream status "
            "changes to subscribers. See `/docs` for the interactive reference."
        ),
        lifespan=lifespan,
        openapi_tags=OPENAPI_TAGS,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["X-API-Key", "Idempotency-Key", "Content-Type"],
        expose_headers=["X-Request-ID"],
    )

    # The bundle is ~270 kB of JavaScript; uncompressed that dominates first paint
    # on a mobile connection. 1 kB floor so tiny JSON responses are not re-encoded
    # for no gain.
    app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024)

    # Inside request_context (so a 429 still carries X-Request-ID) and outside the
    # routes. Registered here rather than with a decorator to keep the ordering
    # explicit: middleware added later wraps the ones added earlier.
    app.middleware("http")(rate_limit_middleware)

    @app.middleware("http")
    async def request_context(request: Request, call_next):  # type: ignore[no-untyped-def]
        """Attach a correlation id to every log line and response."""
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            request_id=request_id,
            method=request.method,
            path=request.url.path,
        )

        # Cheap body-size guard: reject oversized uploads before parsing them.
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > resolved.max_request_bytes:
            return JSONResponse(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                content={"detail": "request body too large"},
                headers={"X-Request-ID": request_id},
            )

        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    app.include_router(api_router)

    @app.get("/healthz", tags=["ops"], summary="Liveness + database readiness")
    async def healthz() -> JSONResponse:
        try:
            async with get_session_factory()() as session:
                await session.execute(text("SELECT 1"))
        except Exception as exc:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "degraded", "database": "unreachable", "error": str(exc)},
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ok", "database": "ok", "version": __version__},
        )

    # LAST, deliberately. The SPA fallback is a catch-all route, and Starlette
    # matches in registration order — mounting it before `/healthz` made the health
    # check answer 404, which the smoke test caught. Skipped when `web/dist` is
    # absent so the API runs on its own.
    frontend = find_frontend_dir(resolved.frontend_dir)
    if frontend is not None:
        mount_frontend(app, frontend)

    return app


app = create_app()
