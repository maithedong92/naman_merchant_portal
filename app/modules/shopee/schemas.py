from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class ShopeeCredentialsUpdateRequest(BaseModel):
    partner_id: str = Field(..., min_length=1, max_length=64)
    partner_key: str = Field(..., min_length=8, max_length=256)
    shop_id: Optional[str] = Field(None, max_length=64)
    base_url: Optional[str] = Field(None, max_length=255)


class ShopeeSyncSettingsUpdateRequest(BaseModel):
    shop_id: Optional[str] = None
    warehouse_mode: Optional[Literal["SINGLE", "MULTI_WAREHOUSE"]] = None
    default_location_id: Optional[str] = None
    source_store_codes: Optional[List[str]] = None
    warehouse_store_map: Optional[Dict[str, str]] = None
    stock_source: Optional[Literal["UMP_POSTGRES", "ARITO_DIRECT"]] = None
    default_order_store_code: Optional[str] = None
    auto_stock_sync_enabled: Optional[bool] = None
    auto_price_sync_enabled: Optional[bool] = None
    order_sync_enabled: Optional[bool] = None
    promo_sync_enabled: Optional[bool] = None
    dedupe_haravan_shopee_orders: Optional[bool] = None
    max_price_drop_percent: Optional[float] = Field(None, ge=5.0, le=90.0)
    stock_sync_interval_seconds: Optional[int] = Field(None, ge=300, le=86400)


class ShopeeSyncRunRequest(BaseModel):
    dry_run: Optional[bool] = True
    skus: Optional[List[str]] = None
    force_all: bool = False
    bypass_drop_guard: bool = False


class ShopeeOrderCancelRequest(BaseModel):
    reason: str = Field("OUT_OF_STOCK", description="Shopee cancel reason code")
    item_list: Optional[List[Dict[str, Any]]] = None


class ShopeeBuyerCancelDecisionRequest(BaseModel):
    operation: Literal["ACCEPT", "REJECT"] = "ACCEPT"


class ShopeeOrderReassignStoreRequest(BaseModel):
    store_code: str = Field(..., min_length=1, max_length=50)
    note: Optional[str] = Field(None, max_length=500)


class ShopeeAuthUrlResponse(BaseModel):
    auth_url: str
    redirect_url: str
    partner_id: str
    is_live_credentials: bool


class ShopeeStatusResponse(BaseModel):
    channel_code: str = "SHOPEE"
    is_configured: bool
    connected: bool
    partner_id: str
    base_url: str
    shop_id: Optional[str] = None
    shop_name: Optional[str] = None
    token_expires_at: Optional[datetime] = None
    token_remaining_seconds: Optional[int] = None
    settings: Dict[str, Any]
    mapping_stats: Dict[str, Any]
    worker: Dict[str, Any]
