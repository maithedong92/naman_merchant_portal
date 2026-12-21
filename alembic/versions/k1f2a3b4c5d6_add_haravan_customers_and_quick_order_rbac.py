"""add haravan_customers and quick_order role permissions tables

Revision ID: k1f2a3b4c5d6
Revises: j0e1f2a3b4c5
Create Date: 2026-12-21 15:15:00.000000

"""
import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

logger = logging.getLogger("alembic.runtime.migration")

# revision identifiers, used by Alembic.
revision: str = "k1f2a3b4c5d6"
down_revision: Union[str, None] = "j0e1f2a3b4c5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
    is_pg = bind.dialect.name == "postgresql"
    json_empty_list_default = sa.text("'[]'::jsonb") if is_pg else None

    if "haravan_customers" not in existing_tables:
        op.create_table(
            "haravan_customers",
            sa.Column("id", sa.String(length=80), nullable=False),
            sa.Column("haravan_customer_id", sa.String(length=64), nullable=True),
            sa.Column("phone", sa.String(length=32), nullable=True),
            sa.Column("phone_raw", sa.String(length=64), nullable=True),
            sa.Column("email", sa.String(length=255), nullable=True),
            sa.Column("first_name", sa.String(length=120), nullable=True),
            sa.Column("last_name", sa.String(length=120), nullable=True),
            sa.Column("full_name", sa.String(length=255), nullable=False, server_default=sa.text("''")),
            sa.Column("search_text", sa.Text(), nullable=False, server_default=sa.text("''")),
            sa.Column("default_address", json_type, nullable=True),
            sa.Column("addresses", json_type, nullable=False, server_default=json_empty_list_default),
            sa.Column("orders_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("total_spent", sa.Numeric(precision=18, scale=2), nullable=False, server_default=sa.text("0")),
            sa.Column("last_order_id", sa.String(length=64), nullable=True),
            sa.Column("last_order_name", sa.String(length=100), nullable=True),
            sa.Column("last_order_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("tags", sa.Text(), nullable=True),
            sa.Column("group_name", sa.String(length=120), nullable=True),
            sa.Column("source", sa.String(length=32), nullable=False, server_default=sa.text("'HARAVAN_API'")),
            sa.Column("is_decoy", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("haravan_updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("synced_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_haravan_customers_haravan_customer_id", "haravan_customers", ["haravan_customer_id"], unique=True)
        op.create_index("ix_haravan_customers_phone", "haravan_customers", ["phone"])
        op.create_index("ix_haravan_customers_active_phone", "haravan_customers", ["is_decoy", "phone"])

    if is_pg:
        op.execute(
            sa.text(
                "CREATE INDEX IF NOT EXISTS ix_haravan_customers_active_order_rank "
                "ON haravan_customers (last_order_at DESC NULLS LAST, orders_count DESC, updated_at DESC) "
                "WHERE is_decoy = false"
            )
        )
        has_pg_trgm = False
        try:
            has_pg_trgm = bool(
                bind.execute(sa.text("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")).scalar()
            )
        except Exception as ext_chk_exc:
            logger.warning("Could not check pg_trgm extension status: %s", ext_chk_exc)

        if not has_pg_trgm:
            try:
                with bind.begin_nested():
                    op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
                    has_pg_trgm = True
            except Exception as ext_exc:
                logger.warning(
                    "CREATE EXTENSION pg_trgm failed (non-superuser role?); skipping GIN trigram index if unavailable: %s",
                    ext_exc,
                )

        if has_pg_trgm:
            try:
                with bind.begin_nested():
                    op.execute(
                        sa.text(
                            "CREATE INDEX IF NOT EXISTS ix_haravan_customers_search_text_trgm "
                            "ON haravan_customers USING gin (search_text gin_trgm_ops) "
                            "WHERE is_decoy = false"
                        )
                    )
            except Exception as gin_exc:
                logger.warning("Could not create ix_haravan_customers_search_text_trgm: %s", gin_exc)

        if "haravan_decoy_orders" in existing_tables:
            op.execute(
                sa.text(
                    "CREATE INDEX IF NOT EXISTS ix_haravan_decoy_orders_customer_phone "
                    "ON haravan_decoy_orders (customer_phone) "
                    "WHERE customer_phone IS NOT NULL"
                )
            )
        if "haravan_orders" in existing_tables:
            op.execute(
                sa.text(
                    "CREATE INDEX IF NOT EXISTS ix_haravan_orders_decoy_phone "
                    "ON haravan_orders (customer_phone) "
                    "WHERE is_decoy = true AND customer_phone IS NOT NULL"
                )
            )

    if "haravan_customer_sync_settings" not in existing_tables:
        op.create_table(
            "haravan_customer_sync_settings",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("sync_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("backfill_completed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("backfill_last_id", sa.String(length=64), nullable=True),
            sa.Column("backfill_synced_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("haravan_total_estimate", sa.Integer(), nullable=True),
            sa.Column("last_seeded_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_incremental_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("quick_order_allowed_roles", json_type, nullable=False, server_default=json_empty_list_default),
            sa.Column("updated_by", sa.String(length=120), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    if is_pg:
        if "haravan_orders" in existing_tables:
            op.execute(sa.text("DROP INDEX IF EXISTS ix_haravan_orders_decoy_phone"))
        if "haravan_decoy_orders" in existing_tables:
            op.execute(sa.text("DROP INDEX IF EXISTS ix_haravan_decoy_orders_customer_phone"))

    if "haravan_customer_sync_settings" in existing_tables:
        op.drop_table("haravan_customer_sync_settings")
    if "haravan_customers" in existing_tables:
        op.drop_table("haravan_customers")
