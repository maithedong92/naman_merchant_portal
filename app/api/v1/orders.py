from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_permission
from app.core.database import get_db
from app.core.exceptions import ForbiddenError, ValidationError
from app.core.responses import APIResponse
from app.models.order import UnifiedOrderStatus
from app.models.store import Store
from app.models.user import User
from app.schemas.common import PaginatedResponse, PaginationMeta
from app.schemas.order import (
    OrderEditRequest,
    OrderFilterParams,
    OrderStatusUpdateSchema,
    OrderSummaryResponse,
    UnifiedOrderResponse,
)
from app.services.authz_service import EffectiveAuthContext
from app.services.channel_registry import channel_registry
from app.services.order_service import OrderService

router = APIRouter(prefix="/orders", tags=["Unified Orders"])


@router.get("/summary", response_model=APIResponse[OrderSummaryResponse])
async def get_order_summary(
    store_id: Optional[str] = Query(None, description="Filter summary by store UUID"),
    store_code: Optional[str] = Query(None, description="Filter summary by store code(s), comma-separated e.g. 10001,10004"),
    channel_code: Optional[str] = Query(None, description="Filter summary by canonical channel code(s), comma-separated"),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    Get live KPI metrics of omnichannel orders:
    Pending, Preparing, Ready, Delivering, Delivered Today, Cancelled Today, Revenue.
    """
    can_view_financial = ctx.can("reports.view_financial")
    effective_store_id = store_id
    effective_store_ids: Optional[List[str]] = None

    if not ctx.scope_filter.is_all_stores:
        if ctx.scope_filter.is_empty:
            return APIResponse.ok(
                data=OrderSummaryResponse(
                    pending_count=0,
                    preparing_count=0,
                    ready_count=0,
                    delivering_count=0,
                    delivered_today_count=0,
                    cancelled_today_count=0,
                    revenue_today=0.0 if can_view_financial else None,
                )
            )
        if len(ctx.allowed_store_ids) == 1:
            effective_store_id = next(iter(ctx.allowed_store_ids))
        else:
            effective_store_id = None
            effective_store_ids = sorted(ctx.allowed_store_ids)
    elif store_code and not effective_store_id:
        codes = [c.strip() for c in store_code.split(",") if c.strip()]
        if codes:
            res = await db.execute(select(Store.id).where(Store.code.in_(codes)))
            matched_ids = list(res.scalars().all())
            if not matched_ids:
                return APIResponse.ok(
                    data=OrderSummaryResponse(revenue_today=0.0 if can_view_financial else None)
                )
            if len(matched_ids) == 1:
                effective_store_id = matched_ids[0]
            else:
                effective_store_ids = matched_ids

    summary_kwargs = {}
    if channel_code:
        summary_kwargs["channel_code"] = channel_code
    if effective_store_ids is not None:
        summary_kwargs["store_ids"] = effective_store_ids
    summary = dict(await OrderService.get_order_summary(effective_store_id, db, **summary_kwargs))
    if not can_view_financial:
        summary["revenue_today"] = None
    return APIResponse.ok(data=OrderSummaryResponse(**summary))


@router.get("", response_model=APIResponse[PaginatedResponse[UnifiedOrderResponse]])
async def list_orders(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    store_id: Optional[str] = Query(None, description="Filter by store UUID"),
    store_code: Optional[str] = Query(None, description="Filter by store code(s), comma-separated e.g. 10001,10004"),
    channel_id: Optional[str] = Query(None, description="Filter by channel UUID"),
    channel_code: Optional[str] = Query(None, description="Filter by channel code(s), comma-separated e.g. SHOPEEFOOD,GRABMART"),
    status: Optional[str] = Query(None, description="Filter by unified order status(es), comma-separated or 'INCOMPLETE' / 'Chưa hoàn thành'"),
    search: Optional[str] = Query(None, description="Search by order code, customer name, phone, etc."),
    from_date: Optional[datetime] = Query(None),
    to_date: Optional[datetime] = Query(None),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    Omnichannel Unified Order Feed.
    Returns real-time orders from all platforms (ShopeeFood, GrabMart, Shopee) scoped by StoreScopeFilter.
    """
    effective_store_id = store_id
    effective_store_ids: Optional[List[str]] = None
    effective_store_code = store_code

    if not ctx.scope_filter.is_all_stores:
        if ctx.scope_filter.is_empty:
            return APIResponse.ok(
                data=PaginatedResponse(
                    items=[],
                    meta=PaginationMeta(
                        page=page,
                        page_size=page_size,
                        total_items=0,
                        total_pages=0,
                    ),
                )
            )
        if len(ctx.allowed_store_ids) == 1:
            effective_store_id = next(iter(ctx.allowed_store_ids))
            effective_store_code = None
        else:
            effective_store_id = None
            effective_store_ids = sorted(ctx.allowed_store_ids)
            effective_store_code = None

    params = OrderFilterParams(
        page=page,
        page_size=page_size,
        store_id=effective_store_id,
        store_ids=effective_store_ids,
        store_code=effective_store_code,
        channel_id=channel_id,
        channel_code=channel_code,
        status=status,
        search=search,
        from_date=from_date,
        to_date=to_date,
    )
    items, total = await OrderService.list_orders(params, db)

    total_pages = (total + page_size - 1) // page_size if total > 0 else 0

    return APIResponse.ok(
        data=PaginatedResponse(
            items=items,
            meta=PaginationMeta(
                page=page,
                page_size=page_size,
                total_items=total,
                total_pages=total_pages,
            ),
        )
    )


@router.get("/{order_id}", response_model=APIResponse[UnifiedOrderResponse])
async def get_order_detail(
    order_id: str,
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view")),
    db: AsyncSession = Depends(get_db),
):
    """Get complete order details including items and state transition history."""
    order = await OrderService.get_order_by_id(order_id, db)
    ctx.scope_filter.assert_store_access(order.store_id)
    return APIResponse.ok(data=order)


@router.patch("/{order_id}/status", response_model=APIResponse[UnifiedOrderResponse])
async def update_order_status(
    order_id: str,
    payload: OrderStatusUpdateSchema,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.process")),
    db: AsyncSession = Depends(get_db),
):
    """
    Transition order status (e.g. ACCEPTED -> PREPARING -> READY -> PICKED_UP -> DELIVERED).
    Enforces `orders.cancel` when `payload.new_status == CANCELLED`.
    """
    if payload.new_status == UnifiedOrderStatus.CANCELLED and not ctx.can("orders.cancel"):
        raise ForbiddenError("Bạn không có quyền hủy đơn hàng (orders.cancel).")

    order = await OrderService.get_order_by_id(order_id, db)
    ctx.scope_filter.assert_store_access(order.store_id)

    payload.changed_by = current_user.username

    updated_order = await OrderService.update_order_status(order_id, payload, db)
    return APIResponse.ok(
        data=updated_order,
        message=f"Đã cập nhật trạng thái đơn hàng sang: {payload.new_status.value}",
    )


@router.put("/{order_id}/edit", response_model=APIResponse[UnifiedOrderResponse])
async def edit_order(
    order_id: str,
    payload: OrderEditRequest,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.process")),
    db: AsyncSession = Depends(get_db),
):
    """
    Edit order items/quantities/replacements on supported channels (GrabMart PUT /partner/v1/orders/{orderID})
    and atomically reconcile virtual stock reservations in NAM-UMP.
    """
    order = await OrderService.get_order_by_id(order_id, db)
    ctx.scope_filter.assert_store_access(order.store_id)

    updated_order = await OrderService.edit_order(
        order_id=order_id,
        payload=payload,
        changed_by=current_user.username,
        db=db,
    )
    msg = (
        f"Đã kiểm tra tính toán lại đơn {updated_order.order_code} trên GrabMart (only_recalculate=True)."
        if payload.only_recalculate
        else f"Đã chỉnh sửa đơn {updated_order.order_code} và đồng bộ tồn kho ảo."
    )
    return APIResponse.ok(data=updated_order, message=msg)


@router.post("/{order_id}/sync-detail", response_model=APIResponse[UnifiedOrderResponse])
async def sync_order_detail_from_channel(
    order_id: str,
    ctx: EffectiveAuthContext = Depends(require_permission("orders.process", "orders.dispatch")),
    db: AsyncSession = Depends(get_db),
):
    """
    Pull latest order details (items, totals, status) from external channel (e.g. ShopeeFood S2S)
    when modifications were made on the Merchant App.
    """
    order = await OrderService.get_order_by_id(order_id, db)
    ctx.scope_filter.assert_store_access(order.store_id)

    ch_code = order.channel.code if order.channel else ""
    adapter = channel_registry.get(ch_code) if ch_code else None
    if not adapter or not hasattr(adapter, "refresh_order_from_channel"):
        raise ValidationError(
            f"Kênh {ch_code or 'này'} hiện chưa hỗ trợ kéo lại chi tiết món từ S2S API."
        )

    updated_order = await adapter.refresh_order_from_channel(order=order, db=db)
    return APIResponse.ok(
        data=updated_order,
        message=f"Đã đồng bộ lại danh sách món và tổng tiền cho đơn {updated_order.order_code}.",
    )
