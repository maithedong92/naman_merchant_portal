"""add_daily_audit_reports_table

Revision ID: g7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-02 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "g7b8c9d0e1f2"
down_revision: Union[str, None] = "f6a7b8c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create daily_audit_reports table and indexes idempotently."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    table_existed = inspector.has_table("daily_audit_reports")
    if not table_existed:
        op.create_table(
            "daily_audit_reports",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("audit_date", sa.String(length=10), nullable=False),
            sa.Column(
                "trigger_type",
                sa.String(length=20),
                nullable=False,
                server_default="SCHEDULED",
            ),
            sa.Column("triggered_by", sa.String(length=100), nullable=True),
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                server_default="RUNNING",
            ),
            sa.Column(
                "overall_status",
                sa.String(length=20),
                nullable=False,
                server_default="HEALTHY",
            ),
            sa.Column(
                "started_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("duration_seconds", sa.Float(), nullable=True),
            sa.Column(
                "total_checks", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column(
                "passed_checks", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column(
                "warning_checks", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column(
                "critical_checks", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column(
                "total_anomalies", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column("summary_json", sa.JSON(), nullable=True),
            sa.Column("findings_json", sa.JSON(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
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
            sa.PrimaryKeyConstraint("id"),
        )

    existing_indexes = (
        {idx["name"] for idx in inspector.get_indexes("daily_audit_reports")}
        if table_existed
        else set()
    )
    if "ix_daily_audit_reports_audit_date" not in existing_indexes:
        op.create_index(
            "ix_daily_audit_reports_audit_date",
            "daily_audit_reports",
            ["audit_date"],
        )
    if "ix_daily_audit_reports_started_at" not in existing_indexes:
        op.create_index(
            "ix_daily_audit_reports_started_at",
            "daily_audit_reports",
            ["started_at"],
        )
    if "ix_daily_audit_reports_status_trigger" not in existing_indexes:
        op.create_index(
            "ix_daily_audit_reports_status_trigger",
            "daily_audit_reports",
            ["status", "trigger_type"],
        )


def downgrade() -> None:
    """Drop daily_audit_reports table if present."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("daily_audit_reports"):
        op.drop_table("daily_audit_reports")
