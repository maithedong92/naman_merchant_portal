"""add channel_sync_events table for unified cross-channel sync observability

Revision ID: o2a3b4c5d6e7
Revises: n2a3b4c5d6e7
Create Date: 2026-12-22 11:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "o2a3b4c5d6e7"
down_revision: Union[str, None] = "n2a3b4c5d6e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _json_type():
    return sa.JSON().with_variant(
        postgresql.JSONB(astext_type=sa.Text()),
        "postgresql",
    )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "channel_sync_events" not in existing_tables:
        op.create_table(
            "channel_sync_events",
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column("channel_code", sa.String(length=32), nullable=False),
            sa.Column("store_code", sa.String(length=32), nullable=True),
            sa.Column("sync_type", sa.String(length=24), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("error_source", sa.String(length=40), nullable=True),
            sa.Column("sku", sa.String(length=64), nullable=True),
            sa.Column("sku_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("success_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("trigger_source", sa.String(length=40), nullable=False, server_default="WORKER"),
            sa.Column("summary_message", sa.Text(), nullable=False),
            sa.Column("root_cause_detail", sa.Text(), nullable=True),
            sa.Column("items_sample", _json_type(), nullable=True),
            sa.Column("incident_id", sa.String(length=36), nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )
        op.create_index("ix_cse_channel_type_created", "channel_sync_events", ["channel_code", "sync_type", "created_at"])
        op.create_index("ix_cse_status_created", "channel_sync_events", ["status", "created_at"])
        op.create_index("ix_cse_sku_created", "channel_sync_events", ["sku", "created_at"])
        op.create_index("ix_cse_error_source_created", "channel_sync_events", ["error_source", "created_at"])
        op.create_index("ix_channel_sync_events_channel_code", "channel_sync_events", ["channel_code"])
        op.create_index("ix_channel_sync_events_store_code", "channel_sync_events", ["store_code"])
        op.create_index("ix_channel_sync_events_sync_type", "channel_sync_events", ["sync_type"])
        op.create_index("ix_channel_sync_events_status", "channel_sync_events", ["status"])
        op.create_index("ix_channel_sync_events_error_source", "channel_sync_events", ["error_source"])
        op.create_index("ix_channel_sync_events_sku", "channel_sync_events", ["sku"])
        op.create_index("ix_channel_sync_events_incident_id", "channel_sync_events", ["incident_id"])
        op.create_index("ix_channel_sync_events_created_at", "channel_sync_events", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "channel_sync_events" in set(inspector.get_table_names()):
        op.drop_table("channel_sync_events")
