from collections import OrderedDict, defaultdict
import json
import logging
import re
import time
import traceback
from typing import Any, Dict, List, Optional, Set, Tuple
import unicodedata
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload

from app.core.config import get_settings
from app.core.exceptions import ValidationError
from app.interfaces.channel_adapter import BaseChannelAdapter
from app.models.channel import Channel
from app.models.haravan_inventory import HaravanVariantMapping
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.product import Category, ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.schemas.order import OrderStatusUpdateSchema
from app.schemas.sync import SyncResult
from app.services.channel_service import channel_service
from app.services.error_service import error_service
from app.services.order_service import OrderService
from app.services.poppies_channel_push import (
    MIN_SAFE_CHANNEL_PRICE_VND,
    apply_channel_governance_to_stock_items,
    compute_channel_sale_price,
    compute_channel_sellable_stock,
    is_anomalous_channel_price,
    load_channel_governance_for_products,
    log_price_anomalies_blocked,
    resolve_channel_product_names,
)
from app.services.poppies_channels import (
    get_channel_family_codes,
    resolve_channel_from_db_result,
)
from app.services.poppies_kit_service import is_marketplace_blocked_kit
from app.modules.shopeefood.service import shopeefood_client

logger = logging.getLogger("naman_portal.modules.shopeefood.adapter")

# Official ShopeeFood numeric restaurant_id per Nam An store code
SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE: Dict[str, int] = {
    "10001": 632674,
    "10004": 1121836,
    "10005": 1144724,
    "10006": 632669,
}

# In-memory store menu cache for ShopeeFood pull requests (/shopeefoodapi/{store_code}.json)
_shopeefood_menu_cache: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_shopeefood_menu_cache_ts: Dict[str, float] = {}
MENU_CACHE_TTL_SECONDS = 300.0
MAX_MENU_CACHE_ENTRIES = 50

# Short-lived cache of live ShopeeFood partner_dish_id sets per store (reduces error_dish_not_found retries)
_shopeefood_live_pids_cache: Dict[str, Set[str]] = {}
_shopeefood_live_pids_cache_ts: Dict[str, float] = {}
LIVE_PIDS_CACHE_TTL_SECONDS = 300.0

# Foody External API v7.0.2 DishStatus enum (Page 9 & Page 22):
#   1 = AVAILABLE (active & sellable; also clears out_of_service)
#   2 = OUT_OF_STOCK (temporary; requires from_time & to_time YYYY-MM-DD HH:MM:SS)
#   3 = INACTIVE (disabled / is_active=False until explicitly re-enabled with status=1)
SHOPEEFOOD_DISH_STATUS_AVAILABLE = 1
SHOPEEFOOD_DISH_STATUS_OUT_OF_STOCK = 2
SHOPEEFOOD_DISH_STATUS_INACTIVE = 3
SHOPEEFOOD_SYNC_BATCH_SIZE = 50


def _normalize_menu_cache_key(store_code: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", str(store_code or ""))


def _extract_money_val(val: Any) -> float:
    """Extract float amount from either a scalar or Foody `{\"value\": ...}` money object."""
    if isinstance(val, dict):
        val = val.get("value")
    if val is None or isinstance(val, bool):
        return 0.0
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def _extract_s2s_items(dish_groups: Any) -> List[Dict[str, Any]]:
    """Flatten Foody `/s2s/order/get_details` nested `dish_groups[].dishes[]` into internal item dicts."""
    items: List[Dict[str, Any]] = []
    if not isinstance(dish_groups, list):
        return items
    for grp in dish_groups:
        if not isinstance(grp, dict):
            continue
        for dish in grp.get("dishes") or []:
            if not isinstance(dish, dict):
                continue
            qty = max(1, int(dish.get("quantity") or 1))
            unit_price = _extract_money_val(dish.get("price"))
            if unit_price <= 0:
                unit_price = _extract_money_val(dish.get("original_price"))
            total_price = _extract_money_val(dish.get("total"))
            items.append({
                "sku": str(dish.get("partner_dish_id") or dish.get("dish_id") or "UNKNOWN"),
                "item_name": dish.get("dish_name") or dish.get("name") or "Món ShopeeFood",
                "quantity": qty,
                "unit_price": unit_price,
                "total_price": total_price if total_price > 0 else unit_price * qty,
                "notes": dish.get("note") or dish.get("notes"),
            })
    return items


async def _retry_shopeefood_dishes_individually(
    api_fn: Any,
    partner_store_id: str,
    dishes: List[Dict[str, Any]],
) -> Tuple[bool, int, List[str]]:
    """Retry each dish individually when a multi-dish batch fails with error_dish_not_found."""
    succeeded = 0
    failed_ids: List[str] = []
    for dish_entry in dishes:
        try:
            single_resp = await api_fn(
                partner_restaurant_id=partner_store_id,
                dishes=[dish_entry],
            )
            if isinstance(single_resp, dict) and single_resp.get("result") == "success":
                succeeded += 1
            else:
                failed_ids.append(str(dish_entry.get("partner_dish_id") or ""))
        except Exception:
            failed_ids.append(str(dish_entry.get("partner_dish_id") or ""))
    return succeeded > 0, succeeded, failed_ids


def invalidate_shopeefood_live_pids_cache(*store_codes: str) -> None:
    """Evict cached live partner_dish_id sets for given stores (or all stores when empty)."""
    if not store_codes:
        _shopeefood_live_pids_cache.clear()
        _shopeefood_live_pids_cache_ts.clear()
        return
    for code in store_codes:
        key = str(code or "").strip()
        if key:
            _shopeefood_live_pids_cache.pop(key, None)
            _shopeefood_live_pids_cache_ts.pop(key, None)


async def _get_cached_live_partner_dish_ids(partner_store_id: str) -> Optional[Set[str]]:
    """Fetch & cache live ShopeeFood partner_dish_ids for a store (TTL 5m). Returns None on API failure."""
    key = str(partner_store_id or "").strip()
    if not key:
        return None
    cached_at = _shopeefood_live_pids_cache_ts.get(key)
    if (
        cached_at is not None
        and key in _shopeefood_live_pids_cache
        and (time.monotonic() - cached_at) <= LIVE_PIDS_CACHE_TTL_SECONDS
    ):
        return _shopeefood_live_pids_cache[key]
    try:
        resp = await shopeefood_client.get_dishes(partner_restaurant_id=key)
        if not isinstance(resp, dict) or resp.get("result") != "success":
            return None
        live_dishes = (resp.get("reply") or {}).get("dishes") or []
        pids = {
            str(d.get("partner_dish_id") or "").strip()
            for d in live_dishes
            if isinstance(d, dict) and str(d.get("partner_dish_id") or "").strip()
        }
        _shopeefood_live_pids_cache[key] = pids
        _shopeefood_live_pids_cache_ts[key] = time.monotonic()
        return pids
    except Exception as ex:
        logger.warning(f"Không thể tải danh sách món live ShopeeFood ({key}): {ex}")
        return None


async def _push_shopeefood_chunk_with_split(
    api_fn: Any,
    partner_store_id: str,
    chunk: List[Dict[str, Any]],
) -> Tuple[int, List[str], Dict[str, Any]]:
    """
    Push a chunk of dishes to ShopeeFood S2S API; if the chunk fails with
    `error_dish_not_found`, binary-split down to single items so one missing dish
    never blocks valid dishes in the batch.
    """
    if not chunk:
        return 0, [], {"result": "success", "reply": None}
    resp = await api_fn(partner_restaurant_id=partner_store_id, dishes=chunk)
    if isinstance(resp, dict) and resp.get("result") == "success":
        return len(chunk), [], resp

    if isinstance(resp, dict) and resp.get("result") == "error_dish_not_found":
        if len(chunk) == 1:
            return 0, [str(chunk[0].get("partner_dish_id") or "")], resp
        if len(chunk) <= 8:
            _, ok_cnt, failed = await _retry_shopeefood_dishes_individually(
                api_fn, partner_store_id, chunk
            )
            return ok_cnt, failed, resp
        mid = len(chunk) // 2
        ok_l, fail_l, resp_l = await _push_shopeefood_chunk_with_split(
            api_fn, partner_store_id, chunk[:mid]
        )
        ok_r, fail_r, resp_r = await _push_shopeefood_chunk_with_split(
            api_fn, partner_store_id, chunk[mid:]
        )
        return ok_l + ok_r, fail_l + fail_r, (resp_r if ok_r > 0 else resp_l)

    return 0, [str(d.get("partner_dish_id") or "") for d in chunk], resp


async def _sync_shopeefood_dishes_batched(
    api_fn: Any,
    partner_store_id: str,
    dishes: List[Dict[str, Any]],
    *,
    chunk_size: int = SHOPEEFOOD_SYNC_BATCH_SIZE,
) -> Tuple[bool, int, List[str], Dict[str, Any], Optional[Dict[str, Any]], int]:
    """
    Push dish updates (status or price) cleanly to ShopeeFood:
    - Small batches (<= 25): direct single call + per-dish retry on error_dish_not_found.
    - Large batches (> 25): pre-filter against cached live partner_dish_ids (skipping non-SF SKUs),
      then push in chunks of `chunk_size` with binary-split fallback.
    Returns: (ok, succeeded_count, failed_ids, last_response, partial_summary, skipped_non_sf_count).
    """
    if not dishes:
        return True, 0, [], {"result": "success", "reply": None}, None, 0

    if len(dishes) <= 25:
        resp = await api_fn(partner_restaurant_id=partner_store_id, dishes=dishes)
        ok = isinstance(resp, dict) and resp.get("result") == "success"
        if ok:
            return True, len(dishes), [], resp, None, 0
        if (
            isinstance(resp, dict)
            and resp.get("result") == "error_dish_not_found"
            and len(dishes) > 1
        ):
            ok, ok_cnt, failed_ids = await _retry_shopeefood_dishes_individually(
                api_fn, partner_store_id, dishes
            )
            if not ok and failed_ids:
                live_pids = await _get_cached_live_partner_dish_ids(partner_store_id)
                if live_pids is not None and all(str(fid).strip() not in live_pids for fid in failed_ids):
                    return (
                        True,
                        ok_cnt,
                        [],
                        {"result": "success", "reply": None, "skipped_not_on_shopeefood": len(failed_ids)},
                        None,
                        len(failed_ids),
                    )
            return ok, ok_cnt, failed_ids, resp, {"succeeded": ok_cnt, "failed_ids": failed_ids}, 0
        if isinstance(resp, dict) and resp.get("result") == "error_dish_not_found":
            req_pids = [str(d.get("partner_dish_id") or "").strip() for d in dishes]
            live_pids = await _get_cached_live_partner_dish_ids(partner_store_id)
            if live_pids is not None and all(pid and pid not in live_pids for pid in req_pids):
                return (
                    True,
                    0,
                    [],
                    {"result": "success", "reply": None, "skipped_not_on_shopeefood": len(dishes)},
                    None,
                    len(dishes),
                )
        return False, 0, [str(d.get("partner_dish_id") or "") for d in dishes], resp, None, 0

    # Large batch (> 25): pre-filter against live ShopeeFood partner_dish_ids to avoid wasted calls
    skipped_non_sf = 0
    filtered = dishes
    live_pids = await _get_cached_live_partner_dish_ids(partner_store_id)
    if live_pids is not None:
        filtered = [
            d for d in dishes
            if str(d.get("partner_dish_id") or "").strip() in live_pids
        ]
        skipped_non_sf = len(dishes) - len(filtered)
        if not filtered:
            return (
                True,
                0,
                [],
                {"result": "success", "reply": None, "skipped_not_on_shopeefood": skipped_non_sf},
                None,
                skipped_non_sf,
            )

    safe_chunk = max(1, int(chunk_size or SHOPEEFOOD_SYNC_BATCH_SIZE))
    total_ok = 0
    all_failed: List[str] = []
    last_resp: Dict[str, Any] = {"result": "success", "reply": None}
    for idx in range(0, len(filtered), safe_chunk):
        chunk = filtered[idx : idx + safe_chunk]
        ok_c, fail_c, resp_c = await _push_shopeefood_chunk_with_split(
            api_fn, partner_store_id, chunk
        )
        total_ok += ok_c
        all_failed.extend(fail_c)
        last_resp = resp_c

    partial = (
        {"succeeded": total_ok, "failed_ids": all_failed, "skipped_not_on_shopeefood": skipped_non_sf}
        if (all_failed or skipped_non_sf)
        else None
    )
    return total_ok > 0, total_ok, all_failed, last_resp, partial, skipped_non_sf


class ShopeeFoodChannelAdapter(BaseChannelAdapter):
    """
    Channel Adapter for ShopeeFood / Foody External S2S API v7.0.2.
    Integrates granular feature toggles:
    - order_webhook_enabled: toggle real-time order ingest
    - auto_confirm_enabled: toggle automatic order confirmation
    - stock_sync_enabled: toggle dish stock/availability sync
    - menu_sync_enabled: toggle menu catalog synchronization
    """

    @property
    def channel_code(self) -> str:
        return "SHOPEEFOOD"

    @property
    def display_name(self) -> str:
        return "ShopeeFood VN"

    # ==========================================================================
    # 1. Menu & Catalog Synchronization
    # ==========================================================================

    async def build_catalog_menu(
        self,
        store_id: str,
        partner_store_id: str,
        db: AsyncSession
    ) -> Dict[str, Any]:
        """
        Build Foody / ShopeeFood JSON catalog format from local database.
        Includes sections, categories, dishes, prices in VND, and operating hours.
        """
        query = (
            select(Product, StoreInventory)
            .join(
                StoreInventory,
                (StoreInventory.product_id == Product.id) & (StoreInventory.store_id == store_id),
                isouter=True,
            )
            .options(selectinload(Product.category), defer(Product.metadata_json))
            .where(Product.is_active == True)
        )
        res = await db.execute(query)
        rows = res.all()

        is_ch_active, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
            db=db,
            raw_channel_code="SHOPEEFOOD",
            product_ids=[str(r[0].id) for r in rows] if rows else None,
        )

        # Match GrabMart's curated online SKU selection & 2,800-item cap
        MAX_SHOPEEFOOD_MENU_ITEMS = 2800
        sorted_rows = sorted(
            rows,
            key=lambda r: (
                0 if (is_ch_active and (map_by_pid.get(str(r[0].id)).is_enabled if map_by_pid.get(str(r[0].id)) is not None else True)) else 1,
                0 if (r[0].image_url or "").strip() else 1,
                0 if (r[1] and not r[1].is_out_of_stock and compute_channel_sellable_stock(r[1].available_stock, getattr(r[0], "conversion_rate", 1.0)) >= 1) else 1,
                str(r[0].sku),
            ),
        )

        # Group items into categories
        category_map: Dict[str, Dict[str, Any]] = {}
        blocked_anomalies: List[Dict[str, Any]] = []
        total_added = 0
        for product, inv in sorted_rows:
            if total_added >= MAX_SHOPEEFOOD_MENU_ITEMS:
                break
            if is_marketplace_blocked_kit(product, "SHOPEEFOOD"):
                continue

            ch_map = map_by_pid.get(str(product.id))
            erp_price = (
                float(ch_map.custom_price)
                if (
                    has_partner_pricing
                    and ch_map is not None
                    and ch_map.custom_price is not None
                    and float(ch_map.custom_price) > 0
                )
                else float(product.base_price or 0)
            )
            conv_rate = getattr(product, "conversion_rate", 1.0)
            item_price = compute_channel_sale_price(erp_price, conv_rate)
            if item_price <= 0:
                continue

            is_enabled_on_channel = bool(
                is_ch_active and (ch_map.is_enabled if ch_map is not None else True)
            )
            anomalous, anomaly_reason = is_anomalous_channel_price(
                item_price, erp_price, conv_rate
            )
            if anomalous:
                if is_enabled_on_channel:
                    blocked_anomalies.append({
                        "sku": str(product.sku),
                        "blocked_price": item_price,
                        "raw_erp_price": erp_price,
                        "conversion_rate": float(conv_rate or 1.0),
                        "reason": anomaly_reason,
                    })
                continue

            cate_name = product.category.name if product.category else "Bách Hóa Tổng Hợp"
            cate_id = product.category.code if product.category else "general"

            if cate_id not in category_map:
                category_map[cate_id] = {
                    "id": str(cate_id),
                    "name": cate_name,
                    "sequence": product.category.sequence if product.category else 99,
                    "sort_type": 1,
                    "availableStatus": "AVAILABLE",
                    "items": [],
                }

            sellable_qty = (
                compute_channel_sellable_stock(inv.available_stock, conv_rate)
                if (inv and inv.available_stock is not None)
                else 0
            )
            is_available = (
                "AVAILABLE"
                if (
                    is_enabled_on_channel
                    and inv
                    and not inv.is_out_of_stock
                    and sellable_qty > 0
                )
                else "UNAVAILABLE"
            )

            eff_name_vi, eff_name_en = resolve_channel_product_names(product, ch_map)
            mapped_dish_id = (
                str(ch_map.channel_item_id).strip()
                if (ch_map is not None and getattr(ch_map, "channel_item_id", None))
                else ""
            )
            dish_item: Dict[str, Any] = {
                "id": mapped_dish_id or str(product.sku),
                "name": eff_name_vi,
                "price": item_price,
                "description": product.description or "",
                "availableStatus": is_available,
                "photos": [product.image_url] if product.image_url else [],
            }
            if eff_name_en:
                dish_item["name_en"] = eff_name_en
            category_map[cate_id]["items"].append(dish_item)
            total_added += 1

        categories_list = list(category_map.values())
        categories_list.sort(key=lambda x: x["sequence"])

        menu_payload = {
            "partnerMerchantID": partner_store_id,
            "currency": {"code": "VND", "symbol": "₫", "exponent": 0},
            "sections": [{
                "id": 1,
                "name": "Regular Menu",
                "serviceHours": {
                    "mon": [{"startTime": "07:00", "endTime": "21:30"}],
                    "tue": [{"startTime": "07:00", "endTime": "21:30"}],
                    "wed": [{"startTime": "07:00", "endTime": "21:30"}],
                    "thu": [{"startTime": "07:00", "endTime": "21:30"}],
                    "fri": [{"startTime": "07:00", "endTime": "21:30"}],
                    "sat": [{"startTime": "07:00", "endTime": "21:30"}],
                    "sun": [{"startTime": "07:00", "endTime": "21:30"}],
                },
                "categories": categories_list,
            }]
        }

        if blocked_anomalies and db is not None:
            await log_price_anomalies_blocked(
                db=db,
                module="SHOPEEFOOD",
                endpoint="/s2s/menu/sync",
                http_method="GET",
                anomalies=blocked_anomalies,
                store_id=store_id,
                log_fn=error_service.log_error,
            )

        cache_key = _normalize_menu_cache_key(partner_store_id) or str(partner_store_id)
        _shopeefood_menu_cache[cache_key] = menu_payload
        _shopeefood_menu_cache.move_to_end(cache_key)
        _shopeefood_menu_cache_ts[cache_key] = time.monotonic()
        while len(_shopeefood_menu_cache) > MAX_MENU_CACHE_ENTRIES:
            evicted_key, _ = _shopeefood_menu_cache.popitem(last=False)
            _shopeefood_menu_cache_ts.pop(evicted_key, None)
        return menu_payload

    async def sync_menu(
        self,
        store_id: str,
        partner_store_id: str,
        db: AsyncSession
    ) -> SyncResult:
        """Sync menu catalog to ShopeeFood if feature is enabled."""
        # Check feature toggle
        enabled = await channel_service.is_feature_enabled(self.channel_code, "menu_sync_enabled", db)
        if not enabled:
            logger.info(f"Đồng bộ thực đơn {self.channel_code} bị bỏ qua do tính năng đang TẮT.")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=False,
                message="Tính năng 'Đồng bộ thực đơn' cho ShopeeFood hiện đang TẮT trong cài đặt quản trị.",
            )

        try:
            menu_data = await self.build_catalog_menu(store_id, partner_store_id, db)
            total_items = sum(
                len(c["items"])
                for s in menu_data.get("sections", [])
                for c in s.get("categories", [])
            )

            # By default, DO NOT invoke Foody /s2s/menu/sync because ShopeeFood's crawler URL
            # may still point at legacy Haravan endpoints (which would wipe partner_dish_id back
            # to 10-digit Haravan IDs). Reconcile live stock & prices in-place via S2S instead.
            allow_crawler_notify = bool(
                getattr(get_settings(), "SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK", False)
            )
            if not allow_crawler_notify:
                reconcile_res = await self.reconcile_store_live_stock_and_prices(
                    store_id=store_id,
                    partner_store_id=partner_store_id,
                    db=db,
                    sync_prices=True,
                    dry_run=False,
                )
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="MENU",
                    success=reconcile_res.success,
                    total_synced=reconcile_res.total_synced,
                    message=(
                        f"Đã làm mới cache thực đơn ({total_items} món) và đối soát trực tiếp S2S "
                        f"tồn/giá ShopeeFood ({partner_store_id}): {reconcile_res.message}"
                    ),
                    details={
                        "mode": "s2s_live_reconcile",
                        "catalog_items_cached": total_items,
                        "reconcile": reconcile_res.details,
                    },
                )

            # Notify ShopeeFood S2S API that new menu is ready (only when crawler URL is verified)
            notify_resp = await shopeefood_client.notify_menu_sync(partner_restaurant_id=partner_store_id)
            if not isinstance(notify_resp, dict) or notify_resp.get("result") != "success":
                err_msg = (
                    notify_resp.get("error")
                    if isinstance(notify_resp, dict)
                    else str(notify_resp)
                ) or "ShopeeFood S2S API did not return success"
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="MENU",
                    success=False,
                    total_synced=0,
                    message=f"Đồng bộ thực đơn ShopeeFood thất bại (Cửa hàng: {partner_store_id}): {err_msg}",
                    details={"notification_response": notify_resp},
                )

            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=True,
                total_synced=total_items,
                message=f"Đã chuẩn bị {total_items} món ăn và thông báo đồng bộ thực đơn tới ShopeeFood (Cửa hàng: {partner_store_id})",
                details={"notification_response": notify_resp},
            )
        except Exception as ex:
            logger.error(f"Lỗi khi đồng bộ menu ShopeeFood chi nhánh {store_id}: {str(ex)}")
            if db is not None:
                try:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    await error_service.log_error(
                        db=db,
                        error_code="SHOPEEFOOD_SYNC_MENU_ERROR",
                        message=f"Lỗi khi đồng bộ menu ShopeeFood chi nhánh {store_id}: {str(ex)}",
                        severity=ErrorSeverity.ERROR,
                        module="SHOPEEFOOD",
                        stack_trace=traceback.format_exc(),
                        endpoint="/shopeefood/menu/sync",
                        http_method="POST",
                    )
                except Exception as log_ex:
                    logger.error(f"Failed to record operational error: {log_ex}")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=False,
                message=f"Lỗi đồng bộ menu ShopeeFood: {str(ex)}",
            )

    def get_cached_menu(self, store_code: str) -> Optional[Dict[str, Any]]:
        """Retrieve pre-built menu from cache for ShopeeFood GET /shopeefoodapi/{code}.json."""
        cache_key = _normalize_menu_cache_key(store_code)
        if not cache_key:
            return None
        cached = _shopeefood_menu_cache.get(cache_key)
        if cached is None:
            return None
        cached_at = _shopeefood_menu_cache_ts.get(cache_key)
        if cached_at is not None and (time.monotonic() - cached_at) > MENU_CACHE_TTL_SECONDS:
            _shopeefood_menu_cache.pop(cache_key, None)
            _shopeefood_menu_cache_ts.pop(cache_key, None)
            return None
        _shopeefood_menu_cache.move_to_end(cache_key)
        return cached

    def invalidate_cached_menu(self, *store_codes: str) -> None:
        """Evict cached store menus when SKU prices or availability change."""
        for code in store_codes:
            if code:
                _shopeefood_menu_cache.pop(code, None)
                _shopeefood_menu_cache_ts.pop(code, None)
                norm = _normalize_menu_cache_key(code)
                if norm:
                    _shopeefood_menu_cache.pop(norm, None)
                    _shopeefood_menu_cache_ts.pop(norm, None)

    # ==========================================================================
    # 2. Inventory / Stock Synchronization
    # ==========================================================================

    async def sync_inventory(
        self,
        store_id: str,
        partner_store_id: str,
        stock_items: List[Dict[str, Any]],
        db: AsyncSession
    ) -> SyncResult:
        """Push dish status (AVAILABLE / OUT_OF_STOCK) and optional price updates to ShopeeFood."""
        enabled = await channel_service.is_feature_enabled(self.channel_code, "stock_sync_enabled", db)
        if not enabled:
            logger.info(f"Đồng bộ tồn kho {self.channel_code} bị bỏ qua do tính năng đang TẮT.")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=False,
                message="Tính năng 'Đồng bộ tồn kho' cho ShopeeFood hiện đang TẮT trong cài đặt quản trị.",
            )

        try:
            has_price_updates = any(it.get("price") is not None for it in stock_items)
            governed_items = await apply_channel_governance_to_stock_items(
                db=db, raw_channel_code="SHOPEEFOOD", stock_items=stock_items
            )
            blocked_anomalies: List[Dict[str, Any]] = []
            dishes = []
            price_dishes = []
            for item in governed_items:
                anom = item.pop("_price_anomaly", None)
                if isinstance(anom, dict):
                    blocked_anomalies.append(anom)
                partner_dish_id = str(
                    item.get("channel_item_id") or item.get("sku") or item.get("product_id")
                )
                is_out = item.get("is_out_of_stock", False)
                dishes.append({
                    "partner_dish_id": partner_dish_id,
                    # Foody v7.0.2: status=1 (AVAILABLE), status=3 (INACTIVE / is_active=False).
                    # Note: status=2 (OUT_OF_STOCK) requires from_time & to_time and auto-expires.
                    "status": (
                        SHOPEEFOOD_DISH_STATUS_INACTIVE
                        if is_out
                        else SHOPEEFOOD_DISH_STATUS_AVAILABLE
                    ),
                })
                raw_p = item.get("price")
                if has_price_updates and raw_p is not None and float(raw_p) > 0:
                    rounded_p = int(round(float(raw_p)))
                    if rounded_p >= int(MIN_SAFE_CHANNEL_PRICE_VND):
                        price_dishes.append({
                            "partner_dish_id": partner_dish_id,
                            "price": rounded_p,
                        })
                    else:
                        blocked_anomalies.append({
                            "sku": partner_dish_id,
                            "blocked_price": rounded_p,
                            "reason": "below_min_channel_price",
                        })

            if blocked_anomalies and db is not None:
                await log_price_anomalies_blocked(
                    db=db,
                    module="SHOPEEFOOD",
                    endpoint="/s2s/dish/bulk_update",
                    http_method="POST",
                    anomalies=blocked_anomalies,
                    store_id=store_id,
                    log_fn=error_service.log_error,
                )

            (
                status_ok,
                status_synced_cnt,
                _status_failed_ids,
                response,
                partial_status_sync,
                _status_skipped_non_sf,
            ) = await _sync_shopeefood_dishes_batched(
                shopeefood_client.update_dish_status,
                partner_store_id,
                dishes,
            )

            price_resp: Optional[Dict[str, Any]] = None
            menu_notify_resp: Optional[Dict[str, Any]] = None
            menu_sync_fallback_skipped: Optional[str] = None
            price_ok = False
            price_synced_cnt = 0
            menu_ok = False
            partial_price_sync: Optional[Dict[str, Any]] = None
            if has_price_updates:
                self.invalidate_cached_menu(partner_store_id)
                if price_dishes:
                    (
                        price_ok,
                        price_synced_cnt,
                        _price_failed_ids,
                        price_resp,
                        partial_price_sync,
                        _price_skipped_non_sf,
                    ) = await _sync_shopeefood_dishes_batched(
                        shopeefood_client.bulk_update_dishes,
                        partner_store_id,
                        price_dishes,
                    )
                    if not price_ok:
                        allow_fallback = bool(
                            getattr(get_settings(), "SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK", False)
                        )
                        if not allow_fallback:
                            logger.warning(
                                f"ShopeeFood bulk_update_dishes trả về {price_resp}; "
                                f"bỏ qua notify_menu_sync tự động (SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK=False) "
                                f"để tránh ShopeeFood crawl URL menu cũ ({partner_store_id})."
                            )
                            menu_sync_fallback_skipped = "disabled_by_config"
                        else:
                            menu_enabled = await channel_service.is_feature_enabled(
                                self.channel_code, "menu_sync_enabled", db
                            )
                            if menu_enabled:
                                logger.warning(
                                    f"ShopeeFood bulk_update_dishes trả về {price_resp}; "
                                    f"kích hoạt notify_menu_sync dự phòng cho cửa hàng {partner_store_id}."
                                )
                                menu_notify_resp = await shopeefood_client.notify_menu_sync(
                                    partner_restaurant_id=partner_store_id
                                )
                                menu_ok = (
                                    isinstance(menu_notify_resp, dict)
                                    and menu_notify_resp.get("result") == "success"
                                )

            details: Dict[str, Any] = {"api_response": response}
            if partial_status_sync is not None:
                details["partial_status_sync"] = partial_status_sync
            if price_resp is not None:
                details["price_update_response"] = price_resp
            if partial_price_sync is not None:
                details["partial_price_sync"] = partial_price_sync
            if menu_notify_resp is not None:
                details["menu_sync_fallback_response"] = menu_notify_resp
            if menu_sync_fallback_skipped is not None:
                details["menu_sync_fallback_skipped"] = menu_sync_fallback_skipped

            price_step_ok = (not has_price_updates) or (not price_dishes) or price_ok or menu_ok
            overall_ok = (status_ok and price_step_ok) or (has_price_updates and (price_ok or menu_ok))
            if not overall_ok:
                err_msg = (
                    (price_resp.get("error") if isinstance(price_resp, dict) else None)
                    or (response.get("error") if isinstance(response, dict) else None)
                    or (response.get("result") if isinstance(response, dict) else str(response))
                    or "ShopeeFood S2S API did not return success"
                )
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="STOCK",
                    success=False,
                    total_synced=0,
                    message=f"Cập nhật tồn kho ShopeeFood thất bại ({partner_store_id}): {err_msg}",
                    details=details,
                )

            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=True,
                total_synced=(
                    price_synced_cnt
                    if (has_price_updates and not status_ok)
                    else status_synced_cnt
                ),
                message=f"Đã cập nhật trạng thái tồn {status_synced_cnt} món trên ShopeeFood ({partner_store_id})",
                details=details,
            )
        except Exception as ex:
            logger.error(f"Lỗi khi cập nhật tồn kho ShopeeFood: {str(ex)}")
            if db is not None:
                try:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    await error_service.log_error(
                        db=db,
                        error_code="SHOPEEFOOD_SYNC_STOCK_ERROR",
                        message=f"Lỗi khi cập nhật tồn kho ShopeeFood (Store {store_id}): {str(ex)}",
                        severity=ErrorSeverity.ERROR,
                        module="SHOPEEFOOD",
                        stack_trace=traceback.format_exc(),
                        endpoint="/shopeefood/inventory/sync",
                        http_method="POST",
                    )
                except Exception as log_ex:
                    logger.error(f"Failed to record operational error: {log_ex}")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=False,
                message=f"Lỗi cập nhật tồn kho ShopeeFood: {str(ex)}",
            )

    async def reconcile_store_live_stock_and_prices(
        self,
        store_id: str,
        partner_store_id: str,
        db: AsyncSession,
        *,
        sync_prices: bool = True,
        dry_run: bool = False,
        chunk_size: int = SHOPEEFOOD_SYNC_BATCH_SIZE,
    ) -> SyncResult:
        """
        Safely reconcile live ShopeeFood dishes whose `partner_dish_id` is a Poppies SKU
        against UMP Arito StoreInventory + Poppies effective prices via direct S2S
        `/s2s/dish/set_statuses` (status=1 AVAILABLE / status=3 INACTIVE) and
        `/s2s/dish/bulk_update` (price). Never triggers `/s2s/menu/sync`.
        """
        enabled = await channel_service.is_feature_enabled(self.channel_code, "stock_sync_enabled", db)
        if not enabled:
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=False,
                message="Tính năng 'Đồng bộ tồn kho' cho ShopeeFood hiện đang TẮT trong cài đặt quản trị.",
            )

        try:
            # Resolve real DB store_id when store_code is passed
            resolved_store_id = store_id
            store_res = await db.execute(
                select(Store.id, Store.code).where(
                    (Store.id == store_id) | (Store.code == partner_store_id)
                )
            )
            store_row = store_res.first()
            if store_row:
                resolved_store_id = str(store_row[0])

            dishes_resp = await shopeefood_client.get_dishes(partner_restaurant_id=partner_store_id)
            if not isinstance(dishes_resp, dict) or dishes_resp.get("result") != "success":
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=resolved_store_id,
                    sync_type="STOCK",
                    success=False,
                    total_synced=0,
                    message=f"Không thể tải danh sách món live ShopeeFood ({partner_store_id}): {dishes_resp}",
                    details={"api_response": dishes_resp},
                )

            live_dishes = (dishes_resp.get("reply") or {}).get("dishes") or []
            live_pids: Set[str] = {
                str(d.get("partner_dish_id") or "").strip()
                for d in live_dishes
                if isinstance(d, dict) and str(d.get("partner_dish_id") or "").strip()
            }
            _shopeefood_live_pids_cache[str(partner_store_id).strip()] = set(live_pids)
            _shopeefood_live_pids_cache_ts[str(partner_store_id).strip()] = time.monotonic()

            if not live_pids:
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=resolved_store_id,
                    sync_type="STOCK",
                    success=True,
                    total_synced=0,
                    message=f"ShopeeFood ({partner_store_id}) chưa có món live nào để đối soát.",
                    details={"total_live_dishes": 0},
                )

            # Load ONLY Products matching live partner_dish_ids (low RAM footprint)
            prod_rows = (
                await db.execute(
                    select(
                        Product.id,
                        Product.sku,
                        Product.base_price,
                        Product.conversion_rate,
                        Product.is_active,
                    ).where(Product.sku.in_(list(live_pids)))
                )
            ).all()
            prod_by_sku: Dict[str, Dict[str, Any]] = {
                str(r[1]).strip(): {
                    "id": str(r[0]),
                    "sku": str(r[1]).strip(),
                    "base_price": float(r[2] or 0.0),
                    "conversion_rate": float(r[3] or 1.0),
                    "is_active": bool(r[4]),
                }
                for r in prod_rows
                if r[1]
            }
            matched_pids = [p["id"] for p in prod_by_sku.values()]

            inv_by_pid: Dict[str, Tuple[float, bool]] = {}
            if matched_pids:
                inv_rows = (
                    await db.execute(
                        select(
                            StoreInventory.product_id,
                            StoreInventory.available_stock,
                            StoreInventory.is_out_of_stock,
                        ).where(
                            StoreInventory.store_id == resolved_store_id,
                            StoreInventory.product_id.in_(matched_pids),
                        )
                    )
                ).all()
                inv_by_pid = {
                    str(r[0]): (float(r[1] or 0.0), bool(r[2]))
                    for r in inv_rows
                }

            ch_res = await db.execute(
                select(Channel).where(Channel.code.in_(get_channel_family_codes("SHOPEEFOOD")))
            )
            sf_ch = await resolve_channel_from_db_result(ch_res, "SHOPEEFOOD")
            has_partner_pricing = bool(
                (sf_ch.config or {}).get("has_partner_pricing", False)
                if sf_ch is not None
                else False
            )
            cpm_by_pid: Dict[str, Tuple[Optional[float], bool]] = {}
            if sf_ch is not None and matched_pids:
                cpm_rows = (
                    await db.execute(
                        select(
                            ChannelProductMapping.product_id,
                            ChannelProductMapping.custom_price,
                            ChannelProductMapping.is_enabled,
                        ).where(
                            ChannelProductMapping.channel_id == sf_ch.id,
                            ChannelProductMapping.product_id.in_(matched_pids),
                        )
                    )
                ).all()
                cpm_by_pid = {
                    str(r[0]): (
                        float(r[1]) if r[1] is not None else None,
                        bool(r[2]),
                    )
                    for r in cpm_rows
                }

            # Release read transaction before outbound HTTP calls
            if hasattr(db, "rollback"):
                try:
                    await db.rollback()
                except Exception:
                    pass

            status_updates: List[Dict[str, Any]] = []
            price_updates: List[Dict[str, Any]] = []
            turned_off_cnt = 0
            turned_on_cnt = 0
            unmatched_active_cnt = 0
            live_sku_dishes = 0
            seen_skus: Set[str] = set()

            for dish in live_dishes:
                if not isinstance(dish, dict):
                    continue
                pid = str(dish.get("partner_dish_id") or "").strip()
                live_active = bool(dish.get("is_active"))
                prod = prod_by_sku.get(pid)
                if not prod:
                    if live_active:
                        unmatched_active_cnt += 1
                    continue
                if pid in seen_skus:
                    continue
                seen_skus.add(pid)
                live_sku_dishes += 1

                avail_raw, inv_oos = inv_by_pid.get(prod["id"], (0.0, True))
                sellable = compute_channel_sellable_stock(avail_raw, prod["conversion_rate"])
                custom_price, cpm_enabled = cpm_by_pid.get(prod["id"], (None, True))

                raw_erp_price = (
                    custom_price
                    if (has_partner_pricing and custom_price is not None)
                    else prod["base_price"]
                )
                eff_price = compute_channel_sale_price(raw_erp_price, prod["conversion_rate"])
                anomalous, anomaly_reason = is_anomalous_channel_price(
                    eff_price, raw_erp_price, prod["conversion_rate"]
                )

                should_be_active = (
                    prod["is_active"]
                    and cpm_enabled
                    and (not inv_oos)
                    and sellable > 0
                    and not (anomalous and anomaly_reason == "below_min_channel_price")
                )

                if should_be_active != live_active:
                    if should_be_active:
                        turned_on_cnt += 1
                    else:
                        turned_off_cnt += 1
                    status_updates.append({
                        "partner_dish_id": pid,
                        "status": (
                            SHOPEEFOOD_DISH_STATUS_AVAILABLE
                            if should_be_active
                            else SHOPEEFOOD_DISH_STATUS_INACTIVE
                        ),
                    })

                if sync_prices and (not anomalous) and eff_price >= float(MIN_SAFE_CHANNEL_PRICE_VND):
                    rounded_target = int(round(eff_price))
                    live_price = int(round(float(dish.get("price") or 0)))
                    if rounded_target != live_price:
                        price_updates.append({
                            "partner_dish_id": pid,
                            "price": rounded_target,
                        })

            status_ok_cnt = 0
            status_failed: List[str] = []
            price_ok_cnt = 0
            price_failed: List[str] = []
            safe_chunk = max(1, int(chunk_size or SHOPEEFOOD_SYNC_BATCH_SIZE))

            if not dry_run:
                for idx in range(0, len(status_updates), safe_chunk):
                    chunk = status_updates[idx : idx + safe_chunk]
                    ok_c, fail_c, _ = await _push_shopeefood_chunk_with_split(
                        shopeefood_client.update_dish_status, partner_store_id, chunk
                    )
                    status_ok_cnt += ok_c
                    status_failed.extend(fail_c)

                for idx in range(0, len(price_updates), safe_chunk):
                    chunk = price_updates[idx : idx + safe_chunk]
                    ok_c, fail_c, _ = await _push_shopeefood_chunk_with_split(
                        shopeefood_client.bulk_update_dishes, partner_store_id, chunk
                    )
                    price_ok_cnt += ok_c
                    price_failed.extend(fail_c)

                self.invalidate_cached_menu(partner_store_id)
            else:
                status_ok_cnt = len(status_updates)
                price_ok_cnt = len(price_updates)

            overall_ok = (len(status_failed) == 0 and len(price_failed) == 0) or (
                status_ok_cnt + price_ok_cnt > 0
            )
            details = {
                "dry_run": dry_run,
                "total_live_dishes": len(live_dishes),
                "live_sku_dishes": live_sku_dishes,
                "unmatched_active_count": unmatched_active_cnt,
                "status_drifted": len(status_updates),
                "status_turned_off": turned_off_cnt,
                "status_turned_on": turned_on_cnt,
                "status_synced": status_ok_cnt,
                "status_failed_count": len(status_failed),
                "status_failed_ids": status_failed[:30],
                "price_drifted": len(price_updates),
                "price_synced": price_ok_cnt,
                "price_failed_count": len(price_failed),
                "price_failed_ids": price_failed[:30],
            }
            return SyncResult(
                channel_code=self.channel_code,
                store_id=resolved_store_id,
                sync_type="STOCK",
                success=overall_ok,
                total_synced=status_ok_cnt + price_ok_cnt,
                message=(
                    f"{'[DRY-RUN] ' if dry_run else ''}Đối soát live ShopeeFood ({partner_store_id}): "
                    f"{live_sku_dishes}/{len(live_dishes)} món chuẩn SKU · "
                    f"Tồn kho cập nhật {status_ok_cnt}/{len(status_updates)} "
                    f"(Tắt {turned_off_cnt}, Mở {turned_on_cnt}) · "
                    f"Giá cập nhật {price_ok_cnt}/{len(price_updates)}"
                ),
                details=details,
            )
        except Exception as ex:
            logger.error(f"Lỗi khi đối soát live ShopeeFood ({partner_store_id}): {ex}")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=False,
                total_synced=0,
                message=f"Lỗi đối soát live ShopeeFood ({partner_store_id}): {ex}",
            )

    # ==========================================================================
    # 3. Inbound Webhook Handling (Orders & Status Updates)
    # ==========================================================================

    @staticmethod
    def _map_webhook_status(raw_status: Any) -> Optional[UnifiedOrderStatus]:
        """Map ShopeeFood / Foody numeric or string status to UnifiedOrderStatus."""
        if raw_status is None:
            return None
        if isinstance(raw_status, int) or (isinstance(raw_status, str) and raw_status.strip().isdigit()):
            code = int(str(raw_status).strip())
            # Foody External API v7.0.2 OrderMerchantStatus & OrderUpdateStatus codes
            numeric_map = {
                0: UnifiedOrderStatus.ACCEPTED,   # OrderUpdateStatus.CONFIRM
                1: UnifiedOrderStatus.PICKED_UP,  # OrderMerchantStatus.PICKED
                2: UnifiedOrderStatus.DELIVERED,  # OrderMerchantStatus.DELIVERED
                3: UnifiedOrderStatus.ACCEPTED,   # OrderMerchantStatus.CONFIRMED
                5: UnifiedOrderStatus.PENDING,    # OrderMerchantStatus.M_ASSIGNED
                6: UnifiedOrderStatus.PENDING,    # OrderMerchantStatus.M_RECEIVED
                7: UnifiedOrderStatus.CANCELLED,  # OrderMerchantStatus.M_OUT_OF_SERVICE
                8: UnifiedOrderStatus.CANCELLED,  # OrderMerchantStatus.CANCELLED
                9: UnifiedOrderStatus.PENDING,    # OrderMerchantStatus.M_TIMEOUT (S2S confirm timeout -> falls back to Merchant App)
            }
            return numeric_map.get(code)

        s = str(raw_status).strip().upper()
        string_map = {
            "PENDING": UnifiedOrderStatus.PENDING,
            "NEW": UnifiedOrderStatus.PENDING,
            "CREATED": UnifiedOrderStatus.PENDING,
            "CONFIRMED": UnifiedOrderStatus.ACCEPTED,
            "ACCEPTED": UnifiedOrderStatus.ACCEPTED,
            "PREPARING": UnifiedOrderStatus.PREPARING,
            "PROCESSING": UnifiedOrderStatus.PREPARING,
            "COOKING": UnifiedOrderStatus.PREPARING,
            "READY": UnifiedOrderStatus.READY,
            "READY_FOR_PICKUP": UnifiedOrderStatus.READY,
            "PACKED": UnifiedOrderStatus.READY,
            "PICKED_UP": UnifiedOrderStatus.PICKED_UP,
            "SHIPPED": UnifiedOrderStatus.PICKED_UP,
            "DELIVERING": UnifiedOrderStatus.PICKED_UP,
            "DELIVERED": UnifiedOrderStatus.DELIVERED,
            "COMPLETED": UnifiedOrderStatus.DELIVERED,
            "DONE": UnifiedOrderStatus.DELIVERED,
            "CANCELLED": UnifiedOrderStatus.CANCELLED,
            "CANCELED": UnifiedOrderStatus.CANCELLED,
            "CANCEL": UnifiedOrderStatus.CANCELLED,
            "OUT_OF_SERVICE": UnifiedOrderStatus.CANCELLED,
            "REJECTED": UnifiedOrderStatus.CANCELLED,
            "FAILED": UnifiedOrderStatus.CANCELLED,
        }
        return string_map.get(s)

    async def handle_order_webhook(
        self,
        headers: Dict[str, str],
        raw_body: bytes,
        db: AsyncSession,
        verified_order_details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Process incoming ShopeeFood order or update_order webhook.
        Checks if 'order_webhook_enabled' is active.
        If 'auto_confirm_enabled' is active, auto-transitions new order to ACCEPTED and notifies Foody.
        When existing order is updated (created is False), updates driver info and transitions status.
        When `verified_order_details` is supplied (S2S Proof-of-Order), hydrates full order items & totals.
        """
        enabled = await channel_service.is_feature_enabled(self.channel_code, "order_webhook_enabled", db)
        if not enabled:
            logger.warning("Nhận webhook đơn hàng ShopeeFood nhưng tính năng 'Nhận đơn qua Webhook' đang TẮT.")
            return {
                "result": "failed",
                "error": "Tính năng nhận webhook đơn hàng ShopeeFood hiện đang tạm dừng bởi Quản trị viên."
            }

        payload = json.loads(raw_body.decode("utf-8"))
        auto_confirm = await channel_service.is_feature_enabled(self.channel_code, "auto_confirm_enabled", db)

        if verified_order_details is not None:
            details = verified_order_details if isinstance(verified_order_details, dict) else {}
            details_rest = details.get("restaurant") if isinstance(details.get("restaurant"), dict) else {}

            partner_restaurant_id = str(
                details_rest.get("partner_restaurant_id") or details_rest.get("id") or ""
            ).strip()
            if not partner_restaurant_id:
                raise ValueError("Verified S2S ShopeeFood order details missing restaurant identifier.")

            channel_order_id = str(
                details.get("code") or details.get("order_code") or details.get("order_id") or ""
            ).strip()
            raw_status = details.get("status") if details.get("status") is not None else details.get("order_status")
            mapped_status = self._map_webhook_status(raw_status)

            if mapped_status in (
                UnifiedOrderStatus.CANCELLED,
                UnifiedOrderStatus.DELIVERED,
                UnifiedOrderStatus.PICKED_UP,
                UnifiedOrderStatus.READY,
                UnifiedOrderStatus.PREPARING,
            ):
                initial_status = mapped_status
            else:
                initial_status = UnifiedOrderStatus.ACCEPTED if auto_confirm else (mapped_status or UnifiedOrderStatus.PENDING)

            deliver_addr = details.get("deliver_address") if isinstance(details.get("deliver_address"), dict) else {}
            customer_obj = details.get("customer") if isinstance(details.get("customer"), dict) else {}
            customer_name = customer_obj.get("name") or deliver_addr.get("name")
            customer_phone = customer_obj.get("phone") or deliver_addr.get("phone")
            delivery_address = deliver_addr.get("address") or customer_obj.get("address")

            driver_info = details.get("assignee") if isinstance(details.get("assignee"), dict) else {}
            driver_name = driver_info.get("name")
            driver_phone = driver_info.get("phone")
            driver_plate = (
                driver_info.get("license_plate")
                or driver_info.get("plate")
                or driver_info.get("vehicle_number")
            )

            customer_bill = details.get("customer_bill") if isinstance(details.get("customer_bill"), dict) else {}
            subtotal_amount = _extract_money_val(details.get("order_value"))
            discount_amount = _extract_money_val(details.get("total_merchant_discount"))
            delivery_fee = _extract_money_val(customer_bill.get("shipping_fee"))
            total_amount = _extract_money_val(details.get("total_value"))

            order_data = {
                "display_order_id": channel_order_id[-6:] if channel_order_id else None,
                "initial_status": initial_status,
                "subtotal_amount": subtotal_amount,
                "discount_amount": discount_amount,
                "delivery_fee": delivery_fee,
                "total_amount": total_amount,
                "customer_name": customer_name,
                "customer_phone": customer_phone,
                "delivery_address": delivery_address,
                "driver_name": driver_name,
                "driver_phone": driver_phone,
                "driver_license_plate": driver_plate,
                "raw_payload": {"webhook": payload, "s2s_order_details": details},
            }
            items_data = _extract_s2s_items(details.get("dish_groups"))
            status_note = (
                details.get("cancel_reason")
                or details.get("cancellation_reason")
                or details.get("note")
                or details.get("message")
                or "ShopeeFood S2S verified update"
            )
        else:
            partner_restaurant_id = str(
                payload.get("partner_restaurant_id")
                or payload.get("restaurant_id")
                or "10001"
            )
            channel_order_id = str(
                payload.get("order_id") or payload.get("order_code") or ""
            )

            raw_status = (
                payload.get("order_status")
                if payload.get("order_status") is not None
                else payload.get("status")
            )
            mapped_status = self._map_webhook_status(raw_status)

            if mapped_status in (
                UnifiedOrderStatus.CANCELLED,
                UnifiedOrderStatus.DELIVERED,
                UnifiedOrderStatus.PICKED_UP,
                UnifiedOrderStatus.READY,
                UnifiedOrderStatus.PREPARING,
            ):
                initial_status = mapped_status
            else:
                initial_status = UnifiedOrderStatus.ACCEPTED if auto_confirm else (mapped_status or UnifiedOrderStatus.PENDING)

            customer_info = payload.get("customer") or {}
            driver_info = payload.get("driver") or payload.get("shipper") or {}

            driver_name = (
                (driver_info.get("name") if isinstance(driver_info, dict) else None)
                or payload.get("driver_name")
                or payload.get("shipper_name")
            )
            driver_phone = (
                (driver_info.get("phone") if isinstance(driver_info, dict) else None)
                or payload.get("driver_phone")
                or payload.get("shipper_phone")
            )
            driver_plate = (
                (
                    driver_info.get("license_plate")
                    or driver_info.get("plate")
                    or driver_info.get("vehicle_number")
                    if isinstance(driver_info, dict)
                    else None
                )
                or payload.get("driver_license_plate")
                or payload.get("license_plate")
            )

            subtotal_amount = float(payload["subtotal"]) if payload.get("subtotal") is not None else 0.0
            discount_amount = float(payload["discount"]) if payload.get("discount") is not None else 0.0
            delivery_fee = float(payload["shipping_fee"]) if payload.get("shipping_fee") is not None else 0.0
            total_amount = float(payload["total_amount"]) if payload.get("total_amount") is not None else 0.0

            order_data = {
                "display_order_id": payload.get("display_order_id") or (channel_order_id[-6:] if channel_order_id else None),
                "initial_status": initial_status,
                "subtotal_amount": subtotal_amount,
                "discount_amount": discount_amount,
                "delivery_fee": delivery_fee,
                "total_amount": total_amount,
                "customer_name": customer_info.get("name") if isinstance(customer_info, dict) else None,
                "customer_phone": customer_info.get("phone") if isinstance(customer_info, dict) else None,
                "delivery_address": customer_info.get("address") if isinstance(customer_info, dict) else None,
                "driver_name": driver_name,
                "driver_phone": driver_phone,
                "driver_license_plate": driver_plate,
                "raw_payload": payload,
            }

            items_data = []
            for itm in (payload.get("items") or []):
                qty = int(itm.get("quantity", 1))
                unit_price = float(itm.get("price", 0.0))
                items_data.append({
                    "sku": str(itm.get("partner_dish_id") or itm.get("sku") or itm.get("dish_id") or "UNKNOWN"),
                    "item_name": itm.get("name") or itm.get("dish_name") or "Món ShopeeFood",
                    "quantity": qty,
                    "unit_price": unit_price,
                    "total_price": unit_price * qty,
                    "notes": itm.get("notes") or itm.get("note"),
                })
            status_note = (
                payload.get("cancel_reason")
                or payload.get("cancellation_reason")
                or payload.get("note")
                or payload.get("message")
                or "ShopeeFood webhook update"
            )

        order, created = await OrderService.create_or_get_inbound_order(
            channel_code=self.channel_code,
            partner_store_id=partner_restaurant_id,
            channel_order_id=channel_order_id,
            order_data=order_data,
            items_data=items_data,
            db=db,
        )

        # If order already existed (e.g. /webhooks/update_order), reconcile item/price edits (update_type=1 or S2S delta), driver info, and status
        if not created:
            is_order_item_update = str(payload.get("update_type") or "").strip() == "1"
            has_verified_amount_change = bool(
                verified_order_details is not None
                and items_data
                and (
                    abs(float(order.subtotal_amount or 0.0) - float(order_data.get("subtotal_amount") or 0.0)) >= 1.0
                    or abs(float(order.total_amount or 0.0) - float(order_data.get("total_amount") or 0.0)) >= 1.0
                )
            )
            if (is_order_item_update or has_verified_amount_change) and order.status != UnifiedOrderStatus.CANCELLED:
                reconciled_snapshot = None
                if verified_order_details is not None and items_data:
                    reconciled_snapshot = (order_data, items_data)
                else:
                    try:
                        details_resp = await shopeefood_client.get_order_details(
                            order_code=channel_order_id,
                            partner_restaurant_id=partner_restaurant_id,
                            mark_as_received=0,
                        )
                        reply_dict = details_resp.get("reply") if isinstance(details_resp, dict) else None
                        if isinstance(reply_dict, dict) and reply_dict:
                            reconciled_snapshot = self._extract_s2s_order_snapshot(reply_dict, payload)
                    except Exception as det_ex:
                        logger.warning(f"Could not pull ShopeeFood get_order_details on update_type=1 for {channel_order_id}: {det_ex}")

                if reconciled_snapshot and reconciled_snapshot[1]:
                    reconcile_note = (
                        "Đồng bộ chỉnh sửa món/tổng tiền từ ShopeeFood (update_type=1)"
                        if is_order_item_update
                        else "Đồng bộ cập nhật món/giá từ ShopeeFood S2S"
                    )
                    order = await OrderService.reconcile_edited_inbound_order(
                        order_id=order.id,
                        order_data=reconciled_snapshot[0],
                        items_data=reconciled_snapshot[1],
                        db=db,
                        changed_by="SHOPEEFOOD_WEBHOOK",
                        note=reconcile_note,
                    )

            driver_updated = False
            if driver_name and getattr(order, "driver_name", None) != driver_name:
                order.driver_name = driver_name
                driver_updated = True
            if driver_phone and getattr(order, "driver_phone", None) != driver_phone:
                order.driver_phone = driver_phone
                driver_updated = True
            if driver_plate and getattr(order, "driver_license_plate", None) != driver_plate:
                order.driver_license_plate = driver_plate
                driver_updated = True

            if mapped_status is not None and mapped_status != order.status:
                if OrderService.is_valid_transition(order.status, mapped_status):
                    updated_order = await OrderService.update_order_status(
                        db=db,
                        order_id=order.id,
                        payload=OrderStatusUpdateSchema(
                            new_status=mapped_status,
                            note=str(status_note),
                            changed_by="SHOPEEFOOD_WEBHOOK",
                            cancellation_reason=str(status_note) if mapped_status == UnifiedOrderStatus.CANCELLED else None,
                        ),
                        sync_to_channel=False,
                        trigger_channel_sync=False,
                    )
                    if updated_order is not None:
                        order = updated_order
                else:
                    logger.info(
                        f"Bỏ qua webhook ShopeeFood trạng thái cũ/ngoài thứ tự cho đơn {channel_order_id}: "
                        f"{order.status.value} -> {mapped_status.value}"
                    )
                    if driver_updated and db is not None:
                        await db.commit()
            elif driver_updated and db is not None:
                await db.commit()

        # If auto-confirm is enabled, trigger outbound confirmation to ShopeeFood
        if auto_confirm and created:
            try:
                await shopeefood_client.update_order_status(
                    order_code=channel_order_id,
                    status=0,  # 0: CONFIRM
                    partner_restaurant_id=partner_restaurant_id,
                )
                logger.info(f"Đã tự động xác nhận đơn hàng ShopeeFood {channel_order_id} (Auto-Confirm ON)")
            except Exception as cf_ex:
                logger.warning(f"Lỗi khi gửi tự động xác nhận đơn {channel_order_id} tới ShopeeFood: {str(cf_ex)}")

        return {
            "result": "success",
            "reply": {
                "order_id": order.channel_order_id,
                "internal_order_code": order.order_code,
                "status": order.status.value if hasattr(order.status, "value") else str(order.status),
                "auto_confirmed": auto_confirm,
                "created": created,
            }
        }

    @staticmethod
    def _extract_s2s_order_snapshot(
        details: Dict[str, Any],
        webhook_payload: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Extract canonical items and monetary totals from Foody `/s2s/order/get_details` `reply` dict."""
        customer_bill = details.get("customer_bill") if isinstance(details.get("customer_bill"), dict) else {}
        s2s_order_data: Dict[str, Any] = {
            "subtotal_amount": _extract_money_val(details.get("order_value")),
            "discount_amount": _extract_money_val(details.get("total_merchant_discount")),
            "delivery_fee": _extract_money_val(customer_bill.get("shipping_fee")),
            "total_amount": _extract_money_val(details.get("total_value")),
            "raw_payload": (
                {"webhook": webhook_payload, "s2s_order_details": details}
                if webhook_payload is not None
                else {"s2s_order_details": details}
            ),
        }
        s2s_items_data = _extract_s2s_items(details.get("dish_groups"))
        return s2s_order_data, s2s_items_data

    async def refresh_order_from_channel(
        self,
        order: UnifiedOrder,
        db: AsyncSession,
    ) -> UnifiedOrder:
        """
        Pull authoritative order details via ShopeeFood S2S `/s2s/order/get_details`
        and reconcile line items, totals, driver info, and virtual stock delta.
        """
        partner_store_id = ""
        if order.channel_id and order.store_id:
            mapping = (
                await db.execute(
                    select(StoreChannelMapping).where(
                        StoreChannelMapping.channel_id == order.channel_id,
                        StoreChannelMapping.store_id == order.store_id,
                    )
                )
            ).scalars().first()
            if mapping and mapping.partner_store_id:
                partner_store_id = str(mapping.partner_store_id)
        if not partner_store_id and isinstance(order.raw_payload, dict):
            rest = order.raw_payload.get("s2s_order_details", {}).get("restaurant", {})
            partner_store_id = str(rest.get("partner_restaurant_id") or rest.get("id") or "")

        details_resp = await shopeefood_client.get_order_details(
            order_code=order.channel_order_id,
            partner_restaurant_id=partner_store_id or None,
            mark_as_received=0,
        )
        reply = details_resp.get("reply") if isinstance(details_resp, dict) else None
        if not isinstance(reply, dict) or not reply:
            raise ValidationError(
                f"Không lấy được chi tiết mới từ ShopeeFood S2S cho đơn {order.channel_order_id}."
            )

        prev_webhook = (
            order.raw_payload.get("webhook")
            if isinstance(order.raw_payload, dict) and isinstance(order.raw_payload.get("webhook"), dict)
            else None
        )
        s2s_order_data, s2s_items_data = self._extract_s2s_order_snapshot(reply, prev_webhook)

        driver_info = reply.get("assignee") if isinstance(reply.get("assignee"), dict) else {}
        if driver_info:
            if driver_info.get("name"):
                order.driver_name = driver_info.get("name")
            if driver_info.get("phone"):
                order.driver_phone = driver_info.get("phone")
            plate = driver_info.get("license_plate") or driver_info.get("plate") or driver_info.get("vehicle_number")
            if plate:
                order.driver_license_plate = plate

        updated = await OrderService.reconcile_edited_inbound_order(
            order_id=order.id,
            order_data=s2s_order_data,
            items_data=s2s_items_data,
            db=db,
            changed_by="SHOPEEFOOD_SYNC",
            note="Đồng bộ lại danh sách món và tổng tiền từ ShopeeFood S2S",
        )

        raw_status = reply.get("status") if reply.get("status") is not None else reply.get("order_status")
        mapped_status = self._map_webhook_status(raw_status)
        if mapped_status is not None and mapped_status != updated.status and updated.status not in (
            UnifiedOrderStatus.DELIVERED,
            UnifiedOrderStatus.CANCELLED,
        ):
            try:
                updated = await OrderService.update_order_status(
                    order_id=updated.id,
                    payload=OrderStatusUpdateSchema(
                        new_status=mapped_status,
                        note="Đồng bộ trạng thái từ ShopeeFood S2S",
                        changed_by="SHOPEEFOOD_SYNC",
                    ),
                    db=db,
                    sync_to_channel=False,
                )
            except Exception as st_ex:
                logger.warning(f"Bỏ qua đồng bộ trạng thái chéo ShopeeFood cho {updated.order_code}: {st_ex}")

        return updated

    # ==========================================================================
    # 4. Outbound Order Lifecycle Operations
    # ==========================================================================

    async def update_order_status(
        self,
        channel_order_id: str,
        partner_store_id: str,
        new_status: UnifiedOrderStatus,
        db: AsyncSession,
        reason: Optional[str] = None
    ) -> bool:
        """
        Send state transition from Nam An Merchant Portal to ShopeeFood S2S API.
        - ACCEPTED -> POST /s2s/order/update (status: 0 CONFIRM)
        - CANCELLED -> POST /s2s/order/update (status: 2 OUT_OF_SERVICE, reason_ids: [79])
        """
        try:
            if new_status == UnifiedOrderStatus.ACCEPTED:
                res = await shopeefood_client.update_order_status(
                    order_code=channel_order_id,
                    status=0,
                    partner_restaurant_id=partner_store_id,
                )
                return res.get("result") == "success"

            elif new_status == UnifiedOrderStatus.CANCELLED:
                res = await shopeefood_client.update_order_status(
                    order_code=channel_order_id,
                    status=2,  # OUT_OF_SERVICE
                    partner_restaurant_id=partner_store_id,
                    reason_ids=[79],  # Out of Stock
                    merchant_note=reason or "Hết hàng tại chi nhánh",
                )
                return res.get("result") == "success"

            # For other statuses like READY, PICKED_UP, DELIVERED
            return True
        except Exception as ex:
            logger.error(f"Lỗi khi cập nhật trạng thái đơn lên ShopeeFood: {str(ex)}")
            if db is not None:
                try:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    await error_service.log_error(
                        db=db,
                        error_code="SHOPEEFOOD_SYNC_ORDER_STATUS_ERROR",
                        message=f"Lỗi gửi cập nhật trạng thái đơn {channel_order_id} sang '{new_status.value}' lên ShopeeFood: {str(ex)}",
                        severity=ErrorSeverity.ERROR,
                        module="SHOPEEFOOD",
                        stack_trace=traceback.format_exc(),
                        endpoint="/shopeefood/orders/status",
                        http_method="POST",
                        request_payload={"order_id": channel_order_id, "partner_store_id": partner_store_id, "new_status": new_status.value, "error": str(ex)},
                    )
                except Exception as log_ex:
                    logger.error(f"Failed to record operational error: {log_ex}")
            return False


def _normalize_dish_name(value: Any) -> str:
    """Normalize dish/product titles with NFC Unicode, lowercase, and collapsed spaces."""
    cleaned = unicodedata.normalize("NFC", str(value or "")).strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def _normalize_dish_name_loose(value: Any) -> str:
    """Normalize dish/product titles ignoring trailing/inline punctuation differences (e.g. '50g..' vs '50G')."""
    cleaned = unicodedata.normalize("NFC", str(value or "")).strip().lower()
    cleaned = re.sub(r"[^a-z0-9\u00c0-\u1ef9]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


async def remap_shopeefood_partner_ids_to_sku(
    db: AsyncSession,
    *,
    legacy_id_to_sku: Optional[Dict[str, str]] = None,
    store_codes: Optional[List[str]] = None,
    batch_size: int = 100,
    dry_run: bool = False,
    sync_stock_after: bool = False,
) -> Dict[str, Any]:
    """
    Migrate ShopeeFood `partner_dish_id` directly to Poppies `Product.sku` via S2S API
    `POST /s2s/dish/update_partner_id_mappings`, clear legacy `channel_item_id` values,
    and optionally reconcile live stock & prices immediately after remapping.
    """
    prod_res = await db.execute(
        select(Product).options(
            defer(Product.metadata_json),
            defer(Product.description),
            defer(Product.image_url),
        )
    )
    products = prod_res.scalars().all()
    prod_id_by_sku: Dict[str, str] = {}
    active_by_norm_name: Dict[str, List[str]] = defaultdict(list)
    active_by_loose_name: Dict[str, List[str]] = defaultdict(list)
    for prod in products:
        sku_val = str(getattr(prod, "sku", "") or "").strip()
        if not sku_val:
            continue
        prod_id_by_sku[sku_val] = str(getattr(prod, "id", "") or "")
        if getattr(prod, "is_active", False):
            norm_n = _normalize_dish_name(getattr(prod, "name", ""))
            if norm_n:
                active_by_norm_name[norm_n].append(sku_val)
            loose_n = _normalize_dish_name_loose(getattr(prod, "name", ""))
            if loose_n:
                active_by_loose_name[loose_n].append(sku_val)

    legacy_map: Dict[str, str] = {}
    if isinstance(db, AsyncSession):
        try:
            hvm_rows = (
                await db.execute(
                    select(
                        HaravanVariantMapping.haravan_product_id,
                        HaravanVariantMapping.haravan_variant_id,
                        HaravanVariantMapping.sku,
                    )
                    .where(HaravanVariantMapping.sku != "")
                    .order_by(
                        HaravanVariantMapping.is_published.desc(),
                        HaravanVariantMapping.sync_eligible.desc(),
                        HaravanVariantMapping.id.asc(),
                    )
                )
            ).all()
            for hv_pid, hv_vid, sku_val in hvm_rows:
                sku_str = str(sku_val or "").strip()
                if not sku_str or sku_str not in prod_id_by_sku:
                    continue
                if hv_pid is not None:
                    legacy_map.setdefault(str(int(hv_pid)), sku_str)
                if hv_vid is not None:
                    legacy_map.setdefault(str(int(hv_vid)), sku_str)
        except Exception as hvm_ex:
            logger.warning(
                "Không thể tự động nạp HaravanVariantMapping cho remap ShopeeFood: %s",
                hvm_ex,
            )

    # Release read transaction before long external HTTP calls
    if hasattr(db, "rollback"):
        try:
            await db.rollback()
        except Exception:
            pass

    for k, v in (legacy_id_to_sku or {}).items():
        k_clean = str(k).strip()
        v_clean = str(v).strip()
        if k_clean and v_clean:
            legacy_map[k_clean] = v_clean

    target_stores = list(store_codes) if store_codes else list(SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE.keys())
    safe_batch = max(1, int(batch_size or 100))
    per_store: Dict[str, Dict[str, Any]] = {}
    remapped_skus: Set[str] = set()
    already_sku_global: Set[str] = set()
    failed_skus: Set[str] = set()
    remapped_total = 0
    any_store_succeeded = False

    for store_code in target_stores:
        restaurant_id = SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE.get(store_code)
        if restaurant_id is None:
            per_store[store_code] = {
                "success": False,
                "error": f"Unknown ShopeeFood store_code '{store_code}'",
                "remapped": 0,
                "already_sku": 0,
                "skipped_duplicates": [],
                "unmatched": [],
                "failed_items": [],
            }
            continue

        dishes_resp = await shopeefood_client.get_dishes(partner_restaurant_id=store_code)
        if not isinstance(dishes_resp, dict) or dishes_resp.get("result") != "success":
            per_store[store_code] = {
                "success": False,
                "restaurant_id": restaurant_id,
                "error": dishes_resp,
                "remapped": 0,
                "already_sku": 0,
                "skipped_duplicates": [],
                "unmatched": [],
                "failed_items": [],
            }
            continue

        dishes = (dishes_resp.get("reply") or {}).get("dishes") or []
        already_skus: Set[str] = set()
        already_sku_count = 0
        raw_candidates: List[Tuple[str, Dict[str, Any]]] = []
        unmatched: List[Dict[str, Any]] = []
        skipped_duplicates: List[Dict[str, Any]] = []

        for dish in dishes:
            curr_pid = str(dish.get("partner_dish_id") or "").strip()
            if curr_pid and curr_pid in prod_id_by_sku:
                already_sku_count += 1
                already_skus.add(curr_pid)
                already_sku_global.add(curr_pid)
                continue

            resolved_sku: Optional[str] = None
            cand_sku = legacy_map.get(curr_pid)
            if cand_sku and cand_sku in prod_id_by_sku:
                resolved_sku = cand_sku
            else:
                name_cands = active_by_norm_name.get(_normalize_dish_name(dish.get("name")), [])
                if len(name_cands) == 1:
                    resolved_sku = name_cands[0]
                else:
                    loose_cands = active_by_loose_name.get(_normalize_dish_name_loose(dish.get("name")), [])
                    if len(loose_cands) == 1:
                        resolved_sku = loose_cands[0]

            if not resolved_sku:
                unmatched.append({
                    "dish_id": dish.get("dish_id"),
                    "partner_dish_id": curr_pid,
                    "name": dish.get("name"),
                    "is_active": dish.get("is_active"),
                })
                continue

            raw_candidates.append((resolved_sku, dish))

        candidates_by_sku: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for sku_val, dish in raw_candidates:
            if sku_val in already_skus:
                skipped_duplicates.append({
                    "sku": sku_val,
                    "dish_id": dish.get("dish_id"),
                    "partner_dish_id": dish.get("partner_dish_id"),
                    "name": dish.get("name"),
                    "reason": "sku_already_live_on_shopeefood",
                })
                continue
            candidates_by_sku[sku_val].append(dish)

        to_remap: List[Dict[str, Any]] = []
        for sku_val, cands in candidates_by_sku.items():
            ranked = sorted(
                cands,
                key=lambda d: (
                    0 if bool(d.get("is_active")) else 1,
                    1 if str(d.get("name") or "").strip().lower().startswith(("org ", "chips ")) else 0,
                    int(d.get("dish_id") or 0),
                ),
            )
            winner = ranked[0]
            to_remap.append({
                "dish_id": int(winner["dish_id"]),
                "partner_dish_id": sku_val,
            })
            for loser in ranked[1:]:
                skipped_duplicates.append({
                    "sku": sku_val,
                    "dish_id": loser.get("dish_id"),
                    "partner_dish_id": loser.get("partner_dish_id"),
                    "name": loser.get("name"),
                    "reason": f"duplicate_kept_{winner.get('dish_id')}",
                })

        store_remapped = 0
        failed_items: List[Dict[str, Any]] = []
        if not dry_run and to_remap:
            for idx in range(0, len(to_remap), safe_batch):
                chunk = to_remap[idx : idx + safe_batch]
                upd_resp = await shopeefood_client.update_partner_id_mappings(
                    restaurant_id=restaurant_id,
                    dishes=chunk,
                )
                if isinstance(upd_resp, dict) and upd_resp.get("result") == "success":
                    store_remapped += len(chunk)
                    remapped_skus.update(item["partner_dish_id"] for item in chunk)
                else:
                    for single_item in chunk:
                        single_resp = await shopeefood_client.update_partner_id_mappings(
                            restaurant_id=restaurant_id,
                            dishes=[single_item],
                        )
                        if isinstance(single_resp, dict) and single_resp.get("result") == "success":
                            store_remapped += 1
                            remapped_skus.add(single_item["partner_dish_id"])
                        else:
                            failed_skus.add(single_item["partner_dish_id"])
                            failed_items.append({
                                "dish_id": single_item["dish_id"],
                                "partner_dish_id": single_item["partner_dish_id"],
                                "response": single_resp,
                            })
        elif dry_run:
            store_remapped = len(to_remap)

        any_store_succeeded = True
        remapped_total += store_remapped
        per_store[store_code] = {
            "success": len(failed_items) == 0,
            "restaurant_id": restaurant_id,
            "total_dishes": len(dishes),
            "already_sku": already_sku_count,
            "candidates": len(to_remap),
            "remapped": store_remapped,
            "skipped_duplicates_count": len(skipped_duplicates),
            "skipped_duplicates": skipped_duplicates,
            "unmatched_count": len(unmatched),
            "unmatched": unmatched,
            "failed_count": len(failed_items),
            "failed_items": failed_items,
        }

    async def _clear_legacy_db_mappings(session: AsyncSession) -> int:
        cleared = 0
        is_full_store_run = set(target_stores) >= set(SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE.keys())
        all_stores_fetched = all(
            per_store.get(sc, {}).get("error") is None for sc in target_stores
        )
        if is_full_store_run and not all_stores_fetched:
            return 0

        ch_res = await session.execute(
            select(Channel).where(Channel.code.in_(get_channel_family_codes("SHOPEEFOOD")))
        )
        sf_ch = await resolve_channel_from_db_result(ch_res, "SHOPEEFOOD")
        if sf_ch is not None:
            target_skus = (remapped_skus | already_sku_global) - failed_skus
            target_pids = [
                prod_id_by_sku[s] for s in target_skus if prod_id_by_sku.get(s)
            ]
            if not target_pids:
                return 0
            cpm_stmt = (
                select(ChannelProductMapping)
                .options(defer(ChannelProductMapping.channel_sync_payload))
                .where(
                    ChannelProductMapping.channel_id == sf_ch.id,
                    ChannelProductMapping.channel_item_id.isnot(None),
                    ChannelProductMapping.product_id.in_(target_pids),
                )
            )
            m_rows = (await session.execute(cpm_stmt)).scalars().all()
            for m in m_rows:
                if m.channel_item_id is not None:
                    m.channel_item_id = None
                    cleared += 1
            await session.commit()
        return cleared

    cleared_legacy_mappings = 0
    if not dry_run and any_store_succeeded:
        invalidate_shopeefood_live_pids_cache(*target_stores)
        try:
            cleared_legacy_mappings = await _clear_legacy_db_mappings(db)
        except Exception as db_ex:
            logger.warning(
                f"Primary DB session stale after ShopeeFood HTTP remap ({db_ex}); retrying cleanup on fresh session."
            )
            from app.core.database import AsyncSessionLocal

            async with AsyncSessionLocal() as fresh_db:
                cleared_legacy_mappings = await _clear_legacy_db_mappings(fresh_db)

    stock_reconcile: Dict[str, Any] = {}
    if sync_stock_after and not dry_run and any_store_succeeded:
        adapter_inst = ShopeeFoodChannelAdapter()
        for store_code in target_stores:
            if per_store.get(store_code, {}).get("error") is not None:
                continue
            rec = await adapter_inst.reconcile_store_live_stock_and_prices(
                store_id=store_code,
                partner_store_id=store_code,
                db=db,
                sync_prices=True,
                dry_run=False,
            )
            stock_reconcile[store_code] = {
                "success": rec.success,
                "total_synced": rec.total_synced,
                "message": rec.message,
                "details": rec.details,
            }

    result_payload: Dict[str, Any] = {
        "success": any_store_succeeded,
        "dry_run": dry_run,
        "stores_processed": len(target_stores),
        "remapped_total": remapped_total,
        "cleared_legacy_mappings": cleared_legacy_mappings,
        "per_store": per_store,
    }
    if sync_stock_after:
        result_payload["stock_reconcile"] = stock_reconcile
    return result_payload
