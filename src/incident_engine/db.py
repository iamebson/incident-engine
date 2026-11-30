"""Async engine/session wiring.

The engine is a lazily-created module-level singleton rather than a module-level
`create_async_engine(...)` call, for one reason: the test suite points the app at
a throwaway PostgreSQL instance, and a singleton created at import time would
already be bound to the wrong URL by the time the fixture runs.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from incident_engine.config import get_settings


class Base(DeclarativeBase):
    """Declarative base. Metadata is the single source of truth for migrations."""


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def create_engine(url: str, *, poolclass: type[Any] | None = None, **overrides: Any) -> AsyncEngine:
    settings = get_settings()
    options: dict[str, Any] = {
        "pool_pre_ping": True,  # survive a database restart / Neon scale-to-zero
        "pool_recycle": settings.db_pool_recycle_seconds,
        "echo": settings.db_echo,
    }
    # NullPool (used by the test suite) rejects sizing arguments outright, and
    # it has no pool to size anyway.
    if poolclass is None:
        options["pool_size"] = settings.db_pool_size
        options["max_overflow"] = settings.db_max_overflow
    else:
        options["poolclass"] = poolclass
    options.update(overrides)
    return create_async_engine(url, **options)


def configure(
    url: str | None = None, *, poolclass: type[Any] | None = None, **engine_options: Any
) -> AsyncEngine:
    """(Re)bind the module-level engine. Safe to call repeatedly; used by tests."""
    global _engine, _session_factory

    target = url or get_settings().database_url
    _engine = create_engine(target, **engine_options)
    _session_factory = async_sessionmaker(
        _engine,
        expire_on_commit=False,  # objects stay usable after commit (FastAPI responses)
        autoflush=False,
    )
    return _engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        configure()
    assert _engine is not None  # narrowed for type checkers
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        configure()
    assert _session_factory is not None
    return _session_factory


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, rolled back on exception."""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
