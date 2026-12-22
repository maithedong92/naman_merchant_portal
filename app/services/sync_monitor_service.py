from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.models.channel import Channel
from app.models.operational_error import ErrorSeverity, ErrorStatus, OperationalErrorLog
from app.models.product import ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.models.sync_event import ChannelSyncEvent
from app.services.error_service import error_service

logger = logging.getLogger("naman_portal.sync_monitor")

ERROR_SOURCE_META: Dict[str, Dict[str, str]] = {
    "PLATFORM_PROMO_LOCK": {
        "label_vi": "Sàn khóa sửa giá do đang chạy CTKM",
        "suggestion_vi": "UMP đã tự động chuyển SKU sang HẾT HÀNG (tồn = 0) để bảo vệ giá cho tới khi CTKM kết thúc và đồng bộ giá thành công.",
    },
    "PLATFORM_PRODUCT_LOCK": {
        "label_vi": "Sàn tạm khóa chỉnh sửa sản phẩm",
        "suggestion_vi": "Kiểm tra trạng thái kiểm duyệt / khóa chống gian lận của sản phẩm trên Seller Center.",
    },
    "PLATFORM_VALIDATION": {
        "label_vi": "Sàn từ chối dữ liệu (thiếu ảnh / sai định dạng)",
        "suggestion_vi": "Bổ sung ảnh thật, mô tả >= 100 ký tự hoặc chuẩn hóa độ dài tên/giá trên Poppies.",
    },
    "PLATFORM_NOT_FOUND": {
        "label_vi": "SKU chưa tồn tại hoặc đã bị xóa trên sàn",
        "suggestion_vi": "Chạy đồng bộ Menu / map lại item_id hoặc publish SKU lên chi nhánh trên sàn.",
    },
    "PLATFORM_RATE_LIMIT": {
        "label_vi": "Sàn giới hạn tần suất (HTTP 409 / 429)",
        "suggestion_vi": "Sàn đang xử lý bản cập nhật trước đó; hệ thống sẽ tự thử lại ở chu kỳ kế tiếp.",
    },
    "PLATFORM_AUTH": {
        "label_vi": "Token OAuth / API Key sàn hết hạn hoặc sai quyền",
        "suggestion_vi": "Vào Tổng quan kết nối kênh bán (/admin) để gia hạn OAuth hoặc kiểm tra API Key.",
    },
    "UMP_PRICE_GUARD": {
        "label_vi": "UMP chặn giá bất thường (< 1.000đ / giảm sâu)",
        "suggestion_vi": "Kiểm tra lại base_price, custom_price và conversion_rate của SKU trên Poppies ERP.",
    },
    "CONVERSION_RATE_DRIFT": {
        "label_vi": "Lệch giá do tỷ lệ quy đổi (conversion_rate)",
        "suggestion_vi": "Kiểm tra quy cách cân nặng / conversion_rate trên Poppies và đẩy lại giá sàn.",
    },
    "PRICE_DRIFT": {
        "label_vi": "Giá live trên sàn lệch so với Poppies SSOT",
        "suggestion_vi": "Bấm 'Đẩy lại giá' hoặc kiểm tra xem sản phẩm có đang bị CTKM khóa giá hay không.",
    },
    "ERP_SOURCE_ERROR": {
        "label_vi": "Lỗi kết nối / dữ liệu nguồn ERP (Arito / Poppies)",
        "suggestion_vi": "Kiểm tra kết nối Arito SQL / Poppies API trên trang Trạng thái Hệ thống.",
    },
    "NETWORK_ERROR": {
        "label_vi": "Lỗi mạng / Timeout khi gọi API sàn",
        "suggestion_vi": "Kiểm tra độ ổn định kết nối mạng từ máy chủ VPS ra API sàn.",
    },
    "UMP_ADAPTER_ERROR": {
        "label_vi": "Lỗi nội bộ UMP Adapter / Xử lý đồng bộ",
        "suggestion_vi": "Xem chi tiết stack trace trên /system-status để đội kỹ thuật xử lý ngay.",
    },
}


def classify_sync_error(
    error_text: Optional[str],
    *,
    channel_code: Optional[str] = None,
    sync_type: Optional[str] = None,
) -> Tuple[str, str, ErrorSeverity]:
    """
    Deterministically classify where a sync failure came from so operators immediately know
    whether the root cause is Platform Promo Lock, Platform Validation, Auth, ERP, Network, or UMP code.
    Returns `(error_source, root_cause_vi, severity)`.
    """
    raw = str(error_text or "").strip()
    low = raw.lower()

    if any(k in low for k in (
        "has promotion", "ongoing promotion", "in_promotion", "campaign",
        "error_update_price_fail", "discount", "flash sale", "cannot update price",
    )):
        return (
            "PLATFORM_PROMO_LOCK",
            ERROR_SOURCE_META["PLATFORM_PROMO_LOCK"]["label_vi"],
            ErrorSeverity.ERROR,
        )
    if any(k in low for k in (
        "check_product_lock", "anti_fraud", "338300005", "product is locked",
        "item is locked", "product_under_review", "banned",
    )):
        return (
            "PLATFORM_PRODUCT_LOCK",
            ERROR_SOURCE_META["PLATFORM_PRODUCT_LOCK"]["label_vi"],
            ErrorSeverity.WARNING,
        )
    if any(k in low for k in (
        "oauth", "error_auth", "unauthorized", "401", "403", "forbidden",
        "token hết hạn", "invalid_access_token", "invalid token",
    )):
        return (
            "PLATFORM_AUTH",
            ERROR_SOURCE_META["PLATFORM_AUTH"]["label_vi"],
            ErrorSeverity.CRITICAL,
        )
    if any(k in low for k in (
        "below_min_channel_price", "price_anomaly_blocked", "giá bất thường", "drop_guard", "< 1,000", "< 1.000",
    )):
        return (
            "UMP_PRICE_GUARD",
            ERROR_SOURCE_META["UMP_PRICE_GUARD"]["label_vi"],
            ErrorSeverity.WARNING,
        )
    if any(k in low for k in (
        "409", "429", "too frequently", "rate limit", "too many requests", "conflict",
    )):
        return (
            "PLATFORM_RATE_LIMIT",
            ERROR_SOURCE_META["PLATFORM_RATE_LIMIT"]["label_vi"],
            ErrorSeverity.WARNING,
        )
    if any(k in low for k in (
        "not found", "not_found", "404", "error_dish_not_found", "item_not_found",
        "không tồn tại", "deleted",
    )):
        return (
            "PLATFORM_NOT_FOUND",
            ERROR_SOURCE_META["PLATFORM_NOT_FOUND"]["label_vi"],
            ErrorSeverity.WARNING,
        )
    if any(k in low for k in (
        "image is required", "error_param", "422", "unprocessable", "invalid",
        "too long", "too short", "mô tả", "thiếu ảnh", "validation",
    )):
        return (
            "PLATFORM_VALIDATION",
            ERROR_SOURCE_META["PLATFORM_VALIDATION"]["label_vi"],
            ErrorSeverity.ERROR,
        )
    if any(k in low for k in (
        "arito", "poppies", "sql timeout", "fail-closed", "pricing snapshot",
    )):
        return (
            "ERP_SOURCE_ERROR",
            ERROR_SOURCE_META["ERP_SOURCE_ERROR"]["label_vi"],
            ErrorSeverity.ERROR,
        )
    if any(k in low for k in (
        "timeout", "timed out", "connecterror", "all connection attempts failed",
        "network", "502", "503", "504", "readtimeout",
    )):
        return (
            "NETWORK_ERROR",
            ERROR_SOURCE_META["NETWORK_ERROR"]["label_vi"],
            ErrorSeverity.ERROR,
        )
    return (
        "UMP_ADAPTER_ERROR",
        ERROR_SOURCE_META["UMP_ADAPTER_ERROR"]["label_vi"],
        ErrorSeverity.ERROR,
    )


def is_promo_price_lock_error(error_text: Optional[str]) -> bool:
    """True when the error indicates the platform rejected a price update due to an active promotion."""
    if not error_text:
        return False
    src, _, _ = classify_sync_error(error_text)
    return src == "PLATFORM_PROMO_LOCK"


def _promo_lock_key(channel_code: str, shop_id: Optional[str]) -> str:
    ch = str(channel_code or "").strip().upper()
    sid = str(shop_id or "default").strip() or "default"
    return f"{ch}:{sid}"


def get_promo_price_lock(
    prod_obj: Any,
    channel_code: str,
    shop_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Return active promo-price-lock OOS hold metadata for `(channel_code, shop_id)` if present."""
    if prod_obj is None:
        return None
    meta = getattr(prod_obj, "metadata_json", None)
    if not isinstance(meta, dict):
        return None
    locks = meta.get("promo_price_lock_oos")
    if not isinstance(locks, dict):
        return None
    entry = locks.get(_promo_lock_key(channel_code, shop_id))
    return dict(entry) if isinstance(entry, dict) else None


def set_promo_price_lock(
    prod_obj: Any,
    channel_code: str,
    shop_id: Optional[str],
    *,
    target_price: Optional[float],
    reason: str,
) -> bool:
    """Persist promo-price-lock OOS hold on `Product.metadata_json` so stock stays 0 until price sync succeeds."""
    if prod_obj is None:
        return False
    from sqlalchemy.orm.attributes import flag_modified

    meta = dict(getattr(prod_obj, "metadata_json", None) or {})
    locks = dict(meta.get("promo_price_lock_oos") or {})
    locks[_promo_lock_key(channel_code, shop_id)] = {
        "target_price": float(round(float(target_price))) if target_price is not None else None,
        "locked_at": datetime.now(timezone.utc).isoformat(),
        "reason": str(reason or "PLATFORM_PROMO_LOCK")[:300],
    }
    meta["promo_price_lock_oos"] = locks
    prod_obj.metadata_json = meta
    try:
        flag_modified(prod_obj, "metadata_json")
    except Exception:
        pass
    return True


def clear_promo_price_lock(
    prod_obj: Any,
    channel_code: str,
    shop_id: Optional[str],
) -> bool:
    """Clear promo-price-lock OOS hold once price synchronization succeeds."""
    if prod_obj is None:
        return False
    meta = getattr(prod_obj, "metadata_json", None)
    if not isinstance(meta, dict):
        return False
    locks = meta.get("promo_price_lock_oos")
    key = _promo_lock_key(channel_code, shop_id)
    if not isinstance(locks, dict) or key not in locks:
        return False
    from sqlalchemy.orm.attributes import flag_modified

    new_meta = dict(meta)
    new_locks = dict(locks)
    new_locks.pop(key, None)
    if new_locks:
        new_meta["promo_price_lock_oos"] = new_locks
    else:
        new_meta.pop("promo_price_lock_oos", None)
    prod_obj.metadata_json = new_meta
    try:
        flag_modified(prod_obj, "metadata_json")
    except Exception:
        pass
    return True


_HARAVAN_WEIGHT_TITLE_RE = re.compile(
    r"^\s*(\d+(?:[.,]\d+)?)\s*(kg|ký|ky|g|gr|gam|gram)\s*$",
    re.IGNORECASE,
)
_KG_UNIT_TOKENS = frozenset({"KG", "KÝ", "KY", "KILOGRAM"})


def parse_haravan_variant_weight_kg(
    variant_title: Optional[str],
    unit: Optional[str],
) -> Optional[float]:
    """
    For KG-priced ERP products sold on Haravan as weight variants (e.g. `100G`, `250G`, `300G`, `500G`, `1KG`),
    extract the exact KG multiplier from `variant_title`. Returns None for non-KG items or non-weight titles.
    """
    u_norm = str(unit or "").strip().upper()
    if u_norm not in _KG_UNIT_TOKENS:
        return None
    vt = str(variant_title or "").strip()
    if not vt or vt.lower() == "default title":
        return None
    m = _HARAVAN_WEIGHT_TITLE_RE.match(vt)
    if not m:
        return None
    try:
        num = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    if num <= 0:
        return None
    unit_tok = m.group(2).lower()
    if unit_tok in ("g", "gr", "gam", "gram"):
        return round(num / 1000.0, 6)
    return round(num, 6)


def _normalize_module_for_incident(channel_code: str) -> str:
    code = str(channel_code or "CORE").strip().upper()
    if code in ("GRAB", "GRABMART", "GRAB_MART"):
        return "GRABMART"
    if code in ("SHOPEEFOOD", "SHOPEE_FOOD", "NOW_VN"):
        return "SHOPEEFOOD"
    if code in ("SHOPEEMART", "SHOPEE_MART", "SHOPEE_FRESH"):
        return "SHOPEEMART"
    if code in ("SHOPEE", "SHOPEE_MALL"):
        return "SHOPEE"
    if code in ("HARAVAN", "WEB"):
        return "HARAVAN"
    if code in ("POPPIES", "ARITO"):
        return "POPPIES"
    return code[:50]


class SyncMonitorService:
    """
    Unified Cross-Channel Sync Observability & Zero-Leak /system-status Incident Bridge.
    Every outbound sync (PRICE, STOCK, NAME, MENU, PROMOTION, AUTOLIST, PRICE_AUDIT)
    is persisted to `channel_sync_events` and ANY failure/partial/block MUST log into
    `operational_error_logs` so no sync error ever goes unnoticed.
    """

    async def record_sync_event(
        self,
        db: Optional[AsyncSession],
        *,
        channel_code: str,
        sync_type: str,
        status: str,
        summary_message: str,
        store_code: Optional[str] = None,
        sku: Optional[str] = None,
        sku_count: int = 0,
        success_count: int = 0,
        failed_count: int = 0,
        trigger_source: str = "WORKER",
        error_source: Optional[str] = None,
        root_cause_detail: Optional[str] = None,
        items_sample: Optional[List[Dict[str, Any]]] = None,
        duration_ms: Optional[int] = None,
        endpoint: Optional[str] = None,
        incident_severity: Optional[ErrorSeverity] = None,
        incident_error_code: Optional[str] = None,
        skip_incident_log: bool = False,
    ) -> Optional[ChannelSyncEvent]:
        """Record a ChannelSyncEvent and mandatorily log any failure/partial into /system-status."""
        canon_ch = str(channel_code or "CORE").strip().upper()[:32]
        canon_type = str(sync_type or "STOCK").strip().upper()[:24]
        canon_status = str(status or "SUCCESS").strip().upper()[:16]
        is_problem = canon_status in ("FAILED", "PARTIAL", "BLOCKED") or int(failed_count or 0) > 0

        eff_err_source = error_source
        eff_severity = incident_severity or ErrorSeverity.ERROR
        if is_problem and not eff_err_source:
            eff_err_source, _, inferred_sev = classify_sync_error(
                root_cause_detail or summary_message,
                channel_code=canon_ch,
                sync_type=canon_type,
            )
            if incident_severity is None:
                eff_severity = inferred_sev

        trimmed_sample = list(items_sample[:50]) if isinstance(items_sample, list) else None
        eff_sku = str(sku).strip()[:64] if sku else None
        if not eff_sku and trimmed_sample:
            first_sku = trimmed_sample[0].get("sku")
            if first_sku:
                eff_sku = str(first_sku).strip()[:64]

        async def _persist(session: AsyncSession) -> ChannelSyncEvent:
            incident_id: Optional[str] = None
            if is_problem and not skip_incident_log:
                module_name = _normalize_module_for_incident(canon_ch)
                err_code = incident_error_code or f"{module_name}_{canon_type}_{eff_err_source or 'ERROR'}"
                err_code = err_code[:100]
                src_label = (ERROR_SOURCE_META.get(eff_err_source or "", {}) or {}).get(
                    "label_vi", eff_err_source or "Lỗi đồng bộ"
                )
                inc_msg = f"[{canon_ch}/{canon_type}] {src_label}: {summary_message}"
                if root_cause_detail and root_cause_detail not in summary_message:
                    inc_msg = f"{inc_msg} | Chi tiết: {root_cause_detail[:400]}"
                try:
                    inc = await error_service.log_error(
                        db=session,
                        module=module_name,
                        error_code=err_code,
                        message=inc_msg[:1800],
                        severity=eff_severity,
                        endpoint=endpoint or f"sync:{canon_ch.lower()}:{canon_type.lower()}",
                        request_payload={
                            "channel_code": canon_ch,
                            "store_code": store_code,
                            "sync_type": canon_type,
                            "status": canon_status,
                            "error_source": eff_err_source,
                            "sku": eff_sku,
                            "sku_count": int(sku_count or 0),
                            "success_count": int(success_count or 0),
                            "failed_count": int(failed_count or 0),
                            "trigger_source": trigger_source,
                            "items_sample": (trimmed_sample or [])[:10],
                        },
                    )
                    if inc is not None and getattr(inc, "id", None):
                        incident_id = str(inc.id)
                    elif db is not None and session is db:
                        # Caller's DB connection may have timed out during a long HTTP batch;
                        # guarantee zero-leak by persisting via an isolated fresh session.
                        async with AsyncSessionLocal() as retry_db:
                            inc_retry = await error_service.log_error(
                                db=retry_db,
                                module=module_name,
                                error_code=err_code,
                                message=inc_msg[:1800],
                                severity=eff_severity,
                                endpoint=endpoint or f"sync:{canon_ch.lower()}:{canon_type.lower()}",
                                request_payload={
                                    "channel_code": canon_ch,
                                    "store_code": store_code,
                                    "sync_type": canon_type,
                                    "status": canon_status,
                                    "error_source": eff_err_source,
                                    "sku": eff_sku,
                                    "sku_count": int(sku_count or 0),
                                    "success_count": int(success_count or 0),
                                    "failed_count": int(failed_count or 0),
                                    "trigger_source": trigger_source,
                                    "items_sample": (trimmed_sample or [])[:10],
                                },
                            )
                            await retry_db.commit()
                            if inc_retry is not None and getattr(inc_retry, "id", None):
                                incident_id = str(inc_retry.id)
                except Exception as inc_ex:
                    logger.error("SyncMonitorService failed to write OperationalErrorLog: %s", inc_ex)

            event = ChannelSyncEvent(
                channel_code=canon_ch,
                store_code=(str(store_code)[:32] if store_code else None),
                sync_type=canon_type,
                status=canon_status,
                error_source=(str(eff_err_source)[:40] if eff_err_source else None),
                sku=eff_sku,
                sku_count=int(sku_count or 0),
                success_count=int(success_count or 0),
                failed_count=int(failed_count or 0),
                trigger_source=str(trigger_source or "WORKER")[:40],
                summary_message=str(summary_message or "")[:2000],
                root_cause_detail=(str(root_cause_detail)[:2000] if root_cause_detail else None),
                items_sample=trimmed_sample,
                incident_id=incident_id,
                duration_ms=(int(duration_ms) if duration_ms is not None else None),
            )
            session.add(event)
            await session.flush()
            return event

        try:
            use_caller = db is not None and isinstance(db, AsyncSession) and getattr(db, "is_active", True)
            if use_caller:
                ev = await _persist(db)
                await db.commit()
                return ev
            async with AsyncSessionLocal() as iso_db:
                ev = await _persist(iso_db)
                await iso_db.commit()
                return ev
        except Exception as ex:
            logger.debug("SyncMonitorService.record_sync_event skipped cleanly: %s", ex)
            return None

    async def scan_shopeemart_price_drift(
        self,
        db: AsyncSession,
        *,
        trigger_source: str = "MANUAL",
        store_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Live-scan ShopeeMart mapped outlets via `get_item_base_info` and compare
        live `original_price` against Poppies SSOT (`compute_channel_sale_price`).
        Logs full `PRICE_AUDIT` event and mandatory `/system-status` incident if drift > 0.
        """
        from app.modules.shopeemart.service import shopeemart_client
        from app.services.poppies_channel_push import (
            compute_channel_sale_price,
            load_channel_governance_for_products,
        )

        started = time.monotonic()
        await shopeemart_client.hydrate_from_db(db)

        stmt = (
            select(StoreChannelMapping, Store)
            .join(Channel, Channel.id == StoreChannelMapping.channel_id)
            .join(Store, Store.id == StoreChannelMapping.store_id)
            .where(
                Channel.code.in_(["SHOPEEMART", "SHOPEE_MART", "SHOPEE_FRESH"]),
                StoreChannelMapping.is_active == True,
                Store.is_active == True,
            )
        )
        if store_code and store_code.strip().upper() != "ALL":
            stmt = stmt.where(Store.code == store_code.strip())
        scm_rows = (await db.execute(stmt)).all()

        products = (
            await db.execute(select(Product).where(Product.is_active == True))
        ).scalars().all()
        _, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
            db=db,
            raw_channel_code="SHOPEEMART",
            product_ids=[str(p.id) for p in products],
        )

        # Deduplicate shop_id -> (store_code, shop_id)
        shops: List[Tuple[str, str]] = []
        seen_shops = set()
        for scm, st in scm_rows:
            eff_sid = shopeemart_client._pick_best_shop_id(str(scm.partner_store_id))
            if not eff_sid or eff_sid in seen_shops:
                continue
            seen_shops.add(eff_sid)
            shops.append((str(st.code), str(eff_sid)))

        # Build lightweight in-memory lookup & close read transaction BEFORE long HTTP scan
        # so PostgreSQL never hits idle_in_transaction_session_timeout (~60s).
        shop_item_lookups: Dict[str, Dict[int, Tuple[str, str, float, float, float]]] = {}
        for st_code, sid in shops:
            item_lookup: Dict[int, Tuple[str, str, float, float, float]] = {}
            for p in products:
                m = map_by_pid.get(str(p.id))
                m_enabled = (
                    bool(m.get("is_enabled", True))
                    if isinstance(m, dict)
                    else bool(getattr(m, "is_enabled", True))
                ) if m is not None else True
                if not m_enabled:
                    continue
                meta = p.metadata_json if isinstance(p.metadata_json, dict) else {}
                by_shop = (
                    meta.get("shopee_items_by_shop")
                    if isinstance(meta.get("shopee_items_by_shop"), dict)
                    else (
                        meta.get("shopee_item_id_by_shop")
                        if isinstance(meta.get("shopee_item_id_by_shop"), dict)
                        else {}
                    )
                )
                raw_iid = by_shop.get(sid) or (meta.get("shopee_item_id") if str(meta.get("shopee_shop_id") or "") == sid else None)
                if not raw_iid:
                    continue
                try:
                    iid = int(raw_iid)
                except (TypeError, ValueError):
                    continue
                if iid <= 0:
                    continue
                conv = float(getattr(p, "conversion_rate", 1.0) or 1.0)
                m_custom = (
                    m.get("custom_price")
                    if isinstance(m, dict)
                    else getattr(m, "custom_price", None)
                ) if m is not None else None
                raw_p = (
                    float(m_custom)
                    if (has_partner_pricing and m_custom is not None)
                    else float(p.base_price or 0.0)
                )
                exp_p = float(round(compute_channel_sale_price(raw_p, conv)))
                if exp_p < 1000:
                    continue
                item_lookup[iid] = (str(p.sku), str(p.name or ""), exp_p, raw_p, conv)
            shop_item_lookups[sid] = item_lookup

        try:
            await db.rollback()
        except Exception:
            pass

        checked_items = 0
        drifted_items: List[Dict[str, Any]] = []
        banned_items: List[Dict[str, Any]] = []
        api_errors: List[str] = []

        for st_code, sid in shops:
            item_lookup = shop_item_lookups.get(sid) or {}

            all_iids = list(item_lookup.keys())
            for offset in range(0, len(all_iids), 50):
                batch_iids = all_iids[offset: offset + 50]
                try:
                    resp = None
                    last_batch_ex = None
                    for attempt in range(3):
                        try:
                            resp = await shopeemart_client.get_item_base_info(
                                item_id_list=batch_iids,
                                shop_id=sid,
                            )
                            last_batch_ex = None
                            break
                        except Exception as b_ex:
                            last_batch_ex = b_ex
                            low_b = str(b_ex).lower()
                            if attempt < 2 and any(k in low_b for k in ("error_server", "system error", "429", "timeout", "502", "503", "504")):
                                import asyncio
                                await asyncio.sleep(1.0 * (attempt + 1))
                                continue
                            raise
                    if resp is None:
                        raise last_batch_ex or RuntimeError("Empty ShopeeMart response")
                    item_list = (resp.get("response") or {}).get("item_list") or []
                    for it in item_list:
                        if not isinstance(it, dict):
                            continue
                        iid = int(it.get("item_id") or 0)
                        found = item_lookup.get(iid)
                        if not found:
                            continue
                        checked_items += 1
                        p_sku, p_name, exp_p, raw_p, conv = found
                        item_status = str(it.get("item_status") or "").upper()
                        if item_status == "BANNED":
                            banned_items.append({
                                "sku": p_sku,
                                "name": p_name,
                                "store_code": st_code,
                                "shop_id": sid,
                                "item_id": iid,
                                "status": "BANNED",
                            })
                        pi_list = it.get("price_info") or []
                        live_orig = None
                        live_curr = None
                        if isinstance(pi_list, list) and pi_list and isinstance(pi_list[0], dict):
                            live_orig = pi_list[0].get("original_price")
                            live_curr = pi_list[0].get("current_price")
                        if live_orig is None:
                            continue
                        try:
                            live_p = float(live_orig)
                        except (TypeError, ValueError):
                            continue
                        diff = live_p - exp_p
                        if abs(diff) >= 100.0:
                            has_promo = (
                                live_curr is not None
                                and abs(float(live_curr) - live_p) >= 1.0
                            ) or bool(it.get("promotion_id"))
                            is_conv_drift = conv != 1.0 and abs(live_p - float(round(raw_p))) < 100.0
                            if is_conv_drift:
                                err_src = "CONVERSION_RATE_DRIFT"
                                reason_vi = f"Giá sàn ({live_p:,.0f}đ) khớp giá đơn vị gốc nhưng chưa nhân conversion_rate={conv:g} (kỳ vọng {exp_p:,.0f}đ)"
                            elif has_promo:
                                err_src = "PLATFORM_PROMO_LOCK"
                                reason_vi = f"Sản phẩm đang có CTKM trên ShopeeMart nên bị khóa cập nhật giá gốc ({live_p:,.0f}đ vs Poppies {exp_p:,.0f}đ)"
                            else:
                                err_src = "PRICE_DRIFT"
                                reason_vi = f"Giá live ShopeeMart ({live_p:,.0f}đ) lệch {diff:+,.0f}đ so với Poppies ({exp_p:,.0f}đ)"
                            diff_pct = round((diff / exp_p) * 100.0, 1) if exp_p > 0 else 0.0
                            drifted_items.append({
                                "channel_code": "SHOPEEMART",
                                "sku": p_sku,
                                "name": p_name,
                                "store_code": st_code,
                                "shop_id": sid,
                                "item_id": iid,
                                "expected_price": exp_p,
                                "live_price": live_p,
                                "live_current_price": float(live_curr) if live_curr is not None else live_p,
                                "diff_vnd": round(diff),
                                "diff_pct": diff_pct,
                                "conversion_rate": conv,
                                "error_source": err_src,
                                "reason_vi": reason_vi,
                                "can_retry_price": True,
                            })
                except Exception as ex:
                    api_errors.append(f"CN {st_code} (shop {sid}): {ex}")

        duration_ms = int((time.monotonic() - started) * 1000)
        drifted_items.sort(key=lambda x: abs(float(x.get("diff_vnd", 0))), reverse=True)

        drift_cnt = len(drifted_items)
        status = "FAILED" if api_errors else ("PARTIAL" if drift_cnt > 0 else "SUCCESS")
        primary_err_src = None
        if api_errors:
            primary_err_src, _, _ = classify_sync_error(api_errors[0], channel_code="SHOPEEMART", sync_type="PRICE_AUDIT")
        elif drift_cnt > 0:
            conv_cnt = sum(1 for d in drifted_items if d["error_source"] == "CONVERSION_RATE_DRIFT")
            promo_cnt = sum(1 for d in drifted_items if d["error_source"] == "PLATFORM_PROMO_LOCK")
            if promo_cnt >= conv_cnt and promo_cnt > 0:
                primary_err_src = "PLATFORM_PROMO_LOCK"
            elif conv_cnt > 0:
                primary_err_src = "CONVERSION_RATE_DRIFT"
            else:
                primary_err_src = "PRICE_DRIFT"

        summary = (
            f"Quét {checked_items} SKU trên {len(shops)} gian hàng ShopeeMart: "
            f"phát hiện {drift_cnt} SKU lệch giá live"
            + (f", {len(banned_items)} SKU BANNED" if banned_items else "")
            + (f", {len(api_errors)} lỗi API" if api_errors else "")
            + "."
        )
        root_detail = None
        if api_errors:
            root_detail = "; ".join(api_errors[:3])
        elif drifted_items:
            top3 = [
                f"{d['sku']} (CN {d['store_code']}): sàn {d['live_price']:,.0f}đ vs Poppies {d['expected_price']:,.0f}đ [{d['error_source']}]"
                for d in drifted_items[:5]
            ]
            root_detail = " | ".join(top3)

        if drift_cnt > 0 or api_errors:
            try:
                await error_service.auto_resolve_by_code(
                    db=db,
                    module="SHOPEEMART",
                    error_code="SHOPEEMART_LIVE_PRICE_DRIFT_DETECTED",
                    resolution_notes="Đã thay thế bằng kết quả quét lệch giá ShopeeMart mới nhất.",
                )
            except Exception:
                pass
        ev = await self.record_sync_event(
            db,
            channel_code="SHOPEEMART",
            store_code=(store_code.strip() if store_code and store_code.strip().upper() != "ALL" else "ALL"),
            sync_type="PRICE_AUDIT",
            status=status,
            summary_message=summary,
            sku=(drifted_items[0]["sku"] if drifted_items else None),
            sku_count=checked_items,
            success_count=max(0, checked_items - drift_cnt),
            failed_count=drift_cnt + len(api_errors),
            trigger_source=trigger_source,
            error_source=primary_err_src,
            root_cause_detail=root_detail,
            items_sample=drifted_items[:50],
            duration_ms=duration_ms,
            endpoint="sync:shopeemart:price_audit",
            incident_severity=ErrorSeverity.CRITICAL if drift_cnt >= 5 else ErrorSeverity.ERROR,
            incident_error_code="SHOPEEMART_LIVE_PRICE_DRIFT_DETECTED",
        )

        if drift_cnt == 0 and not api_errors:
            try:
                await error_service.auto_resolve_by_code(
                    db=db,
                    module="SHOPEEMART",
                    error_code="SHOPEEMART_LIVE_PRICE_DRIFT_DETECTED",
                    resolution_notes=f"Quét đối chiếu live ShopeeMart ({checked_items} SKU) khớp 100% giá Poppies SSOT.",
                )
            except Exception:
                pass

        return {
            "channel_code": "SHOPEEMART",
            "mode": "LIVE_API",
            "event_id": str(ev.id) if ev else None,
            "incident_id": (str(ev.incident_id) if ev and ev.incident_id else None),
            "shops_scanned": len(shops),
            "checked_items": checked_items,
            "drifted_count": drift_cnt,
            "banned_count": len(banned_items),
            "api_errors": api_errors,
            "drifted_items": drifted_items[:50],
            "duration_ms": duration_ms,
            "summary": summary,
        }

    async def scan_shopeefood_price_drift(
        self,
        db: AsyncSession,
        *,
        trigger_source: str = "MANUAL",
        store_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Live-audit ShopeeFood dish prices (GET /s2s/dish/get) across active restaurants vs Poppies SSOT."""
        from app.modules.shopeefood.adapter import SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE
        from app.modules.shopeefood.service import shopeefood_client
        from app.services.poppies_channel_push import (
            compute_channel_sale_price,
            load_channel_governance_for_products,
        )

        started = time.monotonic()
        products = (
            await db.execute(select(Product).where(Product.is_active == True))
        ).scalars().all()
        _, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
            db=db,
            raw_channel_code="SHOPEEFOOD",
            product_ids=[str(p.id) for p in products],
        )

        sku_lookup: Dict[str, Tuple[str, float, float, float]] = {}
        for p in products:
            m = map_by_pid.get(str(p.id))
            m_enabled = (
                bool(m.get("is_enabled", True))
                if isinstance(m, dict)
                else bool(getattr(m, "is_enabled", True))
            ) if m is not None else True
            if not m_enabled:
                continue
            conv = float(getattr(p, "conversion_rate", 1.0) or 1.0)
            m_custom = (
                m.get("custom_price")
                if isinstance(m, dict)
                else getattr(m, "custom_price", None)
            ) if m is not None else None
            raw_p = (
                float(m_custom)
                if (has_partner_pricing and m_custom is not None and float(m_custom) > 0)
                else float(p.base_price or 0.0)
            )
            exp_p = float(round(compute_channel_sale_price(raw_p, conv)))
            if exp_p < 1000:
                continue
            sku_lookup[str(p.sku).strip()] = (str(p.name or ""), exp_p, raw_p, conv)

        target_stores = (
            [store_code.strip()]
            if store_code and store_code.strip().upper() != "ALL"
            else list(SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE.keys())
        )

        try:
            await db.rollback()
        except Exception:
            pass

        checked_items = 0
        drifted_items: List[Dict[str, Any]] = []
        api_errors: List[str] = []

        for st_code in target_stores:
            try:
                resp = await shopeefood_client.get_dishes(partner_restaurant_id=st_code)
                if not isinstance(resp, dict) or resp.get("result") != "success":
                    api_errors.append(f"CN {st_code}: {resp.get('error') or resp.get('result') or 'API error'}")
                    continue
                dishes = (resp.get("reply") or {}).get("dishes") or []
                for d in dishes:
                    if not isinstance(d, dict) or not d.get("is_active", True):
                        continue
                    sku = str(d.get("partner_dish_id") or "").strip()
                    found = sku_lookup.get(sku)
                    if not found:
                        continue
                    raw_live = d.get("price")
                    if raw_live is None:
                        continue
                    try:
                        live_p = float(raw_live)
                    except (TypeError, ValueError):
                        continue
                    checked_items += 1
                    p_name, exp_p, raw_p, conv = found
                    diff = live_p - exp_p
                    if abs(diff) >= 100.0:
                        is_conv_drift = conv != 1.0 and abs(live_p - float(round(raw_p))) < 100.0
                        if is_conv_drift:
                            err_src = "CONVERSION_RATE_DRIFT"
                            reason_vi = f"Giá ShopeeFood ({live_p:,.0f}đ) khớp giá gốc 1 đơn vị nhưng chưa nhân conversion_rate={conv:g} (kỳ vọng {exp_p:,.0f}đ)"
                        else:
                            err_src = "PRICE_DRIFT"
                            reason_vi = f"Giá live ShopeeFood ({live_p:,.0f}đ) lệch {diff:+,.0f}đ so với Poppies ({exp_p:,.0f}đ)"
                        diff_pct = round((diff / exp_p) * 100.0, 1) if exp_p > 0 else 0.0
                        drifted_items.append({
                            "channel_code": "SHOPEEFOOD",
                            "sku": sku,
                            "name": p_name,
                            "store_code": st_code,
                            "shop_id": str(SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE.get(st_code, st_code)),
                            "item_id": d.get("dish_id"),
                            "expected_price": exp_p,
                            "live_price": live_p,
                            "live_current_price": live_p,
                            "diff_vnd": round(diff),
                            "diff_pct": diff_pct,
                            "conversion_rate": conv,
                            "error_source": err_src,
                            "reason_vi": reason_vi,
                            "can_retry_price": True,
                        })
            except Exception as ex:
                api_errors.append(f"CN {st_code}: {str(ex)[:200]}")

        drifted_items.sort(key=lambda x: abs(x.get("diff_vnd", 0)), reverse=True)
        duration_ms = int((time.monotonic() - started) * 1000)
        drift_cnt = len(drifted_items)
        status = "SUCCESS" if (drift_cnt == 0 and not api_errors) else ("FAILED" if api_errors and checked_items == 0 else "PARTIAL")
        primary_err_src = None
        if api_errors and drift_cnt == 0:
            primary_err_src, _, _ = classify_sync_error(api_errors[0], channel_code="SHOPEEFOOD", sync_type="PRICE_AUDIT")
        elif drift_cnt > 0:
            conv_cnt = sum(1 for d in drifted_items if d["error_source"] == "CONVERSION_RATE_DRIFT")
            primary_err_src = "CONVERSION_RATE_DRIFT" if conv_cnt > 0 else "PRICE_DRIFT"

        summary = (
            f"Quét {checked_items} món đang bán trên {len(target_stores)} gian hàng ShopeeFood: "
            f"phát hiện {drift_cnt} SKU lệch giá live"
            + (f", {len(api_errors)} lỗi API" if api_errors else "")
            + "."
        )
        ev = await self.record_sync_event(
            db,
            channel_code="SHOPEEFOOD",
            store_code=(store_code.strip() if store_code and store_code.strip().upper() != "ALL" else "ALL"),
            sync_type="PRICE_AUDIT",
            status=status,
            summary_message=summary,
            sku=(drifted_items[0]["sku"] if drifted_items else None),
            sku_count=checked_items,
            success_count=max(0, checked_items - drift_cnt),
            failed_count=drift_cnt + len(api_errors),
            trigger_source=trigger_source,
            error_source=primary_err_src,
            root_cause_detail=("; ".join(api_errors[:3]) if api_errors else None),
            items_sample=drifted_items[:50],
            duration_ms=duration_ms,
            endpoint="sync:shopeefood:price_audit",
            incident_severity=ErrorSeverity.CRITICAL if drift_cnt >= 10 else ErrorSeverity.ERROR,
            incident_error_code="SHOPEEFOOD_LIVE_PRICE_DRIFT_DETECTED",
        )
        if drift_cnt == 0 and not api_errors:
            try:
                await error_service.auto_resolve_by_code(
                    db=db,
                    module="SHOPEEFOOD",
                    error_code="SHOPEEFOOD_LIVE_PRICE_DRIFT_DETECTED",
                    resolution_notes=f"Quét đối chiếu live ShopeeFood ({checked_items} món) khớp 100% giá Poppies SSOT.",
                )
            except Exception:
                pass
        return {
            "channel_code": "SHOPEEFOOD",
            "mode": "LIVE_API",
            "event_id": str(ev.id) if ev else None,
            "incident_id": (str(ev.incident_id) if ev and ev.incident_id else None),
            "shops_scanned": len(target_stores),
            "checked_items": checked_items,
            "drifted_count": drift_cnt,
            "api_errors": api_errors,
            "drifted_items": drifted_items[:50],
            "duration_ms": duration_ms,
            "summary": summary,
        }

    async def scan_haravan_price_drift(
        self,
        db: AsyncSession,
        *,
        trigger_source: str = "MANUAL",
    ) -> Dict[str, Any]:
        """Live-audit published Haravan Website variant prices vs Poppies WEB/base_price SSOT."""
        from app.modules.haravan.client import HaravanClient
        from app.services.poppies_channel_push import (
            compute_channel_sale_price,
            load_channel_governance_for_products,
        )

        started = time.monotonic()
        products = (
            await db.execute(select(Product).where(Product.is_active == True))
        ).scalars().all()
        _, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
            db=db,
            raw_channel_code="WEB",
            product_ids=[str(p.id) for p in products],
        )

        sku_lookup: Dict[str, Tuple[str, str, float, float, float]] = {}
        for p in products:
            m = map_by_pid.get(str(p.id))
            m_custom = (
                m.get("custom_price")
                if isinstance(m, dict)
                else getattr(m, "custom_price", None)
            ) if m is not None else None
            raw_p = (
                float(m_custom)
                if (has_partner_pricing and m_custom is not None and float(m_custom) > 0)
                else float(p.base_price or 0.0)
            )
            conv = float(getattr(p, "conversion_rate", 1.0) or 1.0)
            if raw_p < 1000:
                continue
            sku_lookup[str(p.sku).strip()] = (
                str(p.name or ""),
                str(getattr(p, "unit", "") or ""),
                float(round(raw_p)),
                float(round(compute_channel_sale_price(raw_p, conv))),
                conv,
            )

        try:
            await db.rollback()
        except Exception:
            pass

        checked_items = 0
        drifted_items: List[Dict[str, Any]] = []
        api_errors: List[str] = []

        client = HaravanClient()
        try:
            hrv_prods = await client.fetch_products_catalog(
                published_status="published",
                page_size=50,
                max_pages=400,
            )
            seen_vids = set()
            for hp in hrv_prods:
                if not isinstance(hp, dict):
                    continue
                hp_title = str(hp.get("title") or "")
                for v in (hp.get("variants") or []):
                    if not isinstance(v, dict):
                        continue
                    vid = v.get("id")
                    if vid in seen_vids:
                        continue
                    seen_vids.add(vid)
                    sku = str(v.get("sku") or "").strip()
                    found = sku_lookup.get(sku)
                    if not found:
                        continue
                    raw_live = v.get("price")
                    if raw_live is None:
                        continue
                    try:
                        live_p = float(raw_live)
                    except (TypeError, ValueError):
                        continue
                    checked_items += 1
                    p_name, p_unit, exp_unit_p, exp_pack_p, conv = found
                    v_title = str(v.get("title") or "").strip()
                    weight_kg = parse_haravan_variant_weight_kg(v_title, p_unit)
                    if weight_kg is not None:
                        exp_p = float(round(exp_unit_p * weight_kg))
                        if exp_p < 1000.0 or abs(live_p - exp_p) < 100.0:
                            continue
                    else:
                        exp_p = exp_unit_p
                        if abs(live_p - exp_unit_p) < 100.0 or (conv != 1.0 and abs(live_p - exp_pack_p) < 100.0):
                            continue
                    diff = live_p - exp_p
                    diff_pct = round((diff / exp_p) * 100.0, 1) if exp_p > 0 else 0.0
                    weight_note = f" (quy đổi biến thể {v_title} = {exp_unit_p:,.0f}đ × {weight_kg:g})" if weight_kg is not None else ""
                    drifted_items.append({
                        "channel_code": "HARAVAN",
                        "sku": sku,
                        "name": p_name or hp_title,
                        "variant_title": v_title,
                        "weight_factor": weight_kg if weight_kg is not None else 1.0,
                        "store_code": "WEB",
                        "shop_id": "HARAVAN",
                        "item_id": vid,
                        "expected_price": exp_p,
                        "live_price": live_p,
                        "live_current_price": live_p,
                        "diff_vnd": round(diff),
                        "diff_pct": diff_pct,
                        "conversion_rate": weight_kg if weight_kg is not None else conv,
                        "error_source": "PRICE_DRIFT",
                        "reason_vi": f"Giá live Website Haravan ({live_p:,.0f}đ) lệch {diff:+,.0f}đ so với Poppies ({exp_p:,.0f}đ){weight_note}",
                        "can_retry_price": True,
                    })
        except Exception as ex:
            api_errors.append(f"Haravan API: {str(ex)[:200]}")
        finally:
            try:
                await client.close()
            except Exception:
                pass

        drifted_items.sort(key=lambda x: abs(x.get("diff_vnd", 0)), reverse=True)
        duration_ms = int((time.monotonic() - started) * 1000)
        drift_cnt = len(drifted_items)
        status = "SUCCESS" if (drift_cnt == 0 and not api_errors) else ("FAILED" if api_errors and checked_items == 0 else "PARTIAL")
        primary_err_src = None
        if api_errors and drift_cnt == 0:
            primary_err_src, _, _ = classify_sync_error(api_errors[0], channel_code="HARAVAN", sync_type="PRICE_AUDIT")
        elif drift_cnt > 0:
            primary_err_src = "PRICE_DRIFT"

        summary = (
            f"Quét {checked_items} variant đang đăng trên Website Haravan: "
            f"phát hiện {drift_cnt} SKU lệch giá live"
            + (f", {len(api_errors)} lỗi API" if api_errors else "")
            + "."
        )
        if drift_cnt > 0 or api_errors:
            try:
                await error_service.auto_resolve_by_code(
                    db=db,
                    module="HARAVAN",
                    error_code="HARAVAN_LIVE_PRICE_DRIFT_DETECTED",
                    resolution_notes="Đã thay thế bằng kết quả quét lệch giá Haravan mới nhất.",
                )
            except Exception:
                pass
        ev = await self.record_sync_event(
            db,
            channel_code="HARAVAN",
            store_code="WEB",
            sync_type="PRICE_AUDIT",
            status=status,
            summary_message=summary,
            sku=(drifted_items[0]["sku"] if drifted_items else None),
            sku_count=checked_items,
            success_count=max(0, checked_items - drift_cnt),
            failed_count=drift_cnt + len(api_errors),
            trigger_source=trigger_source,
            error_source=primary_err_src,
            root_cause_detail=("; ".join(api_errors[:3]) if api_errors else None),
            items_sample=drifted_items[:50],
            duration_ms=duration_ms,
            endpoint="sync:haravan:price_audit",
            incident_severity=ErrorSeverity.WARNING if drift_cnt > 0 else ErrorSeverity.ERROR,
            incident_error_code="HARAVAN_LIVE_PRICE_DRIFT_DETECTED",
        )
        if drift_cnt == 0 and not api_errors:
            try:
                await error_service.auto_resolve_by_code(
                    db=db,
                    module="HARAVAN",
                    error_code="HARAVAN_LIVE_PRICE_DRIFT_DETECTED",
                    resolution_notes=f"Quét đối chiếu live Website Haravan ({checked_items} variant) khớp 100% giá Poppies SSOT.",
                )
            except Exception:
                pass
        return {
            "channel_code": "HARAVAN",
            "mode": "LIVE_API",
            "event_id": str(ev.id) if ev else None,
            "incident_id": (str(ev.incident_id) if ev and ev.incident_id else None),
            "checked_items": checked_items,
            "drifted_count": drift_cnt,
            "api_errors": api_errors,
            "drifted_items": drifted_items[:50],
            "duration_ms": duration_ms,
            "summary": summary,
        }

    async def scan_shopee_mall_price_drift(
        self,
        db: AsyncSession,
        *,
        trigger_source: str = "MANUAL",
    ) -> Dict[str, Any]:
        """Audit Shopee Mall (`SHOPEE`) mapped item prices vs Poppies SHOPEE SSOT."""
        from app.models.shopee_mapping import ShopeeItemMapping
        from app.services.poppies_channel_push import (
            compute_channel_sale_price,
            load_channel_governance_for_products,
        )

        started = time.monotonic()
        mappings = (
            await db.execute(
                select(ShopeeItemMapping).where(
                    ShopeeItemMapping.product_id.is_not(None),
                    ShopeeItemMapping.item_status == "NORMAL",
                )
            )
        ).scalars().all()
        prod_ids = list({str(m.product_id) for m in mappings if m.product_id})
        products = (
            await db.execute(select(Product).where(Product.id.in_(prod_ids)))
        ).scalars().all() if prod_ids else []
        prod_by_id = {str(p.id): p for p in products}
        _, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
            db=db,
            raw_channel_code="SHOPEE",
            product_ids=prod_ids,
        ) if prod_ids else (True, False, {})

        checked_items = 0
        drifted_items: List[Dict[str, Any]] = []
        for m in mappings:
            p = prod_by_id.get(str(m.product_id))
            if not p or m.current_shopee_price is None:
                continue
            cpm = map_by_pid.get(str(p.id))
            m_custom = (
                cpm.get("custom_price")
                if isinstance(cpm, dict)
                else getattr(cpm, "custom_price", None)
            ) if cpm is not None else None
            raw_p = (
                float(m_custom)
                if (has_partner_pricing and m_custom is not None and float(m_custom) > 0)
                else float(p.base_price or 0.0)
            )
            conv = float(getattr(p, "conversion_rate", 1.0) or 1.0)
            exp_p = float(round(compute_channel_sale_price(raw_p, conv)))
            if exp_p < 1000:
                continue
            checked_items += 1
            live_p = float(m.current_shopee_price)
            diff = live_p - exp_p
            if abs(diff) >= 100.0:
                is_conv_drift = conv != 1.0 and abs(live_p - float(round(raw_p))) < 100.0
                if is_conv_drift:
                    err_src = "CONVERSION_RATE_DRIFT"
                    reason_vi = f"Giá Shopee Mall ({live_p:,.0f}đ) chưa nhân conversion_rate={conv:g} (kỳ vọng {exp_p:,.0f}đ)"
                elif bool(m.has_ongoing_promotion):
                    err_src = "PLATFORM_PROMO_LOCK"
                    reason_vi = f"Sản phẩm đang có CTKM trên Shopee Mall nên bị khóa sửa giá ({live_p:,.0f}đ vs Poppies {exp_p:,.0f}đ)"
                else:
                    err_src = "PRICE_DRIFT"
                    reason_vi = f"Giá Shopee Mall ({live_p:,.0f}đ) lệch {diff:+,.0f}đ so với Poppies ({exp_p:,.0f}đ)"
                drifted_items.append({
                    "channel_code": "SHOPEE",
                    "sku": str(p.sku),
                    "name": str(p.name or m.item_name or p.sku),
                    "store_code": "MALL",
                    "shop_id": str(m.shop_id),
                    "item_id": int(m.item_id),
                    "expected_price": exp_p,
                    "live_price": live_p,
                    "live_current_price": live_p,
                    "diff_vnd": round(diff),
                    "diff_pct": round((diff / exp_p) * 100.0, 1) if exp_p > 0 else 0.0,
                    "conversion_rate": conv,
                    "error_source": err_src,
                    "reason_vi": reason_vi,
                    "can_retry_price": True,
                })

        drifted_items.sort(key=lambda x: abs(x.get("diff_vnd", 0)), reverse=True)
        duration_ms = int((time.monotonic() - started) * 1000)
        drift_cnt = len(drifted_items)
        summary = (
            f"Shopee Mall: chưa có SKU ánh xạ (chưa đồng bộ catalog OAuth)."
            if checked_items == 0
            else f"Quét {checked_items} SKU Shopee Mall: phát hiện {drift_cnt} SKU lệch giá."
        )
        ev = await self.record_sync_event(
            db,
            channel_code="SHOPEE",
            store_code="MALL",
            sync_type="PRICE_AUDIT",
            status="SUCCESS" if drift_cnt == 0 else "PARTIAL",
            summary_message=summary,
            sku=(drifted_items[0]["sku"] if drifted_items else None),
            sku_count=checked_items,
            success_count=max(0, checked_items - drift_cnt),
            failed_count=drift_cnt,
            trigger_source=trigger_source,
            error_source=(drifted_items[0]["error_source"] if drifted_items else None),
            items_sample=drifted_items[:50],
            duration_ms=duration_ms,
            endpoint="sync:shopee:price_audit",
            incident_error_code="SHOPEE_LIVE_PRICE_DRIFT_DETECTED",
        )
        return {
            "channel_code": "SHOPEE",
            "mode": "CATALOG_CACHE",
            "event_id": str(ev.id) if ev else None,
            "incident_id": (str(ev.incident_id) if ev and ev.incident_id else None),
            "checked_items": checked_items,
            "drifted_count": drift_cnt,
            "drifted_items": drifted_items[:50],
            "duration_ms": duration_ms,
            "summary": summary,
        }

    async def scan_grabmart_price_audit(
        self,
        db: AsyncSession,
        *,
        trigger_source: str = "MANUAL",
    ) -> Dict[str, Any]:
        """Audit GrabMart (Push-only API: Grab pulls /grabmart/menu from UMP; check recent Grab sync errors)."""
        started = time.monotonic()
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        recent_fails = (
            await db.execute(
                select(ChannelSyncEvent)
                .where(
                    ChannelSyncEvent.channel_code == "GRAB",
                    ChannelSyncEvent.sync_type.in_(["PRICE", "MENU", "STOCK"]),
                    ChannelSyncEvent.status.in_(["FAILED", "PARTIAL"]),
                    ChannelSyncEvent.created_at >= since,
                )
                .order_by(desc(ChannelSyncEvent.created_at))
                .limit(20)
            )
        ).scalars().all()
        active_prod_cnt = int(
            (await db.execute(select(func.count(Product.id)).where(Product.is_active == True))).scalar() or 0
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        summary = (
            f"GrabMart (Push-only — Grab tự kéo menu từ UMP, {active_prod_cnt} SKU active): "
            + (
                f"có {len(recent_fails)} sự kiện đồng bộ lỗi trong 24h gần nhất."
                if recent_fails
                else "0 lỗi đẩy giá/menu trong 24h gần nhất."
            )
        )
        ev = await self.record_sync_event(
            db,
            channel_code="GRAB",
            store_code="ALL",
            sync_type="PRICE_AUDIT",
            status="SUCCESS" if not recent_fails else "PARTIAL",
            summary_message=summary,
            sku_count=active_prod_cnt,
            success_count=active_prod_cnt,
            failed_count=len(recent_fails),
            trigger_source=trigger_source,
            error_source=(recent_fails[0].error_source if recent_fails else None),
            root_cause_detail=(recent_fails[0].summary_message if recent_fails else None),
            items_sample=[],
            duration_ms=duration_ms,
            endpoint="sync:grab:price_audit",
            skip_incident_log=True,
        )
        return {
            "channel_code": "GRAB",
            "mode": "PUSH_ONLY",
            "event_id": str(ev.id) if ev else None,
            "incident_id": None,
            "checked_items": active_prod_cnt,
            "drifted_count": 0,
            "recent_error_events": len(recent_fails),
            "drifted_items": [],
            "duration_ms": duration_ms,
            "summary": summary,
        }

    async def scan_all_channels_price_drift(
        self,
        db: AsyncSession,
        *,
        trigger_source: str = "MANUAL",
        channel_code: Optional[str] = None,
        store_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run live price-drift audit across ALL connected channels (or 1 specific channel)."""
        started = time.monotonic()
        req_ch = str(channel_code or "ALL").strip().upper()
        targets = (
            ["SHOPEEMART", "SHOPEEFOOD", "HARAVAN", "SHOPEE", "GRAB"]
            if req_ch in ("", "ALL")
            else [req_ch]
        )

        per_channel: List[Dict[str, Any]] = []
        all_drifted: List[Dict[str, Any]] = []
        total_checked = 0
        total_drifted = 0

        for ch in targets:
            if ch == "SHOPEEMART":
                res = await self.scan_shopeemart_price_drift(db, trigger_source=trigger_source, store_code=store_code)
            elif ch == "SHOPEEFOOD":
                res = await self.scan_shopeefood_price_drift(db, trigger_source=trigger_source, store_code=store_code)
            elif ch == "HARAVAN":
                res = await self.scan_haravan_price_drift(db, trigger_source=trigger_source)
            elif ch == "SHOPEE":
                res = await self.scan_shopee_mall_price_drift(db, trigger_source=trigger_source)
            elif ch == "GRAB":
                res = await self.scan_grabmart_price_audit(db, trigger_source=trigger_source)
            else:
                continue
            per_channel.append({
                "channel_code": ch,
                "mode": res.get("mode", "LIVE_API"),
                "checked_items": int(res.get("checked_items") or 0),
                "drifted_count": int(res.get("drifted_count") or 0),
                "summary": res.get("summary") or "",
                "incident_id": res.get("incident_id"),
                "duration_ms": int(res.get("duration_ms") or 0),
            })
            total_checked += int(res.get("checked_items") or 0)
            total_drifted += int(res.get("drifted_count") or 0)
            all_drifted.extend(res.get("drifted_items") or [])

        all_drifted.sort(key=lambda x: abs(x.get("diff_vnd", 0)), reverse=True)
        duration_ms = int((time.monotonic() - started) * 1000)
        summary = (
            f"Quét đối chiếu giá đa kênh ({len(per_channel)} kênh, {total_checked:,} SKU): "
            f"phát hiện {total_drifted} SKU lệch giá live."
        )
        return {
            "channel_code": req_ch,
            "checked_items": total_checked,
            "drifted_count": total_drifted,
            "channel_audits": per_channel,
            "drifted_items": all_drifted[:150],
            "duration_ms": duration_ms,
            "summary": summary,
        }

    async def retry_sku_price_push(
        self,
        db: AsyncSession,
        *,
        channel_code: str,
        sku: str,
        store_code: Optional[str] = None,
        item_id: Optional[int] = None,
        actor_username: str = "ADMIN",
    ) -> Dict[str, Any]:
        """Force-push current Poppies price & stock for a single SKU on a target channel and record exact outcome."""
        from app.services.poppies_channel_push import (
            load_channel_governance_for_products,
            propagate_skus_to_external_channel,
        )

        started = time.monotonic()
        clean_sku = str(sku or "").strip()
        canon_ch = str(channel_code or "SHOPEEMART").strip().upper()
        branch = store_code.strip() if store_code and store_code.strip().upper() not in ("ALL", "WEB", "MALL") else None

        if canon_ch == "HARAVAN":
            from app.models.haravan_inventory import HaravanVariantMapping
            from app.modules.haravan.client import HaravanClient

            prod = (await db.execute(select(Product).where(Product.sku == clean_sku))).scalar_one_or_none()
            if prod is None:
                summaries = [{"channel_code": "HARAVAN", "store_code": "WEB", "success": False, "message": f"Không tìm thấy SKU {clean_sku} trong UMP."}]
            else:
                _, has_pp, map_by_pid = await load_channel_governance_for_products(
                    db=db, raw_channel_code="WEB", product_ids=[str(prod.id)]
                )
                cpm = map_by_pid.get(str(prod.id))
                m_custom = (cpm.get("custom_price") if isinstance(cpm, dict) else getattr(cpm, "custom_price", None)) if cpm is not None else None
                raw_p = float(m_custom) if (has_pp and m_custom is not None and float(m_custom) > 0) else float(prod.base_price or 0.0)
                p_unit = str(getattr(prod, "unit", "") or "")

                target_vids: List[Tuple[int, str]] = []
                if item_id:
                    target_vids.append((int(item_id), ""))
                else:
                    vmaps = (
                        await db.execute(
                            select(HaravanVariantMapping).where(
                                HaravanVariantMapping.sku == clean_sku,
                                HaravanVariantMapping.is_published == True,
                            )
                        )
                    ).scalars().all()
                    target_vids = [(int(vm.haravan_variant_id), str(vm.variant_title or "")) for vm in vmaps]

                summaries = []
                if not target_vids:
                    summaries.append({"channel_code": "HARAVAN", "store_code": "WEB", "success": False, "message": f"Không tìm thấy variant Haravan nào đang đăng cho SKU {clean_sku}."})
                else:
                    client = HaravanClient()
                    try:
                        for vid, cached_vtitle in target_vids:
                            try:
                                live_v = await client.get_variant(vid)
                                vtitle = str(live_v.get("title") or cached_vtitle or "").strip()
                                w_kg = parse_haravan_variant_weight_kg(vtitle, p_unit)
                                target_p = float(round(raw_p * w_kg)) if w_kg is not None else float(round(raw_p))
                                if target_p < 1000.0:
                                    summaries.append({
                                        "channel_code": "HARAVAN",
                                        "store_code": "WEB",
                                        "variant_id": vid,
                                        "success": False,
                                        "message": f"UMP chặn giá bất thường (< 1.000đ) cho variant #{vid} ({vtitle}): {target_p:,.0f}đ",
                                    })
                                    continue
                                await client.update_variant_price(vid, target_p)
                                summaries.append({
                                    "channel_code": "HARAVAN",
                                    "store_code": "WEB",
                                    "variant_id": vid,
                                    "variant_title": vtitle,
                                    "target_price": target_p,
                                    "success": True,
                                    "message": f"Đã cập nhật giá Haravan variant #{vid} ({vtitle or 'Default'}) = {target_p:,.0f}đ",
                                })
                            except Exception as v_ex:
                                summaries.append({
                                    "channel_code": "HARAVAN",
                                    "store_code": "WEB",
                                    "variant_id": vid,
                                    "success": False,
                                    "message": f"Haravan variant #{vid}: {str(v_ex)[:300]}",
                                })
                    finally:
                        try:
                            await client.close()
                        except Exception:
                            pass
        elif canon_ch == "SHOPEE":
            from app.modules.shopee.inventory_price_service import shopee_catalog_service

            res_mall = await shopee_catalog_service.sync_price(
                db,
                dry_run=False,
                skus=[clean_sku],
                force_all=True,
                triggered_by=f"MANUAL_RETRY:{actor_username}",
            )
            mall_errs = res_mall.get("errors") or []
            summaries = [
                {
                    "channel_code": "SHOPEE",
                    "store_code": "MALL",
                    "success": bool(res_mall.get("success")) and not mall_errs,
                    "message": (
                        mall_errs[0].get("error")
                        if mall_errs
                        else f"Đã đẩy giá Shopee Mall ({res_mall.get('pushed', 0)} OK)"
                    ),
                }
            ]
        else:
            summaries = await propagate_skus_to_external_channel(
                db=db,
                raw_channel_code=canon_ch,
                skus=[clean_sku],
                branch_code=branch,
            )
        duration_ms = int((time.monotonic() - started) * 1000)
        ok_cnt = sum(1 for s in summaries if s.get("success"))
        fail_msgs = [str(s.get("message") or "") for s in summaries if not s.get("success")]
        status = "SUCCESS" if (summaries and not fail_msgs) else ("FAILED" if fail_msgs else "PARTIAL")
        err_src = None
        if fail_msgs:
            err_src, _, _ = classify_sync_error(fail_msgs[0], channel_code=canon_ch, sync_type="PRICE")

        summary_msg = (
            f"Đẩy lại giá/tồn SKU {clean_sku} lên {canon_ch}: thành công {ok_cnt}/{len(summaries)} chi nhánh"
            + (f" · Lỗi: {fail_msgs[0]}" if fail_msgs else "")
        )
        ev = await self.record_sync_event(
            db,
            channel_code=canon_ch,
            store_code=branch or "ALL",
            sync_type="PRICE",
            status=status,
            summary_message=summary_msg,
            sku=clean_sku,
            sku_count=len(summaries) or 1,
            success_count=ok_cnt,
            failed_count=len(fail_msgs),
            trigger_source=f"MANUAL_RETRY:{actor_username}",
            error_source=err_src,
            root_cause_detail="; ".join(fail_msgs[:3]) if fail_msgs else None,
            items_sample=summaries[:20],
            duration_ms=duration_ms,
            endpoint=f"sync:{canon_ch.lower()}:manual_retry_price",
        )
        return {
            "event_id": str(ev.id) if ev else None,
            "incident_id": (str(ev.incident_id) if ev and ev.incident_id else None),
            "channel_code": canon_ch,
            "sku": clean_sku,
            "store_code": branch or "ALL",
            "status": status,
            "error_source": err_src,
            "error_source_label": (ERROR_SOURCE_META.get(err_src or "", {}) or {}).get("label_vi"),
            "suggestion_vi": (ERROR_SOURCE_META.get(err_src or "", {}) or {}).get("suggestion_vi"),
            "summaries": summaries,
            "duration_ms": duration_ms,
        }

    async def get_overview(
        self,
        db: AsyncSession,
        *,
        hours: int = 24,
    ) -> Dict[str, Any]:
        since = datetime.now(timezone.utc) - timedelta(hours=max(1, min(168, int(hours or 24))))

        # 1. Aggregates by channel + sync_type + status
        agg_rows = (
            await db.execute(
                select(
                    ChannelSyncEvent.channel_code,
                    ChannelSyncEvent.sync_type,
                    ChannelSyncEvent.status,
                    func.count(ChannelSyncEvent.id),
                    func.coalesce(func.sum(ChannelSyncEvent.failed_count), 0),
                    func.max(ChannelSyncEvent.created_at),
                )
                .where(ChannelSyncEvent.created_at >= since)
                .group_by(
                    ChannelSyncEvent.channel_code,
                    ChannelSyncEvent.sync_type,
                    ChannelSyncEvent.status,
                )
            )
        ).all()

        by_channel: Dict[str, Dict[str, Any]] = {}
        total_events = 0
        total_ok = 0
        total_fail = 0
        for ch, stype, st, cnt, fail_sum, last_at in agg_rows:
            cnt_i = int(cnt or 0)
            total_events += cnt_i
            if st == "SUCCESS":
                total_ok += cnt_i
            else:
                total_fail += cnt_i
            entry = by_channel.setdefault(
                ch,
                {
                    "channel_code": ch,
                    "total_events": 0,
                    "success_events": 0,
                    "failed_events": 0,
                    "failed_items": 0,
                    "last_sync_at": None,
                    "by_type": {},
                },
            )
            entry["total_events"] += cnt_i
            if st == "SUCCESS":
                entry["success_events"] += cnt_i
            else:
                entry["failed_events"] += cnt_i
            entry["failed_items"] += int(fail_sum or 0)
            if last_at and (entry["last_sync_at"] is None or last_at > entry["last_sync_at"]):
                entry["last_sync_at"] = last_at
            t_entry = entry["by_type"].setdefault(stype, {"ok": 0, "fail": 0})
            if st == "SUCCESS":
                t_entry["ok"] += cnt_i
            else:
                t_entry["fail"] += cnt_i

        # 2. Aggregates by error_source
        src_rows = (
            await db.execute(
                select(
                    ChannelSyncEvent.error_source,
                    func.count(ChannelSyncEvent.id),
                    func.coalesce(func.sum(ChannelSyncEvent.failed_count), 0),
                )
                .where(
                    ChannelSyncEvent.created_at >= since,
                    ChannelSyncEvent.error_source.is_not(None),
                )
                .group_by(ChannelSyncEvent.error_source)
                .order_by(desc(func.count(ChannelSyncEvent.id)))
            )
        ).all()
        by_error_source = [
            {
                "error_source": src,
                "label_vi": (ERROR_SOURCE_META.get(src, {}) or {}).get("label_vi", src),
                "suggestion_vi": (ERROR_SOURCE_META.get(src, {}) or {}).get("suggestion_vi", ""),
                "events_count": int(cnt or 0),
                "failed_items": int(fsum or 0),
            }
            for src, cnt, fsum in src_rows
            if src
        ]

        # 3. Open sync-related incidents on /system-status
        open_sync_incidents = int(
            (
                await db.execute(
                    select(func.count(OperationalErrorLog.id)).where(
                        OperationalErrorLog.resolution_status.in_(
                            [ErrorStatus.OPEN.value, ErrorStatus.INVESTIGATING.value]
                        ),
                        or_(
                            OperationalErrorLog.module.in_(
                                ["SHOPEEMART", "GRABMART", "SHOPEEFOOD", "SHOPEE", "HARAVAN", "POPPIES"]
                            ),
                            OperationalErrorLog.error_code.ilike("%SYNC%"),
                            OperationalErrorLog.error_code.ilike("%PRICE%"),
                        ),
                    )
                )
            ).scalar()
            or 0
        )

        # 4. Latest PRICE_AUDIT event per channel (multi-channel combined view)
        audit_channels = ("SHOPEEMART", "SHOPEEFOOD", "HARAVAN", "SHOPEE", "GRAB")
        channel_audits: List[Dict[str, Any]] = []
        combined_items: List[Dict[str, Any]] = []
        total_audit_checked = 0
        total_audit_drifted = 0
        latest_audit_at = None
        latest_audit_id = None
        latest_audit_inc = None

        for a_ch in audit_channels:
            a_ev = (
                await db.execute(
                    select(ChannelSyncEvent)
                    .where(
                        ChannelSyncEvent.sync_type == "PRICE_AUDIT",
                        ChannelSyncEvent.channel_code == a_ch,
                    )
                    .order_by(desc(ChannelSyncEvent.created_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if a_ev is None:
                continue
            raw_items = a_ev.items_sample if isinstance(a_ev.items_sample, list) else []
            ch_checked = int(a_ev.sku_count or 0)
            # Only count actual price-drifted SKUs (do NOT conflate transient API error count into drift count)
            if a_ch == "GRAB":
                ch_drifted = 0
            elif len(raw_items) < 50:
                ch_drifted = len(raw_items)
            else:
                ch_drifted = int(a_ev.failed_count or len(raw_items))
            total_audit_checked += ch_checked
            total_audit_drifted += ch_drifted
            if latest_audit_at is None or a_ev.created_at > latest_audit_at:
                latest_audit_at = a_ev.created_at
                latest_audit_id = str(a_ev.id)
            if a_ev.incident_id and not latest_audit_inc:
                latest_audit_inc = a_ev.incident_id

            for it in raw_items:
                if isinstance(it, dict):
                    row = dict(it)
                    row.setdefault("channel_code", a_ch)
                    row.setdefault("can_retry_price", True)
                    combined_items.append(row)

            channel_audits.append({
                "channel_code": a_ch,
                "mode": "PUSH_ONLY" if a_ch == "GRAB" else ("CATALOG_CACHE" if a_ch == "SHOPEE" else "LIVE_API"),
                "status": a_ev.status,
                "checked_count": ch_checked,
                "drifted_count": ch_drifted,
                "summary_message": a_ev.summary_message,
                "incident_id": a_ev.incident_id,
                "created_at": a_ev.created_at.isoformat(),
            })

        combined_items.sort(key=lambda x: abs(int(x.get("diff_vnd") or 0)), reverse=True)
        latest_audit_payload = (
            {
                "id": latest_audit_id,
                "created_at": latest_audit_at.isoformat() if latest_audit_at else None,
                "status": "SUCCESS" if total_audit_drifted == 0 else "PARTIAL",
                "drifted_count": total_audit_drifted,
                "checked_count": total_audit_checked,
                "summary_message": (
                    f"Quét {len(channel_audits)} kênh ({total_audit_checked:,} SKU): "
                    f"phát hiện {total_audit_drifted} SKU lệch giá live."
                ),
                "incident_id": latest_audit_inc,
                "channel_audits": channel_audits,
                "items_sample": combined_items[:150],
            }
            if channel_audits
            else None
        )

        channels_list = []
        for ch_key in ("SHOPEEMART", "GRAB", "SHOPEEFOOD", "SHOPEE", "HARAVAN"):
            item = by_channel.pop(
                ch_key,
                {
                    "channel_code": ch_key,
                    "total_events": 0,
                    "success_events": 0,
                    "failed_events": 0,
                    "failed_items": 0,
                    "last_sync_at": None,
                    "by_type": {},
                },
            )
            if item["last_sync_at"]:
                item["last_sync_at"] = item["last_sync_at"].isoformat()
            channels_list.append(item)
        for extra in by_channel.values():
            if extra["last_sync_at"]:
                extra["last_sync_at"] = extra["last_sync_at"].isoformat()
            channels_list.append(extra)

        return {
            "window_hours": hours,
            "total_events": total_events,
            "success_events": total_ok,
            "failed_events": total_fail,
            "success_rate_pct": round((total_ok / total_events) * 100.0, 1) if total_events > 0 else 100.0,
            "open_sync_incidents": open_sync_incidents,
            "latest_price_audit": latest_audit_payload,
            "channels": channels_list,
            "by_error_source": by_error_source,
            "error_source_catalog": ERROR_SOURCE_META,
        }

    async def list_events(
        self,
        db: AsyncSession,
        *,
        channel_code: Optional[str] = None,
        sync_type: Optional[str] = None,
        status: Optional[str] = None,
        error_source: Optional[str] = None,
        store_code: Optional[str] = None,
        sku: Optional[str] = None,
        hours: int = 72,
        page: int = 1,
        page_size: int = 40,
    ) -> Tuple[List[Dict[str, Any]], int]:
        since = datetime.now(timezone.utc) - timedelta(hours=max(1, min(336, int(hours or 72))))
        conds = [ChannelSyncEvent.created_at >= since]
        if channel_code:
            conds.append(ChannelSyncEvent.channel_code == channel_code.strip().upper())
        if sync_type:
            conds.append(ChannelSyncEvent.sync_type == sync_type.strip().upper())
        if status:
            conds.append(ChannelSyncEvent.status == status.strip().upper())
        if error_source:
            conds.append(ChannelSyncEvent.error_source == error_source.strip().upper())
        if store_code:
            conds.append(ChannelSyncEvent.store_code == store_code.strip())
        if sku:
            like_q = f"%{sku.strip()}%"
            conds.append(
                or_(
                    ChannelSyncEvent.sku.ilike(like_q),
                    ChannelSyncEvent.summary_message.ilike(like_q),
                    ChannelSyncEvent.root_cause_detail.ilike(like_q),
                )
            )

        total = int(
            (await db.execute(select(func.count(ChannelSyncEvent.id)).where(*conds))).scalar() or 0
        )
        rows = (
            await db.execute(
                select(ChannelSyncEvent)
                .where(*conds)
                .order_by(desc(ChannelSyncEvent.created_at))
                .offset((max(1, page) - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().all()

        items = [
            {
                "id": str(r.id),
                "channel_code": r.channel_code,
                "store_code": r.store_code,
                "sync_type": r.sync_type,
                "status": r.status,
                "error_source": r.error_source,
                "error_source_label": (
                    (ERROR_SOURCE_META.get(r.error_source, {}) or {}).get("label_vi", r.error_source)
                    if r.error_source
                    else None
                ),
                "suggestion_vi": (
                    (ERROR_SOURCE_META.get(r.error_source, {}) or {}).get("suggestion_vi")
                    if r.error_source
                    else None
                ),
                "sku": r.sku,
                "sku_count": int(r.sku_count or 0),
                "success_count": int(r.success_count or 0),
                "failed_count": int(r.failed_count or 0),
                "trigger_source": r.trigger_source,
                "summary_message": r.summary_message,
                "root_cause_detail": r.root_cause_detail,
                "items_sample": r.items_sample or [],
                "incident_id": r.incident_id,
                "duration_ms": r.duration_ms,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
        return items, total


sync_monitor_service = SyncMonitorService()
