from typing import Any, Dict, Optional

from sqlalchemy import JSON, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin, generate_uuid


class BackupConfig(Base, TimestampMixin):
    """Encrypted configuration store for backup tiers (e.g., Google Drive Offsite OAuth)."""

    __tablename__ = "backup_configs"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=generate_uuid
    )
    config_key: Mapped[str] = mapped_column(
        String(100),
        unique=True,
        index=True,
        nullable=False,
        comment="Khóa cấu hình backup (VD: backup_gdrive_config)",
    )
    value_json: Mapped[Dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=dict,
        comment="Cấu hình dạng JSON (các trường secret được mã hóa Fernet enc:v1:...)",
    )
    updated_by: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
        comment="Tài khoản SuperAdmin cập nhật gần nhất",
    )
