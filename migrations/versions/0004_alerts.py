"""alert channels, escalation policies, and the delivery ledger

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-30

M5. Escalation is modelled as rows with `due_at` rather than in-memory timers, so
a restart cannot lose a pending page. `alert_deliveries.dedup_key` is unique,
which makes scheduling idempotent.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "alert_channels",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column(
            "config", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "kind IN ('slack','discord','webhook','email')", name="ck_alert_channels_kind"
        ),
    )
    op.create_index("ix_alert_channels_org_id", "alert_channels", ["org_id"])
    op.create_index("ix_alert_channels_active", "alert_channels", ["is_active"])

    op.create_table(
        "escalation_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column(
            "monitor_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("monitors.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_escalation_policies_org_id", "escalation_policies", ["org_id"])
    op.create_index("ix_escalation_policies_monitor", "escalation_policies", ["monitor_id"])

    op.create_table(
        "escalation_steps",
        sa.Column("id", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column(
            "policy_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("escalation_policies.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("step_index", sa.Integer(), nullable=False),
        sa.Column("delay_seconds", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "channel_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("alert_channels.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.UniqueConstraint("policy_id", "step_index", name="uq_escalation_steps_order"),
        sa.CheckConstraint("delay_seconds >= 0", name="ck_escalation_steps_delay_nonneg"),
        sa.CheckConstraint("step_index >= 0", name="ck_escalation_steps_index_nonneg"),
    )

    op.create_table(
        "alert_deliveries",
        sa.Column("id", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "channel_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("alert_channels.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("step_index", sa.Integer(), nullable=False),
        sa.Column("dedup_key", sa.Text(), nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "due_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('pending','sending','sent','dead','cancelled')",
            name="ck_alert_deliveries_status",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_alert_deliveries_attempts_nonneg"),
    )
    op.create_index(
        "ix_alert_deliveries_due",
        "alert_deliveries",
        ["due_at"],
        postgresql_where=sa.text("status IN ('pending','sending')"),
    )
    op.create_index("ix_alert_deliveries_incident", "alert_deliveries", ["incident_id"])


def downgrade() -> None:
    op.drop_index("ix_alert_deliveries_incident", table_name="alert_deliveries")
    op.drop_index("ix_alert_deliveries_due", table_name="alert_deliveries")
    op.drop_table("alert_deliveries")

    op.drop_table("escalation_steps")

    op.drop_index("ix_escalation_policies_monitor", table_name="escalation_policies")
    op.drop_index("ix_escalation_policies_org_id", table_name="escalation_policies")
    op.drop_table("escalation_policies")

    op.drop_index("ix_alert_channels_active", table_name="alert_channels")
    op.drop_index("ix_alert_channels_org_id", table_name="alert_channels")
    op.drop_table("alert_channels")
