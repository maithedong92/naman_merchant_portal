"""add_haravan_inventory_sync_tables

Revision ID: i9d0e1f2a3b4
Revises: h8c9d0e1f2a3
Create Date: 2026-12-07 10:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "i9d0e1f2a3b4"
down_revision: Union[str, None] = "h8c9d0e1f2a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_index(
    inspector: sa.Inspector,
    table_name: str,
    index_name: str,
    columns: list[str],
    unique: bool = False,
) -> None:
    existing = {idx["name"] for idx in inspector.get_indexes(table_name)}
    if index_name not in existing:
        op.create_index(index_name, table_name, columns, unique=unique)


def upgrade() -> None:
    """Create haravan_inventory_sync_settings and haravan_variant_mappings idempotently."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("haravan_inventory_sync_settings"):
        op.create_table(
            "haravan_inventory_sync_settings",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("auto_sync_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("stock_source", sa.String(length=32), nullable=False, server_default="ARITO_DIRECT"),
            sa.Column("location_id", sa.BigInteger(), nullable=False, server_default=sa.text("476571")),
            sa.Column("location_name", sa.String(length=120), nullable=False, server_default="Nam An Market"),
            sa.Column(
                "source_store_codes",
                sa.JSON(),
                nullable=False,
                server_default=sa.text('\'["10001","10004","10005","10006","10008"]\''),
            ),
            sa.Column("batch_size", sa.Integer(), nullable=False, server_default=sa.text("100")),
            sa.Column("interval_seconds", sa.Integer(), nullable=False, server_default=sa.text("1800")),
            sa.Column("full_reconcile_hours", sa.Integer(), nullable=False, server_default=sa.text("24")),
            sa.Column("last_catalog_sync_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_stock_sync_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_full_reconcile_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("updated_by", sa.String(length=100), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )

    if not inspector.has_table("haravan_variant_mappings"):
        op.create_table(
            "haravan_variant_mappings",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("haravan_variant_id", sa.BigInteger(), nullable=False),
            sa.Column("haravan_product_id", sa.BigInteger(), nullable=False),
            sa.Column("sku", sa.String(length=100), nullable=False),
            sa.Column("product_id", sa.String(length=36), nullable=True),
            sa.Column("product_title", sa.String(length=500), nullable=True),
            sa.Column("variant_title", sa.String(length=255), nullable=True),
            sa.Column("inventory_management", sa.String(length=50), nullable=True),
            sa.Column("inventory_policy", sa.String(length=50), nullable=True),
            sa.Column("published_scope", sa.String(length=50), nullable=True),
            sa.Column("is_published", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("sync_eligible", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("ineligible_reason", sa.String(length=255), nullable=True),
            sa.Column("last_haravan_qty", sa.Integer(), nullable=True),
            sa.Column("last_pushed_qty", sa.Integer(), nullable=True),
            sa.Column("last_pushed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_sync_status", sa.String(length=30), nullable=True),
            sa.Column("last_sync_error", sa.Text(), nullable=True),
            sa.Column("haravan_updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )

    inspector = sa.inspect(bind)
    _ensure_index(
        inspector,
        "haravan_variant_mappings",
        "ix_haravan_variant_mappings_haravan_variant_id",
        ["haravan_variant_id"],
        unique=True,
    )
    _ensure_index(
        inspector,
        "haravan_variant_mappings",
        "ix_haravan_variant_mappings_haravan_product_id",
        ["haravan_product_id"],
    )
    _ensure_index(
        inspector,
        "haravan_variant_mappings",
        "ix_haravan_variant_mappings_sku",
        ["sku"],
    )
    _ensure_index(
        inspector,
        "haravan_variant_mappings",
        "ix_haravan_variant_mappings_product_id",
        ["product_id"],
    )
    _ensure_index(
        inspector,
        "haravan_variant_mappings",
        "ix_haravan_variant_mappings_sync_eligible",
        ["sync_eligible"],
    )
    _ensure_index(
        inspector,
        "haravan_variant_mappings",
        "ix_haravan_variant_sku_eligible",
        ["sku", "sync_eligible"],
    )
    _ensure_index(
        inspector,
        "haravan_variant_mappings",
        "ix_haravan_variant_product_id",
        ["haravan_product_id"],
    )


def downgrade() -> None:
    """Drop Haravan inventory sync tables in reverse dependency order."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table_name in (
        "haravan_variant_mappings",
        "haravan_inventory_sync_settings",
    ):
        if inspector.has_table(table_name):
            op.drop_table(table_name)
