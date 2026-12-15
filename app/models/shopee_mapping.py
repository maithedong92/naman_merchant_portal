from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin, generate_uuid


class ShopeeSyncSetting(Base, TimestampMixin):
    """Singleton runtime configuration controlling NAM_UMP <-> Shopee Mall (SHOPEE) integration."""

    __tablename__ = "shopee_sync_settings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default="default")
    shop_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    shop_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # User-configurable warehouse & stock routing
    warehouse_mode: Mapped[str] = mapped_column(String(32), default="SINGLE", nullable=False)
    default_location_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source_store_codes: Mapped[list] = mapped_column(
        JSON,
        default=lambda: ["10001", "10004", "10005", "10006", "10008"],
        nullable=False,
    )
    warehouse_store_map: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    stock_source: Mapped[str] = mapped_column(String(32), default="UMP_POSTGRES", nullable=False)
    default_order_store_code: Mapped[str] = mapped_column(String(50), default="10008", nullable=False)

    # Independent live safety flags (all default False = Dry-Run / safe)
    auto_stock_sync_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_price_sync_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    order_sync_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    promo_sync_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    dedupe_haravan_shopee_orders: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Guardrails & intervals
    max_price_drop_percent: Mapped[float] = mapped_column(Float, default=50.0, nullable=False)
    stock_sync_interval_seconds: Mapped[int] = mapped_column(Integer, default=900, nullable=False)

    # Runtime timestamps & diagnostics
    last_catalog_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_stock_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_price_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_order_poll_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)


class ShopeeItemMapping(Base, TimestampMixin):
    """Mapping between Shopee Mall items/models and internal UMP SKUs (isolated from ShopeeMart)."""

    __tablename__ = "shopee_item_mappings"
    __table_args__ = (
        Index("ix_shopee_item_unique", "shop_id", "item_id", "model_id", unique=True),
        Index("ix_shopee_item_matched_sku", "matched_sku", "sync_eligible"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    shop_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    item_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    model_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    item_sku: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    model_sku: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    matched_sku: Mapped[Optional[str]] = mapped_column(String(100), index=True, nullable=True)
    product_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("products.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    item_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    model_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    item_status: Mapped[str] = mapped_column(String(32), default="NORMAL", nullable=False)
    current_shopee_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    current_shopee_stock: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    location_stocks_json: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    has_ongoing_promotion: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    sync_eligible: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
    ineligible_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    last_pushed_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    last_pushed_stock: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_pushed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    last_sync_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    shopee_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
