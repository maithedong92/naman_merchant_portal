"""add haravan decoy anti-leak tables and is_decoy flag

Revision ID: j0e1f2a3b4c5
Revises: i9d0e1f2a3b4
Create Date: 2026-12-18 10:32:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "j0e1f2a3b4c5"
down_revision: Union[str, None] = "i9d0e1f2a3b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")

    # 1. Add is_decoy flag to haravan_orders (idempotent)
    if "haravan_orders" in existing_tables:
        existing_cols = {c["name"] for c in inspector.get_columns("haravan_orders")}
        if "is_decoy" not in existing_cols:
            op.add_column(
                "haravan_orders",
                sa.Column(
                    "is_decoy",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.text("false"),
                ),
            )
            op.create_index("ix_haravan_orders_is_decoy", "haravan_orders", ["is_decoy"])

    # 2. haravan_decoy_settings
    if "haravan_decoy_settings" not in existing_tables:
        op.create_table(
            "haravan_decoy_settings",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("dry_run", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("daily_target", sa.Integer(), nullable=False, server_default=sa.text("1000")),
            sa.Column("cancel_delay_hours", sa.Integer(), nullable=False, server_default=sa.text("24")),
            sa.Column("cancel_mode", sa.String(length=32), nullable=False, server_default=sa.text("'ROLLING_24H'")),
            sa.Column("owned_phone_pool", json_type, nullable=False),
            sa.Column("consecutive_errors", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("auto_paused_reason", sa.Text(), nullable=True),
            sa.Column("last_created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_cancelled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("updated_by", sa.String(length=120), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )

    # 3. haravan_decoy_orders
    if "haravan_decoy_orders" not in existing_tables:
        op.create_table(
            "haravan_decoy_orders",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("haravan_order_id", sa.String(length=64), nullable=False),
            sa.Column("haravan_order_number", sa.String(length=100), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'CREATED'")),
            sa.Column("customer_name", sa.String(length=255), nullable=True),
            sa.Column("customer_phone", sa.String(length=64), nullable=True),
            sa.Column("total_price", sa.Numeric(precision=18, scale=2), nullable=False, server_default=sa.text("0")),
            sa.Column("item_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("inventory_verified_zero_delta", sa.Boolean(), nullable=True),
            sa.Column("cancel_after_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("cancelled_on_haravan_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancel_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("meta_json", json_type, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("haravan_order_id", name="uq_haravan_decoy_orders_haravan_order_id"),
        )
        op.create_index("ix_haravan_decoy_orders_haravan_order_id", "haravan_decoy_orders", ["haravan_order_id"], unique=True)
        op.create_index("ix_haravan_decoy_orders_haravan_order_number", "haravan_decoy_orders", ["haravan_order_number"])
        op.create_index("ix_haravan_decoy_orders_status", "haravan_decoy_orders", ["status"])
        op.create_index("ix_haravan_decoy_orders_status_cancel_after", "haravan_decoy_orders", ["status", "cancel_after_at"])
        op.create_index("ix_haravan_decoy_orders_created_at", "haravan_decoy_orders", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_haravan_decoy_orders_created_at", table_name="haravan_decoy_orders")
    op.drop_index("ix_haravan_decoy_orders_status_cancel_after", table_name="haravan_decoy_orders")
    op.drop_index("ix_haravan_decoy_orders_status", table_name="haravan_decoy_orders")
    op.drop_index("ix_haravan_decoy_orders_haravan_order_number", table_name="haravan_decoy_orders")
    op.drop_index("ix_haravan_decoy_orders_haravan_order_id", table_name="haravan_decoy_orders")
    op.drop_table("haravan_decoy_orders")
    op.drop_table("haravan_decoy_settings")
    op.drop_index("ix_haravan_orders_is_decoy", table_name="haravan_orders")
    op.drop_column("haravan_orders", "is_decoy")
