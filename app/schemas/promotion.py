from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import PaginationMeta


class PromotionSettingsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    auto_sync_enabled: bool = False
    grab_enabled: bool = True
    shopeemart_enabled: bool = True
    shopee_mall_enabled: bool = False
    callback_enabled: bool = True
    last_pull_watermark: Optional[str] = None
    last_pull_at: Optional[datetime] = None
    updated_by: Optional[str] = None
    worker_running: bool = False
    worker_last_sync_at: Optional[datetime] = None
    worker_last_error: Optional[str] = None


class PromotionSettingsUpdateRequest(BaseModel):
    auto_sync_enabled: Optional[bool] = None
    grab_enabled: Optional[bool] = None
    shopeemart_enabled: Optional[bool] = None
    shopee_mall_enabled: Optional[bool] = None
    callback_enabled: Optional[bool] = None


class PromotionSyncRequest(BaseModel):
    dry_run: Optional[bool] = Field(
        default=None,
        description="Nếu None sẽ dùng chế độ mặc định hiện tại của hệ thống (auto_sync_enabled).",
    )
    channel_codes: Optional[List[str]] = None
    store_codes: Optional[List[str]] = None
    force: bool = False


class PromotionStopRequest(BaseModel):
    target_status: Literal["PAUSED", "ENDED"] = "PAUSED"
    channel_code: Optional[str] = None
    store_code: Optional[str] = None
    pause_manually: bool = True


class PromotionBatchSyncRequest(BaseModel):
    dry_run: Optional[bool] = None
    channel_code: Optional[str] = None
    rollover_only: bool = False


class ChannelPromotionMappingResponse(BaseModel):
    id: str
    promotion_id: str
    promotion_code: str
    channel_code: str
    store_code: str
    partner_store_id: str
    external_campaign_id: Optional[str] = None
    external_campaign_name: Optional[str] = None
    sync_status: str
    is_dry_run: bool = False
    effective_start_at: Optional[datetime] = None
    effective_end_at: Optional[datetime] = None
    applied_skus: List[str] = Field(default_factory=list)
    conflict_details: List[Dict[str, Any]] = Field(default_factory=list)
    dry_run_payload: Optional[Dict[str, Any]] = None
    last_error: Optional[str] = None
    callback_status: Optional[str] = None
    callback_sent_at: Optional[datetime] = None
    last_synced_at: Optional[datetime] = None


class PoppiesPromotionSummaryItem(BaseModel):
    id: str
    promotion_code: str
    poppies_promotion_id: Optional[str] = None
    name: str
    description: Optional[str] = None
    status: str
    promo_scope: Optional[str] = None
    discount_type: str
    discount_value: Optional[float] = None
    discount_cap: Optional[float] = None
    min_basket_amount: Optional[float] = None
    quota_total: Optional[int] = None
    quota_per_user: Optional[int] = None
    is_consumer_promo: bool = True
    channel_scope: str = "ALL"
    customer_scope: str = "ALL"
    channel_codes: List[str] = Field(default_factory=list)
    branch_codes: List[str] = Field(default_factory=list)
    start_at: Optional[datetime] = None
    end_at: Optional[datetime] = None
    price_unit_basis: str = "ERP_BASE_UNIT"
    items_count: int = 0
    skus_preview: List[str] = Field(default_factory=list)
    is_eligible: bool = False
    ineligible_reason: Optional[str] = None
    sync_paused_manually: bool = False
    last_pulled_at: Optional[datetime] = None
    mappings: List[ChannelPromotionMappingResponse] = Field(default_factory=list)


class PoppiesPromotionDetailResponse(PoppiesPromotionSummaryItem):
    items: List[Dict[str, Any]] = Field(default_factory=list)
    resolved_items: List[Dict[str, Any]] = Field(default_factory=list)
    conditions: Dict[str, Any] = Field(default_factory=dict)
    rewards: Dict[str, Any] = Field(default_factory=dict)
    working_hours: Optional[Dict[str, Any]] = None


class PromotionListResponse(BaseModel):
    items: List[PoppiesPromotionSummaryItem]
    meta: PaginationMeta


class PromotionSummaryResponse(BaseModel):
    settings: PromotionSettingsResponse
    total_promotions: int = 0
    eligible_promotions: int = 0
    ineligible_promotions: int = 0
    mapping_counts: Dict[str, int] = Field(default_factory=dict)
    channel_counts: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    discount_type_counts: Dict[str, int] = Field(default_factory=dict)
