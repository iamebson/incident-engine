"""deploys: what shipped, and the incidents it is correlated with

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-07

M7. Identity is `(repo, sha, environment, run_id)`, which lets a workflow post
"started" and then "succeeded" for the same deploy and get one row. `run_id` is
NOT NULL with an empty-string default because a unique constraint does not
deduplicate NULLs, and a silently duplicated deploy is the failure this table
exists to prevent.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "deploys",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("repo", sa.String(200), nullable=False),
        sa.Column("service", sa.String(200), nullable=False),
        sa.Column(
            "environment", sa.String(80), nullable=False, server_default=sa.text("'production'")
        ),
        sa.Column("sha", sa.String(64), nullable=False),
        sa.Column("ref", sa.String(200), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default=sa.text("'started'")),
        sa.Column("actor", sa.String(120), nullable=True),
        sa.Column("workflow", sa.String(200), nullable=True),
        sa.Column("run_id", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("run_url", sa.Text(), nullable=True),
        sa.Column(
            "monitor_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("monitors.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('started','succeeded','failed','cancelled')", name="ck_deploys_status"
        ),
        sa.UniqueConstraint("repo", "sha", "environment", "run_id", name="uq_deploys_identity"),
    )
    op.create_index("ix_deploys_org_id", "deploys", ["org_id"])
    op.create_index("ix_deploys_incident", "deploys", ["incident_id"])
    op.create_index(
        "ix_deploys_service_started", "deploys", ["service", sa.text("started_at DESC")]
    )


def downgrade() -> None:
    op.drop_index("ix_deploys_service_started", table_name="deploys")
    op.drop_index("ix_deploys_incident", table_name="deploys")
    op.drop_index("ix_deploys_org_id", table_name="deploys")
    op.drop_table("deploys")
