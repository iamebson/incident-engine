"""worker state: lease attempts, last error, and dead letters

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30

M2 additions. `monitor_state` already carried `lease_owner` and
`lease_expires_at` from 0001; this adds the retry bookkeeping those leases need,
plus the dead-letter table for probes that exhausted their retries.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "monitor_state",
        sa.Column(
            "lease_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column("monitor_state", sa.Column("last_error", sa.Text(), nullable=True))

    op.create_table(
        "dead_letters",
        sa.Column("id", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column(
            "monitor_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("monitors.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column(
            "context",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("replayed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_dead_letters_monitor_created",
        "dead_letters",
        ["monitor_id", sa.text("created_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_dead_letters_monitor_created", table_name="dead_letters")
    op.drop_table("dead_letters")
    op.drop_column("monitor_state", "last_error")
    op.drop_column("monitor_state", "lease_attempts")
