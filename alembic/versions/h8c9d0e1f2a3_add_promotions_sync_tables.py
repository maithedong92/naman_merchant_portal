"""add_promotions_sync_tables

Revision ID: h8c9d0e1f2a3
Revises: g7b8c9d0e1f2
Create Date: 2026-12-03 09:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "h8c9d0e1f2a3"
down_revision: Union[str, None] = "g7b8c9d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_index(inspector: sa.Inspector, table_name: str, index_name: str, columns: list[str], unique: bool = False) -> None:
    existing = {idx["name"] for idx in inspector.get_indexes(table_name)}
    if index_name not in existing:
        op.create_index(index_name, table_name, columns, unique=unique)


def upgrade() -> None:
    """Create promotion_sync_settings, poppies_promotions, and channel_promotion_mappings idempotently."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("promotion_sync_settings"):
        op.create_table(
            "promotion_sync_settings",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("auto_sync_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("grab_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("shopeemart_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("callback_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("last_pull_watermark", sa.String(length=64), nullable=True),
            sa.Column("last_pull_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_by", sa.String(length=100), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )

    if not inspector.has_table("poppies_promotions"):
        op.create_table(
            "poppies_promotions",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("promotion_code", sa.String(length=100), nullable=False),
            sa.Column("poppies_promotion_id", sa.String(length=100), nullable=True),
            sa.Column("name", sa.String(length=500), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=40), nullable=False, server_default="active"),
            sa.Column("promo_scope", sa.String(length=50), nullable=True),
            sa.Column("promo_mechanism", sa.String(length=50), nullable=True),
            sa.Column("discount_type", sa.String(length=50), nullable=False),
            sa.Column("discount_value", sa.Float(), nullable=True),
            sa.Column("discount_cap", sa.Float(), nullable=True),
            sa.Column("min_basket_amount", sa.Float(), nullable=True),
            sa.Column("quota_total", sa.Integer(), nullable=True),
            sa.Column("quota_per_user", sa.Integer(), nullable=True),
            sa.Column("is_consumer_promo", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("channel_scope", sa.String(length=30), nullable=False, server_default="ALL"),
            sa.Column("customer_scope", sa.String(length=40), nullable=False, server_default="ALL"),
            sa.Column("channel_codes", sa.JSON(), nullable=True),
            sa.Column("branch_codes", sa.JSON(), nullable=True),
            sa.Column("start_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("end_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("working_hours", sa.JSON(), nullable=True),
            sa.Column("price_unit_basis", sa.String(length=40), nullable=False, server_default="ERP_BASE_UNIT"),
            sa.Column("items_json", sa.JSON(), nullable=True),
            sa.Column("conditions_json", sa.JSON(), nullable=True),
            sa.Column("rewards_json", sa.JSON(), nullable=True),
            sa.Column("poppies_updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("payload_hash", sa.String(length=64), nullable=True),
            sa.Column("is_eligible", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("ineligible_reason", sa.String(length=255), nullable=True),
            sa.Column("sync_paused_manually", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("last_pulled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "poppies_promotions", "ix_poppies_promotions_promotion_code", ["promotion_code"], unique=True)
    _ensure_index(inspector, "poppies_promotions", "ix_poppies_promotions_status", ["status"])
    _ensure_index(inspector, "poppies_promotions", "ix_poppies_promotions_discount_type", ["discount_type"])
    _ensure_index(inspector, "poppies_promotions", "ix_poppies_promotions_is_eligible", ["is_eligible"])

    if not inspector.has_table("channel_promotion_mappings"):
        op.create_table(
            "channel_promotion_mappings",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("promotion_id", sa.String(length=36), nullable=False),
            sa.Column("promotion_code", sa.String(length=100), nullable=False),
            sa.Column("channel_code", sa.String(length=30), nullable=False),
            sa.Column("store_code", sa.String(length=50), nullable=False),
            sa.Column("partner_store_id", sa.String(length=100), nullable=False),
            sa.Column("external_campaign_id", sa.String(length=120), nullable=True),
            sa.Column("external_campaign_name", sa.String(length=255), nullable=True),
            sa.Column("sync_status", sa.String(length=30), nullable=False, server_default="PENDING"),
            sa.Column("is_dry_run", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("payload_hash", sa.String(length=64), nullable=True),
            sa.Column("effective_start_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("effective_end_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("applied_skus_json", sa.JSON(), nullable=True),
            sa.Column("conflict_details_json", sa.JSON(), nullable=True),
            sa.Column("dry_run_payload_json", sa.JSON(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("callback_status", sa.String(length=30), nullable=True),
            sa.Column("callback_sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["promotion_id"], ["poppies_promotions.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "channel_promotion_mappings", "ix_channel_promo_unique", ["promotion_id", "channel_code", "store_code"], unique=True)
    _ensure_index(inspector, "channel_promotion_mappings", "ix_channel_promotion_mappings_promotion_id", ["promotion_id"])
    _ensure_index(inspector, "channel_promotion_mappings", "ix_channel_promotion_mappings_promotion_code", ["promotion_code"])
    _ensure_index(inspector, "channel_promotion_mappings", "ix_channel_promotion_mappings_channel_code", ["channel_code"])
    _ensure_index(inspector, "channel_promotion_mappings", "ix_channel_promotion_mappings_store_code", ["store_code"])
    _ensure_index(inspector, "channel_promotion_mappings", "ix_channel_promotion_mappings_external_campaign_id", ["external_campaign_id"])
    _ensure_index(inspector, "channel_promotion_mappings", "ix_channel_promotion_mappings_sync_status", ["sync_status"])


def downgrade() -> None:
    """Drop promotion sync tables in reverse dependency order."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table_name in (
        "channel_promotion_mappings",
        "poppies_promotions",
        "promotion_sync_settings",
    ):
        if inspector.has_table(table_name):
            op.drop_table(table_name)
