from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin, generate_uuid


class HaravanInventorySyncSetting(Base, TimestampMixin):
    """Singleton runtime configuration controlling Arito/UMP -> Haravan inventory synchronization."""

    __tablename__ = "haravan_inventory_sync_settings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default="default")
    auto_sync_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    stock_source: Mapped[str] = mapped_column(String(32), default="ARITO_DIRECT", nullable=False)
    location_id: Mapped[int] = mapped_column(BigInteger, default=476571, nullable=False)
    location_name: Mapped[str] = mapped_column(String(120), default="Nam An Market", nullable=False)
    source_store_codes: Mapped[list] = mapped_column(
        JSON,
        default=lambda: ["10001", "10004", "10005", "10006", "10008"],
        nullable=False,
    )
    batch_size: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    interval_seconds: Mapped[int] = mapped_column(Integer, default=1800, nullable=False)
    full_reconcile_hours: Mapped[int] = mapped_column(Integer, default=24, nullable=False)
    last_catalog_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_stock_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_full_reconcile_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)


class HaravanVariantMapping(Base, TimestampMixin):
    """Mapping between Haravan product variants and internal UMP/Arito SKUs for inventory sync."""

    __tablename__ = "haravan_variant_mappings"
    __table_args__ = (
        Index("ix_haravan_variant_sku_eligible", "sku", "sync_eligible"),
        Index("ix_haravan_variant_product_id", "haravan_product_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    haravan_variant_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    haravan_product_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    sku: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    product_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("products.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    product_title: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    variant_title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    inventory_management: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    inventory_policy: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    published_scope: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    is_published: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sync_eligible: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
    ineligible_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    last_haravan_qty: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_pushed_qty: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_pushed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_status: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    last_sync_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    haravan_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
