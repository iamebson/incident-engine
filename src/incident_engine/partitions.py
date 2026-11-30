"""Monthly partition management for `check_results`.

The month arithmetic is kept in pure functions so it can be unit-tested without
a database — that is the part most likely to have an off-by-one bug, and the
part that would otherwise only be exercised once a month in production.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

PARTITION_PREFIX = "check_results_"
DEFAULT_PARTITION = "check_results_default"
_ADVISORY_LOCK_KEY = "incident_engine.ensure_partitions"


@dataclass(frozen=True, slots=True)
class MonthRange:
    """One monthly partition: [start, end) in UTC."""

    year: int
    month: int
    start: datetime
    end: datetime

    @property
    def name(self) -> str:
        return f"{PARTITION_PREFIX}y{self.year:04d}m{self.month:02d}"

    @property
    def start_sql(self) -> str:
        return _sql_timestamp(self.start)

    @property
    def end_sql(self) -> str:
        return _sql_timestamp(self.end)


def _sql_timestamp(value: datetime) -> str:
    """Render an aware datetime as a quoted ISO-8601 literal with an explicit cast.

    DDL is a utility statement and cannot take bind parameters, so these values
    are inlined. They are derived from validated integers, never from user input.
    """
    return f"'{value.astimezone(UTC).isoformat()}'::timestamptz"


def _add_months(year: int, month: int, delta: int) -> tuple[int, int]:
    """Add `delta` months, rolling the year over correctly in both directions."""
    index = (year * 12 + (month - 1)) + delta
    return index // 12, index % 12 + 1


def month_range(year: int, month: int) -> MonthRange:
    """Build the half-open [start, end) bounds for a calendar month, in UTC.

    The end bound is simply the first instant of the following month, which
    sidesteps the usual last-day-of-month / leap-year special cases entirely.
    """
    if not 1 <= month <= 12:
        raise ValueError(f"month must be 1..12, got {month!r}")
    if not 1970 <= year <= 9999:
        raise ValueError(f"year out of supported range: {year!r}")

    next_year, next_month = _add_months(year, month, 1)
    return MonthRange(
        year=year,
        month=month,
        start=datetime(year, month, 1, tzinfo=UTC),
        end=datetime(next_year, next_month, 1, tzinfo=UTC),
    )


def month_sequence(
    anchor: datetime, *, months_back: int = 1, months_ahead: int = 3
) -> list[MonthRange]:
    """The rolling window of partitions that should exist around `anchor`."""
    if months_back < 0 or months_ahead < 0:
        raise ValueError("months_back and months_ahead must be non-negative")

    year, month = anchor.astimezone(UTC).year, anchor.astimezone(UTC).month
    return [
        month_range(*_add_months(year, month, delta))
        for delta in range(-months_back, months_ahead + 1)
    ]


async def _existing_partition_names(conn: AsyncConnection) -> set[str]:
    result = await conn.execute(
        text(
            """
            SELECT child.relname
            FROM pg_inherits
            JOIN pg_class parent ON parent.oid = pg_inherits.inhparent
            JOIN pg_class child  ON child.oid  = pg_inherits.inhrelid
            WHERE parent.relname = 'check_results'
            """
        )
    )
    return {row[0] for row in result}


async def _create_partition(conn: AsyncConnection, rng: MonthRange) -> None:
    """Create one monthly partition, relocating any rows stranded in DEFAULT."""
    orphaned = await conn.scalar(
        text(
            f"""
            SELECT EXISTS (
                SELECT 1 FROM {DEFAULT_PARTITION}
                WHERE checked_at >= {rng.start_sql} AND checked_at < {rng.end_sql}
            )
            """
        )
    )

    if not orphaned:
        # Postgres still scans DEFAULT to prove the new bounds do not overlap,
        # but with no rows in range the plain CREATE is safe and cheap.
        await conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS {rng.name}
                PARTITION OF check_results
                FOR VALUES FROM ({rng.start_sql}) TO ({rng.end_sql})
                """
            )
        )
        return

    # Rows already landed in DEFAULT for this month (partition maintenance was
    # late). Detach, create the bounded partition, move the strays, reattach.
    # All four statements share one transaction and one ACCESS EXCLUSIVE lock on
    # the parent, so concurrent inserts block rather than fail.
    await conn.execute(text(f"ALTER TABLE check_results DETACH PARTITION {DEFAULT_PARTITION}"))
    await conn.execute(
        text(
            f"""
            CREATE TABLE IF NOT EXISTS {rng.name}
            PARTITION OF check_results
            FOR VALUES FROM ({rng.start_sql}) TO ({rng.end_sql})
            """
        )
    )
    await conn.execute(
        text(
            f"""
            INSERT INTO {rng.name}
            SELECT * FROM {DEFAULT_PARTITION}
            WHERE checked_at >= {rng.start_sql} AND checked_at < {rng.end_sql}
            """
        )
    )
    await conn.execute(
        text(
            f"""
            DELETE FROM {DEFAULT_PARTITION}
            WHERE checked_at >= {rng.start_sql} AND checked_at < {rng.end_sql}
            """
        )
    )
    await conn.execute(
        text(f"ALTER TABLE check_results ATTACH PARTITION {DEFAULT_PARTITION} DEFAULT")
    )


async def ensure_partitions(
    conn: AsyncConnection,
    *,
    months_back: int = 1,
    months_ahead: int = 3,
    anchor: datetime | None = None,
) -> list[str]:
    """Create any missing partitions in the rolling window.

    Must be called inside a transaction on `conn`. Returns the names created.
    Holds a transaction-scoped advisory lock so two booting instances (or a cron
    job racing a deploy) cannot run the detach/attach dance concurrently.
    """
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": _ADVISORY_LOCK_KEY}
    )

    existing = await _existing_partition_names(conn)
    created: list[str] = []

    for rng in month_sequence(
        anchor or datetime.now(UTC), months_back=months_back, months_ahead=months_ahead
    ):
        if rng.name in existing:
            continue
        await _create_partition(conn, rng)
        created.append(rng.name)

    return created
