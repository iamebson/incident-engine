"""Shared test fixtures.

The integration tier needs a real PostgreSQL — partitioning, `ON CONFLICT`
inference on a partitioned table, and `percentile_cont` are all things SQLite
would happily pretend to support while testing nothing that ships.

Resolution order for the database:

1. `TEST_DATABASE_URL` if set (this is what CI uses, pointing at a Postgres
   service container).
2. `embedded_postgres`, which ships real PostgreSQL binaries as a wheel. This is
   the zero-Docker path and the one a contributor on Windows will hit.
3. Skip the integration tests with a loud reason rather than silently passing.

Unit tests (`tests/test_partitions.py`, `test_detection.py`, `test_security.py`,
`test_config.py`) never touch a database and always run.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
TEST_DB_NAME = "incident_engine_test"

# Tables truncated between tests. CASCADE covers partitions of check_results.
_TRUNCATE_SQL = (
    "TRUNCATE TABLE worker_heartbeats, deploys, alert_deliveries, escalation_steps, "
    "escalation_policies, "
    "alert_channels, "
    "stream_events, processed_events, outbox, incident_updates, incidents, "
    "monitor_vantage_state, dead_letters, check_results, ingest_requests, monitor_state, "
    "monitors, api_keys RESTART IDENTITY CASCADE"
)


def _as_sqlalchemy_url(dsn: str) -> str:
    """Turn a libpq-style DSN into a SQLAlchemy asyncpg URL."""
    if dsn.startswith("postgresql+asyncpg://"):
        return dsn
    _scheme, _, rest = dsn.partition("://")
    if not rest:
        raise ValueError(f"unrecognised DSN: {dsn!r}")
    return f"postgresql+asyncpg://{rest}"


def _with_database(dsn: str, name: str) -> str:
    base, _, _old = dsn.rpartition("/")
    return f"{base}/{name}"


async def _create_database_if_missing(admin_dsn: str, name: str) -> None:
    import asyncpg

    connection = await asyncpg.connect(admin_dsn)
    try:
        exists = await connection.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if not exists:
            # Identifiers cannot be parameterised; `name` is a module constant.
            await connection.execute(f'CREATE DATABASE "{name}"')
    finally:
        await connection.close()


@pytest.fixture(scope="session")
def test_database_url() -> Iterator[str]:
    """A migrated, empty database, once per session."""
    explicit = os.environ.get("TEST_DATABASE_URL")
    server: Any = None
    cleanup_dir: str | None = None
    raw_dsn: str

    if explicit:
        url = _as_sqlalchemy_url(explicit)
        raw_dsn = explicit
    else:
        try:
            import embedded_postgres as ep
        except ImportError:
            message = (
                "no PostgreSQL available: set TEST_DATABASE_URL, or install the "
                'no-Docker fallback with `pip install -e ".[dev,pg]"`'
            )
            # Never let CI pass while silently skipping the tier that actually
            # tests the database. A vacuous green build is worse than a red one.
            if os.environ.get("CI"):
                pytest.fail(f"CI build has no database — {message}")
            pytest.skip(message)
        cleanup_dir = tempfile.mkdtemp(prefix="incident-engine-pg-")
        server = ep.get_server(Path(cleanup_dir) / "pgdata", cleanup_mode="delete")
        server.ensure_postgres_running()
        raw_dsn = server.get_uri()
        asyncio.run(_create_database_if_missing(raw_dsn, TEST_DB_NAME))
        url = _as_sqlalchemy_url(_with_database(raw_dsn, TEST_DB_NAME))

    # Migrations read their URL from settings, so the environment is the seam.
    os.environ["DATABASE_URL"] = url
    from incident_engine.config import get_settings

    get_settings.cache_clear()

    from alembic import command
    from alembic.config import Config

    alembic_cfg = Config(str(ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(alembic_cfg, "head")

    # Create the rolling partition window so ingest tests land in real
    # partitions rather than in DEFAULT.
    async def _prepare() -> None:
        from sqlalchemy.ext.asyncio import create_async_engine
        from sqlalchemy.pool import NullPool

        from incident_engine.partitions import ensure_partitions

        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as connection:
                await ensure_partitions(connection, months_back=2, months_ahead=3)
        finally:
            await engine.dispose()

    asyncio.run(_prepare())

    try:
        yield url
    finally:
        if server is not None:
            try:
                server.cleanup()
            finally:
                pass


@pytest.fixture
async def db_engine(test_database_url: str) -> AsyncIterator[None]:
    """Fresh engine per test (NullPool), with tables emptied first.

    Function-scoped on purpose: asyncpg connections are bound to the event loop
    that created them, and a session-scoped engine reused across pytest-asyncio's
    per-test loops is a reliable source of "attached to a different loop" errors.
    """
    from sqlalchemy import text
    from sqlalchemy.pool import NullPool

    from incident_engine.db import configure

    configure(test_database_url, poolclass=NullPool)

    from incident_engine.db import get_engine

    engine = get_engine()
    async with engine.begin() as connection:
        await connection.execute(text(_TRUNCATE_SQL))
    yield
    await engine.dispose()


@pytest.fixture
async def client(db_engine: None) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client bound straight to the ASGI app (no network, no server)."""
    from incident_engine.main import create_app

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client


@pytest.fixture
async def make_api_key(
    db_engine: None,
) -> AsyncIterator[Callable[..., Any]]:
    """Factory for API keys with arbitrary scopes/state.

    Defined as a factory (not a single fixture) so scope and revocation tests can
    provision exactly the credential they need.
    """
    from incident_engine.config import get_settings
    from incident_engine.db import get_session_factory
    from incident_engine.models import ApiKey
    from incident_engine.security import generate_api_key

    async def _make(
        *,
        scopes: list[str] | None = None,
        is_active: bool = True,
        revoked: bool = False,
        name: str = "test-key",
    ) -> str:
        settings = get_settings()
        plaintext, prefix, digest = generate_api_key(settings.api_key_pepper)

        api_key = ApiKey(
            name=name,
            prefix=prefix,
            key_hash=digest,
            scopes=scopes or ["ingest", "read", "admin"],
            is_active=is_active,
        )
        if revoked:
            api_key.revoked_at = datetime.now(UTC)

        async with get_session_factory()() as session:
            session.add(api_key)
            await session.commit()

        return plaintext

    yield _make


@pytest.fixture
async def api_key(make_api_key: Callable[..., Any]) -> str:
    return str(await make_api_key())


def auth(api_key: str) -> dict[str, str]:
    return {"X-API-Key": api_key}


async def create_monitor(
    client: httpx.AsyncClient, api_key: str, **overrides: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "API",
        "url": "https://example.com/health",
        "interval_seconds": 60,
        "consecutive_failures_to_open": 3,
        "consecutive_successes_to_close": 2,
    }
    payload.update(overrides)
    response = await client.post("/api/v1/monitors", json=payload, headers=auth(api_key))
    assert response.status_code == 201, response.text
    return dict(response.json())


def check_payload(
    monitor_id: str,
    *,
    ok: bool,
    checked_at: str | None = None,
    vantage: str = "test",
    latency_ms: int = 42,
    status_code: int | None = None,
) -> dict[str, Any]:
    if checked_at is None:
        checked_at = datetime.now(UTC).isoformat()
    return {
        "monitor_id": monitor_id,
        "vantage": vantage,
        "checked_at": checked_at,
        "ok": ok,
        "status_code": status_code if status_code is not None else (200 if ok else 503),
        "latency_ms": latency_ms,
        "error_class": None if ok else "HTTPError",
    }


def new_uuid() -> str:
    return str(uuid.uuid4())
