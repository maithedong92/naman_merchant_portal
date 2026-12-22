from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import TimestampMixin, generate_uuid

_JSON_VARIANT = JSON().with_variant(
    postgresql.JSONB(astext_type=Text()),
    "postgresql",
)


class Role(Base, TimestampMixin):
    """Canonical RBAC v2 role definition (1 role per user)."""

    __tablename__ = "roles"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=generate_uuid
    )
    code: Mapped[str] = mapped_column(
        String(40), unique=True, nullable=False, index=True,
        comment="Mã vai trò chuẩn RBAC v2 (SUPER_ADMIN, HEAD_OFFICE_MANAGER, ...)"
    )
    name_vi: Mapped[str] = mapped_column(
        String(100), nullable=False,
        comment="Tên hiển thị tiếng Việt"
    )
    description_vi: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True,
        comment="Mô tả chi tiết vai trò và phạm vi"
    )
    role_rank: Mapped[int] = mapped_column(
        Integer, nullable=False,
        comment="Thứ bậc phân cấp (SUPER_ADMIN=100 > HEAD_OFFICE_MANAGER=80 > ... > STORE_STAFF=20)"
    )
    allowed_scopes: Mapped[List[str]] = mapped_column(
        _JSON_VARIANT, nullable=False, default=list,
        comment="Danh sách store_scope hợp lệ cho vai trò này"
    )
    is_system: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False,
        comment="Vai trò hệ thống được seed sẵn"
    )
    is_immutable: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False,
        comment="Khóa cứng không cho sửa/xóa (SUPER_ADMIN)"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False,
        comment="Trạng thái kích hoạt vai trò (CLUSTER_MANAGER/MARKETING_OPS tắt ở Phase 1-3A)"
    )
    default_route: Mapped[str] = mapped_column(
        String(100), default="/admin", server_default="/admin", nullable=False,
        comment="Đường dẫn mặc định sau đăng nhập"
    )

    permissions = relationship(
        "RolePermission",
        back_populates="role",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    route_permissions = relationship(
        "RoleRoutePermission",
        back_populates="role",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class RolePermission(Base):
    """Granted business capabilities for a Role (row presence = granted)."""

    __tablename__ = "role_permissions"

    role_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("roles.id", ondelete="CASCADE"),
        primary_key=True,
    )
    permission_key: Mapped[str] = mapped_column(
        String(64),
        primary_key=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    role = relationship("Role", back_populates="permissions")


class RoleRoutePermission(Base):
    """Explicit role-level web route access override (row presence overrides default_cap)."""

    __tablename__ = "role_route_permissions"

    role_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("roles.id", ondelete="CASCADE"),
        primary_key=True,
    )
    route_key: Mapped[str] = mapped_column(
        String(64),
        primary_key=True,
    )
    is_allowed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    role = relationship("Role", back_populates="route_permissions")


class UserRouteOverride(Base):
    """Per-user web route access override (`ALLOW` or `DENY`), taking precedence over Role defaults."""

    __tablename__ = "user_route_overrides"

    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    route_key: Mapped[str] = mapped_column(
        String(64),
        primary_key=True,
    )
    effect: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        comment="ALLOW | DENY",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_by: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    user = relationship(
        "User",
        foreign_keys=[user_id],
        back_populates="route_overrides",
    )


class UserStore(Base):
    """Explicit user-to-store scope assignment with single primary store invariant."""

    __tablename__ = "user_stores"
    __table_args__ = (
        Index(
            "uq_user_stores_one_primary",
            "user_id",
            unique=True,
            postgresql_where=text("is_primary = TRUE"),
            sqlite_where=text("is_primary = 1"),
        ),
    )

    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    store_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("stores.id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    )
    is_primary: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False,
        comment="Chi nhánh chính của nhân sự (tối đa 1 per user)"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    created_by: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    user = relationship(
        "User",
        foreign_keys=[user_id],
        back_populates="assigned_stores",
    )
    store = relationship(
        "Store",
        foreign_keys=[store_id],
        lazy="selectin",
    )


class RbacAuditLog(Base):
    """Atomic forensic audit trail for RBAC, scope, role, and Poppies quarantine mutations."""

    __tablename__ = "rbac_audit_logs"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=generate_uuid
    )
    actor_user_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    actor_username: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True
    )
    target_type: Mapped[str] = mapped_column(
        String(16), nullable=False,
        comment="USER | ROLE | BULK"
    )
    target_id: Mapped[str] = mapped_column(
        String(36), nullable=False, index=True
    )
    target_label: Mapped[Optional[str]] = mapped_column(
        String(120), nullable=True
    )
    action: Mapped[str] = mapped_column(
        String(50), nullable=False
    )
    before_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        _JSON_VARIANT, nullable=True
    )
    after_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        _JSON_VARIANT, nullable=True
    )
    reason: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True
    )
    ip_address: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )
    user_agent: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
        index=True,
    )
