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
        CheckConstraint("quorum_required >= 1", name="ck_monitors_quorum_min"),
        Index("ix_monitors_active", "is_active", postgresql_where=text("deleted_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    # Reserved for multi-tenancy (decision: single-tenant now, org_id from day
    # one so adding scoping later is a migration, not a rewrite). NULL = the
    # default single-tenant workspace.
    org_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True), index=True)

    # How many independent vantage points must agree before this monitor is
    # considered DOWN. Default 1 reproduces single-vantage behaviour exactly,
    # which is why the M1/M2 test suites still pass unchanged.
    quorum_required: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))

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


class MonitorVantageState(Base):
    """Per-vantage evaluation state.

    Exists because quorum needs each vantage's opinion *separately*. Folding three
    vantages' samples into one counter sequence would make three simultaneous
    failures look like a streak of three, opening incidents three times too early.
    Each vantage keeps its own consecutive-failure streak; the monitor's status is
    then an aggregate of those opinions (see `detection.aggregate_status`).
    """

    __tablename__ = "monitor_vantage_state"
    __table_args__ = (
        CheckConstraint(
            "current_status IN ('unknown','up','degraded','down')",
            name="ck_vantage_state_status",
        ),
        CheckConstraint("consecutive_failures >= 0", name="ck_vantage_failures_nonneg"),
        CheckConstraint("consecutive_successes >= 0", name="ck_vantage_successes_nonneg"),
    )

    monitor_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        primary_key=True,
    )
    vantage: Mapped[str] = mapped_column(String(64), primary_key=True)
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
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


INCIDENT_SEVERITIES = ("minor", "major", "critical")
INCIDENT_STATUSES = ("investigating", "identified", "monitoring", "resolved")


class Incident(Base):
    """One incident, optionally attached to a monitor (NULL = manually declared)."""

    __tablename__ = "incidents"
    __table_args__ = (
        CheckConstraint("severity IN ('minor','major','critical')", name="ck_incidents_severity"),
        CheckConstraint(
            "status IN ('investigating','identified','monitoring','resolved')",
            name="ck_incidents_status",
        ),
        # THE guarantee: at most one unresolved incident per monitor, enforced by
        # the database rather than by application timing. Manual incidents
        # (monitor_id IS NULL) are exempt so several can be open at once.
        Index(
            "one_open_incident_per_monitor",
            "monitor_id",
            unique=True,
            postgresql_where=text("resolved_at IS NULL AND monitor_id IS NOT NULL"),
        ),
        Index("ix_incidents_monitor_opened", "monitor_id", desc("opened_at")),
        Index(
            "ix_incidents_active",
            "opened_at",
            postgresql_where=text("resolved_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    org_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True), index=True)
    # SET NULL: an incident is history and must survive its monitor being removed.
    monitor_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("monitors.id", ondelete="SET NULL")
    )

    title: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'major'")
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'investigating'")
    )
    impact: Mapped[str | None] = mapped_column(Text)
    is_public: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Set when this monitor has opened too many incidents recently, so the
    # timeline can say "this is flapping" instead of looking like bad luck.
    is_flapping: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))

    opened_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )
    acknowledged_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(TZDateTime)

    created_by: Mapped[str] = mapped_column(
        String(120), nullable=False, server_default=text("'system'")
    )
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class IncidentUpdate(Base):
    """A timeline entry on an incident: what changed and when, in order."""

    __tablename__ = "incident_updates"
    __table_args__ = (Index("ix_incident_updates_incident_created", "incident_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    author: Mapped[str] = mapped_column(
        String(120), nullable=False, server_default=text("'system'")
    )
    is_public: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )


class Outbox(Base):
    """Transactional outbox.

    A domain change and its event commit in the same transaction, so an event can
    neither be lost (change committed, publish failed) nor invented (published,
    change rolled back). A relay then publishes and marks them.

    This is the piece that makes "event-driven" true rather than aspirational, and
    it is what Redis in M4 will sit behind without changing any caller.
    """

    __tablename__ = "outbox"
    __table_args__ = (
        Index("ix_outbox_unpublished", "id", postgresql_where=text("published_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    aggregate_type: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class ProcessedEvent(Base):
    """Consumer-side dedup.

    Delivery is at-least-once, so consumers must be idempotent. A row here means
    "this consumer has already handled this event"; the primary key makes the
    check-and-claim a single atomic insert.
    """

    __tablename__ = "processed_events"

    consumer: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )


class StreamEvent(Base):
    """Durable, ordered event log backing SSE replay in M4.

    `seq` is monotonic, which is exactly what the SSE `Last-Event-ID` header needs:
    a reconnecting client sends the last seq it saw and the server replays
    everything after it, with no missed updates.
    """

    __tablename__ = "stream_events"
    __table_args__ = (Index("ix_stream_events_channel_seq", "channel", "seq"),)

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String(64), nullable=False)
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )


# ────────────────────────── ops: worker heartbeat (M8) ──────────────────────


class WorkerHeartbeat(Base):
    """A worker's last-known liveness, so something can notice it died.

    The dead-man's switch is the interesting half of observability here: this
    service's job is to notice when *other* things stop responding, so it is
    exactly the service whose own silence goes unnoticed. Every worker
    upserts one row per heartbeat, and `/api/v1/ops/health` reports the age of
    the newest one.
    """

    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    hostname: Mapped[str | None] = mapped_column(String(200))
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    stats: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


# ─────────────────────────────── deploys (M7) ───────────────────────────────

DEPLOY_STATUSES = ("started", "succeeded", "failed", "cancelled")


class Deploy(Base):
    """One deployment event, correlated with incidents.

    Identity is `(repo, sha, environment, run_id)`, which is what makes a workflow
    cheap to write: it may post "started" and then "succeeded" for the same run,
    and the second call updates the first row rather than creating a second.

    `run_id` is stored as an empty string when the caller omits it, because a
    unique constraint does not deduplicate NULLs — and a silent duplicate deploy
    is exactly the kind of thing this table exists to make impossible.
    """

    __tablename__ = "deploys"
    __table_args__ = (
        CheckConstraint(
            "status IN ('started','succeeded','failed','cancelled')", name="ck_deploys_status"
        ),
        UniqueConstraint("repo", "sha", "environment", "run_id", name="uq_deploys_identity"),
        Index("ix_deploys_service_started", "service", desc("started_at")),
        Index("ix_deploys_incident", "incident_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    org_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True), index=True)

    repo: Mapped[str] = mapped_column(String(200), nullable=False)
    # What the deploy ships. Defaults to the repo name, but a monorepo needs to
    # say "the api service", and correlation is by service.
    service: Mapped[str] = mapped_column(String(200), nullable=False)
    environment: Mapped[str] = mapped_column(
        String(80), nullable=False, server_default=text("'production'")
    )
    sha: Mapped[str] = mapped_column(String(64), nullable=False)
    ref: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'started'")
    )
    actor: Mapped[str | None] = mapped_column(String(120))
    workflow: Mapped[str | None] = mapped_column(String(200))
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, server_default=text("''"))
    run_url: Mapped[str | None] = mapped_column(Text)

    # Optional explicit link to the component this deploy ships.
    monitor_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("monitors.id", ondelete="SET NULL")
    )
    # SET NULL: the deploy is history and outlives the incident it was part of.
    incident_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("incidents.id", ondelete="SET NULL")
    )

    started_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    duration_seconds: Mapped[int | None] = mapped_column(Integer)

    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )


# ─────────────────────────────── alerting (M5) ───────────────────────────────

CHANNEL_KINDS = ("slack", "discord", "webhook", "email")
DELIVERY_STATUSES = ("pending", "sending", "sent", "dead", "cancelled")


class AlertChannel(Base):
    """A configured destination: a Slack webhook, an email endpoint, and so on.

    `config` holds the kind-specific payload (webhook URL, recipient, signing
    secret). It is JSONB because channel types differ wildly and a column per
    variant would be a schema change per integration.
    """

    __tablename__ = "alert_channels"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('slack','discord','webhook','email')", name="ck_alert_channels_kind"
        ),
        Index("ix_alert_channels_active", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    org_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True), index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class EscalationPolicy(Base):
    """Ordered steps to notify. `monitor_id` NULL means "the default policy"."""

    __tablename__ = "escalation_policies"
    __table_args__ = (Index("ix_escalation_policies_monitor", "monitor_id"),)

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    org_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True), index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    monitor_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("monitors.id", ondelete="CASCADE")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )


class EscalationStep(Base):
    """One rung of the ladder: wait `delay_seconds`, then notify `channel_id`."""

    __tablename__ = "escalation_steps"
    __table_args__ = (
        UniqueConstraint("policy_id", "step_index", name="uq_escalation_steps_order"),
        CheckConstraint("delay_seconds >= 0", name="ck_escalation_steps_delay_nonneg"),
        CheckConstraint("step_index >= 0", name="ck_escalation_steps_index_nonneg"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    policy_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("escalation_policies.id", ondelete="CASCADE"),
        nullable=False,
    )
    step_index: Mapped[int] = mapped_column(Integer, nullable=False)
    delay_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    channel_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("alert_channels.id", ondelete="CASCADE"),
        nullable=False,
    )


class AlertDelivery(Base):
    """One notification attempt, and the escalation schedule itself.

    Escalation is expressed as `due_at` rows rather than in-memory timers, so a
    restart does not lose a pending page. `dedup_key` is unique, which makes
    "schedule this incident's alerts" idempotent: evaluating the same monitor
    twice cannot produce two pages.

    `status` doubles as a claim: a dispatcher sets `sending` and pushes `due_at`
    forward before doing network I/O, so a crash mid-send leaves a row that
    becomes claimable again instead of one that is stuck forever.
    """

    __tablename__ = "alert_deliveries"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','sending','sent','dead','cancelled')",
            name="ck_alert_deliveries_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_alert_deliveries_attempts_nonneg"),
        Index(
            "ix_alert_deliveries_due",
            "due_at",
            postgresql_where=text("status IN ('pending','sending')"),
        ),
        Index("ix_alert_deliveries_incident", "incident_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("alert_channels.id", ondelete="CASCADE"), nullable=False
    )
    step_index: Mapped[int] = mapped_column(Integer, nullable=False)

    # f"{incident_id}:{step_index}:{channel_id}" — the idempotency guarantee.
    dedup_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)

    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'pending'")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    due_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    last_error: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
