"""A populated demo environment: embedded Postgres, seeded data, API + SPA.

Why this exists: an empty status page demonstrates nothing. Screenshots, a
Lighthouse run, and "try it in thirty seconds" all need realistic data — 90 days
of uptime, a live incident with a timeline, a resolved one, and a private monitor
that must *not* appear on the public page.

It uses `embedded-postgres` (the `pg` extra), so it needs no Docker and no
credentials, and it leaves nothing behind when it exits.

    python scripts/demo_server.py
    python scripts/demo_server.py --port 9000 --keep

Prints the demo API key at the end, so the war room and admin console are usable
immediately: open http://127.0.0.1:8000/, then Admin -> paste the key.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import pathlib
import random
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]

API_KEY_NAME = "demo"


def _log(message: str) -> None:
    print(message, flush=True)


def _seed_checks(
    monitor_id: Any,
    *,
    now: datetime,
    days: int,
    outage: tuple[int, int, int] | None = None,
    bad_days: tuple[tuple[int, float], ...] = (),
    gap_days: tuple[int, int] | None = None,
) -> list[dict[str, Any]]:
    """Hourly-ish samples for `days`, with a deterministic failure pattern.

    Deterministic on purpose: the same demo renders the same picture every time,
    which matters when a screenshot is part of the deliverable.
    """
    rng = random.Random(20261130)
    vantages = ("render-iad", "gha-runner", "cf-worker")
    rows: list[dict[str, Any]] = []

    outages: list[tuple[datetime, datetime]] = []
    if outage is not None:
        days_ago, minutes_in, minutes_long = outage
        start = (now - timedelta(days=days_ago)).replace(minute=0, second=0, microsecond=0)
        start += timedelta(minutes=minutes_in)
        outages.append((start, start + timedelta(minutes=minutes_long)))

    bad_windows = [
        (
            (now - timedelta(days=days_ago)).replace(hour=0, minute=0, second=0, microsecond=0),
            (now - timedelta(days=days_ago)).replace(hour=23, minute=59, second=59, microsecond=0),
            fail_ratio,
        )
        for days_ago, fail_ratio in bad_days
    ]

    for day_offset in range(days):
        day_start = (now - timedelta(days=day_offset)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        if gap_days is not None and gap_days[0] <= day_offset <= gap_days[1]:
            continue  # a monitoring gap: rendered as "no data", not as an outage

        for hour in range(0, 24, 3):
            checked_at = day_start + timedelta(hours=hour, minutes=rng.randint(0, 9))
            if checked_at > now:
                continue

            ok = True
            status_code = 200
            for start, end in outages:
                if start <= checked_at <= end:
                    ok, status_code = False, 503
            for start, end, fail_ratio in bad_windows:
                if start <= checked_at <= end and rng.random() < fail_ratio:
                    ok, status_code = False, 500

            rows.append(
                {
                    "monitor_id": monitor_id,
                    "vantage": vantages[hour // 3 % len(vantages)],
                    "checked_at": checked_at,
                    "ok": ok,
                    "status_code": status_code,
                    "latency_ms": rng.randint(18, 90) if ok else rng.randint(400, 2500),
                    "error_class": None if ok else "HTTPError",
                }
            )
    return rows


async def seed(database_url: str) -> str:
    """Create the demo dataset. Returns the plaintext API key."""
    from sqlalchemy import delete, insert
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from incident_engine.config import get_settings
    from incident_engine.models import (
        AlertChannel,
        AlertDelivery,
        ApiKey,
        CheckResult,
        Deploy,
        EscalationPolicy,
        EscalationStep,
        Incident,
        IncidentUpdate,
        Monitor,
        MonitorState,
    )
    from incident_engine.partitions import ensure_partitions
    from incident_engine.security import generate_api_key

    engine = create_async_engine(database_url, poolclass=NullPool)
    now = datetime.now(UTC)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            # Wipe, so re-running against `--keep` data is idempotent.
            for model in (
                AlertDelivery,
                EscalationStep,
                EscalationPolicy,
                AlertChannel,
                IncidentUpdate,
                Incident,
                MonitorState,
                CheckResult,
                Monitor,
            ):
                await session.execute(delete(model))

            # Partition maintenance works on a connection, not a session.
            await ensure_partitions(await session.connection(), months_back=4, months_ahead=1)

            monitors = {
                "api": Monitor(
                    name="Public API",
                    url="https://api.example.com/healthz",
                    interval_seconds=60,
                    is_public=True,
                ),
                "dashboard": Monitor(
                    name="Dashboard",
                    url="https://app.example.com/",
                    interval_seconds=60,
                    is_public=True,
                ),
                "webhooks": Monitor(
                    name="Webhook delivery",
                    url="https://hooks.example.com/ping",
                    interval_seconds=120,
                    is_public=True,
                ),
                "pipeline": Monitor(
                    name="Data pipeline",
                    url="https://pipeline.example.com/status",
                    interval_seconds=30,
                    consecutive_failures_to_open=2,
                    is_public=True,
                ),
                "internal": Monitor(
                    name="Internal metrics",
                    url="https://metrics.internal.example.com/healthz",
                    interval_seconds=30,
                    is_public=False,
                ),
            }
            session.add_all(monitors.values())
            await session.flush()

            statuses = {
                "api": ("up", 0, 3),
                "dashboard": ("up", 0, 1),
                "webhooks": ("up", 0, 2),
                "pipeline": ("down", 6, 0),
                "internal": ("down", 12, 0),
            }
            session.add_all(
                [
                    MonitorState(
                        monitor_id=monitors[key].id,
                        current_status=statuses[key][0],
                        consecutive_failures=statuses[key][1],
                        consecutive_successes=statuses[key][2],
                        last_check_at=now - timedelta(minutes=2),
                        next_run_at=now + timedelta(minutes=1),
                    )
                    for key in monitors
                ]
            )

            check_rows: list[dict[str, Any]] = []
            check_rows += _seed_checks(monitors["api"].id, now=now, days=90, outage=(20, 720, 40))
            check_rows += _seed_checks(
                monitors["dashboard"].id, now=now, days=90, bad_days=((5, 0.35), (40, 0.6))
            )
            check_rows += _seed_checks(
                monitors["webhooks"].id, now=now, days=90, gap_days=(12, 14), bad_days=((33, 0.25),)
            )
            check_rows += _seed_checks(
                monitors["pipeline"].id, now=now, days=90, bad_days=((0, 0.9),)
            )
            check_rows += _seed_checks(
                monitors["internal"].id, now=now, days=90, bad_days=((0, 0.8),)
            )

            for start in range(0, len(check_rows), 500):
                await session.execute(insert(CheckResult), check_rows[start : start + 500])

            active = Incident(
                monitor_id=monitors["pipeline"].id,
                title="Data pipeline is falling behind",
                severity="major",
                status="identified",
                impact="Events are delayed by roughly 15 minutes. Data is not lost, only late.",
                is_public=True,
                opened_at=now - timedelta(hours=3, minutes=12),
                acknowledged_at=now - timedelta(hours=3),
                created_by="monitor:pipeline",
            )
            resolved_recent = Incident(
                monitor_id=monitors["dashboard"].id,
                title="Dashboard returning 500s",
                severity="minor",
                status="resolved",
                impact="Some dashboard views failed to load.",
                is_public=True,
                opened_at=now - timedelta(days=5, hours=2),
                resolved_at=now - timedelta(days=5, minutes=35),
                created_by="monitor:dashboard",
            )
            resolved_old = Incident(
                monitor_id=monitors["webhooks"].id,
                title="Webhook delivery delays",
                severity="major",
                status="resolved",
                impact="Webhooks were delivered up to 8 minutes late.",
                is_public=True,
                opened_at=now - timedelta(days=40, hours=1),
                resolved_at=now - timedelta(days=40, minutes=50),
                created_by="monitor:webhooks",
            )
            internal_only = Incident(
                title="Disk pressure on the primary",
                severity="critical",
                status="investigating",
                impact="Internal only: the primary is above 85% disk usage.",
                is_public=False,
                opened_at=now - timedelta(hours=1),
                created_by="api:operator",
            )
            session.add_all([active, resolved_recent, resolved_old, internal_only])
            await session.flush()

            session.add_all(
                [
                    IncidentUpdate(
                        incident_id=active.id,
                        status="investigating",
                        body="We are seeing delayed event processing on the pipeline.",
                        author="api:operator",
                        created_at=now - timedelta(hours=3, minutes=12),
                    ),
                    IncidentUpdate(
                        incident_id=active.id,
                        status="identified",
                        body=(
                            "A backlog of unacked messages is the cause. We are draining it and "
                            "expect delays to clear within the hour."
                        ),
                        author="api:operator",
                        created_at=now - timedelta(hours=2, minutes=5),
                    ),
                    IncidentUpdate(
                        incident_id=active.id,
                        status="identified",
                        body="Internal only: the consumer pool is scaled to 3 of 6.",
                        author="api:operator",
                        is_public=False,
                        created_at=now - timedelta(hours=1, minutes=40),
                    ),
                    IncidentUpdate(
                        incident_id=resolved_recent.id,
                        status="investigating",
                        body="Dashboard requests are failing for some users.",
                        author="system",
                        created_at=now - timedelta(days=5, hours=2),
                    ),
                    IncidentUpdate(
                        incident_id=resolved_recent.id,
                        status="resolved",
                        body="A bad deploy was rolled back. Dashboards are loading normally.",
                        author="api:operator",
                        created_at=now - timedelta(days=5, minutes=35),
                    ),
                    IncidentUpdate(
                        incident_id=resolved_old.id,
                        status="resolved",
                        body="A saturated queue cleared after we increased worker concurrency.",
                        author="api:operator",
                        created_at=now - timedelta(days=40, minutes=50),
                    ),
                ]
            )

            # Deploys correlated with the open incident: the one that caused it,
            # and a later successful one — the first thing an engineer checks.
            session.add_all(
                [
                    Deploy(
                        repo="acme/pipeline",
                        service="data-pipeline",
                        environment="production",
                        sha="9f3c2b1a4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f90",
                        ref="main",
                        status="failed",
                        actor="octocat",
                        workflow="deploy.yml",
                        run_id="8842",
                        run_url="https://github.com/acme/pipeline/actions/runs/8842",
                        incident_id=active.id,
                        started_at=now - timedelta(hours=3, minutes=20),
                        finished_at=now - timedelta(hours=3, minutes=12),
                        duration_seconds=480,
                    ),
                    Deploy(
                        repo="acme/pipeline",
                        service="data-pipeline",
                        environment="production",
                        sha="1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9012",
                        ref="main",
                        status="succeeded",
                        actor="octocat",
                        workflow="deploy.yml",
                        run_id="8843",
                        run_url="https://github.com/acme/pipeline/actions/runs/8843",
                        incident_id=active.id,
                        started_at=now - timedelta(minutes=42),
                        finished_at=now - timedelta(minutes=38),
                        duration_seconds=240,
                    ),
                ]
            )

            channel = AlertChannel(
                name="#oncall",
                kind="slack",
                config={"webhook_url": "https://hooks.slack.example.com/services/DEMO"},
            )
            session.add(channel)
            await session.flush()

            policy = EscalationPolicy(name="default", monitor_id=None)
            session.add(policy)
            await session.flush()
            for index, delay in enumerate((0, 300, 900)):
                session.add(
                    EscalationStep(
                        policy_id=policy.id,
                        step_index=index,
                        delay_seconds=delay,
                        channel_id=channel.id,
                    )
                )

            session.add_all(
                [
                    AlertDelivery(
                        incident_id=active.id,
                        channel_id=channel.id,
                        step_index=0,
                        dedup_key=f"{active.id}:0:{channel.id}",
                        status="sent",
                        attempts=1,
                        due_at=now - timedelta(hours=3, minutes=12),
                        sent_at=now - timedelta(hours=3, minutes=11),
                    ),
                    AlertDelivery(
                        incident_id=active.id,
                        channel_id=channel.id,
                        step_index=1,
                        dedup_key=f"{active.id}:1:{channel.id}",
                        status="pending",
                        attempts=0,
                        due_at=now + timedelta(minutes=2),
                    ),
                    AlertDelivery(
                        incident_id=resolved_recent.id,
                        channel_id=channel.id,
                        step_index=0,
                        dedup_key=f"{resolved_recent.id}:0:{channel.id}",
                        status="dead",
                        attempts=4,
                        due_at=now - timedelta(days=5, hours=2),
                        last_error="channel returned 404",
                    ),
                ]
            )

            settings = get_settings()
            plaintext, prefix, digest = generate_api_key(settings.api_key_pepper)
            session.add(
                ApiKey(
                    name=API_KEY_NAME,
                    prefix=prefix,
                    key_hash=digest,
                    scopes=["ingest", "read", "admin"],
                )
            )

            await session.commit()
            return plaintext
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a populated demo instance")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--keep", action="store_true", help="Keep the database directory for a faster restart"
    )
    args = parser.parse_args()

    try:
        import embedded_postgres as ep
    except ImportError:
        _log("embedded-postgres is missing. Install the pg extra: pip install -e '.[pg]'")
        return 1

    data_dir = (
        ROOT / ".pgdata-demo"
        if args.keep
        else pathlib.Path(tempfile.mkdtemp(prefix="ie-demo-")) / "pgdata"
    )
    cleanup_mode = "stop" if args.keep else "delete"

    _log(f"starting embedded PostgreSQL in {data_dir}")
    server = ep.get_server(data_dir, cleanup_mode=cleanup_mode)
    server.ensure_postgres_running()
    admin_dsn = server.get_uri()

    import asyncpg

    db_name = "incident_engine_demo"

    async def create_db() -> None:
        connection = await asyncpg.connect(admin_dsn)
        try:
            await connection.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
            await connection.execute(f'CREATE DATABASE "{db_name}"')
        finally:
            await connection.close()

    asyncio.run(create_db())

    raw = f"{admin_dsn.rsplit('/', 1)[0]}/{db_name}"
    database_url = "postgresql+asyncpg://" + raw.split("://", 1)[1]
    env = {
        **os.environ,
        "DATABASE_URL": database_url,
        "ENVIRONMENT": "local",
        "API_KEY_PEPPER": "demo-pepper-not-a-secret",
        "REALTIME_BACKPLANE": "memory",
    }
    os.environ.update(
        {key: value for key, value in env.items() if key in {"DATABASE_URL", "API_KEY_PEPPER"}}
    )

    _log("applying migrations")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        _log(result.stdout)
        _log(result.stderr)
        return 1

    _log("seeding demo data (90 days of history)")
    api_key = asyncio.run(seed(database_url))

    from incident_engine.frontend import find_frontend_dir

    bundle = find_frontend_dir(None)
    if bundle is None:
        _log("WARNING: web/dist is missing. Run: cd web; npm run build")

    _log("")
    _log(f"  status page : http://127.0.0.1:{args.port}/")
    _log(f"  war room    : http://127.0.0.1:{args.port}/#/war-room")
    _log(f"  admin       : http://127.0.0.1:{args.port}/#/admin")
    _log(f"  API docs    : http://127.0.0.1:{args.port}/docs")
    _log(f"  API key     : {api_key}")
    _log("")
    _log("Ctrl+C to stop.")

    import uvicorn

    try:
        uvicorn.run(
            "incident_engine.main:app",
            host="127.0.0.1",
            port=args.port,
            log_level="warning",
        )
    except KeyboardInterrupt:
        pass
    finally:
        if not args.keep:
            server.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
