import hmac
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    require_permission,
    require_store_manager,
)
from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import ForbiddenError
from app.core.responses import APIResponse
from app.core.security import redact_sensitive_headers
from app.models.user import User
from app.schemas.product import (
    ChannelPublishToggleResult,
    PoppiesChannelPublishStatusRequest,
    PricingSnapshotSyncResponse,
    ProductChannelPublishOverviewResponse,
)
from app.services.authz_service import EffectiveAuthContext, authz_service
from app.services.poppies_service import poppies_service

router = APIRouter(prefix="/pricing", tags=["Pricing & Channel Governance"])
settings = get_settings()


@router.get("/channels", response_model=APIResponse[Dict[str, Any]])
async def get_pricing_channels(
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.view", "channels.view", "inventory.view")),
):
    """
    Get standardized 13 Canonical sales channels metadata conforming strictly to Poppies ERP spec.
    Includes Arito accounting mapping (`ma_kenh`), `has_partner_pricing`, `inherited_from`, and aliases.
    """
    channels = await poppies_service.client.get_pricing_channels()
    return APIResponse.ok(data=channels)


@router.get("/products/{sku}/channels", response_model=APIResponse[ProductChannelPublishOverviewResponse])
async def get_product_channels_overview(
    sku: str,
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.view", "channels.view", "inventory.view")),
    db: AsyncSession = Depends(get_db)
):
    """
    Get ON/OFF publish status, store inheritance, and effective price of a SKU across all 13 Canonical channels.
    """
    overview = await poppies_service.get_sku_channel_publish_overview(db=db, sku=sku)
    return APIResponse.ok(data=overview)


@router.post("/channel-publish-status", response_model=APIResponse[ChannelPublishToggleResult])
async def set_channel_publish_status(
    payload: PoppiesChannelPublishStatusRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.manage")),
    db: AsyncSession = Depends(get_db)
):
    """
    Toggle ON/OFF selling status for 1 SKU on a specified Canonical/alias channel.
    Conforms directly to Poppies ERP API: POST /api/v1/pricing/channel-publish-status.
    Propagates changes immediately to Poppies ERP.
    """
    res = await poppies_service.toggle_sku_channel_publish(
        db=db,
        sku=payload.sku,
        channel_code=payload.scopeCode,
        is_published=payload.isPublished,
        sync_to_poppies=True
    )
    return APIResponse.ok(data=res, message=res["message"])


@router.post("/snapshots/sync", response_model=APIResponse[PricingSnapshotSyncResponse])
async def sync_pricing_snapshot(
    request: Request,
    branch_code: str = Query("10001", description="Store/branch code (10001, 10004, 10005, 10006)"),
    channel_code: str = Query("STORE", description="Canonical or alias channel code"),
    since_version: Optional[str] = Query(None, description="Optional delta version cursor"),
    format: str = Query("map", pattern="^(map|list)$", description="Snapshot format: map or list"),
    current_user: User = Depends(require_store_manager),
    db: AsyncSession = Depends(get_db),
):
    """
    Pull Multi-Channel Pricing & Exclusions Snapshot from Poppies ERP (`GET /api/v1/pos/pricing/snapshots`).
    Strictly Fail-Closed: on HTTP 5xx or timeout, returns HTTP 503/504 and retains Last-Known-Good cache.
    """
    ctx = await authz_service.resolve_context(
        current_user, db if isinstance(db, AsyncSession) else None
    )
    request.state.auth_ctx = ctx
    request.state.authz_version = ctx.x_authz_version

    clean_branch = branch_code.strip() if isinstance(branch_code, str) else ""
    if not clean_branch or clean_branch.upper() == "ALL":
        if not (ctx.can("catalog.manage") and ctx.store_scope == "ALL_STORES"):
            raise ForbiddenError("Chỉ quản trị viên hoặc quản lý tổng bộ mới có thể đồng bộ toàn chuỗi.")
        effective_branch = clean_branch or "10001"
    else:
        has_global_catalog = ctx.can("catalog.manage") and ctx.store_scope == "ALL_STORES"
        has_branch_mgr_guard = (
            ctx.role_code in ("STORE_MANAGER", "CLUSTER_MANAGER")
            and ctx.can("inventory.update_stock")
            and ctx.store_scope != "UNASSIGNED"
        )
        if not (has_global_catalog or has_branch_mgr_guard):
            raise ForbiddenError("Bạn không có quyền đồng bộ bảng giá chi nhánh.")
        store = await ctx.assert_store_access_by_key(db, clean_branch)
        effective_branch = (
            store.code if store is not None and isinstance(getattr(store, "code", None), str) else clean_branch
        )

    res = await poppies_service.sync_channel_pricing_snapshot(
        db=db,
        branch_code=effective_branch,
        channel_code=channel_code,
        since_version=since_version,
        fmt=format,
    )
    return APIResponse.ok(
        data=res,
        message=f"Đã đồng bộ Pricing Snapshot kênh {res['channel_code']} (chi nhánh {effective_branch}).",
    )


@router.post("/sync-poppies", response_model=APIResponse[Dict[str, Any]])
async def sync_and_match_pricing_from_poppies(
    branch_code: str = Query("10001", description="Mã chi nhánh đối chiếu giá bán"),
    sync_master_skus: bool = Query(False, description="Đồng bộ kèm Master SKU & CTTK nếu cần"),
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.manage")),
    db: AsyncSession = Depends(get_db),
):
    """
    Đồng bộ & matching toàn bộ 14+ kênh bán hàng Canonical kèm Pricing & Exclusions Snapshots
    từ Poppies ERP về NAM-UMP.
    """
    res = await poppies_service.sync_and_match_all_from_poppies(
        db=db,
        branch_code=branch_code,
        sync_master_skus=sync_master_skus,
        sync_stock=sync_master_skus,
    )
    return APIResponse.ok(
        data=res,
        message="Đã đồng bộ & matching kênh bán hàng + bảng giá đa kênh từ Poppies ERP!",
    )


@router.post("/channel-names/sync", response_model=APIResponse[Dict[str, Any]])
async def sync_channel_names_from_poppies(
    channel_code: Optional[str] = Query(None, description="Tùy chọn lọc mã kênh (Canonical hoặc alias)"),
    only_custom: bool = Query(True, description="Chỉ kéo các SKU có tên custom VI/EN"),
    since: Optional[str] = Query(None, description="Mốc ISO datetime delta sync"),
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.manage")),
    db: AsyncSession = Depends(get_db),
):
    """
    Kéo thủ công danh sách tên sản phẩm custom song ngữ (VI/EN) theo kênh từ Poppies ERP
    (`GET /api/v1/ump/channel-names`) và đồng bộ ra các sàn đang kích hoạt.
    """
    res = await poppies_service.sync_channel_names_from_poppies(
        db=db,
        channel_code=channel_code,
        since=since,
        only_custom=only_custom,
        auto_propagate=True,
    )
    return APIResponse.ok(
        data=res,
        message=f"Đã đồng bộ {res.get('updated_count', 0)} tên sản phẩm song ngữ theo kênh từ Poppies ERP.",
    )


@router.get("/kits", response_model=APIResponse[Dict[str, Any]])
async def list_poppies_kits(
    category: Optional[str] = Query(None, description="Lọc theo loại Kit: SO | COMBO | GIFT_SET | TRIAL"),
    include_inactive: bool = Query(False, description="Bao gồm mã Kit hết hạn hoặc ngưng hoạt động"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.view", "channels.view", "inventory.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    Xem danh sách mã Kit/SO Poppies V2 (4 prefix `281`-`284`) đã đồng bộ trong NAM-UMP,
    kèm cấu hình thành phần BOM và trạng thái chặn đăng bán sàn TMĐT cho prefix `281` (SO).
    """
    res = await poppies_service.list_local_kits(
        db=db,
        category=category,
        include_inactive=include_inactive,
        limit=limit,
        offset=offset,
    )
    return APIResponse.ok(data=res)


@router.post("/kits/sync", response_model=APIResponse[Dict[str, Any]])
async def sync_kits_from_poppies(
    category: str = Query(
        "POPPIES",
        pattern="^(POPPIES|SO|COMBO|GIFT_SET|TRIAL|LEGACY_DAISY|ALL)$",
        description="Nhóm Kit cần kéo từ Poppies (/api/v1/ump/kits). Mặc định POPPIES (281-284).",
    ),
    since: Optional[str] = Query(None, description="Mốc ISO datetime delta sync"),
    include_inactive: bool = Query(False, description="Bao gồm cả mã Kit đã hết hạn/tắt"),
    auto_propagate: bool = Query(True, description="Tự động đẩy mã Kit hợp lệ (282-284) ra các sàn TMĐT"),
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.manage")),
    db: AsyncSession = Depends(get_db),
):
    """
    Kéo thủ công danh mục Kit/SO Poppies V2 (`281`-`284`) từ `GET /api/v1/ump/kits`.
    Tự động chặn mã `281` (`SO`) trên mọi sàn TMĐT và tính tồn kho theo BOM cho `282`/`283`/`284`.
    """
    res = await poppies_service.sync_kits_from_poppies(
        db=db,
        category=category,
        since=since,
        include_inactive=include_inactive,
        auto_propagate=auto_propagate,
    )
    return APIResponse.ok(
        data=res,
        message=f"Đã đồng bộ {res.get('synced_count', 0)} mã Kit/SO ({res.get('category')}) từ Poppies ERP.",
    )


@router.post("/webhook/price-changed", status_code=status.HTTP_200_OK)
async def poppies_price_change_webhook(
    request: Request,
    payload: Dict[str, Any],
    db: AsyncSession = Depends(get_db),
    x_poppies_webhook_key: Optional[str] = Header(None, alias="X-Poppies-Webhook-Key"),
    x_event_id: Optional[str] = Header(None, alias="X-Event-Id"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    """
    Webhook listener from Poppies ERP PricingOutboxDispatcher.
    Receives price_changed, CHANNEL_PUBLISH_STATUS_CHANGED, CHANNEL_PRICING_STATUS_CHANGED,
    CONVERSION_RATE_UPDATED, and CHANNEL_NAME_UPDATED events.
    Guarantees idempotency, out-of-order protection, and safe multi-channel cache synchronization.
    """
    expected_key = (getattr(settings, "POPPIES_WEBHOOK_KEY", None) or "").strip()
    provided_key = (x_poppies_webhook_key or "").strip()
    if not expected_key or not provided_key or not hmac.compare_digest(provided_key, expected_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Mã xác thực Webhook không hợp lệ."
        )

    res = await poppies_service.process_price_change_webhook(
        db=db,
        payload=payload,
        event_id_header=(x_event_id or idempotency_key),
        headers=redact_sensitive_headers(dict(request.headers)),
    )
    return APIResponse.ok(data=res)


poppies_webhook_alias_router = APIRouter(
    prefix="/webhooks/poppies",
    tags=["Poppies Webhooks"],
)


@poppies_webhook_alias_router.post("/channel-status", status_code=status.HTTP_200_OK)
async def poppies_channel_status_webhook_alias(
    request: Request,
    payload: Dict[str, Any],
    db: AsyncSession = Depends(get_db),
    x_poppies_webhook_key: Optional[str] = Header(None, alias="X-Poppies-Webhook-Key"),
    x_event_id: Optional[str] = Header(None, alias="X-Event-Id"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    """Alias route for Poppies channel publish/pricing status webhook (same auth & idempotency)."""
    return await poppies_price_change_webhook(
        request=request,
        payload=payload,
        db=db,
        x_poppies_webhook_key=x_poppies_webhook_key,
        x_event_id=x_event_id,
        idempotency_key=idempotency_key,
    )
