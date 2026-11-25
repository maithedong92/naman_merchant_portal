"""add_channel_custom_names

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-11-25 12:25:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f6a7b8c9d0e1'
down_revision: Union[str, None] = 'e5f6a7b8c9d0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add bilingual channel custom name columns and widen channels.code to 64 chars."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("channel_product_mappings"):
        existing_cols = {c["name"] for c in inspector.get_columns("channel_product_mappings")}
        if "custom_name_vi" not in existing_cols:
            op.add_column(
                "channel_product_mappings",
                sa.Column(
                    "custom_name_vi",
                    sa.String(length=255),
                    nullable=True,
                    comment="Channel-specific custom Vietnamese product name",
                ),
            )
        if "custom_name_en" not in existing_cols:
            op.add_column(
                "channel_product_mappings",
                sa.Column(
                    "custom_name_en",
                    sa.String(length=255),
                    nullable=True,
                    comment="Channel-specific custom English product name",
                ),
            )

    if bind.dialect.name == "postgresql" and inspector.has_table("channels"):
        ch_cols = {c["name"]: c for c in inspector.get_columns("channels")}
        code_col = ch_cols.get("code")
        cur_len = getattr(code_col.get("type"), "length", None) if code_col else None
        if cur_len is None or cur_len < 64:
            op.alter_column(
                "channels",
                "code",
                existing_type=sa.String(length=cur_len or 50),
                type_=sa.String(length=64),
                existing_nullable=False,
            )


def downgrade() -> None:
    """Drop bilingual channel custom name columns if present."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("channel_product_mappings"):
        existing_cols = {c["name"] for c in inspector.get_columns("channel_product_mappings")}
        if "custom_name_en" in existing_cols:
            op.drop_column("channel_product_mappings", "custom_name_en")
        if "custom_name_vi" in existing_cols:
            op.drop_column("channel_product_mappings", "custom_name_vi")
