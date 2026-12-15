from datetime import datetime
from typing import List, Optional
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import TimestampMixin, generate_uuid


class PromotionSyncSetting(Base, TimestampMixin):
    """Singleton runtime configuration controlling Poppies -> channel promotion synchronization."""

    __tablename__ = "promotion_sync_settings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default="default")
    auto_sync_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    grab_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    shopeemart_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    shopee_mall_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    callback_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_pull_watermark: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_pull_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)


class PoppiesPromotion(Base, TimestampMixin):
    """Normalized snapshot of a Poppies ERP promotion fetched via `/api/v1/ump/promotions`."""

    __tablename__ = "poppies_promotions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    promotion_code: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    poppies_promotion_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(40), index=True, nullable=False, default="active")
    promo_scope: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    promo_mechanism: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    discount_type: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    discount_value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    discount_cap: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    min_basket_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    quota_total: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    quota_per_user: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    is_consumer_promo: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    channel_scope: Mapped[str] = mapped_column(String(30), default="ALL", nullable=False)
    customer_scope: Mapped[str] = mapped_column(String(40), default="ALL", nullable=False)
    channel_codes: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    branch_codes: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    start_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    end_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    working_hours: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    price_unit_basis: Mapped[str] = mapped_column(String(40), default="ERP_BASE_UNIT", nullable=False)
    items_json: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    conditions_json: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    rewards_json: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    poppies_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    payload_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    is_eligible: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    ineligible_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    sync_paused_manually: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_pulled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    channel_mappings: Mapped[List["ChannelPromotionMapping"]] = relationship(
        "ChannelPromotionMapping",
        back_populates="promotion",
        cascade="all, delete-orphan",
    )


class ChannelPromotionMapping(Base, TimestampMixin):
    """Per-channel, per-store campaign/discount mapping managed exclusively by NAM_UMP."""

    __tablename__ = "channel_promotion_mappings"
    __table_args__ = (
        Index("ix_channel_promo_unique", "promotion_id", "channel_code", "store_code", unique=True),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    promotion_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("poppies_promotions.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    promotion_code: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    channel_code: Mapped[str] = mapped_column(String(30), index=True, nullable=False)
    store_code: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    partner_store_id: Mapped[str] = mapped_column(String(100), nullable=False)
    external_campaign_id: Mapped[Optional[str]] = mapped_column(String(120), index=True, nullable=True)
    external_campaign_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    sync_status: Mapped[str] = mapped_column(String(30), index=True, nullable=False, default="PENDING")
    is_dry_run: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    payload_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    effective_start_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    effective_end_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    applied_skus_json: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    conflict_details_json: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    dry_run_payload_json: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    callback_status: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    callback_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    promotion: Mapped["PoppiesPromotion"] = relationship(
        "PoppiesPromotion",
        back_populates="channel_mappings",
    )
