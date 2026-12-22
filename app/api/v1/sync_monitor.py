from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_permission
from app.core.database import get_db
from app.core.responses import APIResponse
from app.services.authz_service import EffectiveAuthContext
from app.services.sync_monitor_service import sync_monitor_service

router = APIRouter(prefix="/sync-monitor", tags=["Cross-Channel Sync Observability"])


class PriceDriftScanRequest(BaseModel):
    channel_code: Optional[str] = Field(None, description="Mã kênh cần quét (ALL / SHOPEEMART / SHOPEEFOOD / HARAVAN / SHOPEE / GRAB)")
    store_code: Optional[str] = Field(None, description="Mã chi nhánh cần quét (bỏ trống = toàn bộ)")


class RetrySkuPriceRequest(BaseModel):
    channel_code: str = Field(default="SHOPEEMART", description="Mã kênh cần đẩy lại giá (SHOPEEMART, GRAB, SHOPEEFOOD, SHOPEE, HARAVAN)")
    sku: str = Field(..., min_length=2, max_length=64, description="Mã SKU cần đồng bộ lại")
    store_code: Optional[str] = Field(None, description="Mã chi nhánh cụ thể (bỏ trống = toàn bộ chi nhánh)")
    item_id: Optional[int] = Field(None, description="ID sản phẩm/biến thể cụ thể (VD: variant_id trên Haravan)")


@router.get(
    "/overview",
    response_model=APIResponse[Dict[str, Any]],
    summary="Tổng quan đồng bộ đa kênh & phân loại nguồn lỗi",
)
async def get_sync_monitor_overview(
    hours: int = Query(24, ge=1, le=168),
    ctx: EffectiveAuthContext = Depends(require_permission("system.view_health")),
    db: AsyncSession = Depends(get_db),
):
    data = await sync_monitor_service.get_overview(db, hours=hours)
    return APIResponse.ok(data=data, message="Lấy tổng quan đồng bộ đa kênh thành công.")


@router.get(
    "/events",
    response_model=APIResponse[Dict[str, Any]],
    summary="Danh sách chi tiết sự kiện đồng bộ giá, tồn, tên, menu, CTKM đa kênh",
)
async def list_sync_monitor_events(
    channel_code: Optional[str] = Query(None),
    sync_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    error_source: Optional[str] = Query(None),
    store_code: Optional[str] = Query(None),
    sku: Optional[str] = Query(None),
    hours: int = Query(72, ge=1, le=336),
    page: int = Query(1, ge=1),
    page_size: int = Query(40, ge=1, le=100),
    ctx: EffectiveAuthContext = Depends(require_permission("system.view_health")),
    db: AsyncSession = Depends(get_db),
):
    items, total = await sync_monitor_service.list_events(
        db,
        channel_code=channel_code,
        sync_type=sync_type,
        status=status,
        error_source=error_source,
        store_code=store_code,
        sku=sku,
        hours=hours,
        page=page,
        page_size=page_size,
    )
    total_pages = max(1, (total + page_size - 1) // page_size) if total else 1
    return APIResponse.ok(
        data={
            "items": items,
            "meta": {
                "page": page,
                "page_size": page_size,
                "total_items": total,
                "total_pages": total_pages,
            },
        },
        message="Lấy lịch sử đồng bộ đa kênh thành công.",
    )


@router.post(
    "/scan-price-drift",
    response_model=APIResponse[Dict[str, Any]],
    summary="Quét đối chiếu giá live tất cả các kênh vs Poppies SSOT và ghi nhận sự cố /system-status",
)
async def scan_all_channels_price_drift_endpoint(
    payload: PriceDriftScanRequest = PriceDriftScanRequest(),
    ctx: EffectiveAuthContext = Depends(require_permission("inventory.update_stock")),
    db: AsyncSession = Depends(get_db),
):
    data = await sync_monitor_service.scan_all_channels_price_drift(
        db,
        trigger_source=f"MANUAL:{ctx.username}",
        channel_code=payload.channel_code,
        store_code=payload.store_code,
    )
    return APIResponse.ok(data=data, message=data.get("summary") or "Hoàn tất quét lệch giá đa kênh.")


@router.post(
    "/retry-price",
    response_model=APIResponse[Dict[str, Any]],
    summary="Đẩy lại giá/tồn theo Poppies SSOT cho 1 SKU trên kênh bán",
)
async def retry_sku_price_endpoint(
    payload: RetrySkuPriceRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("inventory.update_stock")),
    db: AsyncSession = Depends(get_db),
):
    data = await sync_monitor_service.retry_sku_price_push(
        db,
        channel_code=payload.channel_code,
        sku=payload.sku,
        store_code=payload.store_code,
        item_id=payload.item_id,
        actor_username=ctx.username,
    )
    return APIResponse.ok(
        data=data,
        message=f"Đã thực thi đẩy lại giá SKU {payload.sku} lên {payload.channel_code} ({data['status']}).",
    )


@router.post(
    "/scan-name-drift",
    response_model=APIResponse[Dict[str, Any]],
    summary="Quét đối chiếu tên sản phẩm live trên ShopeeMart & ShopeeFood vs Poppies SSOT",
)
async def scan_all_channels_name_drift_endpoint(
    payload: PriceDriftScanRequest = PriceDriftScanRequest(),
    ctx: EffectiveAuthContext = Depends(require_permission("inventory.update_stock")),
    db: AsyncSession = Depends(get_db),
):
    data = await sync_monitor_service.scan_all_channels_name_drift(
        db,
        trigger_source=f"MANUAL:{ctx.username}",
        channel_code=payload.channel_code,
        store_code=payload.store_code,
    )
    return APIResponse.ok(data=data, message=data.get("summary") or "Hoàn tất quét lệch tên đa kênh.")


@router.post(
    "/retry-name",
    response_model=APIResponse[Dict[str, Any]],
    summary="Đẩy lại tên sản phẩm chuẩn Poppies cho 1 SKU lên kênh bán (Mart Shop cho ShopeeMart)",
)
async def retry_sku_name_endpoint(
    payload: RetrySkuPriceRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("inventory.update_stock")),
    db: AsyncSession = Depends(get_db),
):
    data = await sync_monitor_service.retry_sku_name_push(
        db,
        channel_code=payload.channel_code,
        sku=payload.sku,
        store_code=payload.store_code,
        actor_username=ctx.username,
    )
    return APIResponse.ok(
        data=data,
        message=f"Đã thực thi đẩy lại tên SKU {payload.sku} lên {payload.channel_code} ({data['status']}).",
    )
