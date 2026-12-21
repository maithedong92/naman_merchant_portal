from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from sqlalchemy import Boolean, DateTime, Index, Integer, JSON, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin

DEFAULT_QUICK_ORDER_ALLOWED_ROLES = ["SUPER_ADMIN", "CS", "STORE_MANAGER"]


class HaravanCustomer(Base, TimestampMixin):
    """
    Synced customer directory from Haravan Omnichannel + UMP local quick-order customers.
    Used exclusively for fast local Quick Search during Quick Order creation on UMP.
    Decoy customers (created by HaravanDecoyWorker) are flagged `is_decoy=True` and excluded from search.
    """

    __tablename__ = "haravan_customers"
    __table_args__ = (
        Index("ix_haravan_customers_active_phone", "is_decoy", "phone"),
        Index("ix_haravan_customers_active_last_order", "is_decoy", "last_order_at"),
    )

    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    haravan_customer_id: Mapped[Optional[str]] = mapped_column(
        String(64), unique=True, index=True, nullable=True
    )
    phone: Mapped[Optional[str]] = mapped_column(String(32), index=True, nullable=True)
    phone_raw: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), index=True, nullable=True)
    first_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    last_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    full_name: Mapped[str] = mapped_column(String(255), index=True, nullable=False, default="")
    search_text: Mapped[str] = mapped_column(Text, nullable=False, default="")

    default_address: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=True
    )
    addresses: Mapped[List[Dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False, default=list
    )

    orders_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_spent: Mapped[float] = mapped_column(Numeric(18, 2), nullable=False, default=0.0)
    last_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_order_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    last_order_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tags: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    group_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="HARAVAN_API")
    is_decoy: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False, index=True
    )
    haravan_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class HaravanCustomerSyncSetting(Base, TimestampMixin):
    """
    Singleton configuration & state for Haravan customer sync (seed + backfill cursor + incremental)
    and dynamic per-role permission matrix for the Quick Order Float Button on /admin/orders.
    """

    __tablename__ = "haravan_customer_sync_settings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default="default")
    sync_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    backfill_completed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    backfill_last_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    backfill_synced_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    haravan_total_estimate: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_seeded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_incremental_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    quick_order_allowed_roles: Mapped[List[str]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=lambda: list(DEFAULT_QUICK_ORDER_ALLOWED_ROLES),
    )
    updated_by: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
