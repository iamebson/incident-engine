"""Backup/restore drill: prove a dump can actually be restored and used.

A backup nobody has restored is a hope, not a backup. This script does the three
things that make the difference, in order:

1. **Dump** the source database with `pg_dump` (custom format, so `pg_restore` can
   parallelise and be selective).
2. **Restore** it into a scratch database that did not exist a moment ago.
3. **Verify** the restored copy against the source: per-table row counts and a
   content checksum of the tables where a silent difference would matter.

Two ways to run it:

    # Fully local: starts its own PostgreSQL, seeds it, dumps, restores, verifies.
    python scripts/backup_restore_drill.py --embedded

    # Against real databases — this is the Neon-branch variant. Create a branch
    # from a point in time, then compare it with the source.
    python scripts/backup_restore_drill.py \\
        --source-url "$DATABASE_URL" --target-url "$NEON_BRANCH_URL"

Exit code 0 means the restore verified. Non-zero means you just found out your
backup was not usable, which is the entire point of running this.

Details that are deliberate:
* The checksum is `md5` over the ordered concatenation of every column of a table,
  computed inside PostgreSQL. It catches content drift that row counts miss.
* `--skip-checksums` exists for very large tables, and says so in the output
  rather than quietly degrading to counts.
* Nothing touches the source: the script only ever reads it.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import pathlib
import subprocess
import sys
import tempfile
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]

# Tables where a silent difference matters most: the live configuration, the
# incident history, and the append-only streams.
CHECKED_TABLES = (
    "monitors",
    "monitor_state",
    "incidents",
    "incident_updates",
    "deploys",
    "alert_channels",
    "escalation_policies",
    "escalation_steps",
    "api_keys",
    "check_results",
    "outbox",
    "stream_events",
)


def log(message: str = "") -> None:
    print(message, flush=True)


def find_pg_binaries() -> dict[str, str]:
    """Locate pg_dump/pg_restore/psql, preferring the bundled ones."""
    import shutil

    found: dict[str, str] = {}
    for name in ("pg_dump", "pg_restore", "psql"):
        on_path = shutil.which(name)
        if on_path:
            found[name] = on_path

    with contextlib.suppress(ImportError):
        import embedded_postgres as ep

        bundled = pathlib.Path(ep.__file__).parent / "pginstall" / "bin"
        for name in ("pg_dump", "pg_restore", "psql"):
            for candidate in (bundled / name, bundled / f"{name}.exe"):
                if candidate.is_file():
                    found[name] = str(candidate)
                    break

    missing = [name for name in ("pg_dump", "pg_restore", "psql") if name not in found]
    if missing:
        raise SystemExit(
            "missing PostgreSQL client tools: "
            + ", ".join(missing)
            + "\nInstall the pg extra (pip install -e '.[pg]') or put them on PATH."
        )
    return found


def to_libpq(database_url: str) -> str:
    """Strip the SQLAlchemy driver suffix; the CLI tools want a plain URL."""
    return database_url.replace("postgresql+asyncpg://", "postgresql://")


def run(command: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        log(f"  command failed: {' '.join(command[:3])}…")
        log((result.stderr or result.stdout).strip()[:2000])
    return result


async def scalar(dsn: str, statement: str, params: dict[str, Any] | None = None) -> Any:
    import asyncpg

    connection = await asyncpg.connect(dsn)
    try:
        return await connection.fetchval(statement, *(params or {}).values())
    finally:
        await connection.close()


async def create_database(admin_dsn: str, name: str, *, drop_first: bool) -> None:
    import asyncpg

    connection = await asyncpg.connect(admin_dsn)
    try:
        if drop_first:
            await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await connection.execute(f'CREATE DATABASE "{name}"')
    finally:
        await connection.close()


async def drop_database(admin_dsn: str, name: str) -> None:
    import asyncpg

    connection = await asyncpg.connect(admin_dsn)
    try:
        await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await connection.close()


async def table_counts(dsn: str, tables: tuple[str, ...]) -> dict[str, int | None]:
    import asyncpg

    connection = await asyncpg.connect(dsn)
    counts: dict[str, int | None] = {}
    try:
        for table in tables:
            exists = await connection.fetchval("SELECT to_regclass($1)::text", f"public.{table}")
            if exists is None:
                counts[table] = None
                continue
            counts[table] = int(await connection.fetchval(f'SELECT count(*) FROM "{table}"'))
    finally:
        await connection.close()
    return counts


async def table_checksums(dsn: str, tables: tuple[str, ...]) -> dict[str, str | None]:
    """Content fingerprint per table, computed by PostgreSQL.

    Ordering by the whole row makes the value independent of physical order while
    still sensitive to any changed value.
    """
    import asyncpg

    connection = await asyncpg.connect(dsn)
    checksums: dict[str, str | None] = {}
    try:
        for table in tables:
            exists = await connection.fetchval("SELECT to_regclass($1)::text", f"public.{table}")
            if exists is None:
                checksums[table] = None
                continue
            # `::text` on the row renders every column; ordering that text makes the
            # checksum stable regardless of insertion order.
            value = await connection.fetchval(
                f"SELECT md5(coalesce(string_agg(t::text, E'\\n' ORDER BY t::text), '')) "
                f'FROM "{table}" t'
            )
            checksums[table] = value
    finally:
        await connection.close()
    return checksums


def main() -> int:
    parser = argparse.ArgumentParser(description="Dump, restore, and verify a database")
    parser.add_argument("--source-url", help="Database to back up (read-only)")
    parser.add_argument("--target-url", help="Restore into this database (created/dropped)")
    parser.add_argument(
        "--embedded",
        action="store_true",
        help="Start a throwaway PostgreSQL with the demo dataset and drill against it",
    )
    parser.add_argument("--keep", action="store_true", help="Keep the scratch database")
    parser.add_argument(
        "--skip-checksums",
        action="store_true",
        help="Only compare row counts (faster on large tables, weaker evidence)",
    )
    args = parser.parse_args()

    if not args.embedded and not (args.source_url and args.target_url):
        parser.error("pass --embedded, or both --source-url and --target-url")

    binaries = find_pg_binaries()
    log(f"postgres tools: {binaries['pg_dump']}")

    server = None
    admin_dsn: str | None = None
    target_name = "incident_engine_restore_drill"
    failures: list[str] = []

    try:
        if args.embedded:
            import embedded_postgres as ep

            workdir = pathlib.Path(tempfile.mkdtemp(prefix="ie-drill-"))
            log(f"starting disposable PostgreSQL in {workdir}")
            server = ep.get_server(workdir / "pgdata", cleanup_mode="delete")
            server.ensure_postgres_running()
            admin_dsn = server.get_uri()

            source_name = "incident_engine_drill_source"
            asyncio.run(create_database(admin_dsn, source_name, drop_first=True))
            source_dsn = f"{admin_dsn.rsplit('/', 1)[0]}/{source_name}"

            env = {
                **os.environ,
                "DATABASE_URL": "postgresql+asyncpg://" + source_dsn.split("://", 1)[1],
                "ENVIRONMENT": "local",
                "API_KEY_PEPPER": "drill-pepper-not-a-secret",
            }
            log("applying migrations to the source")
            result = run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env)
            if result.returncode != 0:
                return 1

            log("seeding the source with the demo dataset")
            # In-process now, so the settings this will read must be in os.environ
            # too — not just in the subprocess environment.
            os.environ["DATABASE_URL"] = env["DATABASE_URL"]
            os.environ["API_KEY_PEPPER"] = env["API_KEY_PEPPER"]
            sys.path.insert(0, str(ROOT / "scripts"))
            from demo_server import seed

            asyncio.run(seed(env["DATABASE_URL"]))
            target_dsn = f"{admin_dsn.rsplit('/', 1)[0]}/{target_name}"
        else:
            source_dsn = to_libpq(args.source_url or "")
            target_dsn = to_libpq(args.target_url or "")
            admin_dsn = target_dsn.rsplit("/", 1)[0] + "/postgres"

        # ── 1. dump ─────────────────────────────────────────────────────────
        dump_path = pathlib.Path(tempfile.mkdtemp(prefix="ie-dump-")) / "backup.dump"
        log(f"\n[1/3] pg_dump → {dump_path}")
        started = time.perf_counter()
        dumped = run(
            [
                binaries["pg_dump"],
                "--format=custom",
                "--no-owner",
                "--no-privileges",
                f"--file={dump_path}",
                source_dsn,
            ],
            env={**os.environ},
        )
        if dumped.returncode != 0 or not dump_path.is_file():
            return 1
        size_mb = dump_path.stat().st_size / (1024 * 1024)
        log(f"  ok   {size_mb:.2f} MB in {time.perf_counter() - started:.1f}s")

        # ── 2. restore ──────────────────────────────────────────────────────
        log(f"\n[2/3] restore into a fresh database ({target_name})")
        if args.embedded:
            asyncio.run(create_database(admin_dsn, target_name, drop_first=True))
        else:
            log("  note: the target database must already exist and be empty")

        started = time.perf_counter()
        restored = run(
            [
                binaries["pg_restore"],
                "--no-owner",
                "--no-privileges",
                "--exit-on-error",
                f"--dbname={target_dsn}",
                str(dump_path),
            ],
            env={**os.environ},
        )
        if restored.returncode != 0:
            log("  FAIL restore failed")
            return 1
        log(f"  ok   restored in {time.perf_counter() - started:.1f}s")

        # ── 3. verify ───────────────────────────────────────────────────────
        log("\n[3/3] verify the restored copy against the source")
        source_counts = asyncio.run(table_counts(source_dsn, CHECKED_TABLES))
        target_counts = asyncio.run(table_counts(target_dsn, CHECKED_TABLES))

        for table in CHECKED_TABLES:
            expected = source_counts[table]
            actual = target_counts[table]
            if expected is None:
                log(f"  --   {table:22} not present in source")
                continue
            marker = "ok  " if expected == actual else "FAIL"
            if expected != actual:
                failures.append(f"{table}: {expected} rows in source, {actual} restored")
            log(f"  {marker} {table:22} {expected:>8} rows")

        total_source = sum(value or 0 for value in source_counts.values())
        if total_source == 0:
            log("\n  WARNING: the source is empty, so this drill proves very little.")
            failures.append("source database was empty")

        if args.skip_checksums:
            log("\n  checksums skipped (--skip-checksums): counts only, weaker evidence")
        else:
            log("\n  content checksums (md5 over every row, order-independent):")
            source_sums = asyncio.run(table_checksums(source_dsn, CHECKED_TABLES))
            target_sums = asyncio.run(table_checksums(target_dsn, CHECKED_TABLES))
            for table in CHECKED_TABLES:
                expected_sum = source_sums[table]
                if expected_sum is None:
                    continue
                actual_sum = target_sums[table]
                if expected_sum != actual_sum:
                    failures.append(f"{table}: content checksum differs")
                    log(f"  FAIL {table:22} {expected_sum} != {actual_sum}")
                else:
                    log(f"  ok   {table:22} {expected_sum}")

    finally:
        if args.embedded and admin_dsn and not args.keep:
            with contextlib.suppress(Exception):
                asyncio.run(drop_database(admin_dsn, target_name))
        if server is not None:
            with contextlib.suppress(Exception):
                server.cleanup()

    log()
    if failures:
        log(f"RESTORE DRILL FAILED ({len(failures)} problem(s))")
        for failure in failures:
            log(f"  - {failure}")
        return 1
    log("RESTORE DRILL PASSED — the dump restored and the content matches")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
