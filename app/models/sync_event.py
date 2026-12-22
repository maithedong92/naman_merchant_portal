from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import DateTime, Index, Integer, JSON, String, Text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import generate_uuid

_JSON_VARIANT = JSON().with_variant(
    postgresql.JSONB(astext_type=Text()),
    "postgresql",
)


class ChannelSyncEvent(Base):
    """
    Unified outbound synchronization audit trail across all sales platforms
    (ShopeeMart, GrabMart, ShopeeFood, Shopee Mall, Haravan).
    Tracks PRICE, STOCK, NAME, MENU, PROMOTION, AUTOLIST, and PRICE_AUDIT operations
    with deterministic root-cause classification and direct linkage to /system-status incidents.
    """

    __tablename__ = "channel_sync_events"
    __table_args__ = (
        Index("ix_cse_channel_type_created", "channel_code", "sync_type", "created_at"),
        Index("ix_cse_status_created", "status", "created_at"),
        Index("ix_cse_sku_created", "sku", "created_at"),
        Index("ix_cse_error_source_created", "error_source", "created_at"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=generate_uuid
    )
    channel_code: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True,
        comment="SHOPEEMART | GRAB | SHOPEEFOOD | SHOPEE | HARAVAN | POPPIES"
    )
    store_code: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, index=True,
        comment="Mã chi nhánh hoặc shop_id đối tác (10001, 10004, ALL...)"
    )
    sync_type: Mapped[str] = mapped_column(
        String(24), nullable=False, index=True,
        comment="PRICE | STOCK | NAME | MENU | PROMOTION | AUTOLIST | PRICE_AUDIT"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, index=True,
        comment="SUCCESS | PARTIAL | FAILED | BLOCKED"
    )
    error_source: Mapped[Optional[str]] = mapped_column(
        String(40), nullable=True, index=True,
        comment="PLATFORM_PROMO_LOCK | PLATFORM_VALIDATION | PLATFORM_NOT_FOUND | PLATFORM_RATE_LIMIT | PLATFORM_AUTH | UMP_PRICE_GUARD | UMP_ADAPTER_ERROR | ERP_SOURCE_ERROR | NETWORK_ERROR"
    )
    sku: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True,
        comment="SKU chính nếu thao tác đơn lẻ hoặc SKU đầu tiên trong lô lỗi"
    )
    sku_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    success_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    trigger_source: Mapped[str] = mapped_column(
        String(40), default="WORKER", nullable=False,
        comment="POPPIES_DELTA | POPPIES_WEBHOOK | MANUAL | MANUAL_RETRY | WORKER | PRICE_AUDIT | PROMO_SYNC"
    )
    summary_message: Mapped[str] = mapped_column(Text, nullable=False)
    root_cause_detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    items_sample: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(
        _JSON_VARIANT, nullable=True,
        comment="Danh sách tối đa 50 SKU mẫu kèm giá/tồn kỳ vọng vs thực tế và nguồn lỗi"
    )
    incident_id: Mapped[Optional[str]] = mapped_column(
        String(36), nullable=True, index=True,
        comment="ID sự cố tương ứng trong operational_error_logs (/system-status)"
    )
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
        index=True,
    )
