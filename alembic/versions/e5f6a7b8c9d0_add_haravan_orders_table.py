"""add_haravan_orders_table

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-11-25 09:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'e5f6a7b8c9d0'
down_revision: Union[str, None] = 'd4e5f6a7b8c9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create haravan_orders table and indexes idempotently for PostgreSQL Haravan persistence."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("haravan_orders"):
        return

    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table(
        "haravan_orders",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("order_number", sa.String(length=100), nullable=True),
        sa.Column("source", sa.String(length=64), nullable=True),
        sa.Column("assigned_store", sa.String(length=32), nullable=True),
        sa.Column(
            "order_processing_status",
            sa.String(length=64),
            nullable=False,
            server_default="Đơn hàng mới",
        ),
        sa.Column("cancelled_status", sa.String(length=32), nullable=True),
        sa.Column("financial_status", sa.String(length=32), nullable=True),
        sa.Column("fulfillment_status", sa.String(length=32), nullable=True),
        sa.Column("total_price", sa.Numeric(precision=18, scale=2), nullable=False, server_default="0"),
        sa.Column("customer_name", sa.String(length=255), nullable=True),
        sa.Column("customer_phone", sa.String(length=64), nullable=True),
        sa.Column("haravan_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("haravan_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("actual_total", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("payload", json_type, nullable=False),
        sa.Column("internal", json_type, nullable=False),
        sa.Column(
            "synced_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_index("ix_haravan_orders_order_number", "haravan_orders", ["order_number"])
    op.create_index("ix_haravan_orders_source", "haravan_orders", ["source"])
    op.create_index("ix_haravan_orders_assigned_store", "haravan_orders", ["assigned_store"])
    op.create_index(
        "ix_haravan_orders_order_processing_status",
        "haravan_orders",
        ["order_processing_status"],
    )
    op.create_index("ix_haravan_orders_cancelled_status", "haravan_orders", ["cancelled_status"])
    op.create_index("ix_haravan_orders_customer_name", "haravan_orders", ["customer_name"])
    op.create_index("ix_haravan_orders_customer_phone", "haravan_orders", ["customer_phone"])
    op.create_index("ix_haravan_orders_haravan_updated_at", "haravan_orders", ["haravan_updated_at"])
    op.create_index("ix_haravan_orders_completed_at", "haravan_orders", ["completed_at"])
    op.create_index(
        "ix_haravan_orders_store_status",
        "haravan_orders",
        ["assigned_store", "order_processing_status"],
    )
    op.create_index(
        "ix_haravan_orders_status_created",
        "haravan_orders",
        ["order_processing_status", "haravan_created_at"],
    )
    op.create_index("ix_haravan_orders_created_at", "haravan_orders", ["haravan_created_at"])


def downgrade() -> None:
    """Drop haravan_orders table if present."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("haravan_orders"):
        op.drop_table("haravan_orders")
