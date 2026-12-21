"""add backup_configs table for 2-tier backup monitor

Revision ID: l2a3b4c5d6e7
Revises: k1f2a3b4c5d6
Create Date: 2026-12-21 20:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "l2a3b4c5d6e7"
down_revision: Union[str, None] = "k1f2a3b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    json_type = sa.JSON().with_variant(
        postgresql.JSONB(astext_type=sa.Text()), "postgresql"
    )
    is_pg = bind.dialect.name == "postgresql"
    json_empty_obj_default = sa.text("'{}'::jsonb") if is_pg else None

    if "backup_configs" not in existing_tables:
        op.create_table(
            "backup_configs",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("config_key", sa.String(length=100), nullable=False),
            sa.Column(
                "value_json",
                json_type,
                nullable=False,
                server_default=json_empty_obj_default,
            ),
            sa.Column("updated_by", sa.String(length=100), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_backup_configs_config_key",
            "backup_configs",
            ["config_key"],
            unique=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "backup_configs" in existing_tables:
        op.drop_index("ix_backup_configs_config_key", table_name="backup_configs")
        op.drop_table("backup_configs")
