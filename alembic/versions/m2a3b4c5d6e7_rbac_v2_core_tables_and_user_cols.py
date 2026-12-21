"""rbac v2 core tables and user columns

Revision ID: m2a3b4c5d6e7
Revises: k1f2a3b4c5d6
Create Date: 2026-12-21 18:30:00.000000

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite

from app.core.rbac import ROLE_PRESETS, deterministic_role_id

# revision identifiers, used by Alembic.
revision: str = "m2a3b4c5d6e7"
down_revision: Union[str, None] = "k1f2a3b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _json_type():
    return sa.JSON().with_variant(
        postgresql.JSONB(astext_type=sa.Text()),
        "postgresql",
    )


def _seed_rbac_tables(bind) -> None:
    """Idempotently seed 8 canonical roles and their initial role_permissions."""
    now_utc = datetime.now(timezone.utc)
    is_pg = bind.dialect.name == "postgresql"

    roles_table = sa.table(
        "roles",
        sa.column("id", sa.String(36)),
        sa.column("code", sa.String(40)),
        sa.column("name_vi", sa.String(100)),
        sa.column("description_vi", sa.Text()),
        sa.column("role_rank", sa.Integer()),
        sa.column("allowed_scopes", _json_type()),
        sa.column("is_system", sa.Boolean()),
        sa.column("is_immutable", sa.Boolean()),
        sa.column("is_active", sa.Boolean()),
        sa.column("default_route", sa.String(100)),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    perms_table = sa.table(
        "role_permissions",
        sa.column("role_id", sa.String(36)),
        sa.column("permission_key", sa.String(64)),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )

    existing_rows = bind.execute(sa.text("SELECT code, id FROM roles")).fetchall()
    existing_by_code = {row[0]: row[1] for row in existing_rows}

    for preset in ROLE_PRESETS:
        if preset.code in existing_by_code:
            continue
        rid = deterministic_role_id(preset.code)
        role_values = {
            "id": rid,
            "code": preset.code,
            "name_vi": preset.name_vi,
            "description_vi": preset.description_vi,
            "role_rank": preset.role_rank,
            "allowed_scopes": list(preset.allowed_scopes),
            "is_system": preset.is_system,
            "is_immutable": preset.is_immutable,
            "is_active": preset.is_active,
            "default_route": preset.default_route,
            "created_at": now_utc,
            "updated_at": now_utc,
        }
        if is_pg:
            bind.execute(
                postgresql.insert(roles_table)
                .values(**role_values)
                .on_conflict_do_nothing(index_elements=["code"])
            )
        else:
            bind.execute(
                sqlite.insert(roles_table)
                .values(**role_values)
                .on_conflict_do_nothing(index_elements=["code"])
            )

        for perm_key in sorted(preset.permissions):
            perm_values = {
                "role_id": rid,
                "permission_key": perm_key,
                "created_at": now_utc,
            }
            if is_pg:
                bind.execute(
                    postgresql.insert(perms_table)
                    .values(**perm_values)
                    .on_conflict_do_nothing(index_elements=["role_id", "permission_key"])
                )
            else:
                bind.execute(
                    sqlite.insert(perms_table)
                    .values(**perm_values)
                    .on_conflict_do_nothing(index_elements=["role_id", "permission_key"])
                )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"
    json_type = _json_type()

    if is_pg:
        op.execute(sa.text("SET LOCAL lock_timeout = '5s'"))

    # 1. roles
    if "roles" not in existing_tables:
        op.create_table(
            "roles",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("code", sa.String(length=40), nullable=False),
            sa.Column("name_vi", sa.String(length=100), nullable=False),
            sa.Column("description_vi", sa.Text(), nullable=True),
            sa.Column("role_rank", sa.Integer(), nullable=False),
            sa.Column("allowed_scopes", json_type, nullable=False),
            sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("is_immutable", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("default_route", sa.String(length=100), nullable=False, server_default="/admin"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_roles_code", "roles", ["code"], unique=True)

    # 2. role_permissions
    if "role_permissions" not in existing_tables:
        op.create_table(
            "role_permissions",
            sa.Column("role_id", sa.String(length=36), nullable=False),
            sa.Column("permission_key", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["role_id"], ["roles.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("role_id", "permission_key"),
        )

    # 3. user_stores
    if "user_stores" not in existing_tables:
        op.create_table(
            "user_stores",
            sa.Column("user_id", sa.String(length=36), nullable=False),
            sa.Column("store_id", sa.String(length=36), nullable=False),
            sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_by", sa.String(length=36), nullable=True),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["store_id"], ["stores.id"], ondelete="RESTRICT"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("user_id", "store_id"),
        )
        op.create_index("ix_user_stores_store_id", "user_stores", ["store_id"], unique=False)
        if is_pg:
            op.create_index(
                "uq_user_stores_one_primary",
                "user_stores",
                ["user_id"],
                unique=True,
                postgresql_where=sa.text("is_primary = TRUE"),
            )
        else:
            op.create_index(
                "uq_user_stores_one_primary",
                "user_stores",
                ["user_id"],
                unique=True,
                sqlite_where=sa.text("is_primary = 1"),
            )

    # 4. rbac_audit_logs
    if "rbac_audit_logs" not in existing_tables:
        op.create_table(
            "rbac_audit_logs",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("actor_user_id", sa.String(length=36), nullable=True),
            sa.Column("actor_username", sa.String(length=100), nullable=True),
            sa.Column("target_type", sa.String(length=16), nullable=False),
            sa.Column("target_id", sa.String(length=36), nullable=False),
            sa.Column("target_label", sa.String(length=120), nullable=True),
            sa.Column("action", sa.String(length=50), nullable=False),
            sa.Column("before_json", json_type, nullable=True),
            sa.Column("after_json", json_type, nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("ip_address", sa.String(length=64), nullable=True),
            sa.Column("user_agent", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_rbac_audit_logs_actor_user_id", "rbac_audit_logs", ["actor_user_id"], unique=False)
        op.create_index("ix_rbac_audit_logs_target_id", "rbac_audit_logs", ["target_id"], unique=False)
        op.create_index("ix_rbac_audit_logs_created_at", "rbac_audit_logs", ["created_at"], unique=False)

    # 5. Add 6 RBAC v2 columns to users
    existing_user_cols = {c["name"] for c in inspector.get_columns("users")}
    existing_user_fks = {fk.get("name") for fk in inspector.get_foreign_keys("users")}
    existing_user_checks = {ck.get("name") for ck in inspector.get_check_constraints("users")}
    existing_user_indexes = {ix.get("name") for ix in inspector.get_indexes("users")}

    if is_pg:
        if "role_id" not in existing_user_cols:
            op.add_column("users", sa.Column("role_id", sa.String(length=36), nullable=True))
        if "fk_users_role_id_roles" not in existing_user_fks:
            op.create_foreign_key(
                "fk_users_role_id_roles",
                "users",
                "roles",
                ["role_id"],
                ["id"],
                ondelete="SET NULL",
            )
        if "ix_users_role_id" not in existing_user_indexes:
            op.create_index("ix_users_role_id", "users", ["role_id"], unique=False)

        if "store_scope" not in existing_user_cols:
            op.add_column(
                "users",
                sa.Column("store_scope", sa.String(length=20), nullable=False, server_default="UNASSIGNED"),
            )
        if "ck_users_store_scope" not in existing_user_checks:
            op.create_check_constraint(
                "ck_users_store_scope",
                "users",
                "store_scope IN ('ALL_STORES', 'SELECTED_STORES', 'UNASSIGNED')",
            )

        if "auth_source" not in existing_user_cols:
            op.add_column(
                "users",
                sa.Column("auth_source", sa.String(length=20), nullable=False, server_default="LOCAL"),
            )
        if "ck_users_auth_source" not in existing_user_checks:
            op.create_check_constraint(
                "ck_users_auth_source",
                "users",
                "auth_source IN ('POPPIES_SYNCED', 'LOCAL')",
            )

        if "authz_version" not in existing_user_cols:
            op.add_column(
                "users",
                sa.Column("authz_version", sa.Integer(), nullable=False, server_default="1"),
            )
        if "needs_scope_review" not in existing_user_cols:
            op.add_column(
                "users",
                sa.Column("needs_scope_review", sa.Boolean(), nullable=False, server_default=sa.false()),
            )
        if "assignment_note" not in existing_user_cols:
            op.add_column(
                "users",
                sa.Column("assignment_note", sa.String(length=255), nullable=True),
            )
    else:
        with op.batch_alter_table("users") as batch_op:
            if "role_id" not in existing_user_cols:
                batch_op.add_column(sa.Column("role_id", sa.String(length=36), nullable=True))
                batch_op.create_foreign_key(
                    "fk_users_role_id_roles",
                    "roles",
                    ["role_id"],
                    ["id"],
                    ondelete="SET NULL",
                )
                batch_op.create_index("ix_users_role_id", ["role_id"], unique=False)
            if "store_scope" not in existing_user_cols:
                batch_op.add_column(
                    sa.Column("store_scope", sa.String(length=20), nullable=False, server_default="UNASSIGNED")
                )
                batch_op.create_check_constraint(
                    "ck_users_store_scope",
                    "store_scope IN ('ALL_STORES', 'SELECTED_STORES', 'UNASSIGNED')",
                )
            if "auth_source" not in existing_user_cols:
                batch_op.add_column(
                    sa.Column("auth_source", sa.String(length=20), nullable=False, server_default="LOCAL")
                )
                batch_op.create_check_constraint(
                    "ck_users_auth_source",
                    "auth_source IN ('POPPIES_SYNCED', 'LOCAL')",
                )
            if "authz_version" not in existing_user_cols:
                batch_op.add_column(
                    sa.Column("authz_version", sa.Integer(), nullable=False, server_default="1")
                )
            if "needs_scope_review" not in existing_user_cols:
                batch_op.add_column(
                    sa.Column("needs_scope_review", sa.Boolean(), nullable=False, server_default=sa.false())
                )
            if "assignment_note" not in existing_user_cols:
                batch_op.add_column(
                    sa.Column("assignment_note", sa.String(length=255), nullable=True)
                )

    # 6. Idempotent seed of 8 roles + role_permissions
    _seed_rbac_tables(bind)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    if is_pg:
        op.execute(sa.text("SET LOCAL lock_timeout = '5s'"))

    if "users" in existing_tables:
        existing_user_cols = {c["name"] for c in inspector.get_columns("users")}
        existing_user_fks = {fk.get("name") for fk in inspector.get_foreign_keys("users")}
        existing_user_checks = {ck.get("name") for ck in inspector.get_check_constraints("users")}
        existing_user_indexes = {ix.get("name") for ix in inspector.get_indexes("users")}

        if is_pg:
            if "assignment_note" in existing_user_cols:
                op.drop_column("users", "assignment_note")
            if "needs_scope_review" in existing_user_cols:
                op.drop_column("users", "needs_scope_review")
            if "authz_version" in existing_user_cols:
                op.drop_column("users", "authz_version")
            if "ck_users_auth_source" in existing_user_checks:
                op.drop_constraint("ck_users_auth_source", "users", type_="check")
            if "auth_source" in existing_user_cols:
                op.drop_column("users", "auth_source")
            if "ck_users_store_scope" in existing_user_checks:
                op.drop_constraint("ck_users_store_scope", "users", type_="check")
            if "store_scope" in existing_user_cols:
                op.drop_column("users", "store_scope")
            if "ix_users_role_id" in existing_user_indexes:
                op.drop_index("ix_users_role_id", table_name="users")
            if "fk_users_role_id_roles" in existing_user_fks:
                op.drop_constraint("fk_users_role_id_roles", "users", type_="foreignkey")
            if "role_id" in existing_user_cols:
                op.drop_column("users", "role_id")
        else:
            with op.batch_alter_table("users") as batch_op:
                if "assignment_note" in existing_user_cols:
                    batch_op.drop_column("assignment_note")
                if "needs_scope_review" in existing_user_cols:
                    batch_op.drop_column("needs_scope_review")
                if "authz_version" in existing_user_cols:
                    batch_op.drop_column("authz_version")
                if "ck_users_auth_source" in existing_user_checks:
                    batch_op.drop_constraint("ck_users_auth_source", type_="check")
                if "auth_source" in existing_user_cols:
                    batch_op.drop_column("auth_source")
                if "ck_users_store_scope" in existing_user_checks:
                    batch_op.drop_constraint("ck_users_store_scope", type_="check")
                if "store_scope" in existing_user_cols:
                    batch_op.drop_column("store_scope")
                if "ix_users_role_id" in existing_user_indexes:
                    batch_op.drop_index("ix_users_role_id")
                if "fk_users_role_id_roles" in existing_user_fks:
                    batch_op.drop_constraint("fk_users_role_id_roles", type_="foreignkey")
                if "role_id" in existing_user_cols:
                    batch_op.drop_column("role_id")

    if "rbac_audit_logs" in existing_tables:
        op.drop_table("rbac_audit_logs")
    if "user_stores" in existing_tables:
        op.drop_table("user_stores")
    if "role_permissions" in existing_tables:
        op.drop_table("role_permissions")
    if "roles" in existing_tables:
        op.drop_table("roles")
