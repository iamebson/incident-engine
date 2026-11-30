"""Operator CLI.

    python -m incident_engine.cli create-key --name local-dev
    python -m incident_engine.cli ensure-partitions

Uses its own short-lived engine rather than the app's module-level singleton, so
it works without starting the web server.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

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

    sub.add_parser("whoami", help="Print the resolved configuration")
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
    print(f"server      : {version}")
    return 0


async def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "create-key":
        return await _create_key(args.name, args.scopes)
    if args.command == "ensure-partitions":
        return await _ensure_partitions(args.months_back, args.months_ahead)
    if args.command == "whoami":
        return await _whoami()
    raise AssertionError(f"unhandled command: {args.command}")


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return asyncio.run(_dispatch(args))


if __name__ == "__main__":
    raise SystemExit(main())
