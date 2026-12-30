"""
Shopee Mall (Standard Seller Shop, `SHOPEE`) FastAPI Router.

Mounted under both `/api/v1/shopee/...` and `/shopee/...`, 100% isolated from `/shopeemart/...`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import html
import ipaddress
import json
import logging
import os
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import _is_trusted_proxy, require_permission
from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import ForbiddenError
from app.core.responses import APIResponse
from app.models.order import UnifiedOrder
from app.models.sync_log import WebhookAuditLog
from app.services.authz_service import EffectiveAuthContext
from app.modules.shopee.adapter import (
    ShopeeMallChannelAdapter,
    normalize_shopee_mall_cancel_reason,
)
from app.modules.shopee.client import ShopeeAPIError, shopee_mall_client
from app.modules.shopee.inventory_price_service import (
    serialize_shopee_setting,
    shopee_catalog_service,
)
from app.modules.shopee.schemas import (
    ShopeeBuyerCancelDecisionRequest,
    ShopeeCredentialsUpdateRequest,
    ShopeeOrderCancelRequest,
    ShopeeOrderReassignStoreRequest,
    ShopeeSyncRunRequest,
    ShopeeSyncSettingsUpdateRequest,
)
from app.modules.shopee.sync_worker import shopee_sync_worker

logger = logging.getLogger("naman_portal.modules.shopee.router")

router = APIRouter(prefix="/shopee", tags=["Channel - Shopee Mall (SHOPEE)"])
shopee_webhook_router = router
admin_router = APIRouter(prefix="/shopee", tags=["Channel - Shopee Mall (SHOPEE)"])
shopee_admin_router = admin_router
adapter = ShopeeMallChannelAdapter()


async def _assert_shopee_order_scope(
    db: AsyncSession,
    ctx: EffectiveAuthContext,
    order_sn: str,
    partner_shop_id: Optional[str] = None,
) -> None:
    if ctx.scope_filter.is_all_stores:
        return
    if ctx.scope_filter.is_empty:
        raise ForbiddenError("Tài khoản chưa được phân công chi nhánh phụ trách.")
    res = await db.execute(
        select(UnifiedOrder).where(UnifiedOrder.channel_order_id == order_sn.strip())
    )
    order = res.scalar_one_or_none()
    if order is not None and getattr(order, "store_id", None):
        await ctx.assert_store_access_by_key(db, str(order.store_id))
        return
    await ctx.assert_partner_shop_access(db, "SHOPEE", partner_shop_id)

_ALLOWED_SHOPEE_HOSTS = {
    "partner.shopeemobile.com",
    "partner.test-stable.shopeemobile.com",
    "openplatform.sandbox.test-stable.shopeemobile.com",
    "openplatform.sandbox.test-stable.shopee.sg",
}
_WEBHOOK_MAX_SKEW_SECONDS = 300


def _get_public_base_url() -> str:
    cfg = get_settings()
    return (
        getattr(cfg, "PUBLIC_BASE_URL", "")
        or os.environ.get("PUBLIC_BASE_URL", "")
        or ""
    ).strip().rstrip("/")


def _is_trusted_webhook_proxy(request: Request) -> bool:
    peer_ip = request.client.host if request.client else None
    if not peer_ip:
        return False
    cfg = get_settings()
    if peer_ip == "testclient" and str(getattr(cfg, "ENVIRONMENT", "")).lower() == "test":
        return True
    try:
        peer_addr = ipaddress.ip_address(peer_ip)
        for cidr in getattr(cfg, "TRUSTED_PROXY_CIDRS", []):
            if peer_addr in ipaddress.ip_network(cidr, strict=False):
                return True
    except ValueError:
        return _is_trusted_proxy(peer_ip)
    return False


def _build_canonical_webhook_url(request: Request) -> str:
    query_suffix = f"?{request.url.query}" if request.url.query else ""
    public_base = _get_public_base_url()
    if public_base:
        return f"{public_base}{request.url.path}{query_suffix}"
    if _is_trusted_webhook_proxy(request):
        raw_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        proto = raw_proto if raw_proto in ("http", "https") else request.url.scheme
        raw_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
        if raw_host and not any(ch in raw_host for ch in ("/", "\\", " ", "\r", "\n")):
            host = raw_host
        else:
            host = request.headers.get("host") or request.url.netloc
        return f"{proto}://{host}{request.url.path}{query_suffix}"
    return str(request.url)


def _validate_redirect_url(redirect_url: str) -> str:
    parsed = urlparse(redirect_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("https", "http") or not host:
        raise HTTPException(status_code=400, detail="redirect_url không hợp lệ.")
    if host in ("localhost", "127.0.0.1"):
        env = str(getattr(get_settings(), "ENVIRONMENT", "production") or "production").lower()
        if env == "production":
            raise HTTPException(status_code=400, detail="redirect_url localhost không được phép trong production.")
        return redirect_url
    if host == "namanmarket.com" or host.endswith(".namanmarket.com"):
        if parsed.scheme != "https":
            raise HTTPException(status_code=400, detail="redirect_url phải sử dụng https://.")
        return redirect_url
    raise HTTPException(status_code=400, detail="redirect_url không nằm trong danh sách tên miền được phép.")


# ==============================================================================
# 1. Webhook Endpoint (Public + HMAC-SHA256 Verified)
# ==============================================================================
@router.post("/webhooks/order", summary="Shopee Mall Push Webhook (Order Status)")
async def shopee_mall_order_webhook(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    db: AsyncSession = Depends(get_db),
):
    raw_body = await request.body()
    cfg = get_settings()
    verify_sig = bool(getattr(cfg, "SHOPEE_WEBHOOK_SECRET_VERIFY", True))

    if verify_sig and shopee_mall_client.is_configured:
        canonical_url = _build_canonical_webhook_url(request)
        if not shopee_mall_client.verify_webhook_signature(canonical_url, raw_body, authorization):
            # Also try exact request.url in case proxy path differs
            if not shopee_mall_client.verify_webhook_signature(str(request.url), raw_body, authorization):
                raise HTTPException(status_code=401, detail="Invalid Shopee Mall webhook signature.")

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON webhook body.")

    ts_raw = payload.get("timestamp")
    if ts_raw is not None:
        try:
            ts_int = int(ts_raw)
            if abs(int(time.time()) - ts_int) > _WEBHOOK_MAX_SKEW_SECONDS:
                raise HTTPException(status_code=401, detail="Stale Shopee Mall webhook timestamp.")
        except ValueError:
            pass

    # Persist deduplication key in WebhookAuditLog
    body_hash = hashlib.sha256(raw_body or b"{}").hexdigest()
    event_key = f"shopee_mall:{payload.get('code', '')}:{payload.get('timestamp', '')}:{body_hash[:24]}"
    audit = WebhookAuditLog(
        channel_code="SHOPEE_WEBHOOK",
        event_id=event_key,
        payload=payload if isinstance(payload, dict) else {"raw": str(payload)[:500]},
        status="RECEIVED",
    )
    db.add(audit)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        return {"code": 0, "message": "Duplicate webhook ignored", "duplicate": True}

    setting = await shopee_catalog_service.get_or_create_settings(db)
    if not bool(setting.order_sync_enabled):
        audit.status = "IGNORED_DRY_RUN"
        await db.commit()
        return {"code": 0, "message": "Shopee Mall order_sync_enabled=False (ACK)", "ignored": True}

    result = await adapter.handle_order_webhook(dict(request.headers), raw_body, db)
    audit.status = "PROCESSED" if result.get("code") == 0 else "FAILED"
    await db.commit()
    return result


# ==============================================================================
# 2. Credentials, OAuth & Status
# ==============================================================================
@admin_router.put("/credentials", summary="Cập nhật Partner ID / Partner Key riêng cho Shopee Mall")
async def update_shopee_credentials(
    payload: ShopeeCredentialsUpdateRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("system.admin")),
    db: AsyncSession = Depends(get_db),
):
    clean_base: Optional[str] = None
    if payload.base_url:
        parsed = urlparse(payload.base_url.strip())
        if parsed.scheme != "https" or (parsed.hostname or "").lower() not in _ALLOWED_SHOPEE_HOSTS:
            raise HTTPException(
                status_code=400,
                detail="base_url phải là tên miền Shopee Open Platform hợp lệ (https://partner.shopeemobile.com).",
            )
        clean_base = f"https://{parsed.hostname}".rstrip("/")

    if not payload.partner_id.strip().isdigit():
        raise HTTPException(status_code=400, detail="partner_id phải là chuỗi chữ số hợp lệ.")

    shopee_mall_client.save_credentials(
        partner_id=payload.partner_id.strip(),
        partner_key=payload.partner_key.strip(),
        shop_id=payload.shop_id,
        base_url=clean_base,
    )
    await shopee_mall_client.persist_to_db(db)

    if payload.shop_id and shopee_mall_client._sanitize_shop_id(payload.shop_id):
        await shopee_catalog_service.update_settings(
            db,
            {"shop_id": payload.shop_id},
            updated_by=ctx.username,
        )

    return APIResponse.ok(
        data={
            "partner_id": shopee_mall_client.partner_id,
            "shop_id": shopee_mall_client.default_shop_id or None,
            "base_url": shopee_mall_client.base_url,
            "is_configured": shopee_mall_client.is_configured,
        },
        message="Đã lưu thông tin Partner App Shopee Mall (tách biệt hoàn toàn với ShopeeMart).",
    )


@admin_router.get("/auth/url", summary="Tạo link ủy quyền OAuth Shopee Mall")
async def get_shopee_auth_url(
    request: Request,
    redirect_url: Optional[str] = Query(None),
    ctx: EffectiveAuthContext = Depends(require_permission("system.admin")),
    db: AsyncSession = Depends(get_db),
):
    await shopee_mall_client.hydrate_from_db(db)
    if not shopee_mall_client.is_configured:
        raise HTTPException(
            status_code=400,
            detail="Chưa cấu hình SHOPEE_PARTNER_ID và SHOPEE_PARTNER_KEY cho Shopee Mall.",
        )

    if redirect_url:
        final_redirect = _validate_redirect_url(redirect_url.strip())
    else:
        pub = _get_public_base_url()
        if pub:
            final_redirect = f"{pub}/api/v1/shopee/auth/callback"
        else:
            final_redirect = f"{str(request.base_url).rstrip('/')}/api/v1/shopee/auth/callback"

    auth_payload = shopee_mall_client.get_authorization_url(final_redirect)
    auth_url = auth_payload["auth_url"] if isinstance(auth_payload, dict) else str(auth_payload)
    return APIResponse.ok(
        data={
            "auth_url": auth_url,
            "redirect_url": final_redirect,
            "partner_id": shopee_mall_client.partner_id,
            "is_live_credentials": shopee_mall_client.is_configured,
        },
        message="Tạo đường dẫn ủy quyền OAuth Shopee Mall thành công.",
    )


@router.get("/auth/callback", response_class=HTMLResponse, summary="OAuth Callback từ Shopee Open Platform")
async def shopee_auth_callback(
    code: Optional[str] = Query(None),
    shop_id: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    if not code or not shop_id:
        return HTMLResponse(
            content="<h3>Thiếu mã ủy quyền (code) hoặc shop_id từ Shopee.</h3><a href='/admin'>Quay về Admin</a>",
            status_code=400,
        )
    try:
        await shopee_mall_client.hydrate_from_db(db)
        await shopee_mall_client.exchange_code_for_token(
            code=code.strip(), shop_id=shop_id.strip(), db=db
        )
        await shopee_mall_client.persist_to_db(db)

        shop_name: Optional[str] = None
        default_loc: Optional[str] = None
        try:
            info = await shopee_mall_client.get_shop_info(shop_id=shop_id.strip())
            shop_name = str(info.get("shop_name") or (info.get("response") or {}).get("shop_name") or "").strip() or None
        except Exception as info_ex:
            logger.debug("Shopee Mall get_shop_info optional call failed: %s", info_ex)

        try:
            wh = await shopee_mall_client.get_warehouse_detail(shop_id=shop_id.strip())
            wh_list = wh.get("response") if isinstance(wh.get("response"), list) else []
            if wh_list and isinstance(wh_list[0], dict) and wh_list[0].get("location_id"):
                default_loc = str(wh_list[0]["location_id"]).strip()
        except Exception as wh_ex:
            logger.debug("Shopee Mall get_warehouse_detail optional call failed: %s", wh_ex)

        setting = await shopee_catalog_service.get_or_create_settings(db)
        setting.shop_id = shop_id.strip()
        if shop_name:
            setting.shop_name = shop_name[:255]
        if default_loc and not setting.default_location_id:
            setting.default_location_id = default_loc
        setting.last_error = None
        await db.commit()

        safe_sid = html.escape(shop_id.strip())
        safe_name = html.escape(shop_name or f"Shop #{shop_id.strip()}")
        return HTMLResponse(
            content=(
                "<!doctype html><html><head><meta charset='utf-8'><title>Kết nối Shopee Mall thành công</title></head>"
                "<body style='font-family:sans-serif;max-width:560px;margin:60px auto;padding:24px;border:1px solid #e2e8f0;border-radius:12px;'>"
                "<h2 style='color:#059669;margin-top:0'>✅ Kết nối Shopee Mall OAuth thành công!</h2>"
                f"<p>Gian hàng: <strong>{safe_name}</strong> (Shop ID: <code>{safe_sid}</code>)</p>"
                "<p>Chế độ mặc định hiện tại là <strong>Dry-Run an toàn</strong>. Bạn có thể cấu hình kho và bật đồng bộ trong trang Quản trị.</p>"
                "<a href='/admin' style='display:inline-block;padding:10px 18px;background:#ee4d2d;color:#fff;text-decoration:none;border-radius:8px;font-weight:600;'>Quay về Nam An UMP Admin</a>"
                "</body></html>"
            )
        )
    except Exception as ex:
        logger.error("Shopee Mall OAuth callback failed: %s", ex)
        safe_err = html.escape(str(ex))
        return HTMLResponse(
            content=f"<h3>❌ Lỗi kết nối OAuth Shopee Mall</h3><pre>{safe_err}</pre><a href='/admin'>Quay về Admin</a>",
            status_code=500,
        )


@admin_router.get("/status", summary="Trạng thái kết nối, OAuth & thống kê mapping Shopee Mall")
async def get_shopee_status(
    ctx: EffectiveAuthContext = Depends(require_permission("channels.view")),
    db: AsyncSession = Depends(get_db),
):
    await shopee_mall_client.hydrate_from_db(db)
    setting = await shopee_catalog_service.get_or_create_settings(db)
    sid = shopee_mall_client.get_active_shop_id(setting.shop_id)
    entry = shopee_mall_client._token_cache.get(sid) if sid else None

    token_expires_at: Optional[datetime] = None
    remaining: Optional[int] = None
    connected = False
    if isinstance(entry, dict) and not entry.get("unlinked") and entry.get("access_token"):
        exp_ts = float(entry.get("expires_at") or 0.0)
        if exp_ts > 0:
            token_expires_at = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
            remaining = max(0, int(exp_ts - time.time()))
            connected = remaining > 0

    mapping_stats = await shopee_catalog_service.get_mapping_stats(db, shop_id=sid or None)
    return APIResponse.ok(
        data={
            "channel_code": "SHOPEE",
            "is_configured": shopee_mall_client.is_configured,
            "connected": connected,
            "partner_id": shopee_mall_client.partner_id,
            "base_url": shopee_mall_client.base_url,
            "shop_id": sid or None,
            "shop_name": setting.shop_name,
            "token_expires_at": token_expires_at.isoformat() if token_expires_at else None,
            "token_remaining_seconds": remaining,
            "settings": serialize_shopee_setting(setting),
            "mapping_stats": mapping_stats,
            "worker": shopee_sync_worker.get_status(),
        },
        message="Lấy trạng thái Shopee Mall thành công.",
    )


@admin_router.get("/warehouses", summary="Lấy danh sách kho Shopee (location_id) phục vụ cấu hình Multi-Warehouse")
async def get_shopee_warehouses(
    ctx: EffectiveAuthContext = Depends(require_permission("channels.view")),
    db: AsyncSession = Depends(get_db),
):
    await shopee_mall_client.hydrate_from_db(db)
    setting = await shopee_catalog_service.get_or_create_settings(db)
    sid = shopee_mall_client.get_active_shop_id(setting.shop_id)
    if not sid or not shopee_mall_client.has_valid_token(sid):
        raise HTTPException(status_code=400, detail="Shopee Mall chưa kết nối OAuth hợp lệ.")
    try:
        resp = await shopee_mall_client.get_warehouse_detail(shop_id=sid)
        return APIResponse.ok(
            data={"shop_id": sid, "warehouses": resp.get("response") or []},
            message="Lấy danh sách kho Shopee thành công.",
        )
    except ShopeeAPIError as ex:
        raise HTTPException(status_code=502, detail=str(ex))


# ==============================================================================
# 3. User-Configurable Settings
# ==============================================================================
@admin_router.get("/settings", summary="Đọc cấu hình đồng bộ Shopee Mall")
async def get_shopee_settings(
    ctx: EffectiveAuthContext = Depends(require_permission("channels.view")),
    db: AsyncSession = Depends(get_db),
):
    setting = await shopee_catalog_service.get_or_create_settings(db)
    return APIResponse.ok(
        data=serialize_shopee_setting(setting),
        message="Lấy cấu hình Shopee Mall thành công.",
    )


@admin_router.put("/settings", summary="Cập nhật cấu hình kho, nguồn tồn & bật/tắt đồng bộ Shopee Mall")
async def update_shopee_settings(
    payload: ShopeeSyncSettingsUpdateRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("system.admin")),
    db: AsyncSession = Depends(get_db),
):
    updates = payload.model_dump(exclude_unset=True)
    setting = await shopee_catalog_service.update_settings(
        db,
        updates,
        updated_by=ctx.username,
    )
    return APIResponse.ok(
        data=serialize_shopee_setting(setting),
        message="Đã cập nhật cấu hình đồng bộ Shopee Mall.",
    )


# ==============================================================================
# 4. Catalog Match, Stock & Price Sync
# ==============================================================================
@admin_router.post("/catalog/sync", summary="Quét danh mục Shopee Mall và khớp SKU với UMP")
async def sync_shopee_catalog(
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.manage")),
    db: AsyncSession = Depends(get_db),
):
    res = await shopee_catalog_service.sync_catalog_mappings(db)
    return APIResponse.ok(
        data=res,
        message=f"Đồng bộ danh mục Shopee Mall hoàn tất: {res['matched_variants']}/{res['total_variants']} variants khớp SKU.",
    )


@admin_router.get("/mappings", summary="Danh sách mapping sản phẩm/model Shopee Mall <-> SKU UMP")
async def list_shopee_mappings(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    search: Optional[str] = Query(None),
    matched_only: Optional[bool] = Query(None),
    eligible_only: Optional[bool] = Query(None),
    status: Optional[str] = Query(None),
    ctx: EffectiveAuthContext = Depends(require_permission("channels.view")),
    db: AsyncSession = Depends(get_db),
):
    data = await shopee_catalog_service.list_mappings(
        db,
        page=page,
        page_size=page_size,
        search=search,
        matched_only=matched_only,
        eligible_only=eligible_only,
        status=status,
    )
    return APIResponse.ok(data=data, message="Lấy danh sách mapping Shopee Mall thành công.")


@admin_router.post("/sync/stock", summary="Đồng bộ tồn kho lên Shopee Mall (Dry-Run hoặc Live)")
async def trigger_shopee_stock_sync(
    payload: ShopeeSyncRunRequest = ShopeeSyncRunRequest(),
    ctx: EffectiveAuthContext = Depends(require_permission("inventory.update_stock")),
    db: AsyncSession = Depends(get_db),
):
    if not ctx.scope_filter.is_all_stores:
        await shopee_mall_client.hydrate_from_db(db)
        setting = await shopee_catalog_service.get_or_create_settings(db)
        sid = shopee_mall_client.get_active_shop_id(setting.shop_id)
        await ctx.assert_partner_shop_access(db, "SHOPEE", sid)

    res = await shopee_catalog_service.sync_stock(
        db,
        dry_run=payload.dry_run,
        skus=payload.skus,
        force_all=payload.force_all,
        triggered_by=f"MANUAL:{ctx.username}",
    )
    mode_label = "Dry-Run" if res.get("dry_run") else "Live"
    return APIResponse.ok(
        data=res,
        message=f"Đồng bộ tồn kho Shopee Mall ({mode_label}) hoàn tất: {res.get('changed', 0)} thay đổi, {res.get('pushed', 0)} đã đẩy.",
    )


@admin_router.post("/sync/price", summary="Đồng bộ giá bán Poppies SHOPEE lên Shopee Mall (có guardrail)")
async def trigger_shopee_price_sync(
    payload: ShopeeSyncRunRequest = ShopeeSyncRunRequest(),
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.manage")),
    db: AsyncSession = Depends(get_db),
):
    res = await shopee_catalog_service.sync_price(
        db,
        dry_run=payload.dry_run,
        skus=payload.skus,
        force_all=payload.force_all,
        bypass_drop_guard=payload.bypass_drop_guard,
        triggered_by=f"MANUAL:{ctx.username}",
    )
    mode_label = "Dry-Run" if res.get("dry_run") else "Live"
    return APIResponse.ok(
        data=res,
        message=(
            f"Đồng bộ giá Shopee Mall ({mode_label}) hoàn tất: {res.get('changed', 0)} thay đổi, "
            f"chặn {res.get('blocked_anomalies', 0)} bất thường, bỏ qua {res.get('skipped_promo_locked', 0)} đang KM."
        ),
    )


# ==============================================================================
# 5. Orders, Shipping, AWB PDF, CS Store Routing & Returns
# ==============================================================================
@admin_router.post("/orders/poll", summary="Kéo đơn hàng Shopee Mall thủ công (fallback polling)")
async def poll_shopee_orders(
    hours_back: int = Query(24, ge=1, le=336),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.dispatch")),
    db: AsyncSession = Depends(get_db),
):
    res = await adapter.poll_recent_orders(db, hours_back=hours_back)
    return APIResponse.ok(
        data=res,
        message=f"Đã quét {res.get('total_checked', 0)} đơn Shopee Mall (tạo mới {res.get('newly_created', 0)}, cập nhật {res.get('status_synced', 0)}).",
    )


@admin_router.get("/orders/{order_sn}/routing-context", summary="Thông tin đơn Shopee Mall + tồn kho 5 chi nhánh Arito phục vụ CS phân tuyến")
async def get_shopee_order_routing_context(
    order_sn: str,
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view")),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy.orm import selectinload
    from app.models.channel import Channel
    from app.services.arito_inventory_service import arito_service

    setting = await shopee_catalog_service.get_or_create_settings(db)
    sid = shopee_mall_client.get_active_shop_id(setting.shop_id)
    await _assert_shopee_order_scope(db, ctx, order_sn, sid)

    clean_sn = order_sn.strip()
    row = (
        await db.execute(
            select(UnifiedOrder)
            .join(Channel, Channel.id == UnifiedOrder.channel_id)
            .where(
                Channel.code.in_(["SHOPEE", "SHOPEE_MALL"]),
                (UnifiedOrder.channel_order_id == clean_sn) | (UnifiedOrder.id == clean_sn),
            )
            .options(selectinload(UnifiedOrder.items), selectinload(UnifiedOrder.store))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy đơn Shopee Mall '{clean_sn}'.")

    items_out = [
        {
            "sku": str(it.sku or "").strip(),
            "title": str(it.item_name or "Sản phẩm Shopee Mall"),
            "quantity": int(it.quantity or 1),
            "unit_price": float(it.unit_price or 0.0),
        }
        for it in (row.items or [])
    ]
    skus = [it["sku"] for it in items_out if it["sku"] and it["sku"] != "UNKNOWN"]

    arito_live_stock: Dict[str, Any] = {}
    recommendation: Optional[Dict[str, Any]] = None
    if skus:
        try:
            arito_live_stock = await arito_service.get_inventory_by_skus(skus, db=db)
        except Exception as ex:
            logger.warning("Shopee Mall routing-context arito_live_stock fallback for %s: %s", clean_sn, ex)
        try:
            recommendation = await arito_service.recommend_best_store_for_order(
                [{"sku": it["sku"], "quantity": it["quantity"]} for it in items_out if it["sku"]],
                db=db,
            )
        except Exception as ex:
            logger.warning("Shopee Mall routing-context recommendation fallback for %s: %s", clean_sn, ex)

    raw = row.raw_payload if isinstance(row.raw_payload, dict) else {}
    return APIResponse.ok(
        data={
            "order_id": str(row.id),
            "order_sn": str(row.channel_order_id),
            "order_code": str(row.order_code),
            "status": str(row.status.value if hasattr(row.status, "value") else row.status),
            "current_store_code": str(row.store.code) if row.store else None,
            "current_store_name": str(row.store.name) if row.store else None,
            "customer_name": row.customer_name,
            "customer_phone": row.customer_phone,
            "delivery_address": row.delivery_address,
            "customer_note": raw.get("message_to_seller") or None,
            "shipping_carrier": raw.get("shipping_carrier") or None,
            "tracking_no": raw.get("tracking_no") or None,
            "total_amount": float(row.total_amount or 0.0),
            "order_time": row.order_time.isoformat() if row.order_time else None,
            "items": items_out,
            "arito_live_stock": arito_live_stock,
            "recommendation": recommendation,
        },
        message="Lấy dữ liệu tồn kho 5 chi nhánh phân tuyến đơn Shopee Mall thành công.",
    )


@admin_router.post("/orders/{order_sn}/ship", summary="Xác nhận chuẩn bị hàng (ship_order) lên Shopee Mall")
async def ship_shopee_order(
    order_sn: str,
    ctx: EffectiveAuthContext = Depends(require_permission("orders.process")),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy.orm.attributes import flag_modified
    from app.models.channel import Channel
    from app.models.order import UnifiedOrderStatus
    from app.schemas.order import OrderStatusUpdateSchema
    from app.services.order_service import OrderService

    await shopee_mall_client.hydrate_from_db(db)
    setting = await shopee_catalog_service.get_or_create_settings(db)
    sid = shopee_mall_client.get_active_shop_id(setting.shop_id)
    await _assert_shopee_order_scope(db, ctx, order_sn, sid)
    if not sid:
        raise HTTPException(status_code=400, detail="Shopee Mall chưa kết nối OAuth.")
    clean_sn = order_sn.strip()
    resp = await shopee_mall_client.ship_order(order_sn=clean_sn, shop_id=sid)

    tracking_no: Optional[str] = None
    try:
        tn_resp = await shopee_mall_client.get_tracking_number(order_sn=clean_sn, shop_id=sid)
        tracking_no = str((tn_resp.get("response") or {}).get("tracking_number") or "").strip() or None
    except Exception as tn_ex:
        logger.debug("Shopee Mall post-ship get_tracking_number skipped for %s: %s", clean_sn, tn_ex)

    # Sync local UnifiedOrder status -> READY & save tracking_no for AI-POS F10
    order = (
        await db.execute(
            select(UnifiedOrder)
            .join(Channel, Channel.id == UnifiedOrder.channel_id)
            .where(
                Channel.code.in_(["SHOPEE", "SHOPEE_MALL"]),
                UnifiedOrder.channel_order_id == clean_sn,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if order is not None:
        if tracking_no:
            raw = dict(order.raw_payload) if isinstance(order.raw_payload, dict) else {}
            raw["tracking_no"] = tracking_no
            order.raw_payload = raw
            flag_modified(order, "raw_payload")
        if order.status in (UnifiedOrderStatus.PENDING, UnifiedOrderStatus.ACCEPTED, UnifiedOrderStatus.PREPARING):
            try:
                await OrderService.update_order_status(
                    order_id=order.id,
                    update_data=OrderStatusUpdateSchema(
                        new_status=UnifiedOrderStatus.READY,
                        note=f"Xác nhận chuẩn bị hàng Shopee Mall (ship_order)" + (f" · VĐ: {tracking_no}" if tracking_no else ""),
                        changed_by=ctx.username,
                    ),
                    db=db,
                    sync_to_channel=False,
                )
            except Exception as st_ex:
                logger.debug("Shopee Mall post-ship local status transition skipped for %s: %s", clean_sn, st_ex)
        await db.commit()

    return APIResponse.ok(
        data={"shopee_response": resp, "tracking_no": tracking_no},
        message=f"Đã xác nhận chuẩn bị hàng (ship_order) cho đơn Shopee Mall {clean_sn}.",
    )


@admin_router.post("/orders/{order_sn}/cancel", summary="Hủy đơn Shopee Mall")
async def cancel_shopee_order(
    order_sn: str,
    payload: ShopeeOrderCancelRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("orders.cancel")),
    db: AsyncSession = Depends(get_db),
):
    await shopee_mall_client.hydrate_from_db(db)
    setting = await shopee_catalog_service.get_or_create_settings(db)
    sid = shopee_mall_client.get_active_shop_id(setting.shop_id)
    await _assert_shopee_order_scope(db, ctx, order_sn, sid)
    if not sid:
        raise HTTPException(status_code=400, detail="Shopee Mall chưa kết nối OAuth.")
    reason = normalize_shopee_mall_cancel_reason(payload.reason)
    resp = await shopee_mall_client.cancel_order(
        order_sn=order_sn.strip(),
        cancel_reason=reason,
        item_list=payload.item_list,
        shop_id=sid,
    )
    return APIResponse.ok(data=resp, message=f"Đã gửi yêu cầu hủy đơn Shopee Mall {order_sn} ({reason}).")


@admin_router.post("/orders/{order_sn}/buyer-cancel", summary="Chấp nhận / Từ chối yêu cầu hủy từ người mua")
async def handle_shopee_buyer_cancel(
    order_sn: str,
    payload: ShopeeBuyerCancelDecisionRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("orders.process")),
    db: AsyncSession = Depends(get_db),
):
    await shopee_mall_client.hydrate_from_db(db)
    setting = await shopee_catalog_service.get_or_create_settings(db)
    sid = shopee_mall_client.get_active_shop_id(setting.shop_id)
    await _assert_shopee_order_scope(db, ctx, order_sn, sid)
    if not sid:
        raise HTTPException(status_code=400, detail="Shopee Mall chưa kết nối OAuth.")
    resp = await shopee_mall_client.handle_buyer_cancellation(
        order_sn=order_sn.strip(),
        operation=payload.operation,
        shop_id=sid,
    )
    return APIResponse.ok(
        data=resp,
        message=f"Đã xử lý yêu cầu hủy của khách ({payload.operation}) cho đơn {order_sn}.",
    )


@admin_router.post("/orders/{order_sn}/reassign-store", summary="CS điều phối đơn Shopee Mall sang chi nhánh khác")
async def reassign_shopee_order_store(
    order_sn: str,
    payload: ShopeeOrderReassignStoreRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("orders.dispatch")),
    db: AsyncSession = Depends(get_db),
):
    order = await adapter.reassign_order_store(
        order_sn=order_sn.strip(),
        target_store_code=payload.store_code,
        changed_by=ctx.username,
        note=payload.note,
        db=db,
    )
    return APIResponse.ok(
        data={
            "order_id": str(order.id),
            "order_sn": str(order.channel_order_id),
            "store_id": str(order.store_id),
            "target_store_code": payload.store_code,
        },
        message=f"Đã điều phối đơn Shopee Mall {order_sn} sang chi nhánh {payload.store_code}.",
    )


@admin_router.get("/orders/{order_sn}/awb-pdf", summary="Tải phiếu giao hàng (Thermal AWB PDF) từ Shopee Mall")
async def download_shopee_awb_pdf(
    order_sn: str,
    document_type: str = Query("THERMAL_AIR_WAYBILL"),
    package_number: Optional[str] = Query(None),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view")),
    db: AsyncSession = Depends(get_db),
):
    await shopee_mall_client.hydrate_from_db(db)
    setting = await shopee_catalog_service.get_or_create_settings(db)
    sid = shopee_mall_client.get_active_shop_id(setting.shop_id)
    await _assert_shopee_order_scope(db, ctx, order_sn, sid)
    if not sid:
        raise HTTPException(status_code=400, detail="Shopee Mall chưa kết nối OAuth.")
    try:
        pdf_bytes, used_type = await shopee_mall_client.fetch_or_create_shipping_document_pdf(
            order_sn=order_sn.strip(),
            shop_id=sid,
            document_type=document_type,
            package_number=package_number,
        )
    except Exception as ex:
        raise HTTPException(status_code=502, detail=f"Không thể tải AWB PDF từ Shopee Mall: {ex}")

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="shopee_awb_{order_sn.strip()}.pdf"',
            "X-Shopee-Document-Type": used_type,
        },
    )


@admin_router.get("/returns", summary="Danh sách yêu cầu Trả hàng / Hoàn tiền Shopee Mall")
async def list_shopee_returns(
    page_no: int = Query(0, ge=0),
    page_size: int = Query(20, ge=1, le=100),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view", "reports.view_operational")),
    db: AsyncSession = Depends(get_db),
):
    await shopee_mall_client.hydrate_from_db(db)
    setting = await shopee_catalog_service.get_or_create_settings(db)
    sid = shopee_mall_client.get_active_shop_id(setting.shop_id)
    if not ctx.scope_filter.is_all_stores:
        await ctx.assert_partner_shop_access(db, "SHOPEE", sid)
    if not sid or not shopee_mall_client.has_valid_token(sid):
        return APIResponse.ok(
            data={"returns": [], "connected": False},
            message="Shopee Mall chưa kết nối OAuth.",
        )
    resp = await shopee_mall_client.get_return_list(page_no=page_no, page_size=page_size, shop_id=sid)
    return APIResponse.ok(
        data=resp.get("response") or {},
        message="Lấy danh sách trả hàng/hoàn tiền Shopee Mall thành công.",
    )
