import logging
from typing import Optional
from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import enforce_pos_rate_limit, require_pos_api_key
from app.core.database import get_db
from app.core.responses import APIResponse
from app.schemas.pos_online_order import NormalizedOnlineOrder, PosOnlineOrderSearchResult
from app.services.pos_online_order_service import PosOnlineOrderService

router = APIRouter(prefix="/pos/online-orders", tags=["AI-POS F10 Online Orders"])
logger = logging.getLogger("naman_portal.pos_online_orders")


@router.get("/health", response_model=APIResponse[dict])
async def pos_online_orders_health(
    _caller: str = Depends(require_pos_api_key),
    db: AsyncSession = Depends(get_db),
):
    """Authenticated S2S health probe for AI-POS F10 gateway."""
    try:
        val = (await db.execute(text("SELECT 1"))).scalar()
        return APIResponse.ok(
            data={
                "status": "UP",
                "database": "CONNECTED",
                "check": val,
                "auth": "OK",
                "service": "NAM-UMP AI-POS F10 Gateway",
            },
            message="Cổng tra cứu đơn hàng Online (F10) cho AI-POS đang hoạt động bình thường.",
        )
    except Exception as ex:
        logger.error("AI-POS health check DB error: %s", ex)
        return JSONResponse(
            status_code=503,
            content=APIResponse.fail(
                message="Không thể kết nối cơ sở dữ liệu PostgreSQL.",
                error_code="DATABASE_CONNECTION_ERROR",
            ).model_dump(),
        )


@router.get("/lookup", response_model=APIResponse[NormalizedOnlineOrder])
async def lookup_online_order_by_query(
    code: str = Query(
        ...,
        min_length=1,
        max_length=128,
        description="Mã đơn (#NA..., NA..., mã sàn, mã vận đơn) — không cần URL-encode dấu #.",
    ),
    branch_code: Optional[str] = Query(
        None,
        max_length=32,
        description="Mã chi nhánh POS tùy chọn (vd: 10001 hoặc CH10001) để ưu tiên khi trùng short code.",
    ),
    _caller: str = Depends(require_pos_api_key),
    _rate: None = Depends(enforce_pos_rate_limit),
    db: AsyncSession = Depends(get_db),
):
    """Lookup single normalized online order by code via query parameter."""
    order = await PosOnlineOrderService.lookup_online_order(
        db=db,
        raw_code=code,
        branch_code=branch_code,
    )
    return APIResponse.ok(
        data=order,
        message=f"Đã tìm thấy đơn hàng online '{order.order_number}'.",
    )


@router.get("", response_model=APIResponse[PosOnlineOrderSearchResult])
async def search_online_orders(
    q: Optional[str] = Query(None, max_length=128, description="Từ khóa tìm kiếm mã đơn / tên / SĐT"),
    channel_code: Optional[str] = Query(None, max_length=64, description="Lọc theo Canonical Channel (vd: SHOPEE, GRAB, ZALO)"),
    branch_code: Optional[str] = Query(None, max_length=32, description="Lọc theo mã chi nhánh (vd: 10001, CH10001)"),
    limit: int = Query(20, ge=1, le=50, description="Số bản ghi tối đa (1..50)"),
    _caller: str = Depends(require_pos_api_key),
    _rate: None = Depends(enforce_pos_rate_limit),
    db: AsyncSession = Depends(get_db),
):
    """Search normalized online orders across both Haravan and Unified direct-channel tables."""
    result = await PosOnlineOrderService.search_online_orders(
        db=db,
        q=q,
        channel_code=channel_code,
        branch_code=branch_code,
        limit=limit,
    )
    return APIResponse.ok(
        data=result,
        message=f"Tìm thấy {result.total} đơn hàng online phù hợp.",
    )


@router.get("/{order_code}", response_model=APIResponse[NormalizedOnlineOrder])
async def lookup_online_order_by_path(
    order_code: str = Path(
        ...,
        min_length=1,
        max_length=128,
        description="Mã đơn online (#NA cần encode %23NA hoặc bỏ dấu #, mã đơn sàn, hoặc mã vận đơn).",
    ),
    branch_code: Optional[str] = Query(
        None,
        max_length=32,
        description="Mã chi nhánh POS tùy chọn (vd: 10001 hoặc CH10001) để ưu tiên khi trùng short code.",
    ),
    _caller: str = Depends(require_pos_api_key),
    _rate: None = Depends(enforce_pos_rate_limit),
    db: AsyncSession = Depends(get_db),
):
    """Lookup single normalized online order by path identifier."""
    order = await PosOnlineOrderService.lookup_online_order(
        db=db,
        raw_code=order_code,
        branch_code=branch_code,
    )
    return APIResponse.ok(
        data=order,
        message=f"Đã tìm thấy đơn hàng online '{order.order_number}'.",
    )
