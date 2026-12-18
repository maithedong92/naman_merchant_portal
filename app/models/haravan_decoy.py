from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import Boolean, DateTime, Index, Integer, JSON, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin, generate_uuid


class HaravanDecoySetting(Base, TimestampMixin):
    """
    Singleton configuration row (`id='default'`) controlling the Haravan Anti-Leak
    Decoy Order generator & next-day Haravan cancellation worker.

    Defaults to `enabled=False, dry_run=True` (safe paused state on deploy).
    Phone numbers in live mode are strictly restricted to `owned_phone_pool`
    provided by SuperAdmin.
    """

    __tablename__ = "haravan_decoy_settings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default="default")
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    dry_run: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    daily_target: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1000, server_default="1000"
    )
    cancel_delay_hours: Mapped[int] = mapped_column(
        Integer, nullable=False, default=24, server_default="24"
    )
    cancel_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="ROLLING_24H",
        server_default="ROLLING_24H",
        comment="ROLLING_24H (cancel evenly 24h after creation) or NEXT_DAY_ICT",
    )
    owned_phone_pool: Mapped[List[str]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=list,
        comment="SuperAdmin-supplied list of owned/trap phone numbers used for decoy orders",
    )
    consecutive_errors: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    auto_paused_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_cancelled_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)


class HaravanDecoyOrder(Base, TimestampMixin):
    """
    Internal PostgreSQL registry of every decoy order created by UMP on Haravan.
    Allows UMP to identify, auto-cancel internally, and exclude decoy orders from
    operational UI & reporting purely by `haravan_order_id` without putting any
    distinguishable tag or note on Haravan itself.
    """

    __tablename__ = "haravan_decoy_orders"
    __table_args__ = (
        Index("ix_haravan_decoy_orders_status_cancel_after", "status", "cancel_after_at"),
        Index("ix_haravan_decoy_orders_created_at", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    haravan_order_id: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    haravan_order_number: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="CREATED",
        index=True,
        comment="CREATED, CANCELLED_ON_HARAVAN, CANCEL_FAILED, DRY_RUN",
    )
    customer_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    customer_phone: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    total_price: Mapped[float] = mapped_column(Numeric(18, 2), nullable=False, default=0.0)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inventory_verified_zero_delta: Mapped[Optional[bool]] = mapped_column(
        Boolean, nullable=True
    )
    cancel_after_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    cancelled_on_haravan_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancel_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    meta_json: Mapped[Dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False, default=dict
    )
