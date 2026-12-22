"""add route permissions and per-user route overrides tables

Revision ID: n2a3b4c5d6e7
Revises: m2a3b4c5d6e7
Create Date: 2026-12-22 10:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "n2a3b4c5d6e7"
down_revision: Union[str, None] = "m2a3b4c5d6e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "role_route_permissions" not in existing_tables:
        op.create_table(
            "role_route_permissions",
            sa.Column(
                "role_id",
                sa.String(length=36),
                sa.ForeignKey("roles.id", ondelete="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column("route_key", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column(
                "is_allowed",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )
        op.create_index(
            "ix_role_route_permissions_route_key",
            "role_route_permissions",
            ["route_key"],
        )

    if "user_route_overrides" not in existing_tables:
        op.create_table(
            "user_route_overrides",
            sa.Column(
                "user_id",
                sa.String(length=36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column("route_key", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column("effect", sa.String(length=10), nullable=False),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_by",
                sa.String(length=36),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.CheckConstraint(
                "effect IN ('ALLOW', 'DENY')",
                name="ck_user_route_overrides_effect",
            ),
        )
        op.create_index(
            "ix_user_route_overrides_route_key",
            "user_route_overrides",
            ["route_key"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "user_route_overrides" in existing_tables:
        op.drop_index("ix_user_route_overrides_route_key", table_name="user_route_overrides")
        op.drop_table("user_route_overrides")

    if "role_route_permissions" in existing_tables:
        op.drop_index("ix_role_route_permissions_route_key", table_name="role_route_permissions")
        op.drop_table("role_route_permissions")
