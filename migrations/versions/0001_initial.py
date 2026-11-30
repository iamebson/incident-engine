"""initial schema: api keys, monitors, state, partitioned check series

Revision ID: 0001
Revises:
Create Date: 2026-11-30

`check_results` is written as raw DDL rather than `op.create_table` because
partitioned tables carry more baggage than Alembic's table builder models
cleanly (`PARTITION BY RANGE`, the composite primary key, the DEFAULT partition).
The migration deliberately creates only the parent plus the DEFAULT partition:
the rolling monthly window is created at runtime by
`incident_engine.partitions.ensure_partitions`, which keeps this migration
deterministic no matter what date it is first applied.

DEFAULT is a safety net, not the steady state. It guarantees that ingestion can
never fail because partition maintenance was late; the maintenance job moves any
stragglers into a real partition when it runs.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ── api_keys ────────────────────────────────────────────────────────────
    op.create_table(
        "api_keys",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("prefix", sa.String(16), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column(
            "scopes",
            postgresql.ARRAY(sa.String(32)),
            nullable=False,
            server_default=sa.text("ARRAY['ingest','read']::varchar[]"),
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("length(prefix) > 0", name="ck_api_keys_prefix_nonempty"),
        sa.UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
    )
    op.create_index("ix_api_keys_active", "api_keys", ["is_active"])

    # ── monitors ────────────────────────────────────────────────────────────
    op.create_table(
        "monitors",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("method", sa.String(8), nullable=False, server_default=sa.text("'GET'")),
        sa.Column(
            "headers",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("expected_status", sa.Integer(), nullable=False, server_default=sa.text("200")),
        sa.Column("interval_seconds", sa.Integer(), nullable=False, server_default=sa.text("60")),
        sa.Column("timeout_ms", sa.Integer(), nullable=False, server_default=sa.text("5000")),
        sa.Column(
            "consecutive_failures_to_open",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("3"),
        ),
        sa.Column(
            "consecutive_successes_to_close",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("2"),
        ),
        sa.Column("min_dwell_seconds", sa.Integer(), nullable=False, server_default=sa.text("60")),
        sa.Column("is_public", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("interval_seconds >= 10", name="ck_monitors_interval_min"),
        sa.CheckConstraint("timeout_ms BETWEEN 100 AND 60000", name="ck_monitors_timeout_range"),
        sa.CheckConstraint(
            "expected_status BETWEEN 100 AND 599", name="ck_monitors_expected_status_range"
        ),
        sa.CheckConstraint(
            "consecutive_failures_to_open >= 1", name="ck_monitors_failures_to_open_min"
        ),
        sa.CheckConstraint(
            "consecutive_successes_to_close >= 1", name="ck_monitors_successes_to_close_min"
        ),
        sa.CheckConstraint("min_dwell_seconds >= 0", name="ck_monitors_min_dwell_nonneg"),
    )
    op.create_index("ix_monitors_org_id", "monitors", ["org_id"])
    op.create_index(
        "ix_monitors_active",
        "monitors",
        ["is_active"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    # ── monitor_state ───────────────────────────────────────────────────────
    op.create_table(
        "monitor_state",
        sa.Column(
            "monitor_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("monitors.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "current_status", sa.String(16), nullable=False, server_default=sa.text("'unknown'")
        ),
        sa.Column(
            "consecutive_failures", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "consecutive_successes", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("last_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "next_run_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("lease_owner", sa.String(120), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "current_status IN ('unknown','up','degraded','down')",
            name="ck_monitor_state_status",
        ),
        sa.CheckConstraint("consecutive_failures >= 0", name="ck_monitor_state_failures_nonneg"),
        sa.CheckConstraint("consecutive_successes >= 0", name="ck_monitor_state_successes_nonneg"),
    )
    # `now()` is STABLE, not IMMUTABLE, so it cannot appear in an index
    # predicate — hence two partial indexes instead of one compound predicate.
    op.create_index(
        "ix_monitor_state_free",
        "monitor_state",
        ["next_run_at"],
        postgresql_where=sa.text("lease_owner IS NULL"),
    )
    op.create_index(
        "ix_monitor_state_expired",
        "monitor_state",
        ["lease_expires_at"],
        postgresql_where=sa.text("lease_owner IS NOT NULL"),
    )

    # ── check_results (partitioned) ─────────────────────────────────────────
    op.execute(
        """
        CREATE TABLE check_results (
            id          BIGSERIAL,
            checked_at  TIMESTAMPTZ NOT NULL,
            monitor_id  UUID NOT NULL,
            vantage     VARCHAR(64) NOT NULL,
            ok          BOOLEAN NOT NULL,
            status_code INTEGER,
            latency_ms  INTEGER,
            error_class VARCHAR(120),
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_check_results_latency
                CHECK (latency_ms IS NULL OR latency_ms >= 0),
            CONSTRAINT ck_check_results_status_code
                CHECK (status_code IS NULL OR status_code BETWEEN 100 AND 599),
            -- The partition key must be part of every unique constraint, so it
            -- is part of the primary key here.
            PRIMARY KEY (id, checked_at),
            -- Natural key of a probe: also the ON CONFLICT arbiter that makes
            -- ingest idempotent.
            CONSTRAINT uq_check_results_natural
                UNIQUE (monitor_id, vantage, checked_at)
        ) PARTITION BY RANGE (checked_at)
        """
    )
    # Creating the index on the parent means every future partition inherits it.
    op.execute(
        """
        CREATE INDEX ix_check_results_monitor_time
            ON check_results (monitor_id, checked_at DESC)
        """
    )
    op.execute("CREATE TABLE check_results_default PARTITION OF check_results DEFAULT")

    # ── ingest_requests (idempotency ledger) ────────────────────────────────
    op.create_table(
        "ingest_requests",
        sa.Column(
            "api_key_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("api_keys.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("idempotency_key", sa.Text(), primary_key=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_ingest_requests_created_at", "ingest_requests", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_ingest_requests_created_at", table_name="ingest_requests")
    op.drop_table("ingest_requests")

    # DROP on the parent removes every partition, including DEFAULT.
    op.execute("DROP TABLE IF EXISTS check_results CASCADE")

    op.drop_index("ix_monitor_state_expired", table_name="monitor_state")
    op.drop_index("ix_monitor_state_free", table_name="monitor_state")
    op.drop_table("monitor_state")

    op.drop_index("ix_monitors_active", table_name="monitors")
    op.drop_index("ix_monitors_org_id", table_name="monitors")
    op.drop_table("monitors")

    op.drop_index("ix_api_keys_active", table_name="api_keys")
    op.drop_table("api_keys")
