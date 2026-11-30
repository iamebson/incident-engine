"""SQLAlchemy models.

M1 scope: API keys, monitors, their current state, and the check time series.
Incidents, the outbox, and alert deliveries arrive in M3.

Two deliberate choices worth defending in review:

1. **`check_results` has no foreign key to `monitors`.** It is an append-only
   time series that must outlive the monitor record. Monitors are soft-deleted
   (`deleted_at`), never hard-deleted, so referential meaning is preserved
   without paying foreign-key overhead on the hottest write path in the system.
2. **`check_results` is declaratively partitioned by month** on `checked_at`.
   Pruning old data becomes `DETACH PARTITION` — instant, no `DELETE` bloat, no
   vacuum cliff. The price is that the partition key must appear in every
   unique constraint (see `uq_check_results_natural`).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    desc,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from incident_engine.db import Base

TZDateTime = DateTime(timezone=True)

# Valid values for monitor_state.current_status. Kept as a module constant so the
# state machine (M3) and the CHECK constraint cannot drift apart.
MONITOR_STATUSES = ("unknown", "up", "degraded", "down")


class ApiKey(Base):
    """A hashed API credential. The plaintext is never persisted."""

    __tablename__ = "api_keys"
    __table_args__ = (
        CheckConstraint("length(prefix) > 0", name="ck_api_keys_prefix_nonempty"),
        Index("ix_api_keys_active", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)

    # Non-secret display label, e.g. "ie_7Fq2Zx9a". Safe to show in a key list.
    prefix: Mapped[str] = mapped_column(String(16), nullable=False)

    # HMAC-SHA256(pepper, plaintext). Unique so authentication is a single
    # index probe rather than a scan-and-compare over every key.
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    scopes: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)), nullable=False, server_default=text("ARRAY['ingest','read']::varchar[]")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    last_used_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(TZDateTime)

    @property
    def is_usable(self) -> bool:
        return self.is_active and self.revoked_at is None


class Monitor(Base):
    """A thing being watched: an HTTP endpoint plus its evaluation policy."""

    __tablename__ = "monitors"
    __table_args__ = (
        CheckConstraint("interval_seconds >= 10", name="ck_monitors_interval_min"),
        CheckConstraint("timeout_ms BETWEEN 100 AND 60000", name="ck_monitors_timeout_range"),
        CheckConstraint(
            "expected_status BETWEEN 100 AND 599", name="ck_monitors_expected_status_range"
        ),
        CheckConstraint(
            "consecutive_failures_to_open >= 1", name="ck_monitors_failures_to_open_min"
        ),
        CheckConstraint(
            "consecutive_successes_to_close >= 1", name="ck_monitors_successes_to_close_min"
        ),
        CheckConstraint("min_dwell_seconds >= 0", name="ck_monitors_min_dwell_nonneg"),
        Index("ix_monitors_active", "is_active", postgresql_where=text("deleted_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    # Reserved for multi-tenancy (decision: single-tenant now, org_id from day
    # one so adding scoping later is a migration, not a rewrite). NULL = the
    # default single-tenant workspace.
    org_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True), index=True)

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    method: Mapped[str] = mapped_column(String(8), nullable=False, server_default=text("'GET'"))
    headers: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )

    expected_status: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("200")
    )
    interval_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("60")
    )
    timeout_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("5000"))

    # Detection policy — the hysteresis knobs described in PLAN.md section 2.6.
    consecutive_failures_to_open: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("3")
    )
    consecutive_successes_to_close: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("2")
    )
    min_dwell_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("60")
    )

    is_public: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class MonitorState(Base):
    """Materialised current state, and simultaneously the scheduler's work queue.

    The counters live next to the state they mutate so that a single row lock
    gives us a consistent read-modify-write for both.
    """

    __tablename__ = "monitor_state"
    __table_args__ = (
        CheckConstraint(
            "current_status IN ('unknown','up','degraded','down')",
            name="ck_monitor_state_status",
        ),
        CheckConstraint("consecutive_failures >= 0", name="ck_monitor_state_failures_nonneg"),
        CheckConstraint("consecutive_successes >= 0", name="ck_monitor_state_successes_nonneg"),
        # Two partial indexes cover the two claim paths. `now()` is STABLE, not
        # IMMUTABLE, so it can never appear in an index predicate — the expiry
        # comparison belongs in the claim query, not the index.
        Index("ix_monitor_state_free", "next_run_at", postgresql_where=text("lease_owner IS NULL")),
        Index(
            "ix_monitor_state_expired",
            "lease_expires_at",
            postgresql_where=text("lease_owner IS NOT NULL"),
        ),
    )

    monitor_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        primary_key=True,
    )

    current_status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'unknown'")
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    consecutive_successes: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    last_check_at: Mapped[datetime | None] = mapped_column(TZDateTime)

    # Scheduler fields (consumed by the worker pool in M2).
    next_run_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )
    lease_owner: Mapped[str | None] = mapped_column(String(120))
    lease_expires_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    # Counts *execution* failures (our side broke), not probe failures (the
    # target broke). A failing target is data; a failing worker is a bug.
    lease_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(Text)

    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class CheckResult(Base):
    """Append-only probe result. Partitioned by month on `checked_at`."""

    __tablename__ = "check_results"
    __table_args__ = (
        CheckConstraint("latency_ms IS NULL OR latency_ms >= 0", name="ck_check_results_latency"),
        CheckConstraint(
            "status_code IS NULL OR status_code BETWEEN 100 AND 599",
            name="ck_check_results_status_code",
        ),
        # The natural key of a probe. Doubles as the ON CONFLICT arbiter that
        # makes ingest idempotent, which is why it must include the partition key.
        UniqueConstraint("monitor_id", "vantage", "checked_at", name="uq_check_results_natural"),
        Index("ix_check_results_monitor_time", "monitor_id", desc("checked_at")),
        {"postgresql_partition_by": "RANGE (checked_at)"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    checked_at: Mapped[datetime] = mapped_column(TZDateTime, primary_key=True)

    monitor_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    # Which network vantage produced this sample ("render-iad", "gha-runner", ...).
    vantage: Mapped[str] = mapped_column(String(64), nullable=False, default="local")

    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status_code: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error_class: Mapped[str | None] = mapped_column(String(120))

    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )


class IngestRequest(Base):
    """Idempotency ledger for batched ingest.

    A client that retries `POST /checks` with the same `Idempotency-Key` gets the
    original response replayed instead of a second batch of rows. Bounded by
    `idempotency_ttl_hours` and swept by a maintenance task.
    """

    __tablename__ = "ingest_requests"
    __table_args__ = (Index("ix_ingest_requests_created_at", "created_at"),)

    api_key_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("api_keys.id", ondelete="CASCADE"),
        primary_key=True,
    )
    idempotency_key: Mapped[str] = mapped_column(Text, primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )


class DeadLetter(Base):
    """A scheduled probe that exhausted its retries without completing.

    Only *execution* failures land here — the worker could not do its job. A
    target that answers badly is a legitimate check result, not a dead letter
    (see ADR 0005). Every row is therefore a signal about our infrastructure or
    a monitor's configuration, which is exactly what an operator should see.
    """

    __tablename__ = "dead_letters"
    __table_args__ = (Index("ix_dead_letters_monitor_created", "monitor_id", desc("created_at")),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    error: Mapped[str] = mapped_column(Text, nullable=False)
    # Free-form context (vantage, owner, timing) for debugging after the fact.
    context: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )
    replayed_at: Mapped[datetime | None] = mapped_column(TZDateTime)
