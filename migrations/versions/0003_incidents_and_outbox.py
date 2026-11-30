"""incidents, per-vantage state, and the transactional outbox

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30

M3. The interesting constraint here is `one_open_incident_per_monitor`: a partial
unique index that makes "at most one active incident per monitor" a database
invariant rather than an application convention.

`monitors.quorum_required` defaults to 1, which reproduces the previous
single-vantage behaviour exactly — existing monitors keep working untouched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ── quorum policy ───────────────────────────────────────────────────────
    op.add_column(
        "monitors",
        sa.Column("quorum_required", sa.Integer(), nullable=False, server_default=sa.text("1")),
    )
    op.create_check_constraint("ck_monitors_quorum_min", "monitors", "quorum_required >= 1")

    # ── per-vantage evaluation state ────────────────────────────────────────
    op.create_table(
        "monitor_vantage_state",
        sa.Column(
            "monitor_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("monitors.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("vantage", sa.String(64), primary_key=True),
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
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "current_status IN ('unknown','up','degraded','down')",
            name="ck_vantage_state_status",
        ),
        sa.CheckConstraint("consecutive_failures >= 0", name="ck_vantage_failures_nonneg"),
        sa.CheckConstraint("consecutive_successes >= 0", name="ck_vantage_successes_nonneg"),
    )

    # ── incidents ───────────────────────────────────────────────────────────
    op.create_table(
        "incidents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "monitor_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("monitors.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False, server_default=sa.text("'major'")),
        sa.Column(
            "status", sa.String(24), nullable=False, server_default=sa.text("'investigating'")
        ),
        sa.Column("impact", sa.Text(), nullable=True),
        sa.Column("is_public", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("is_flapping", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "opened_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(120), nullable=False, server_default=sa.text("'system'")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "severity IN ('minor','major','critical')", name="ck_incidents_severity"
        ),
        sa.CheckConstraint(
            "status IN ('investigating','identified','monitoring','resolved')",
            name="ck_incidents_status",
        ),
    )
    op.create_index("ix_incidents_org_id", "incidents", ["org_id"])
    op.create_index(
        "ix_incidents_monitor_opened", "incidents", ["monitor_id", sa.text("opened_at DESC")]
    )
    op.create_index(
        "ix_incidents_active",
        "incidents",
        ["opened_at"],
        postgresql_where=sa.text("resolved_at IS NULL"),
    )
    # The invariant. Partial so it only constrains *unresolved* incidents, and
    # only those attached to a monitor.
    op.create_index(
        "one_open_incident_per_monitor",
        "incidents",
        ["monitor_id"],
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL AND monitor_id IS NOT NULL"),
    )

    op.create_table(
        "incident_updates",
        sa.Column("id", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("author", sa.String(120), nullable=False, server_default=sa.text("'system'")),
        sa.Column("is_public", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "ix_incident_updates_incident_created", "incident_updates", ["incident_id", "created_at"]
    )

    # ── transactional outbox ────────────────────────────────────────────────
    op.create_table(
        "outbox",
        sa.Column("id", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column("aggregate_type", sa.String(64), nullable=False),
        sa.Column("aggregate_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_outbox_unpublished", "outbox", ["id"], postgresql_where=sa.text("published_at IS NULL")
    )

    op.create_table(
        "processed_events",
        sa.Column("consumer", sa.String(64), primary_key=True),
        sa.Column("event_id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )

    op.create_table(
        "stream_events",
        sa.Column("seq", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column("channel", sa.String(64), nullable=False),
        sa.Column("type", sa.String(64), nullable=False),
        sa.Column(
            "data",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_stream_events_channel_seq", "stream_events", ["channel", "seq"])


def downgrade() -> None:
    op.drop_index("ix_stream_events_channel_seq", table_name="stream_events")
    op.drop_table("stream_events")

    op.drop_table("processed_events")

    op.drop_index("ix_outbox_unpublished", table_name="outbox")
    op.drop_table("outbox")

    op.drop_index("ix_incident_updates_incident_created", table_name="incident_updates")
    op.drop_table("incident_updates")

    op.drop_index("one_open_incident_per_monitor", table_name="incidents")
    op.drop_index("ix_incidents_active", table_name="incidents")
    op.drop_index("ix_incidents_monitor_opened", table_name="incidents")
    op.drop_index("ix_incidents_org_id", table_name="incidents")
    op.drop_table("incidents")

    op.drop_table("monitor_vantage_state")

    op.drop_constraint("ck_monitors_quorum_min", "monitors", type_="check")
    op.drop_column("monitors", "quorum_required")
