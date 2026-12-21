from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import require_permission
from app.core.database import get_db
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.responses import APIResponse
from app.models.promotion import ChannelPromotionMapping, PoppiesPromotion
from app.services.authz_service import EffectiveAuthContext
from app.schemas.common import PaginationMeta
from app.schemas.promotion import (
    ChannelPromotionMappingResponse,
    PoppiesPromotionDetailResponse,
    PoppiesPromotionSummaryItem,
    PromotionBatchSyncRequest,
    PromotionListResponse,
    PromotionSettingsResponse,
    PromotionSettingsUpdateRequest,
    PromotionStopRequest,
    PromotionSummaryResponse,
    PromotionSyncRequest,
)
from app.services.promotion_sync_service import (
    promotion_sync_service,
    resolve_item_channel_prices,
)
from app.services.promotion_sync_worker import promotion_sync_worker

router = APIRouter(prefix="/promotions", tags=["Promotions Sync"])


def _get_scoped_store_codes(ctx: EffectiveAuthContext) -> Optional[List[str]]:
    """Return None for ALL_STORES, [] for UNASSIGNED, or sorted list of allowed store codes."""
    if ctx.scope_filter.is_all_stores:
        return None
    if ctx.scope_filter.is_empty:
        return []
    return sorted(ctx.allowed_store_codes)


def _serialize_mapping(m: ChannelPromotionMapping) -> ChannelPromotionMappingResponse:
    return ChannelPromotionMappingResponse(
        id=str(m.id),
        promotion_id=str(m.promotion_id),
        promotion_code=m.promotion_code,
        channel_code=m.channel_code,
        store_code=m.store_code,
        partner_store_id=m.partner_store_id,
        external_campaign_id=m.external_campaign_id,
        external_campaign_name=m.external_campaign_name,
        sync_status=m.sync_status,
        is_dry_run=bool(m.is_dry_run),
        effective_start_at=m.effective_start_at,
        effective_end_at=m.effective_end_at,
        applied_skus=list(m.applied_skus_json or []),
        conflict_details=list(m.conflict_details_json or []),
        dry_run_payload=m.dry_run_payload_json,
        last_error=m.last_error,
        callback_status=m.callback_status,
        callback_sent_at=m.callback_sent_at,
        last_synced_at=m.last_synced_at,
    )


def _serialize_promotion_summary(
    promo: PoppiesPromotion,
    scoped_store_codes: Optional[List[str]] = None,
) -> PoppiesPromotionSummaryItem:
    raw_items = list(promo.items_json or [])
    mappings = sorted(
        list(promo.channel_mappings or []),
        key=lambda m: (m.channel_code or "", m.store_code or ""),
    )
    if scoped_store_codes is not None:
        allowed_set = set(scoped_store_codes)
        mappings = [m for m in mappings if m.store_code in allowed_set]

    return PoppiesPromotionSummaryItem(
        id=str(promo.id),
        promotion_code=promo.promotion_code,
        poppies_promotion_id=promo.poppies_promotion_id,
        name=promo.name,
        description=promo.description,
        status=promo.status,
        promo_scope=promo.promo_scope,
        discount_type=promo.discount_type,
        discount_value=promo.discount_value,
        discount_cap=promo.discount_cap,
        min_basket_amount=promo.min_basket_amount,
        quota_total=promo.quota_total,
        quota_per_user=promo.quota_per_user,
        is_consumer_promo=bool(promo.is_consumer_promo),
        channel_scope=promo.channel_scope,
        customer_scope=promo.customer_scope,
        channel_codes=list(promo.channel_codes or []),
        branch_codes=list(promo.branch_codes or []),
        start_at=promo.start_at,
        end_at=promo.end_at,
        price_unit_basis=promo.price_unit_basis,
        items_count=len(raw_items),
        skus_preview=[str(i.get("sku")) for i in raw_items[:5] if isinstance(i, dict) and i.get("sku")],
        is_eligible=bool(promo.is_eligible),
        ineligible_reason=promo.ineligible_reason,
        sync_paused_manually=bool(promo.sync_paused_manually),
        last_pulled_at=promo.last_pulled_at,
        mappings=[_serialize_mapping(m) for m in mappings],
    )


@router.get("/summary", response_model=APIResponse[PromotionSummaryResponse])
async def get_promotions_summary(
    ctx: EffectiveAuthContext = Depends(require_permission("promotions.view")),
    db: AsyncSession = Depends(get_db),
):
    """Get KPI overview, channel sync status breakdown, and runtime Dry-Run/Auto-Sync settings."""
    scoped_codes = _get_scoped_store_codes(ctx)
    if scoped_codes == []:
        return APIResponse.ok(
            data=PromotionSummaryResponse(
                settings=PromotionSettingsResponse(),
                total_promotions=0,
                eligible_promotions=0,
                ineligible_promotions=0,
                mapping_counts={},
                channel_counts={},
                discount_type_counts={},
            ),
            message="Tài khoản chưa được phân công chi nhánh.",
        )
    summary = await promotion_sync_service.get_summary(db)
    settings_dict = dict(summary.get("settings") or {})
    settings_dict["worker_running"] = bool(getattr(promotion_sync_worker, "_is_running", False))
    settings_dict["worker_last_sync_at"] = promotion_sync_worker.last_sync_time
    settings_dict["worker_last_error"] = promotion_sync_worker.last_error
    payload = PromotionSummaryResponse(
        settings=PromotionSettingsResponse(**settings_dict),
        total_promotions=int(summary.get("total_promotions") or 0),
        eligible_promotions=int(summary.get("eligible_promotions") or 0),
        ineligible_promotions=int(summary.get("ineligible_promotions") or 0),
        mapping_counts=dict(summary.get("mapping_counts") or {}),
        channel_counts=dict(summary.get("channel_counts") or {}),
        discount_type_counts=dict(summary.get("discount_type_counts") or {}),
    )
    return APIResponse.ok(data=payload)


@router.get("", response_model=APIResponse[PromotionListResponse])
async def list_promotions(
    page: int = Query(1, ge=1, description="Trang hiện tại"),
    page_size: int = Query(20, ge=1, le=100, description="Số dòng mỗi trang"),
    search: Optional[str] = Query(None, description="Tìm theo mã CTKM, tên hoặc SKU"),
    status: Optional[str] = Query(None, description="Lọc theo trạng thái Poppies (active, pending_execution, paused, ended)"),
    discount_type: Optional[str] = Query(None, description="Lọc theo loại CTKM (DISCOUNT_PERCENT, TIERED_QTY, ...)"),
    eligible_only: Optional[bool] = Query(None, description="Chỉ lấy CTKM đủ điều kiện đẩy lên sàn"),
    channel_code: Optional[str] = Query(None, description="Lọc theo kênh đã map (GRAB, SHOPEEMART)"),
    sync_status: Optional[str] = Query(None, description="Lọc theo trạng thái đồng bộ sàn (DRY_RUN, SYNCED, SKIPPED_CONFLICT, ...)"),
    ctx: EffectiveAuthContext = Depends(require_permission("promotions.view")),
    db: AsyncSession = Depends(get_db),
):
    """List synchronized Poppies promotions with pagination, filtering, and per-store sync statuses."""
    scoped_stores = _get_scoped_store_codes(ctx)
    if scoped_stores == []:
        return APIResponse.ok(
            data=PromotionListResponse(
                items=[],
                meta=PaginationMeta.create(page=page, page_size=page_size, total_items=0),
            ),
            message="Tài khoản chưa được phân công chi nhánh.",
        )
    filters: List[Any] = []

    if search and search.strip():
        q = f"%{search.strip()}%"
        filters.append(
            or_(
                PoppiesPromotion.promotion_code.ilike(q),
                PoppiesPromotion.name.ilike(q),
                cast(PoppiesPromotion.items_json, String).ilike(q),
            )
        )
    if status and status.strip():
        filters.append(PoppiesPromotion.status == status.strip().lower())
    if discount_type and discount_type.strip():
        filters.append(PoppiesPromotion.discount_type == discount_type.strip().upper())
    if eligible_only is not None:
        filters.append(PoppiesPromotion.is_eligible == bool(eligible_only))

    if channel_code and channel_code.strip():
        ch_u = channel_code.strip().upper()
        filters.append(
            exists().where(
                ChannelPromotionMapping.promotion_id == PoppiesPromotion.id,
                ChannelPromotionMapping.channel_code == ch_u,
            )
        )
    if sync_status and sync_status.strip():
        st_u = sync_status.strip().upper()
        map_conds = [
            ChannelPromotionMapping.promotion_id == PoppiesPromotion.id,
            ChannelPromotionMapping.sync_status == st_u,
        ]
        if channel_code and channel_code.strip():
            map_conds.append(ChannelPromotionMapping.channel_code == channel_code.strip().upper())
        if scoped_stores is not None:
            map_conds.append(ChannelPromotionMapping.store_code.in_(scoped_stores))
        filters.append(exists().where(*map_conds))

    count_stmt = select(func.count(PoppiesPromotion.id))
    list_stmt = (
        select(PoppiesPromotion)
        .options(selectinload(PoppiesPromotion.channel_mappings))
        .order_by(
            PoppiesPromotion.is_eligible.desc(),
            PoppiesPromotion.poppies_updated_at.desc().nulls_last(),
            PoppiesPromotion.promotion_code.asc(),
        )
    )
    if filters:
        count_stmt = count_stmt.where(*filters)
        list_stmt = list_stmt.where(*filters)

    total_items = int((await db.execute(count_stmt)).scalar() or 0)
    rows = (
        await db.execute(list_stmt.offset((page - 1) * page_size).limit(page_size))
    ).scalars().all()

    return APIResponse.ok(
        data=PromotionListResponse(
            items=[_serialize_promotion_summary(r, scoped_stores) for r in rows],
            meta=PaginationMeta.create(page=page, page_size=page_size, total_items=total_items),
        )
    )


@router.get("/{promotion_code}", response_model=APIResponse[PoppiesPromotionDetailResponse])
async def get_promotion_detail(
    promotion_code: str,
    ctx: EffectiveAuthContext = Depends(require_permission("promotions.view")),
    db: AsyncSession = Depends(get_db),
):
    """Get complete Poppies promotion payload, resolved channel prices, and per-store sync/conflict details."""
    scoped_stores = _get_scoped_store_codes(ctx)
    if scoped_stores == []:
        raise ForbiddenError("Tài khoản chưa được phân công chi nhánh để xem chi tiết khuyến mãi.")

    code = promotion_code.strip()
    promo = (
        await db.execute(
            select(PoppiesPromotion)
            .options(selectinload(PoppiesPromotion.channel_mappings))
            .where(PoppiesPromotion.promotion_code == code)
        )
    ).scalar_one_or_none()
    if promo is None:
        raise NotFoundError("PoppiesPromotion", code)

    summary = _serialize_promotion_summary(promo, scoped_stores)
    eval_dict = promotion_sync_service._promo_to_eval_dict(promo)

    resolved_items: List[Dict[str, Any]] = []
    for raw_item in list(promo.items_json or []):
        if not isinstance(raw_item, dict):
            continue
        norm_vnd, promo_vnd, err = resolve_item_channel_prices(eval_dict, raw_item)
        resolved_items.append(
            {
                "sku": str(raw_item.get("sku") or ""),
                "product_name": str(raw_item.get("product_name") or ""),
                "conversion_rate": float(raw_item.get("conversion_rate") or 1.0),
                "channel_normal_price_vnd": norm_vnd,
                "channel_promo_price_vnd": promo_vnd,
                "discount_amount_vnd": (norm_vnd - promo_vnd) if (norm_vnd and promo_vnd) else None,
                "error": err,
            }
        )

    detail = PoppiesPromotionDetailResponse(
        **summary.model_dump(),
        items=list(promo.items_json or []),
        resolved_items=resolved_items,
        conditions=dict(promo.conditions_json or {}),
        rewards=dict(promo.rewards_json or {}),
        working_hours=promo.working_hours,
    )
    return APIResponse.ok(data=detail)


@router.put("/settings", response_model=APIResponse[PromotionSettingsResponse])
async def update_promotion_settings(
    payload: PromotionSettingsUpdateRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("promotions.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Toggle Auto-Sync Live vs Dry-Run mode and channel-level promotion sync flags."""
    row = await promotion_sync_service.update_settings(
        db,
        auto_sync_enabled=payload.auto_sync_enabled,
        grab_enabled=payload.grab_enabled,
        shopeemart_enabled=payload.shopeemart_enabled,
        shopee_mall_enabled=payload.shopee_mall_enabled,
        callback_enabled=payload.callback_enabled,
        updated_by=ctx.username,
    )
    mode_label = "AUTO-SYNC LIVE" if row.auto_sync_enabled else "DRY-RUN (AN TOÀN)"
    return APIResponse.ok(
        data=PromotionSettingsResponse(
            auto_sync_enabled=row.auto_sync_enabled,
            grab_enabled=row.grab_enabled,
            shopeemart_enabled=row.shopeemart_enabled,
            shopee_mall_enabled=bool(getattr(row, "shopee_mall_enabled", False)),
            callback_enabled=row.callback_enabled,
            last_pull_watermark=row.last_pull_watermark,
            last_pull_at=row.last_pull_at,
            updated_by=row.updated_by,
            worker_running=bool(getattr(promotion_sync_worker, "_is_running", False)),
            worker_last_sync_at=promotion_sync_worker.last_sync_time,
            worker_last_error=promotion_sync_worker.last_error,
        ),
        message=f"Đã cập nhật cấu hình đồng bộ CTKM (Chế độ hiện tại: {mode_label}).",
    )


@router.post("/pull", response_model=APIResponse[Dict[str, Any]])
async def pull_promotions_from_poppies(
    status: str = Query("active", description="Trạng thái lọc từ Poppies (active | all)"),
    channel_code: Optional[str] = Query(None, description="Tùy chọn lọc theo mã kênh"),
    ctx: EffectiveAuthContext = Depends(require_permission("promotions.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Manually pull latest promotions catalog from Poppies `/api/v1/ump/promotions`."""
    res = await promotion_sync_service.pull_promotions_from_poppies(
        db=db,
        channel_code=channel_code,
        status=status,
    )
    return APIResponse.ok(
        data=res,
        message=(
            f"Đã kéo {res['unique_count']} CTKM từ Poppies ERP "
            f"({res['eligible_count']} CTKM đủ điều kiện đẩy sàn)."
        ),
    )


@router.post("/{promotion_code}/sync", response_model=APIResponse[Dict[str, Any]])
async def sync_single_promotion(
    promotion_code: str,
    payload: Optional[PromotionSyncRequest] = None,
    ctx: EffectiveAuthContext = Depends(require_permission("promotions.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Run Dry-Run simulation or live channel sync for a single promotion."""
    code = promotion_code.strip()
    exists_row = (
        await db.execute(select(PoppiesPromotion.id).where(PoppiesPromotion.promotion_code == code))
    ).scalar_one_or_none()
    if exists_row is None:
        raise NotFoundError("PoppiesPromotion", code)

    req = payload or PromotionSyncRequest()
    res = await promotion_sync_service.sync_promotion(
        db=db,
        promotion_code=code,
        dry_run=req.dry_run,
        channel_codes=req.channel_codes,
        store_codes=req.store_codes,
        force=req.force,
    )
    action_label = "Dry-Run" if res.get("dry_run") else "đồng bộ Live"
    return APIResponse.ok(
        data=res,
        message=f"Đã hoàn tất {action_label} CTKM {code}.",
    )


@router.post("/{promotion_code}/stop", response_model=APIResponse[Dict[str, Any]])
async def stop_single_promotion(
    promotion_code: str,
    payload: Optional[PromotionStopRequest] = None,
    ctx: EffectiveAuthContext = Depends(require_permission("promotions.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Stop/delete UMP-created campaigns on GrabMart/ShopeeMart for a single promotion."""
    code = promotion_code.strip()
    exists_row = (
        await db.execute(select(PoppiesPromotion.id).where(PoppiesPromotion.promotion_code == code))
    ).scalar_one_or_none()
    if exists_row is None:
        raise NotFoundError("PoppiesPromotion", code)

    req = payload or PromotionStopRequest()
    res = await promotion_sync_service.stop_promotion_on_channels(
        db=db,
        promotion_code=code,
        target_status=req.target_status,
        channel_code=req.channel_code,
        store_code=req.store_code,
        pause_manually=req.pause_manually,
    )
    return APIResponse.ok(
        data=res,
        message=f"Đã dừng {res.get('stopped_count', 0)} chiến dịch UMP của CTKM {code}.",
    )


@router.post("/sync-all", response_model=APIResponse[Dict[str, Any]])
async def sync_all_promotions(
    payload: Optional[PromotionBatchSyncRequest] = None,
    ctx: EffectiveAuthContext = Depends(require_permission("promotions.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Batch evaluate Dry-Run or push all eligible Poppies promotions to GrabMart & ShopeeMart."""
    req = payload or PromotionBatchSyncRequest()
    res = await promotion_sync_service.sync_all_eligible(
        db=db,
        dry_run=req.dry_run,
        channel_code=req.channel_code,
        rollover_only=req.rollover_only,
    )
    mode_txt = "Dry-Run" if res.get("dry_run") else "Live"
    return APIResponse.ok(
        data=res,
        message=f"Đã chạy đồng bộ hàng loạt ({mode_txt}) cho {res.get('processed_promotions', 0)} CTKM.",
    )
