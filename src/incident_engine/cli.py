"""Operator CLI.

    python -m incident_engine.cli create-key --name local-dev
    python -m incident_engine.cli ensure-partitions
    python -m incident_engine.cli probe-once --limit 5
    python -m incident_engine.cli dead-letters
    python -m incident_engine.cli dispatch-once

Uses its own short-lived engine for the administrative commands so they work
without starting the web server. `probe-once` is the exception: it drives the
real worker, so it configures the module-level engine the worker expects.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from incident_engine.config import get_settings
from incident_engine.models import ApiKey
from incident_engine.partitions import ensure_partitions
from incident_engine.security import generate_api_key

DEFAULT_SCOPES = ("ingest", "read", "admin")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="incident-engine", description="Incident Engine operator CLI"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    create_key = sub.add_parser("create-key", help="Mint an API key")
    create_key.add_argument("--name", required=True, help="Human label for the key")
    create_key.add_argument(
        "--scopes",
        default=",".join(DEFAULT_SCOPES),
        help=f"Comma-separated scopes (default: {','.join(DEFAULT_SCOPES)})",
    )

    partitions = sub.add_parser(
        "ensure-partitions", help="Create the rolling check_results partition window"
    )
    partitions.add_argument("--months-back", type=int, default=1)
    partitions.add_argument("--months-ahead", type=int, default=3)

    probe_once = sub.add_parser(
        "probe-once",
        help="Run one worker batch and exit (useful for demos and cron)",
    )
    probe_once.add_argument(
        "--limit", type=int, default=10, help="Maximum monitors to claim (default: 10)"
    )
    probe_once.add_argument("--owner", default=None, help="Lease owner label")

    dead_letters = sub.add_parser("dead-letters", help="List recent dead letters")
    dead_letters.add_argument("--limit", type=int, default=20)

    relay = sub.add_parser("relay-once", help="Publish pending outbox events once and exit")
    relay.add_argument("--limit", type=int, default=100)

    dispatch = sub.add_parser("dispatch-once", help="Send all due alert deliveries once and exit")
    dispatch.add_argument(
        "--limit", type=int, default=50, help="Maximum deliveries to claim (default: 50)"
    )

    sub.add_parser("whoami", help="Print the resolved configuration")

    health = sub.add_parser(
        "health",
        help="Exit non-zero unless a worker has heartbeated recently (container healthcheck)",
    )
    health.add_argument(
        "--max-age",
        type=int,
        default=None,
        help="Seconds before a heartbeat counts as stale (default: WORKER_STALE_AFTER_SECONDS)",
    )
    return parser


async def _create_key(name: str, scopes: str) -> int:
    settings = get_settings()
    plaintext, prefix, digest = generate_api_key(settings.api_key_pepper)

    parsed_scopes = [scope.strip() for scope in scopes.split(",") if scope.strip()]
    if not parsed_scopes:
        print("error: at least one scope is required", file=sys.stderr)
        return 2

    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            session.add(
                ApiKey(
                    name=name,
                    prefix=prefix,
                    key_hash=digest,
                    scopes=parsed_scopes,
                )
            )
            await session.commit()
    finally:
        await engine.dispose()

    # The plaintext is shown once, to stdout, so it can be captured by a script.
    # Everything human-facing goes to stderr, keeping stdout pipeable.
    print(plaintext)
    print(
        f"\nCreated API key '{name}' (prefix {prefix}, scopes {','.join(parsed_scopes)}).\n"
        "This value is shown ONCE and is not recoverable — store it now.",
        file=sys.stderr,
    )
    return 0


async def _ensure_partitions(months_back: int, months_ahead: int) -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            created = await ensure_partitions(
                conn, months_back=months_back, months_ahead=months_ahead
            )
    finally:
        await engine.dispose()

    if created:
        print(f"created partitions: {', '.join(created)}")
    else:
        print("partition window already complete")
    return 0


async def _probe_once(limit: int, owner: str | None) -> int:
    """Drive the real worker for exactly one batch, then stop."""
    from incident_engine.db import configure, dispose_engine
    from incident_engine.logging_setup import configure_logging
    from incident_engine.worker.runner import Worker

    settings = get_settings()
    configure_logging(settings.log_level)
    # Copy the settings rather than mutating them: the worker reads its batch
    # size from settings, and a shared mutable object is a trap.
    scoped = settings.model_copy(update={"claim_batch_size": max(1, limit)})

    configure(settings.database_url)
    worker = Worker(scoped, owner=owner or f"cli:{os.getpid()}")
    try:
        processed = await worker.run_once()
    finally:
        await worker.close()
        await dispose_engine()

    print(f"processed: {processed}")
    print(
        "stats: "
        f"claimed={worker.stats['claimed']} "
        f"completed={worker.stats['completed']} "
        f"failed={worker.stats['failed']} "
        f"dead_lettered={worker.stats['dead_lettered']}"
    )
    return 0


async def _dead_letters(limit: int) -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        """
                        SELECT d.id, d.monitor_id, m.name, d.attempts, d.error, d.created_at
                        FROM dead_letters d
                        LEFT JOIN monitors m ON m.id = d.monitor_id
                        ORDER BY d.created_at DESC
                        LIMIT :limit
                        """
                    ),
                    {"limit": limit},
                )
            ).all()
    finally:
        await engine.dispose()

    if not rows:
        print("no dead letters — nothing has exhausted its retries")
        return 0

    for row in rows:
        label = row.name or "(deleted monitor)"
        print(f"{row.created_at:%Y-%m-%d %H:%M:%S}  {label}  attempts={row.attempts}")
        print(f"    {row.error}")
    return 0


async def _relay_once(limit: int) -> int:
    from incident_engine.services.outbox import pending_count, relay_once

    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            published = await relay_once(session, limit=limit)
            await session.commit()
            remaining = await pending_count(session)
    finally:
        await engine.dispose()

    print(f"published: {published}")
    print(f"still pending: {remaining}")
    return 0


async def _dispatch_once(limit: int) -> int:
    from incident_engine.services.alerting import dispatch_once

    settings = get_settings()
    # A short timeout: an undeliverable channel should fail fast and be retried
    # later by the worker, not hold this process open.
    async with httpx.AsyncClient(timeout=settings.alert_timeout_seconds) as client:
        outcome = await dispatch_once(client, settings=settings)
    print(f"claimed  : {outcome.claimed}")
    print(f"sent     : {outcome.sent}")
    print(f"retrying : {outcome.retrying}")
    print(f"dead     : {outcome.dead}")
    print(f"skipped  : {outcome.skipped}")
    return 0


async def _whoami() -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            version = await conn.scalar(text("SELECT version()"))
    finally:
        await engine.dispose()
    redacted = settings.database_url.split("@")[-1] if "@" in settings.database_url else "?"
    print(f"environment : {settings.environment}")
    print(f"database    : ...@{redacted}")
    print(f"vantage     : {settings.worker_vantage}")
    print(f"server      : {version}")
    return 0


async def _health(max_age: int | None) -> int:
    """Report worker liveness, and exit non-zero when the pool looks dead.

    This exists so a container healthcheck can ask the question that actually
    matters. The worker image's built-in HEALTHCHECK curls :8000/healthz, which a
    worker does not serve — it reported unhealthy forever, and an orchestrator
    that acts on health would restart it in a loop. "Has the loop completed an
    iteration recently" is the honest signal, and it is a database row.
    """
    from incident_engine.services.heartbeat import worker_health

    settings = get_settings()
    threshold = max_age if max_age is not None else settings.worker_stale_after_seconds

    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            health = await worker_health(session, stale_after_seconds=threshold)
    finally:
        await engine.dispose()

    if health.newest_age_seconds is None:
        print(
            f"unhealthy: no worker has ever heartbeated (threshold {threshold}s)", file=sys.stderr
        )
        return 1

    age = health.newest_age_seconds
    if not health.healthy:
        print(
            f"unhealthy: newest heartbeat {age:.0f}s old (threshold {threshold}s, "
            f"{health.workers} worker(s))",
            file=sys.stderr,
        )
        return 1

    print(f"healthy: newest heartbeat {age:.0f}s old ({health.workers} worker(s))")
    return 0


async def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "create-key":
        return await _create_key(args.name, args.scopes)
    if args.command == "ensure-partitions":
        return await _ensure_partitions(args.months_back, args.months_ahead)
    if args.command == "probe-once":
        return await _probe_once(args.limit, args.owner)
    if args.command == "dead-letters":
        return await _dead_letters(args.limit)
    if args.command == "relay-once":
        return await _relay_once(args.limit)
    if args.command == "dispatch-once":
        return await _dispatch_once(args.limit)
    if args.command == "whoami":
        return await _whoami()
    if args.command == "health":
        return await _health(args.max_age)
    raise AssertionError(f"unhandled command: {args.command}")


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return asyncio.run(_dispatch(args))


if __name__ == "__main__":
    raise SystemExit(main())
