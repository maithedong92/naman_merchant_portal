import asyncio
from datetime import datetime, timezone
import inspect
import json
import logging
import time
import traceback
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select
from sqlalchemy.exc import InterfaceError, OperationalError, PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.interfaces.channel_adapter import BaseChannelAdapter
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.product import Product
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
    is_anomalous_channel_price,
    load_channel_governance_for_products,
    log_price_anomalies_blocked,
    resolve_channel_product_names,
)
from app.services.poppies_kit_service import is_marketplace_blocked_kit
from app.modules.shopeemart.service import (
    SHOPEE_ALREADY_SHIPPED_ORDER_STATUSES,
    SHOPEE_ARRANGED_PACKAGE_LOGISTICS_STATUSES,
    ShopeeMartShipPrecheckError,
    shopeemart_client,
)

logger = logging.getLogger("naman_portal.modules.shopeemart.adapter")

SHOPEE_SHIPPABLE_ORDER_STATUSES = {"READY_TO_SHIP", "RETRY_SHIP"}
SHOPEE_SHIPPABLE_PACKAGE_LOGISTICS_STATUSES = {"", "LOGISTICS_NOT_START"}
SHOPEE_RETRY_SHIPPABLE_PACKAGE_LOGISTICS_STATUSES = {
    "",
    "LOGISTICS_NOT_START",
    "LOGISTICS_PICKUP_FAILED",
    "LOGISTICS_REQUEST_CANCELED",
}
RECENTLY_SHIPPED_TTL_SECONDS = 30.0
_ship_order_locks: Dict[str, asyncio.Lock] = {}
_recently_shipped_orders: Dict[str, float] = {}


def _get_ship_order_lock(order_sn: str) -> asyncio.Lock:
    if len(_ship_order_locks) > 1000:
        for key in [k for k, lk in list(_ship_order_locks.items()) if not lk.locked()][:500]:
            _ship_order_locks.pop(key, None)
    lock = _ship_order_locks.get(order_sn)
    if lock is None:
        lock = asyncio.Lock()
        _ship_order_locks[order_sn] = lock
    return lock


def _is_recently_shipped(order_sn: str) -> bool:
    now_ts = time.monotonic()
    exp = _recently_shipped_orders.get(order_sn)
    if exp is None:
        return False
    if exp <= now_ts:
        _recently_shipped_orders.pop(order_sn, None)
        return False
    return True


def _mark_recently_shipped(order_sn: str) -> None:
    now_ts = time.monotonic()
    if len(_recently_shipped_orders) > 500:
        expired = [k for k, v in list(_recently_shipped_orders.items()) if v <= now_ts]
        for k in expired:
            _recently_shipped_orders.pop(k, None)
    _recently_shipped_orders[order_sn] = now_ts + RECENTLY_SHIPPED_TTL_SECONDS


def clear_ship_order_dedup_cache(order_sn: Optional[str] = None) -> None:
    """Clear in-memory recently-shipped deduplication cache (for tests or manual reset)."""
    if order_sn is None:
        _recently_shipped_orders.clear()
    else:
        _recently_shipped_orders.pop(str(order_sn).strip(), None)


def evaluate_shopee_order_ship_readiness(live_order: Dict[str, Any]) -> Tuple[str, List[Optional[str]], str]:
    """
    Evaluate whether a live Shopee order from v2.order.get_order_detail should invoke
    v2.logistics.ship_order, or be safely skipped to protect the >90% API success rate.

    Returns: (action, package_numbers, reason)
      - action == "already_shipped": order or all packages already arranged/shipped -> skip & return True
      - action == "not_ready": order is UNPAID / CANCELLED / IN_CANCEL / etc. -> skip & return False
      - action == "ship": order is READY_TO_SHIP or RETRY_SHIP with shippable package(s) -> call ship_order
    """
    live_status = str(live_order.get("order_status") or "").strip().upper()
    if not live_status:
        return "not_ready", [], "order_status=EMPTY"
    if live_status in SHOPEE_ALREADY_SHIPPED_ORDER_STATUSES:
        return "already_shipped", [], f"order_status={live_status}"
    if live_status not in SHOPEE_SHIPPABLE_ORDER_STATUSES:
        return "not_ready", [], f"order_status={live_status}"

    package_list = [p for p in (live_order.get("package_list") or []) if isinstance(p, dict)]
    if not package_list:
        return "ship", [None], f"order_status={live_status}"

    allowed_pkg_statuses = (
        SHOPEE_RETRY_SHIPPABLE_PACKAGE_LOGISTICS_STATUSES
        if live_status == "RETRY_SHIP"
        else SHOPEE_SHIPPABLE_PACKAGE_LOGISTICS_STATUSES
    )
    shippable_pkgs: List[Dict[str, Any]] = []
    pkg_statuses: List[str] = []
    all_arranged = True
    for pkg in package_list:
        l_status = str(pkg.get("logistics_status") or "").strip().upper()
        pkg_statuses.append(l_status or "UNKNOWN")
        if l_status in allowed_pkg_statuses:
            shippable_pkgs.append(pkg)
            all_arranged = False
        elif l_status not in SHOPEE_ARRANGED_PACKAGE_LOGISTICS_STATUSES:
            all_arranged = False

    if not shippable_pkgs:
        if all_arranged:
            return "already_shipped", [], f"order_status={live_status}, package_logistics={','.join(pkg_statuses)}"
        return "not_ready", [], f"order_status={live_status}, package_logistics={','.join(pkg_statuses)}"

    if len(package_list) > 1:
        pkg_numbers: List[Optional[str]] = []
        for pkg in shippable_pkgs:
            pno = str(pkg.get("package_number") or "").strip()
            if not pno:
                return "not_ready", [], f"order_status={live_status}, missing_split_package_number"
            pkg_numbers.append(pno)
        return "ship", pkg_numbers, f"order_status={live_status}, split_packages={len(pkg_numbers)}"

    return "ship", [None], f"order_status={live_status}, package_logistics={','.join(pkg_statuses)}"

VALID_SHOPEE_CANCEL_REASONS = {
    "OUT_OF_STOCK",
    "CUSTOMER_REQUEST",
    "UNDELIVERABLE_AREA",
    "COD_NOT_SUPPORTED",
}


def normalize_shopee_cancel_reason(reason: Optional[str]) -> str:
    """Normalize arbitrary or Vietnamese cancellation reason to valid Shopee Open Platform v2 enum."""
    if not reason:
        return "OUT_OF_STOCK"
    cleaned = str(reason).strip().upper()
    if cleaned in VALID_SHOPEE_CANCEL_REASONS:
        return cleaned
    lower_r = str(reason).strip().lower()
    if "khu vực" in lower_r or "giao" in lower_r or "undeliverable" in lower_r:
        return "UNDELIVERABLE_AREA"
    if (
        "khách" in lower_r
        or "customer" in lower_r
        or "buyer" in lower_r
        or "giả mạo" in lower_r
        or "lừa đảo" in lower_r
        or "fraud" in lower_r
        or "fake" in lower_r
        or "không liên hệ" in lower_r
    ):
        return "CUSTOMER_REQUEST"
    if "cod" in lower_r:
        return "COD_NOT_SUPPORTED"
    return "OUT_OF_STOCK"


class ShopeeMartChannelAdapter(BaseChannelAdapter):
    """
    Production-grade Channel Adapter for ShopeeMart / Shopee Open Platform API v2.
    Integrates Nam An Market Unified Order lifecycle with Shopee Mart and Outlet models.
    """

    @property
    def channel_code(self) -> str:
        return "SHOPEEMART"

    @property
    def display_name(self) -> str:
        return "ShopeeMart / Shopee Fresh VN"

    # ==========================================================================
    # 1. Menu & Catalog Synchronization
    # ==========================================================================

    @staticmethod
    def _extract_item_models(raw_models: Any) -> List[Dict[str, Any]]:
        """Parse Shopee get_model_list entries into normalized dicts."""
        parsed: List[Dict[str, Any]] = []
        if not isinstance(raw_models, list):
            return parsed
        for m in raw_models:
            if not isinstance(m, dict):
                continue
            raw_mid = m.get("model_id")
            if not raw_mid:
                continue
            orig_p: Optional[float] = None
            pi = m.get("price_info") or []
            if isinstance(pi, list) and pi and isinstance(pi[0], dict) and pi[0].get("original_price") is not None:
                try:
                    orig_p = float(pi[0]["original_price"])
                except (TypeError, ValueError):
                    orig_p = None
            parsed.append({
                "model_id": int(raw_mid),
                "model_sku": str(m.get("model_sku") or "").strip(),
                "original_price": orig_p,
            })
        return parsed

    @staticmethod
    def _resolve_shop_model_ids(
        meta: Optional[Dict[str, Any]],
        effective_shop_id: Optional[str],
        sku: Optional[str] = None,
    ) -> List[int]:
        """Resolve cached positive Shopee model_id(s) for a `(shop_id, sku)` pair."""
        if not isinstance(meta, dict):
            return []
        sid_str = str(effective_shop_id).strip() if effective_shop_id else ""
        by_shop = meta.get("shopee_models_by_shop")
        if not sid_str or not isinstance(by_shop, dict):
            return []
        entries = by_shop.get(sid_str)
        if not isinstance(entries, list):
            return []

        parsed: List[tuple] = []
        for entry in entries:
            if isinstance(entry, dict):
                raw_mid = entry.get("model_id")
                msku = str(entry.get("model_sku") or "").strip()
            elif isinstance(entry, int):
                raw_mid = entry
                msku = ""
            else:
                continue
            if raw_mid and int(raw_mid) > 0:
                parsed.append((int(raw_mid), msku))

        if not parsed:
            return []

        clean_sku = str(sku or "").strip()
        if clean_sku:
            matched = [mid for mid, msku in parsed if msku == clean_sku]
            if matched:
                return list(dict.fromkeys(matched))
        return list(dict.fromkeys(mid for mid, _ in parsed))

    @staticmethod
    def _is_model_required_error(err_msg: str) -> bool:
        low = str(err_msg or "").lower()
        return (
            "model_id" in low
            or "has_model" in low
            or "model is required" in low
            or "error_model" in low
            or ("error_param" in low and "model" in low)
        )

    @staticmethod
    def _is_same_price_error(err_msg: str) -> bool:
        low = str(err_msg or "").lower()
        return (
            "same price" in low
            or "error_same_price" in low
            or "price not changed" in low
            or "no change" in low
        )

    @staticmethod
    def _is_platform_product_lock_error(err_msg: str) -> bool:
        """True when Shopee temporarily locks an individual listing (anti-fraud / listing review lock)."""
        low = str(err_msg or "").lower()
        return (
            "check_product_lock" in low
            or "anti_fraud.rule_engine" in low
            or "338300005" in low
            or "product is locked" in low
            or "item is locked" in low
            or "product_under_review" in low
        )

    @staticmethod
    def _build_target_price_list(
        entry_models: List[Dict[str, Any]],
        target_price: float,
        sku: str,
        only_changed: bool = True,
    ) -> List[Dict[str, Any]]:
        """Build `price_list` with matching `model_id`(s) when item has variations."""
        clean_sku = str(sku or "").strip()
        matching = [m for m in entry_models if clean_sku and str(m.get("model_sku") or "").strip() == clean_sku]
        targets = matching if matching else entry_models
        target_rounded = float(round(target_price))
        price_list: List[Dict[str, Any]] = []
        for m in targets:
            mid = int(m["model_id"])
            if mid <= 0:
                continue
            cur_p = m.get("original_price")
            if only_changed and cur_p is not None and abs(target_rounded - round(float(cur_p))) < 1:
                continue
            price_list.append({"model_id": mid, "original_price": target_rounded})
        return price_list

    async def _fetch_and_cache_shop_models(
        self,
        shop_id: str,
        item_id: int,
        prod_obj: Optional[Product],
    ) -> List[Dict[str, Any]]:
        """Fetch model list from Shopee for a `has_model=True` item and cache into `Product.metadata_json`."""
        resp = await shopeemart_client.get_model_list(item_id=int(item_id), shop_id=str(shop_id))
        parsed = self._extract_item_models((resp.get("response") or {}).get("model") or [])
        if prod_obj is not None and parsed and shop_id:
            meta = dict(getattr(prod_obj, "metadata_json", None) or {})
            models_by_shop = dict(meta.get("shopee_models_by_shop") or {})
            models_by_shop[str(shop_id)] = [
                {"model_id": m["model_id"], "model_sku": m["model_sku"]}
                for m in parsed
            ]
            meta["shopee_models_by_shop"] = models_by_shop
            prod_obj.metadata_json = meta
            try:
                flag_modified(prod_obj, "metadata_json")
            except Exception:
                pass
        return parsed

    async def _scan_shop_catalog(
        self,
        shop_id: str,
        db: AsyncSession,
        is_mart_shop: bool = False,
        base_prod_by_sku: Optional[Dict[str, Product]] = None,
    ) -> Dict[str, Any]:
        """Scan `NORMAL` (+ `UNLIST` in live mode) items from Shopee and map to local Products."""
        sid_str = str(shop_id).strip()
        statuses = ("NORMAL", "UNLIST") if shopeemart_client.is_configured else ("NORMAL",)
        max_pages = 20 if shopeemart_client.is_configured else 1

        all_item_ids: List[int] = []
        seen_item_ids = set()
        item_status_map: Dict[int, str] = {}
        last_resp: Dict[str, Any] = {}

        for item_status in statuses:
            offset = 0
            for _ in range(max_pages):
                resp = await shopeemart_client.call_api(
                    method="GET",
                    path="/api/v2/product/get_item_list",
                    shop_id=sid_str,
                    params={"page_size": 50, "item_status": item_status, "offset": offset},
                )
                last_resp = resp
                resp_body = resp.get("response") if isinstance(resp, dict) else None
                if not isinstance(resp_body, dict):
                    break
                shopee_items = resp_body.get("item", []) or []
                for it in shopee_items:
                    if isinstance(it, dict) and it.get("item_id"):
                        iid = int(it["item_id"])
                        if iid not in seen_item_ids:
                            seen_item_ids.add(iid)
                            all_item_ids.append(iid)
                            item_status_map[iid] = str(it.get("item_status") or item_status)
                if not resp_body.get("has_next_page"):
                    break
                next_offset = resp_body.get("next_offset")
                if next_offset is None or int(next_offset) <= offset:
                    break
                offset = int(next_offset)

        mapped_count = 0
        mapped_items: List[Dict[str, Any]] = []
        seen_mapped_ids = set()

        for idx in range(0, len(all_item_ids), 50):
            chunk_ids = all_item_ids[idx:idx + 50]
            try:
                base_info_resp = await shopeemart_client.get_item_base_info(
                    item_id_list=chunk_ids,
                    shop_id=sid_str,
                )
                base_list = (base_info_resp.get("response") or {}).get("item_list") or []

                models_by_item: Dict[int, List[Dict[str, Any]]] = {}
                candidate_skus: List[str] = []
                for b_item in base_list:
                    if not isinstance(b_item, dict):
                        continue
                    s_iid = b_item.get("item_id")
                    if not s_iid:
                        continue
                    s_iid_int = int(s_iid)
                    s_sku = str(b_item.get("item_sku") or "").strip()
                    if s_sku:
                        candidate_skus.append(s_sku)
                    if bool(b_item.get("has_model")) and shopeemart_client.is_configured:
                        try:
                            models = await self._fetch_and_cache_shop_models(
                                shop_id=sid_str, item_id=s_iid_int, prod_obj=None
                            )
                            models_by_item[s_iid_int] = models
                            for m in models:
                                if m.get("model_sku"):
                                    candidate_skus.append(m["model_sku"])
                        except Exception as mod_ex:
                            logger.warning(f"Could not fetch Shopee model list for item {s_iid_int} (shop={sid_str}): {mod_ex}")

                chunk_prod_by_sku = dict(base_prod_by_sku or {})
                unique_skus = list(dict.fromkeys(candidate_skus))
                if unique_skus:
                    all_match_res = await db.execute(select(Product).where(Product.sku.in_(unique_skus)))
                    for p_any in all_match_res.scalars().all():
                        chunk_prod_by_sku[p_any.sku] = p_any

                for b_item in base_list:
                    if not isinstance(b_item, dict):
                        continue
                    raw_iid = b_item.get("item_id")
                    if not raw_iid:
                        continue
                    s_item_id = int(raw_iid)
                    s_sku = str(b_item.get("item_sku") or "").strip()
                    item_models = models_by_item.get(s_item_id, [])

                    p_obj = chunk_prod_by_sku.get(s_sku) if s_sku else None
                    if p_obj is None and item_models:
                        for m in item_models:
                            msku = str(m.get("model_sku") or "").strip()
                            if msku and msku in chunk_prod_by_sku:
                                p_obj = chunk_prod_by_sku[msku]
                                break

                    if p_obj is None:
                        continue

                    meta = dict(getattr(p_obj, "metadata_json", None) or {})
                    by_shop = dict(meta.get("shopee_items_by_shop") or {})
                    by_shop[sid_str] = s_item_id
                    meta["shopee_items_by_shop"] = by_shop
                    if item_models:
                        models_by_shop = dict(meta.get("shopee_models_by_shop") or {})
                        models_by_shop[sid_str] = [
                            {"model_id": m["model_id"], "model_sku": m["model_sku"]}
                            for m in item_models
                        ]
                        meta["shopee_models_by_shop"] = models_by_shop
                    if is_mart_shop:
                        meta["shopee_mart_item_id"] = s_item_id
                    else:
                        meta["shopee_item_id"] = s_item_id
                        meta["shopee_shop_id"] = sid_str
                    p_obj.metadata_json = meta
                    try:
                        flag_modified(p_obj, "metadata_json")
                    except Exception:
                        pass
                    mapped_count += 1

                    if s_item_id not in seen_mapped_ids:
                        seen_mapped_ids.add(s_item_id)
                        cur_price: Optional[float] = None
                        pi = b_item.get("price_info") or []
                        if isinstance(pi, list) and pi and isinstance(pi[0], dict) and pi[0].get("original_price") is not None:
                            try:
                                cur_price = float(pi[0]["original_price"])
                            except (TypeError, ValueError):
                                cur_price = None
                        mapped_items.append({
                            "product": p_obj,
                            "item_id": s_item_id,
                            "item_status": str(b_item.get("item_status") or item_status_map.get(s_item_id, "NORMAL")),
                            "item_name": str(b_item.get("item_name") or ""),
                            "has_model": bool(b_item.get("has_model", False)),
                            "current_price": cur_price,
                            "models": item_models,
                        })
            except Exception as map_ex:
                logger.warning(f"Could not map Shopee item base info chunk (shop={sid_str}): {map_ex}")

        return {
            "scanned_count": len(all_item_ids),
            "mapped_count": mapped_count,
            "mapped_items": mapped_items,
            "last_resp": last_resp,
        }

    async def sync_menu(
        self,
        store_id: str,
        partner_store_id: str,
        db: AsyncSession,
        push_prices: bool = True,
        sync_mart_catalog: bool = True,
    ) -> SyncResult:
        """Synchronize catalog mappings (`NORMAL` + `UNLIST` + `model_id`s) and push retail prices/titles to ShopeeMart."""
        enabled = await channel_service.is_feature_enabled(self.channel_code, "menu_sync_enabled", db)
        if not enabled:
            logger.info(f"Đồng bộ danh mục {self.channel_code} bị bỏ qua do tính năng đang TẮT.")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=False,
                message="Tính năng 'Đồng bộ thực đơn/danh mục' cho ShopeeMart hiện đang TẮT trong cài đặt quản trị.",
            )

        try:
            await shopeemart_client.hydrate_from_db(db)
            effective_shop_id = shopeemart_client._pick_best_shop_id(partner_store_id)
            mart_shop_id = shopeemart_client.get_mart_shop_id()

            if not shopeemart_client.is_configured:
                from app.models.product import ChannelProductMapping

                disabled_shopee_subq = select(ChannelProductMapping.product_id).join(
                    Channel, Channel.id == ChannelProductMapping.channel_id
                ).where(
                    Channel.code.in_(["SHOPEEMART", "SHOPEE_MART"]),
                    ChannelProductMapping.is_enabled == False,
                )
                query = select(Product).where(
                    Product.is_active == True,
                    ~Product.id.in_(disabled_shopee_subq),
                )
                products = (await db.execute(query)).scalars().all()
                prod_by_sku = {p.sku: p for p in products}
                sandbox_scan = await self._scan_shop_catalog(
                    shop_id=effective_shop_id,
                    db=db,
                    is_mart_shop=False,
                    base_prod_by_sku=prod_by_sku,
                )
                if sandbox_scan["mapped_count"] > 0:
                    await db.commit()
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="MENU",
                    success=True,
                    total_synced=len(products),
                    message=f"Đã kích hoạt đồng bộ danh mục {len(products)} sản phẩm lên ShopeeMart shop {effective_shop_id}",
                    details={
                        "response": sandbox_scan["last_resp"],
                        "shopee_shop_id": effective_shop_id,
                        "shopee_items_scanned": sandbox_scan["scanned_count"],
                        "mapped_shopee_items": sandbox_scan["mapped_count"],
                    },
                )

            is_mart_target = bool(mart_shop_id and str(effective_shop_id) == str(mart_shop_id))
            mart_mapped_count = 0
            if sync_mart_catalog and mart_shop_id and not is_mart_target:
                try:
                    mart_scan = await self._scan_shop_catalog(
                        shop_id=mart_shop_id,
                        db=db,
                        is_mart_shop=True,
                    )
                    mart_mapped_count = int(mart_scan["mapped_count"])
                except Exception as mart_ex:
                    logger.warning(f"Best-effort Mart catalog scan ({mart_shop_id}) failed: {mart_ex}")

            scan = await self._scan_shop_catalog(
                shop_id=effective_shop_id,
                db=db,
                is_mart_shop=is_mart_target,
            )
            if scan["mapped_count"] > 0 or mart_mapped_count > 0:
                await db.commit()

            prices_updated = 0
            prices_unchanged = 0
            skipped_disabled = 0
            titles_updated = 0
            price_errors: List[str] = []
            promo_locked_oos_items: List[Dict[str, Any]] = []
            menu_metadata_changed = False
            title_errors: List[str] = []
            blocked_anomalies: List[Dict[str, Any]] = []

            mapped_entries: List[Dict[str, Any]] = scan["mapped_items"]
            if push_prices and not is_mart_target and mapped_entries:
                from app.services.sync_monitor_service import (
                    clear_promo_price_lock,
                    is_promo_price_lock_error,
                    set_promo_price_lock,
                    sync_monitor_service,
                )

                is_ch_active, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
                    db=db,
                    raw_channel_code="SHOPEEMART",
                    product_ids=[str(m["product"].id) for m in mapped_entries],
                )
                for entry in mapped_entries:
                    prod: Product = entry["product"]
                    mapping = map_by_pid.get(str(prod.id))
                    is_enabled = bool(
                        prod.is_active
                        and is_ch_active
                        and (mapping.is_enabled if mapping is not None else True)
                        and (not is_marketplace_blocked_kit(prod, "SHOPEEMART"))
                    )
                    if not is_enabled:
                        skipped_disabled += 1
                        continue

                    has_custom = bool(
                        has_partner_pricing
                        and mapping
                        and mapping.custom_price is not None
                        and float(mapping.custom_price) > 0
                    )
                    raw_p = float(mapping.custom_price) if has_custom else float(prod.base_price or 0.0)
                    conv_rate = getattr(prod, "conversion_rate", 1.0)
                    target_price = compute_channel_sale_price(raw_p, conv_rate)
                    anomalous, anomaly_reason = is_anomalous_channel_price(target_price, raw_p, conv_rate)
                    if anomalous:
                        blocked_anomalies.append({
                            "sku": str(prod.sku),
                            "blocked_price": target_price,
                            "raw_erp_price": raw_p,
                            "conversion_rate": float(conv_rate or 1.0),
                            "reason": anomaly_reason,
                        })
                    elif target_price >= MIN_SAFE_CHANNEL_PRICE_VND:
                        try:
                            if entry["has_model"] and entry["models"]:
                                diff_price_list = self._build_target_price_list(
                                    entry["models"], target_price, prod.sku, only_changed=True
                                )
                                if diff_price_list:
                                    await shopeemart_client.update_price(
                                        shop_id=effective_shop_id,
                                        item_id=entry["item_id"],
                                        price_list=diff_price_list,
                                    )
                                    prices_updated += 1
                                else:
                                    prices_unchanged += 1
                            else:
                                cur_p = entry.get("current_price")
                                if cur_p is None or abs(round(target_price) - round(float(cur_p))) >= 1:
                                    await shopeemart_client.update_price(
                                        shop_id=effective_shop_id,
                                        item_id=entry["item_id"],
                                        original_price=float(round(target_price)),
                                    )
                                    prices_updated += 1
                                else:
                                    prices_unchanged += 1
                            if clear_promo_price_lock(prod, "SHOPEEMART", effective_shop_id):
                                menu_metadata_changed = True
                        except Exception as p_ex:
                            err_s = str(p_ex)
                            if self._is_same_price_error(err_s):
                                prices_unchanged += 1
                                if clear_promo_price_lock(prod, "SHOPEEMART", effective_shop_id):
                                    menu_metadata_changed = True
                            else:
                                forced_oos = False
                                if is_promo_price_lock_error(err_s):
                                    set_promo_price_lock(
                                        prod,
                                        "SHOPEEMART",
                                        effective_shop_id,
                                        target_price=target_price,
                                        reason=err_s,
                                    )
                                    menu_metadata_changed = True
                                    oos_mids = (
                                        [int(m["model_id"]) for m in entry.get("models") or [] if m.get("model_id")]
                                        if entry.get("has_model")
                                        else [0]
                                    ) or [0]
                                    try:
                                        await shopeemart_client.update_stock(
                                            shop_id=effective_shop_id,
                                            item_id=entry["item_id"],
                                            stock_list=[
                                                {"model_id": int(mid), "seller_stock": [{"stock": 0}]}
                                                for mid in oos_mids
                                            ],
                                        )
                                        forced_oos = True
                                    except Exception as oos_ex:
                                        logger.warning(
                                            f"Không thể tự set tồn = 0 cho SKU '{prod.sku}' khi bị khóa giá CTKM trên ShopeeMart: {oos_ex}"
                                        )
                                    promo_locked_oos_items.append({
                                        "sku": str(prod.sku),
                                        "item_id": int(entry["item_id"]),
                                        "expected_price": float(round(target_price)),
                                        "forced_oos": forced_oos,
                                        "error_message": err_s[:300],
                                    })
                                price_errors.append(
                                    f"{prod.sku}: {err_s}" + (" [ĐÃ CHUYỂN HẾT HÀNG TỒN=0]" if forced_oos else "")
                                )
                                if "oauth" in err_s.lower() or "error_auth" in err_s.lower():
                                    break

                    if mapping is not None and getattr(mapping, "custom_name_vi", None):
                        eff_vi, _ = resolve_channel_product_names(prod, mapping)
                        clean_name = eff_vi.strip()
                        if len(clean_name) < 10:
                            clean_name = f"{clean_name} - Nam An Market"
                        clean_name = clean_name[:120]
                        if clean_name != str(entry.get("item_name") or "").strip():
                            meta_p = prod.metadata_json if isinstance(prod.metadata_json, dict) else {}
                            mart_iid = None
                            if mart_shop_id:
                                raw_mid = meta_p.get("shopee_mart_item_id")
                                if raw_mid:
                                    try:
                                        mart_iid = int(raw_mid)
                                    except (TypeError, ValueError):
                                        mart_iid = None
                                if not mart_iid and isinstance(meta_p.get("shopee_items_by_shop"), dict):
                                    raw_by_mart = meta_p["shopee_items_by_shop"].get(mart_shop_id)
                                    if raw_by_mart:
                                        try:
                                            mart_iid = int(raw_by_mart)
                                        except (TypeError, ValueError):
                                            mart_iid = None
                            if mart_shop_id and mart_iid:
                                target_name_shop = mart_shop_id
                                target_name_iid = mart_iid
                            else:
                                target_name_shop = effective_shop_id
                                target_name_iid = int(entry["item_id"])
                            try:
                                await shopeemart_client.update_item(
                                    shop_id=str(target_name_shop),
                                    item_id=target_name_iid,
                                    update_data={"item_name": clean_name},
                                )
                                titles_updated += 1
                            except Exception as t_ex:
                                title_errors.append(f"{prod.sku}: {t_ex}")

                if menu_metadata_changed:
                    try:
                        await db.commit()
                    except Exception as meta_ex:
                        logger.warning(f"Failed to commit promo_price_lock_oos updates in sync_menu: {meta_ex}")

                if promo_locked_oos_items:
                    try:
                        await sync_monitor_service.record_sync_event(
                            db=None,
                            channel_code="SHOPEEMART",
                            store_code=str(partner_store_id or effective_shop_id),
                            sync_type="PRICE",
                            status="PARTIAL" if prices_updated > 0 else "FAILED",
                            sku=promo_locked_oos_items[0]["sku"],
                            sku_count=prices_updated + len(promo_locked_oos_items),
                            success_count=prices_updated,
                            failed_count=len(promo_locked_oos_items),
                            trigger_source="SHOPEEMART_MENU_SYNC",
                            error_source="PLATFORM_PROMO_LOCK",
                            summary_message=(
                                f"ShopeeMart shop #{effective_shop_id} khóa sửa giá do CTKM ({len(promo_locked_oos_items)} SKU) "
                                f"→ đã tự động chuyển HẾT HÀNG (tồn = 0) chờ đồng bộ giá thành công."
                            ),
                            root_cause_detail=promo_locked_oos_items[0]["error_message"],
                            items_sample=promo_locked_oos_items[:50],
                            endpoint="/api/v2/product/update_price",
                        )
                    except Exception:
                        pass

            if blocked_anomalies and db is not None:
                await log_price_anomalies_blocked(
                    db=db,
                    module="SHOPEEMART",
                    endpoint="/api/v2/product/update_price",
                    http_method="POST",
                    anomalies=blocked_anomalies,
                    store_id=store_id,
                    log_fn=error_service.log_error,
                )

            msg = (
                f"Đã đồng bộ danh mục ShopeeMart (Shop #{effective_shop_id}): "
                f"quét {scan['scanned_count']} mặt hàng (NORMAL+UNLIST), khớp {scan['mapped_count']} SKU nội bộ"
            )
            if push_prices and not is_mart_target:
                msg += f", cập nhật giá {prices_updated} SKU"
            if titles_updated > 0:
                msg += f", cập nhật tên {titles_updated} SKU"

            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=len(price_errors) == 0,
                total_synced=scan["scanned_count"],
                message=msg if not price_errors else f"{msg} · {len(price_errors)} lỗi giá: {price_errors[0]}",
                details={
                    "response": scan["last_resp"],
                    "shopee_shop_id": effective_shop_id,
                    "mart_shop_id": mart_shop_id or None,
                    "mart_items_mapped": mart_mapped_count,
                    "shopee_items_scanned": scan["scanned_count"],
                    "mapped_shopee_items": scan["mapped_count"],
                    "prices_updated": prices_updated,
                    "prices_unchanged": prices_unchanged,
                    "skipped_disabled": skipped_disabled,
                    "titles_updated": titles_updated,
                    "price_errors": price_errors[:10],
                    "title_errors": title_errors[:10],
                },
            )
        except Exception as ex:
            logger.error(f"Lỗi khi đồng bộ sản phẩm lên ShopeeMart: {str(ex)}")
            await self._record_operational_error(
                db=db,
                error_code="SHOPEEMART_MENU_SYNC_ERROR",
                message=f"Lỗi đồng bộ danh mục ShopeeMart: {str(ex)}",
                severity=ErrorSeverity.ERROR,
                endpoint="/api/v2/product/get_item_list",
                request_payload={"store_id": store_id, "partner_store_id": partner_store_id},
            )
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=False,
                message=str(ex)
            )

    async def ensure_sku_listed_on_shopee(
        self,
        product: Product,
        db: AsyncSession,
        outlet_targets: List[Tuple[str, str]],
        effective_price: float,
        mapping: Optional[Any] = None,
        stock_by_store_id: Optional[Dict[str, int]] = None,
    ) -> Dict[str, Any]:
        """Create Mart item (`add_item`) if missing and publish it to any unmapped Outlet Shops."""
        await shopeemart_client.hydrate_from_db(db)
        if not shopeemart_client.is_configured:
            return {"skipped": True, "reason": "not_configured"}

        if not await channel_service.is_feature_enabled(self.channel_code, "menu_sync_enabled", db):
            return {"skipped": True, "reason": "menu_sync_disabled"}

        if not getattr(product, "is_active", False) or float(effective_price or 0.0) < MIN_SAFE_CHANNEL_PRICE_VND:
            return {"skipped": True, "reason": "inactive_or_invalid_price"}

        if is_marketplace_blocked_kit(product, "SHOPEEMART"):
            return {"skipped": True, "reason": "so_clearance_kit_blocked"}

        mart_shop_id = shopeemart_client.get_mart_shop_id()
        if not mart_shop_id:
            return {"skipped": True, "reason": "missing_mart_shop_id"}

        if isinstance(db, AsyncSession) and getattr(product, "id", None):
            try:
                lock_stmt = (
                    select(Product)
                    .where(Product.id == product.id)
                    .execution_options(populate_existing=True)
                    .with_for_update()
                )
                locked_res = await db.execute(lock_stmt)
                locked_prod = locked_res.scalar_one_or_none()
                if locked_prod is not None:
                    product = locked_prod
            except Exception as lock_ex:
                logger.debug(f"Skip Product FOR UPDATE lock in ensure_sku_listed_on_shopee: {lock_ex}")

        meta = dict(getattr(product, "metadata_json", None) or {})
        by_shop = dict(meta.get("shopee_items_by_shop") or {})
        mart_item_id = meta.get("shopee_mart_item_id") or by_shop.get(str(mart_shop_id))

        missing_outlets: List[Tuple[str, str]] = [
            (str(sid), str(psid).strip())
            for sid, psid in outlet_targets
            if str(psid).strip().isdigit()
            and str(psid).strip() != str(mart_shop_id)
            and not self._resolve_shop_item_id(meta, str(psid).strip())
        ]
        if mart_item_id and not missing_outlets:
            return {
                "already_listed": True,
                "mart_item_id": int(mart_item_id),
                "created_mart_item": False,
                "published_outlets": {},
                "failed_outlets": [],
            }

        created_mart_item = False
        if not mart_item_id:
            eff_name, _ = resolve_channel_product_names(product, mapping)
            unit_name = meta.get("unit") or getattr(product, "unit", None)
            barcode_val = meta.get("barcode") or getattr(product, "barcode", None)
            raw_weight = meta.get("net_weight") or meta.get("weight") or getattr(product, "weight", None)
            net_weight_val: Optional[float] = None
            if raw_weight is not None:
                try:
                    net_weight_val = float(raw_weight)
                except (TypeError, ValueError):
                    net_weight_val = None
            raw_hsd = (meta.get("tthh") or {}).get("hsd") if isinstance(meta.get("tthh"), dict) else None
            shelf_life_days: Optional[int] = None
            if raw_hsd is not None:
                try:
                    shelf_life_days = int(float(raw_hsd))
                except (TypeError, ValueError):
                    shelf_life_days = None

            init_stock = max([0, *(int(v) for v in (stock_by_store_id or {}).values())])
            push_res = await shopeemart_client.push_erp_product_to_shopee(
                sku=product.sku,
                name=eff_name,
                price=float(round(effective_price)),
                stock=init_stock,
                unit=unit_name,
                barcode=barcode_val,
                description=product.description,
                image_url=product.image_url,
                shop_id=str(mart_shop_id),
                net_weight_kg=net_weight_val,
                country_origin=meta.get("countryOrigin"),
                shelf_life_days=shelf_life_days,
            )
            mart_item_id = ((push_res.get("shopee_response") or {}).get("response") or {}).get("item_id")
            if not mart_item_id:
                return {
                    "created_mart_item": False,
                    "error": "add_item returned no item_id",
                    "push_result": push_res,
                }
            created_mart_item = True
            meta["shopee_mart_item_id"] = int(mart_item_id)
            by_shop[str(mart_shop_id)] = int(mart_item_id)
            meta["shopee_items_by_shop"] = by_shop
            product.metadata_json = meta
            try:
                flag_modified(product, "metadata_json")
            except Exception:
                pass
            await db.commit()

        published_outlets: Dict[str, Dict[str, Any]] = {}
        failed_outlets: List[Dict[str, Any]] = []
        if missing_outlets:
            outlet_ids = [int(psid) for _, psid in missing_outlets]
            outlet_stock_map = {
                int(psid): max(0, int((stock_by_store_id or {}).get(sid, 0)))
                for sid, psid in missing_outlets
            }
            pub_res = await shopeemart_client.publish_item_to_outlet_shop(
                shop_id=str(mart_shop_id),
                item_id=int(mart_item_id),
                outlet_shop_id_list=outlet_ids,
                original_price=float(round(effective_price)),
                outlet_stock_map=outlet_stock_map,
            )
            published_outlets = dict(pub_res.get("published_outlets") or {})
            failed_outlets = list(pub_res.get("failed_outlets") or [])
            meta_updated = False
            for out_sid_str, out_info in published_outlets.items():
                out_iid = out_info.get("item_id") if isinstance(out_info, dict) else None
                if out_iid:
                    by_shop[str(out_sid_str)] = int(out_iid)
                    if not meta.get("shopee_item_id"):
                        meta["shopee_item_id"] = int(out_iid)
                        meta["shopee_shop_id"] = str(out_sid_str)
                    meta_updated = True
            if meta_updated:
                meta["shopee_items_by_shop"] = by_shop
                product.metadata_json = meta
                try:
                    flag_modified(product, "metadata_json")
                except Exception:
                    pass
                await db.commit()

        return {
            "created_mart_item": created_mart_item,
            "mart_item_id": int(mart_item_id),
            "published_outlets": published_outlets,
            "failed_outlets": failed_outlets,
        }

    # ==========================================================================
    # 2. Inventory & Stock Batch Update
    # ==========================================================================

    @staticmethod
    def _resolve_shop_item_id(meta: Optional[Dict[str, Any]], effective_shop_id: Optional[str]) -> Optional[int]:
        """Resolve Shopee item_id strictly scoped to effective_shop_id before legacy fallback."""
        if not isinstance(meta, dict):
            return None
        sid_str = str(effective_shop_id).strip() if effective_shop_id else ""
        by_shop = meta.get("shopee_items_by_shop")
        if sid_str and isinstance(by_shop, dict) and by_shop.get(sid_str):
            return int(by_shop[sid_str])
        legacy_item_id = meta.get("shopee_item_id")
        legacy_shop_id = meta.get("shopee_shop_id")
        if legacy_item_id and (not legacy_shop_id or not sid_str or str(legacy_shop_id).strip() == sid_str):
            return int(legacy_item_id)
        return None

    @staticmethod
    def _prune_stale_shopee_item_mapping(
        prod_obj: Optional[Product], effective_shop_id: Optional[str], stale_item_id: int
    ) -> bool:
        """Remove a deleted/wrong-shop Shopee item_id and model mappings from Product.metadata_json."""
        if prod_obj is None or not isinstance(getattr(prod_obj, "metadata_json", None), dict):
            return False
        meta = dict(prod_obj.metadata_json)
        changed = False
        sid_str = str(effective_shop_id).strip() if effective_shop_id else ""
        by_shop = dict(meta.get("shopee_items_by_shop") or {})
        if sid_str and sid_str in by_shop and int(by_shop[sid_str] or 0) == int(stale_item_id):
            by_shop.pop(sid_str, None)
            meta["shopee_items_by_shop"] = by_shop
            models_by_shop = dict(meta.get("shopee_models_by_shop") or {})
            if sid_str in models_by_shop:
                models_by_shop.pop(sid_str, None)
                meta["shopee_models_by_shop"] = models_by_shop
            changed = True
        if meta.get("shopee_item_id") and int(meta.get("shopee_item_id") or 0) == int(stale_item_id):
            legacy_sid = meta.get("shopee_shop_id")
            if not legacy_sid or not sid_str or str(legacy_sid).strip() == sid_str:
                meta.pop("shopee_item_id", None)
                meta.pop("shopee_shop_id", None)
                changed = True
        if changed:
            prod_obj.metadata_json = meta
            try:
                flag_modified(prod_obj, "metadata_json")
            except Exception:
                pass
        return changed

    @staticmethod
    def _is_stale_item_not_found_error(err_msg: str) -> bool:
        low = err_msg.lower()
        return "product.error_item_not_found" in low or "item_id is not found" in low

    async def sync_inventory(
        self,
        store_id: str,
        partner_store_id: str,
        stock_items: List[Dict[str, Any]],
        db: AsyncSession
    ) -> SyncResult:
        """Push batch stock updates (and optional retail price updates) to ShopeeMart."""
        enabled = await channel_service.is_feature_enabled(self.channel_code, "stock_sync_enabled", db)
        if not enabled:
            logger.info(f"Đồng bộ tồn kho {self.channel_code} bị bỏ qua do tính năng đang TẮT.")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=False,
                message="Tính năng 'Đồng bộ tồn kho' cho ShopeeMart hiện đang TẮT trong cài đặt quản trị.",
            )

        try:
            has_price_updates = any(it.get("price") is not None for it in stock_items)
            governed_items = await apply_channel_governance_to_stock_items(
                db=db, raw_channel_code="SHOPEEMART", stock_items=stock_items
            )
            await shopeemart_client.hydrate_from_db(db)
            effective_shop_id = shopeemart_client._pick_best_shop_id(partner_store_id)
            mart_shop_id = shopeemart_client.get_mart_shop_id()

            skus = [str(it.get("sku", "")) for it in governed_items if it.get("sku")]
            prod_by_sku: Dict[str, Product] = {}
            sku_to_item_id: Dict[str, int] = {}
            sku_to_model_ids: Dict[str, List[int]] = {}
            if skus:
                try:
                    unique_skus = list(dict.fromkeys(skus))
                    for chunk_start in range(0, len(unique_skus), 500):
                        sku_chunk = unique_skus[chunk_start : chunk_start + 500]
                        prod_stmt = select(Product).where(Product.sku.in_(sku_chunk))
                        prod_res = await db.execute(prod_stmt)
                        scalars = prod_res.scalars() if hasattr(prod_res, "scalars") else None
                        if scalars is not None and hasattr(scalars, "all"):
                            prods = scalars.all()
                            if inspect.iscoroutine(prods):
                                prods = await prods
                            for p in prods:
                                prod_by_sku[p.sku] = p
                                meta_p = getattr(p, "metadata_json", None)
                                matched_id = self._resolve_shop_item_id(meta_p, effective_shop_id)
                                if matched_id:
                                    sku_to_item_id[p.sku] = matched_id
                                matched_models = self._resolve_shop_model_ids(meta_p, effective_shop_id, sku=p.sku)
                                if matched_models:
                                    sku_to_model_ids[p.sku] = matched_models
                except Exception as load_ex:
                    logger.warning(f"Could not load shopee_item_id from products: {load_ex}")

            from app.services.sync_monitor_service import (
                clear_promo_price_lock,
                get_promo_price_lock,
                is_promo_price_lock_error,
                set_promo_price_lock,
            )

            has_any_promo_lock = any(
                get_promo_price_lock(p, "SHOPEEMART", effective_shop_id) is not None
                for p in prod_by_sku.values()
            )
            is_ch_active = True
            has_partner_pricing = False
            map_by_pid: Dict[str, Any] = {}
            if (has_price_updates or has_any_promo_lock) and prod_by_sku and shopeemart_client.is_configured:
                is_ch_active, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
                    db=db,
                    raw_channel_code="SHOPEEMART",
                    product_ids=[str(p.id) for p in prod_by_sku.values()],
                )

            blocked_anomalies: List[Dict[str, Any]] = []
            stock_list = []
            for item in governed_items:
                anom = item.pop("_price_anomaly", None)
                if isinstance(anom, dict):
                    blocked_anomalies.append(anom)
                sku_str = str(item.get("sku", ""))
                is_oos = bool(item.get("is_out_of_stock", False))
                qty = 0 if is_oos else max(0, int(float(item.get("available_stock", 0))))
                resolved_item_id = item.get("item_id") or sku_to_item_id.get(sku_str)
                explicit_mid = int(item.get("model_id", 0) or 0)
                cached_mids = sku_to_model_ids.get(sku_str)
                resolved_mids = cached_mids or ([explicit_mid] if explicit_mid > 0 else [0])

                stock_entry: Dict[str, Any] = {
                    "seller_sku": sku_str,
                    "normal_stock": qty,
                    "model_id": resolved_mids[0],
                    "model_ids": resolved_mids,
                    "seller_stock": [{"stock": qty}],
                    "price": item.get("price"),
                }
                if resolved_item_id:
                    stock_entry["item_id"] = int(resolved_item_id)
                stock_list.append(stock_entry)

            if not shopeemart_client.is_configured:
                resp = await shopeemart_client.update_stock(
                    shop_id=effective_shop_id,
                    stock_list=stock_list,
                )
                if blocked_anomalies and db is not None:
                    await log_price_anomalies_blocked(
                        db=db,
                        module="SHOPEEMART",
                        endpoint="/api/v2/product/update_price",
                        http_method="POST",
                        anomalies=blocked_anomalies,
                        store_id=store_id,
                        log_fn=error_service.log_error,
                    )
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="STOCK",
                    success=True,
                    total_synced=len(stock_list),
                    message=f"Đã cập nhật tồn kho {len(stock_list)} SKU trên ShopeeMart shop {effective_shop_id}",
                    details={"response": resp},
                )

            mapped_entries = [e for e in stock_list if e.get("item_id")]
            if not mapped_entries:
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="STOCK",
                    success=True,
                    total_synced=0,
                    message=f"Các SKU này chưa được ánh xạ item_id trên ShopeeMart (Shop #{effective_shop_id}) nên bỏ qua cập nhật tồn kho.",
                    details={"skipped_unmapped": len(stock_list), "shopee_shop_id": effective_shop_id},
                )

            updated_ok = 0
            prices_updated = 0
            forced_oos_skus: List[str] = []
            promo_unlocked_skus: List[str] = []
            last_resp: Dict[str, Any] = {}
            stale_pruned_skus: List[str] = []
            metadata_changed = False
            item_errors: List[str] = []
            price_error_items: List[Dict[str, Any]] = []
            is_mart_target = bool(mart_shop_id and str(effective_shop_id) == str(mart_shop_id))

            async def _push_shopeemart_price(
                *,
                shop_id: str,
                item_id: int,
                sku: str,
                prod_obj: Optional[Product],
                mids: List[int],
                target_p: float,
            ) -> Tuple[bool, List[int], Optional[str], bool]:
                """Attempt price update (with model_id auto-discovery). Returns `(ok, updated_mids, err_msg, meta_dirty)`."""
                meta_dirty = False
                cur_mids = list(mids)
                try:
                    if cur_mids != [0]:
                        await shopeemart_client.update_price(
                            shop_id=shop_id,
                            item_id=item_id,
                            price_list=[{"model_id": int(mid), "original_price": target_p} for mid in cur_mids],
                        )
                    else:
                        await shopeemart_client.update_price(
                            shop_id=shop_id,
                            item_id=item_id,
                            original_price=target_p,
                        )
                    return True, cur_mids, None, meta_dirty
                except Exception as p_ex:
                    p_err = str(p_ex)
                    if self._is_same_price_error(p_err):
                        return True, cur_mids, None, meta_dirty
                    if self._is_model_required_error(p_err) and cur_mids == [0]:
                        try:
                            fetched = await self._fetch_and_cache_shop_models(
                                shop_id=shop_id, item_id=item_id, prod_obj=prod_obj
                            )
                            retry_plist = self._build_target_price_list(
                                fetched, target_p, sku, only_changed=False
                            )
                            if retry_plist:
                                meta_dirty = True
                                cur_mids = [m["model_id"] for m in retry_plist]
                                await shopeemart_client.update_price(
                                    shop_id=shop_id,
                                    item_id=item_id,
                                    price_list=retry_plist,
                                )
                                return True, cur_mids, None, meta_dirty
                        except Exception as p_retry_ex:
                            if self._is_same_price_error(str(p_retry_ex)):
                                return True, cur_mids, None, meta_dirty
                            return False, cur_mids, str(p_retry_ex), meta_dirty
                    return False, cur_mids, p_err, meta_dirty

            for entry in mapped_entries:
                entry_sku = str(entry.get("seller_sku") or "")
                entry_item_id = int(entry["item_id"])
                prod_obj = prod_by_sku.get(entry_sku)
                entry_mids: List[int] = list(entry.get("model_ids") or [0])
                mapping_obj = map_by_pid.get(str(prod_obj.id)) if prod_obj else None
                is_sku_enabled = bool(
                    is_ch_active
                    and (prod_obj.is_active if prod_obj else True)
                    and (mapping_obj.is_enabled if mapping_obj is not None else True)
                    and (not is_marketplace_blocked_kit(prod_obj if prod_obj is not None else entry_sku, "SHOPEEMART"))
                )

                # If this SKU is currently held OUT-OF-STOCK due to a prior PLATFORM_PROMO_LOCK,
                # retry update_price FIRST before pushing stock so stock NEVER flashes > 0 until price sync succeeds!
                existing_promo_lock = (
                    get_promo_price_lock(prod_obj, "SHOPEEMART", effective_shop_id)
                    if not is_mart_target
                    else None
                )
                effective_seller_stock = entry["seller_stock"]
                price_already_handled = False

                if existing_promo_lock is not None and is_sku_enabled:
                    lock_raw_price = entry.get("price")
                    if lock_raw_price is None and prod_obj is not None:
                        has_custom = bool(
                            has_partner_pricing
                            and mapping_obj is not None
                            and mapping_obj.custom_price is not None
                            and float(mapping_obj.custom_price) > 0
                        )
                        erp_p = float(mapping_obj.custom_price) if has_custom else float(prod_obj.base_price or 0.0)
                        lock_raw_price = compute_channel_sale_price(erp_p, getattr(prod_obj, "conversion_rate", 1.0))
                    if (lock_raw_price is None or float(lock_raw_price) < MIN_SAFE_CHANNEL_PRICE_VND) and existing_promo_lock.get("target_price"):
                        lock_raw_price = float(existing_promo_lock["target_price"])

                    if lock_raw_price is not None and float(lock_raw_price) >= MIN_SAFE_CHANNEL_PRICE_VND:
                        target_lock_p = float(round(float(lock_raw_price)))
                        p_ok, entry_mids, p_err, p_dirty = await _push_shopeemart_price(
                            shop_id=effective_shop_id,
                            item_id=entry_item_id,
                            sku=entry_sku,
                            prod_obj=prod_obj,
                            mids=entry_mids,
                            target_p=target_lock_p,
                        )
                        if p_dirty:
                            metadata_changed = True
                        price_already_handled = True
                        if p_ok:
                            prices_updated += 1
                            if clear_promo_price_lock(prod_obj, "SHOPEEMART", effective_shop_id):
                                metadata_changed = True
                            promo_unlocked_skus.append(entry_sku)
                            logger.info(
                                f"Đã mở khóa giá CTKM thành công cho SKU '{entry_sku}' trên ShopeeMart shop #{effective_shop_id} "
                                f"({target_lock_p:,.0f}đ) -> khôi phục tồn kho thật."
                            )
                        else:
                            # Still locked or price update failed: keep stock = 0 (OUT OF STOCK) until price sync succeeds!
                            effective_seller_stock = [{"stock": 0}]
                            if p_err and is_promo_price_lock_error(p_err):
                                set_promo_price_lock(
                                    prod_obj,
                                    "SHOPEEMART",
                                    effective_shop_id,
                                    target_price=target_lock_p,
                                    reason=p_err,
                                )
                                metadata_changed = True
                            forced_oos_skus.append(entry_sku)
                            err_text = p_err or "Promo price lock active"
                            item_errors.append(f"{entry_sku} (price): {err_text} [GIỮ HẾT HÀNG TỒN=0]")
                            price_error_items.append({
                                "sku": entry_sku,
                                "item_id": entry_item_id,
                                "expected_price": target_lock_p,
                                "forced_oos": True,
                                "error_message": err_text[:300],
                            })

                stock_pushed = False
                try:
                    last_resp = await shopeemart_client.update_stock(
                        shop_id=effective_shop_id,
                        item_id=entry_item_id,
                        stock_list=[
                            {"model_id": int(mid), "seller_stock": effective_seller_stock}
                            for mid in entry_mids
                        ],
                    )
                    updated_ok += 1
                    stock_pushed = True
                except Exception as item_ex:
                    err_str = str(item_ex)
                    if self._is_stale_item_not_found_error(err_str):
                        self._prune_stale_shopee_item_mapping(prod_obj, effective_shop_id, entry_item_id)
                        stale_pruned_skus.append(entry_sku)
                        logger.warning(
                            f"Đã tự dọn shopee_item_id cũ ({entry_item_id}) của SKU '{entry_sku}' "
                            f"trên shop #{effective_shop_id} do item không còn tồn tại."
                        )
                        continue
                    if self._is_platform_product_lock_error(err_str):
                        logger.warning(
                            f"Bỏ qua tạm thời SKU '{entry_sku}' (item_id={entry_item_id}) trên ShopeeMart "
                            f"shop #{effective_shop_id} do sàn đang khóa chống gian lận/duyệt listing: {err_str}"
                        )
                        continue
                    if self._is_model_required_error(err_str) and entry_mids == [0]:
                        try:
                            fetched = await self._fetch_and_cache_shop_models(
                                shop_id=effective_shop_id, item_id=entry_item_id, prod_obj=prod_obj
                            )
                            real_mids = self._build_target_price_list(
                                fetched, 0.0, entry_sku, only_changed=False
                            )
                            if real_mids:
                                metadata_changed = True
                                entry_mids = [m["model_id"] for m in real_mids]
                                last_resp = await shopeemart_client.update_stock(
                                    shop_id=effective_shop_id,
                                    item_id=entry_item_id,
                                    stock_list=[
                                        {"model_id": int(mid), "seller_stock": effective_seller_stock}
                                        for mid in entry_mids
                                    ],
                                )
                                updated_ok += 1
                                stock_pushed = True
                            else:
                                item_errors.append(f"{entry_sku}: {err_str}")
                        except Exception as retry_ex:
                            item_errors.append(f"{entry_sku}: {retry_ex}")
                    else:
                        item_errors.append(f"{entry_sku}: {err_str}")
                    if not stock_pushed and (
                        "oauth" in err_str.lower() or "error_auth" in err_str.lower() or "hết hạn" in err_str.lower()
                    ):
                        break

                if price_already_handled or not stock_pushed or not has_price_updates or is_mart_target:
                    continue

                raw_price = entry.get("price")
                if not is_sku_enabled or raw_price is None:
                    continue
                if float(raw_price) < MIN_SAFE_CHANNEL_PRICE_VND:
                    if float(raw_price) > 0:
                        blocked_anomalies.append({
                            "sku": entry_sku,
                            "blocked_price": float(raw_price),
                            "reason": "below_min_channel_price",
                        })
                    continue

                target_p = float(round(float(raw_price)))
                p_ok, entry_mids, p_err, p_dirty = await _push_shopeemart_price(
                    shop_id=effective_shop_id,
                    item_id=entry_item_id,
                    sku=entry_sku,
                    prod_obj=prod_obj,
                    mids=entry_mids,
                    target_p=target_p,
                )
                if p_dirty:
                    metadata_changed = True
                if p_ok:
                    prices_updated += 1
                    if clear_promo_price_lock(prod_obj, "SHOPEEMART", effective_shop_id):
                        metadata_changed = True
                elif p_err:
                    forced_oos = False
                    if is_promo_price_lock_error(p_err):
                        set_promo_price_lock(
                            prod_obj,
                            "SHOPEEMART",
                            effective_shop_id,
                            target_price=target_p,
                            reason=p_err,
                        )
                        metadata_changed = True
                        try:
                            await shopeemart_client.update_stock(
                                shop_id=effective_shop_id,
                                item_id=entry_item_id,
                                stock_list=[
                                    {"model_id": int(mid), "seller_stock": [{"stock": 0}]}
                                    for mid in entry_mids
                                ],
                            )
                            forced_oos = True
                            forced_oos_skus.append(entry_sku)
                            logger.warning(
                                f"ShopeeMart shop #{effective_shop_id} khóa giá CTKM SKU '{entry_sku}' "
                                f"-> đã tự chuyển HẾT HÀNG (tồn = 0) chờ mở khóa giá."
                            )
                        except Exception as oos_ex:
                            logger.error(
                                f"Lỗi khi tự chuyển tồn = 0 cho SKU '{entry_sku}' sau PLATFORM_PROMO_LOCK: {oos_ex}"
                            )
                    item_errors.append(
                        f"{entry_sku} (price): {p_err}" + (" [ĐÃ CHUYỂN HẾT HÀNG TỒN=0]" if forced_oos else "")
                    )
                    price_error_items.append({
                        "sku": entry_sku,
                        "item_id": entry_item_id,
                        "expected_price": target_p,
                        "forced_oos": forced_oos,
                        "error_message": p_err[:300],
                    })
                    if "oauth" in p_err.lower() or "error_auth" in p_err.lower() or "hết hạn" in p_err.lower():
                        break

            if stale_pruned_skus or metadata_changed:
                try:
                    await db.commit()
                except Exception as commit_ex:
                    logger.warning(f"Failed to commit Shopee item/model metadata updates: {commit_ex}")

            if blocked_anomalies and db is not None:
                await log_price_anomalies_blocked(
                    db=db,
                    module="SHOPEEMART",
                    endpoint="/api/v2/product/update_price",
                    http_method="POST",
                    anomalies=blocked_anomalies,
                    store_id=store_id,
                    log_fn=error_service.log_error,
                )

            if price_error_items:
                try:
                    from app.services.sync_monitor_service import sync_monitor_service

                    first_pe = price_error_items[0]
                    await sync_monitor_service.record_sync_event(
                        db=None,
                        channel_code="SHOPEEMART",
                        store_code=str(partner_store_id or effective_shop_id),
                        sync_type="PRICE",
                        status="PARTIAL" if prices_updated > 0 else "FAILED",
                        sku=first_pe.get("sku"),
                        sku_count=prices_updated + len(price_error_items),
                        success_count=prices_updated,
                        failed_count=len(price_error_items),
                        trigger_source="SHOPEEMART_SYNC",
                        summary_message=(
                            f"Lỗi cập nhật giá ShopeeMart shop #{effective_shop_id}: "
                            f"{len(price_error_items)} SKU lỗi ({first_pe.get('sku')}), {prices_updated} SKU thành công"
                            + (
                                f" · Đã tự chuyển hết hàng (tồn=0) {len(forced_oos_skus)} SKU do sàn khóa giá CTKM."
                                if forced_oos_skus
                                else "."
                            )
                        ),
                        root_cause_detail=first_pe.get("error_message"),
                        items_sample=price_error_items[:50],
                        endpoint="/api/v2/product/update_price",
                    )
                except Exception as sm_mon_ex:
                    logger.debug(f"SyncMonitor PRICE error log skipped: {sm_mon_ex}")
            elif prices_updated > 0:
                try:
                    from app.services.sync_monitor_service import sync_monitor_service

                    await sync_monitor_service.record_sync_event(
                        db=None,
                        channel_code="SHOPEEMART",
                        store_code=str(partner_store_id or effective_shop_id),
                        sync_type="PRICE",
                        status="SUCCESS",
                        sku_count=prices_updated,
                        success_count=prices_updated,
                        failed_count=0,
                        trigger_source="SHOPEEMART_SYNC",
                        summary_message=f"Cập nhật giá thành công {prices_updated} SKU trên ShopeeMart shop #{effective_shop_id}.",
                        endpoint="/api/v2/product/update_price",
                    )
                except Exception:
                    pass

            stock_only_errors = [e for e in item_errors if " (price): " not in e]
            if item_errors:
                summary_err = item_errors[0]
                logger.error(f"Lỗi khi cập nhật tồn kho ShopeeMart: {summary_err}")
                if stock_only_errors:
                    await self._record_operational_error(
                        db=db,
                        error_code="SHOPEEMART_STOCK_SYNC_ERROR",
                        message=f"Lỗi cập nhật tồn kho ShopeeMart ({len(stock_only_errors)} lỗi, thành công {updated_ok}): {stock_only_errors[0]}",
                        severity=ErrorSeverity.ERROR,
                        endpoint="/api/v2/product/update_stock",
                        request_payload={
                            "shop_id": effective_shop_id,
                            "item_count": len(stock_items),
                            "updated_ok": updated_ok,
                            "prices_updated": prices_updated,
                            "failed_count": len(stock_only_errors),
                            "stale_pruned_count": len(stale_pruned_skus),
                        },
                    )
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="STOCK",
                    success=False,
                    total_synced=updated_ok,
                    message=summary_err,
                    details={
                        "stale_pruned_skus": stale_pruned_skus,
                        "prices_updated": prices_updated,
                        "price_errors_count": len(price_error_items),
                        "forced_oos_skus": forced_oos_skus,
                        "promo_unlocked_skus": promo_unlocked_skus,
                        "errors": item_errors[:5],
                    },
                )

            try:
                await error_service.auto_resolve_by_code(
                    db=db,
                    module=self.channel_code,
                    error_code="SHOPEEMART_STOCK_SYNC_ERROR",
                    resolution_notes=(
                        f"Đồng bộ tồn kho ShopeeMart shop #{effective_shop_id} thành công "
                        f"({updated_ok} SKU, {prices_updated} giá, dọn {len(stale_pruned_skus)} item_id cũ)."
                    ),
                )
            except Exception as rec_ex:
                logger.debug(f"Auto-resolve skipped for SHOPEEMART_STOCK_SYNC_ERROR: {rec_ex}")

            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=True,
                total_synced=updated_ok,
                message=(
                    f"Đã cập nhật tồn kho {updated_ok} SKU"
                    + (f" và giá {prices_updated} SKU" if prices_updated else "")
                    + f" trên ShopeeMart (Shop #{effective_shop_id})"
                    + (f" · Đã dọn {len(stale_pruned_skus)} item_id cũ" if stale_pruned_skus else "")
                ),
                details={
                    "response": last_resp,
                    "skipped_unmapped": len(stock_list) - len(mapped_entries),
                    "prices_updated": prices_updated,
                    "stale_pruned_skus": stale_pruned_skus,
                },
            )
        except Exception as ex:
            logger.error(f"Lỗi khi cập nhật tồn kho ShopeeMart: {str(ex)}")
            await self._record_operational_error(
                db=db,
                error_code="SHOPEEMART_STOCK_SYNC_ERROR",
                message=f"Lỗi cập nhật tồn kho ShopeeMart: {str(ex)}",
                severity=ErrorSeverity.ERROR,
                endpoint="/api/v2/product/update_stock",
                request_payload={"shop_id": partner_store_id, "item_count": len(stock_items)},
            )
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=False,
                message=str(ex)
            )

    # ==========================================================================
    # 3. Inbound Webhook: Order Creation & Status Changes
    # ==========================================================================

    async def handle_order_webhook(
        self,
        headers: Dict[str, str],
        raw_body: bytes,
        db: AsyncSession
    ) -> Dict[str, Any]:
        """
        Ingest incoming order push notification from ShopeeMart / Shopee Open Platform.
        Handles signature verification, automatic get_order_detail enrichment for lean push events,
        format normalization, and unified state transition.
        """
        enabled = await channel_service.is_feature_enabled(self.channel_code, "order_webhook_enabled", db)
        if not enabled:
            logger.warning("Nhận webhook đơn hàng ShopeeMart nhưng tính năng 'Nhận đơn qua Webhook' đang TẮT.")
            return {
                "code": -1,
                "message": "Tính năng nhận webhook đơn hàng ShopeeMart hiện đang tạm dừng bởi Quản trị viên."
            }

        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}

        # Handle Shopee Open Platform standard wrapper (ordersn vs order_sn)
        data = payload.get("data", payload)
        if not isinstance(data, dict):
            data = {}
        order_sn = str(
            data.get("order_sn")
            or data.get("ordersn")
            or payload.get("order_sn")
            or payload.get("ordersn")
            or ""
        ).strip()
        shop_id = str(data.get("shop_id") or payload.get("shop_id") or "")

        if not order_sn:
            logger.error(f"ShopeeMart webhook payload missing order_sn: {payload}")
            return {"code": 400, "message": "Missing order_sn in webhook payload"}

        # If Shopee sent a lean push notification without item_list, enrich via v2.order.get_order_detail
        if not data.get("item_list") and shopeemart_client.is_configured:
            try:
                detail_resp = await shopeemart_client.get_order_detail(order_sn=order_sn, shop_id=shop_id or None)
                order_list = (detail_resp.get("response") or {}).get("order_list") or []
                if order_list and isinstance(order_list[0], dict):
                    fetched_detail = order_list[0]
                    # Merge fetched detail into data while preserving push status if present
                    merged = {**fetched_detail, **data}
                    if fetched_detail.get("order_status") and not data.get("status"):
                        merged["status"] = fetched_detail["order_status"]
                    if fetched_detail.get("item_list"):
                        merged["item_list"] = fetched_detail["item_list"]
                    if fetched_detail.get("recipient_address"):
                        merged["recipient_address"] = fetched_detail["recipient_address"]
                    if fetched_detail.get("total_amount") is not None:
                        merged["total_amount"] = fetched_detail["total_amount"]
                    for meta_k in ("shipping_carrier", "cod", "package_list", "buyer_username"):
                        if fetched_detail.get(meta_k) is not None and meta_k not in data:
                            merged[meta_k] = fetched_detail[meta_k]
                    data = merged
            except Exception as detail_ex:
                logger.warning(f"Could not enrich ShopeeMart order {order_sn} via get_order_detail: {detail_ex}")

        # Snapshot status / address / items before DB transaction so HTTP calls never keep a DB tx open
        raw_status = str(data.get("status") or data.get("order_status") or "READY_TO_SHIP").strip().upper()
        if raw_status == "RETRY_SHIP":
            clear_ship_order_dedup_cache(order_sn)
        status_map = {
            "UNPAID": UnifiedOrderStatus.PENDING,
            "READY_TO_SHIP": UnifiedOrderStatus.ACCEPTED,
            "RETRY_SHIP": UnifiedOrderStatus.ACCEPTED,
            "PROCESSED": UnifiedOrderStatus.PREPARING,
            "SHIPPED": UnifiedOrderStatus.PICKED_UP,
            "TO_CONFIRM_RECEIVE": UnifiedOrderStatus.PICKED_UP,
            "TO_RETURN": UnifiedOrderStatus.DELIVERED,
            "COMPLETED": UnifiedOrderStatus.DELIVERED,
            "CANCELLED": UnifiedOrderStatus.CANCELLED,
            "IN_CANCEL": UnifiedOrderStatus.CANCELLED,
        }

        # Recipient address details (do not hardcode placeholder strings)
        recipient = data.get("recipient_address", {})
        customer_name = recipient.get("name") or data.get("buyer_username") or None
        customer_phone = recipient.get("phone") or None
        full_addr = recipient.get("full_address")
        if not full_addr:
            addr_parts = [recipient.get("address"), recipient.get("ward"), recipient.get("district"), recipient.get("city")]
            combined_addr = ", ".join([p for p in addr_parts if p])
            full_addr = combined_addr if combined_addr else None

        items_data = []
        raw_items = data.get("item_list", [])
        for itm in raw_items:
            qty = int(itm.get("model_quantity_purchased", itm.get("quantity", 1)))
            price = float(itm.get("model_discounted_price", itm.get("price", 0.0)))
            sku = str(itm.get("model_sku") or itm.get("item_sku") or itm.get("item_id") or "")
            base_item_name = str(itm.get("item_name") or "").strip()
            model_name = str(itm.get("model_name") or "").strip()
            if base_item_name and model_name and model_name not in base_item_name:
                name = f"{base_item_name} ({model_name})"
            else:
                name = base_item_name or model_name
            items_data.append({
                "sku": sku,
                "item_name": name,
                "quantity": qty,
                "unit_price": price,
                "total_price": price * qty
            })

        raw_create_time = data.get("create_time") or payload.get("create_time")
        order_time = datetime.now(timezone.utc)
        if raw_create_time is not None:
            try:
                order_time = datetime.fromtimestamp(float(raw_create_time), tz=timezone.utc)
            except (ValueError, TypeError, OSError):
                order_time = datetime.now(timezone.utc)

        items_subtotal = sum(float(it.get("total_price", 0.0)) for it in items_data)
        total_amt = float(data.get("total_amount", 0.0))
        subtotal_amt = items_subtotal if items_subtotal > 0 else float(data.get("subtotal_amount") or total_amt)

        raw_payload_to_store = dict(payload) if isinstance(payload, dict) else {"raw": payload}
        if raw_items and "item_list" not in raw_payload_to_store:
            raw_payload_to_store["item_list"] = raw_items
        for meta_k in ("shipping_carrier", "cod", "package_list", "order_status", "recipient_address", "buyer_username", "tracking_number"):
            if data.get(meta_k) is not None and meta_k not in raw_payload_to_store:
                raw_payload_to_store[meta_k] = data[meta_k]

        try:
            order = None
            created = False
            for attempt in range(2):
                try:
                    auto_confirm = await channel_service.is_feature_enabled(self.channel_code, "auto_confirm_enabled", db)
                    if raw_status in ("CANCELLED", "IN_CANCEL"):
                        order_status = UnifiedOrderStatus.CANCELLED
                    elif raw_status in ("COMPLETED", "TO_RETURN", "SHIPPED", "TO_CONFIRM_RECEIVE", "PROCESSED"):
                        order_status = status_map[raw_status]
                    elif raw_status == "UNPAID":
                        order_status = UnifiedOrderStatus.PENDING
                    elif auto_confirm:
                        order_status = UnifiedOrderStatus.ACCEPTED
                    else:
                        order_status = status_map.get(raw_status, UnifiedOrderStatus.ACCEPTED)

                    order_data = {
                        "display_order_id": order_sn[-8:] if len(order_sn) >= 8 else order_sn,
                        "initial_status": order_status,
                        "subtotal_amount": subtotal_amt,
                        "discount_amount": float(data.get("seller_discount", 0.0)),
                        "delivery_fee": float(data.get("actual_shipping_fee", 0.0)),
                        "total_amount": total_amt,
                        "customer_name": customer_name,
                        "customer_phone": customer_phone,
                        "delivery_address": full_addr,
                        "order_time": order_time,
                        "raw_payload": raw_payload_to_store
                    }

                    order, created = await OrderService.create_or_get_inbound_order(
                        channel_code=self.channel_code,
                        partner_store_id=shop_id,
                        channel_order_id=order_sn,
                        order_data=order_data,
                        items_data=items_data,
                        db=db
                    )

                    # Enrich existing order metadata when re-polled with richer logistics/COD/address details
                    meta_updated = False
                    if not created:
                        has_rich_meta = any(data.get(k) is not None for k in ("shipping_carrier", "cod", "package_list", "recipient_address"))
                        if has_rich_meta:
                            prev_raw = dict(order.raw_payload) if isinstance(getattr(order, "raw_payload", None), dict) else {}
                            merged_raw = {**prev_raw, **raw_payload_to_store}
                            if merged_raw != prev_raw:
                                order.raw_payload = merged_raw
                                meta_updated = True
                        if customer_name and not getattr(order, "customer_name", None):
                            order.customer_name = customer_name
                            meta_updated = True
                        if customer_phone and not getattr(order, "customer_phone", None):
                            order.customer_phone = customer_phone
                            meta_updated = True
                        if full_addr and not getattr(order, "delivery_address", None):
                            order.delivery_address = full_addr
                            meta_updated = True

                    # If order already existed and status changed, update its status (ignore stale/out-of-order statuses)
                    if not created and order.status != order_status:
                        if OrderService.is_valid_transition(order.status, order_status):
                            order = await OrderService.update_order_status(
                                order_id=order.id,
                                payload=OrderStatusUpdateSchema(
                                    new_status=order_status,
                                    note=f"ShopeeMart Webhook status update: {raw_status}",
                                    changed_by="SHOPEEMART_WEBHOOK",
                                ),
                                db=db,
                                sync_to_channel=False
                            )
                        else:
                            logger.info(
                                f"Bỏ qua webhook ShopeeMart trạng thái cũ/ngoài thứ tự cho đơn {order_sn}: "
                                f"{order.status.value} -> {order_status.value}"
                            )
                            if meta_updated:
                                await db.commit()
                    elif meta_updated:
                        await db.commit()
                    break
                except (PendingRollbackError, OperationalError, InterfaceError) as db_ex:
                    if attempt == 0:
                        logger.warning(
                            f"Transient/stale DB connection on ShopeeMart order {order_sn}, rolling back & retrying once: {db_ex}"
                        )
                        try:
                            await db.rollback()
                        except Exception:
                            pass
                        continue
                    raise

            return {
                "code": 0,
                "message": "success",
                "order_sn": order.channel_order_id,
                "internal_order_code": order.order_code,
                "status": order.status.value if hasattr(order.status, "value") else str(order.status),
                "created": created
            }
        except Exception as ex:
            logger.error(f"Error handling ShopeeMart order webhook: {str(ex)}", exc_info=True)
            if isinstance(db, AsyncSession):
                try:
                    await db.rollback()
                except Exception:
                    pass
            await self._record_operational_error(
                db=db,
                error_code="SHOPEEMART_SUBMIT_ORDER_ERROR",
                message=f"Lỗi khi tiếp nhận đơn hàng ShopeeMart {order_sn}: {str(ex)}",
                severity=ErrorSeverity.CRITICAL,
                endpoint="/shopeemart/webhooks/order",
                request_payload={"order_sn": order_sn, "shop_id": shop_id, "error": str(ex)},
            )
            return {"code": 500, "message": "Lỗi xử lý webhook đơn hàng ShopeeMart."}

    # ==========================================================================
    # 4. Outbound Status Transition (Ready to Ship / Cancel)
    # ==========================================================================

    async def update_order_status(
        self,
        channel_order_id: str,
        partner_store_id: str,
        new_status: UnifiedOrderStatus,
        db: AsyncSession,
        reason: Optional[str] = None,
        order: Optional[UnifiedOrder] = None,
        item_list: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """Call Shopee API to transition order state (e.g., ship order when READY or cancel)."""
        try:
            if new_status == UnifiedOrderStatus.READY:
                # Ready to ship: strictly validate live order & package state BEFORE calling
                # POST /api/v2/logistics/ship_order to prevent duplicate/invalid calls and keep
                # Shopee Open Platform daily API success rate > 90%.
                order_lock = _get_ship_order_lock(channel_order_id)
                async with order_lock:
                    if _is_recently_shipped(channel_order_id):
                        shopeemart_client.record_ship_order_metric(
                            "skipped_already_shipped",
                            order_sn=channel_order_id,
                            detail="in_memory_dedup_cache",
                        )
                        logger.info(
                            f"Bỏ qua gọi trùng ship_order cho đơn ShopeeMart {channel_order_id} (vừa xử lý gần đây)."
                        )
                        return True

                    package_targets: List[Optional[str]] = [None]
                    try:
                        detail_resp = await shopeemart_client.get_order_detail(
                            order_sn=channel_order_id,
                            shop_id=partner_store_id,
                        )
                        order_list = (
                            (detail_resp.get("response") or {}).get("order_list") or []
                            if isinstance(detail_resp, dict)
                            else []
                        )
                        if order_list and isinstance(order_list[0], dict):
                            action, pkg_targets, readiness_reason = evaluate_shopee_order_ship_readiness(order_list[0])
                            if action == "already_shipped":
                                _mark_recently_shipped(channel_order_id)
                                shopeemart_client.record_ship_order_metric(
                                    "skipped_already_shipped",
                                    order_sn=channel_order_id,
                                    detail=readiness_reason,
                                )
                                logger.info(
                                    f"Đơn ShopeeMart {channel_order_id} đã được sắp xếp giao hàng trước đó "
                                    f"({readiness_reason}) — bỏ qua gọi ship_order (idempotent READY)."
                                )
                                return True
                            if action == "not_ready":
                                shopeemart_client.record_ship_order_metric(
                                    "skipped_not_ready",
                                    order_sn=channel_order_id,
                                    detail=readiness_reason,
                                )
                                logger.warning(
                                    f"Đơn ShopeeMart {channel_order_id} chưa sẵn sàng giao hàng ({readiness_reason}) "
                                    f"— chặn gọi ship_order để bảo vệ tỷ lệ API thành công."
                                )
                                return False
                            package_targets = pkg_targets or [None]
                        elif shopeemart_client.is_configured:
                            shopeemart_client.record_ship_order_metric(
                                "skipped_not_ready",
                                order_sn=channel_order_id,
                                detail="get_order_detail_empty_order_list",
                            )
                            logger.warning(
                                f"Không tìm thấy đơn ShopeeMart {channel_order_id} khi kiểm tra get_order_detail "
                                f"— chặn gọi ship_order."
                            )
                            return False
                    except Exception as pre_det_ex:
                        if shopeemart_client.is_configured:
                            shopeemart_client.record_ship_order_metric(
                                "skipped_not_ready",
                                order_sn=channel_order_id,
                                detail=f"get_order_detail_failed:{str(pre_det_ex)[:120]}",
                            )
                            logger.warning(
                                f"Kiểm tra trạng thái get_order_detail thất bại cho đơn {channel_order_id} "
                                f"— tạm chặn gọi ship_order: {pre_det_ex}"
                            )
                            return False
                        logger.debug(
                            f"Pre-flight get_order_detail skipped in sandbox/test mode for {channel_order_id}: {pre_det_ex}"
                        )

                    for pkg_no in package_targets:
                        try:
                            if pkg_no:
                                await shopeemart_client.ship_order(
                                    order_sn=channel_order_id,
                                    shop_id=partner_store_id,
                                    package_number=pkg_no,
                                )
                            else:
                                await shopeemart_client.ship_order(
                                    order_sn=channel_order_id,
                                    shop_id=partner_store_id,
                                )
                        except ShopeeMartShipPrecheckError as pre_ex:
                            if pre_ex.reason_code == "already_shipped":
                                logger.info(
                                    f"Đơn ShopeeMart {channel_order_id} (pkg={pkg_no or 'single'}) đã giao hàng trước đó (pre-check): {pre_ex}"
                                )
                                continue
                            logger.warning(
                                f"Chặn gọi ship_order cho đơn ShopeeMart {channel_order_id} (pkg={pkg_no or 'single'}, {pre_ex.reason_code}): {pre_ex}"
                            )
                            return False
                        except Exception as ship_ex:
                            ship_err_lower = str(ship_ex).lower()
                            if "package_already_shipped" in ship_err_lower or "already been shipped" in ship_err_lower:
                                logger.info(
                                    f"Đơn ShopeeMart {channel_order_id} (pkg={pkg_no or 'single'}) đã được xử lý giao hàng trước đó trên sàn (idempotent READY): {ship_ex}"
                                )
                                continue
                            if "ship_order_not_ready_to_ship" in ship_err_lower or "not_ready_to_ship" in ship_err_lower:
                                try:
                                    detail_resp = await shopeemart_client.get_order_detail(
                                        order_sn=channel_order_id,
                                        shop_id=partner_store_id,
                                    )
                                    order_list = (
                                        (detail_resp.get("response") or {}).get("order_list") or []
                                        if isinstance(detail_resp, dict)
                                        else []
                                    )
                                    live_ord = (
                                        order_list[0]
                                        if order_list and isinstance(order_list[0], dict)
                                        else {}
                                    )
                                    live_status = str(live_ord.get("order_status") or "").strip().upper()
                                    pkg_list = [p for p in (live_ord.get("package_list") or []) if isinstance(p, dict)]
                                    if pkg_no:
                                        matched_pkg = next(
                                            (p for p in pkg_list if str(p.get("package_number") or "").strip() == pkg_no),
                                            None,
                                        )
                                        pkg_st = str((matched_pkg or {}).get("logistics_status") or "").strip().upper()
                                        if pkg_st in SHOPEE_ARRANGED_PACKAGE_LOGISTICS_STATUSES:
                                            logger.info(
                                                f"Kiện {pkg_no} của đơn ShopeeMart {channel_order_id} đã ở trạng thái '{pkg_st}' "
                                                f"trên sàn — tiếp tục kiện còn lại: {ship_ex}"
                                            )
                                            continue
                                        if live_status in SHOPEE_ALREADY_SHIPPED_ORDER_STATUSES:
                                            _mark_recently_shipped(channel_order_id)
                                            logger.info(
                                                f"Đơn ShopeeMart {channel_order_id} (pkg={pkg_no}) đã ở trạng thái '{live_status}' "
                                                f"trên sàn (idempotent READY): {ship_ex}"
                                            )
                                            return True
                                    else:
                                        if live_status in SHOPEE_ALREADY_SHIPPED_ORDER_STATUSES:
                                            _mark_recently_shipped(channel_order_id)
                                            logger.info(
                                                f"Đơn ShopeeMart {channel_order_id} đã ở trạng thái '{live_status}' "
                                                f"trên sàn (idempotent READY): {ship_ex}"
                                            )
                                            return True
                                        pkg_statuses = [
                                            str(p.get("logistics_status") or "").strip().upper()
                                            for p in pkg_list
                                        ]
                                        if pkg_statuses and all(
                                            st in SHOPEE_ARRANGED_PACKAGE_LOGISTICS_STATUSES for st in pkg_statuses
                                        ):
                                            _mark_recently_shipped(channel_order_id)
                                            logger.info(
                                                f"Đơn ShopeeMart {channel_order_id} đã có kiện ở trạng thái '{','.join(pkg_statuses)}' "
                                                f"trên sàn (idempotent READY): {ship_ex}"
                                            )
                                            return True
                                    if live_status in ("UNPAID", "CANCELLED", "IN_CANCEL"):
                                        logger.warning(
                                            f"Đơn ShopeeMart {channel_order_id} đang ở trạng thái '{live_status}' "
                                            f"nên chưa thể gọi ship_order (không ghi lỗi nghiêm trọng): {ship_ex}"
                                        )
                                        return False
                                except Exception as det_ex:
                                    logger.debug(
                                        f"ShopeeMart get_order_detail check failed for {channel_order_id}: {det_ex}"
                                    )
                            raise
                    _mark_recently_shipped(channel_order_id)
                    logger.info(f"Đã gọi Shopee ship_order cho đơn {channel_order_id} shop {partner_store_id}")
                    return True

            elif new_status == UnifiedOrderStatus.CANCELLED:
                cancel_reason = normalize_shopee_cancel_reason(reason)
                extracted_items: List[Dict[str, Any]] = list(item_list or [])

                if cancel_reason == "OUT_OF_STOCK" and not extracted_items:
                    ord_obj = order
                    if ord_obj is None and db is not None:
                        try:
                            ord_res = await db.execute(
                                select(UnifiedOrder).where(UnifiedOrder.channel_order_id == channel_order_id)
                            )
                            ord_obj = ord_res.scalar_one_or_none()
                            if inspect.iscoroutine(ord_obj):
                                ord_obj = await ord_obj
                        except Exception:
                            ord_obj = None

                    raw_payload = (
                        ord_obj.raw_payload
                        if (ord_obj is not None and isinstance(getattr(ord_obj, "raw_payload", None), dict))
                        else {}
                    )
                    source_items = (
                        raw_payload.get("cancel_item_list")
                        or raw_payload.get("item_list")
                        or (raw_payload.get("data", {}).get("item_list") if isinstance(raw_payload.get("data"), dict) else None)
                        or []
                    )
                    for it in source_items:
                        if isinstance(it, dict) and it.get("item_id") is not None:
                            extracted_items.append({
                                "item_id": it.get("item_id"),
                                "model_id": it.get("model_id", 0) or 0,
                            })

                # Cancel order: call /api/v2/order/cancel_order
                if extracted_items:
                    await shopeemart_client.cancel_order(
                        order_sn=channel_order_id,
                        shop_id=partner_store_id,
                        cancel_reason=cancel_reason,
                        item_list=extracted_items,
                    )
                else:
                    await shopeemart_client.cancel_order(
                        order_sn=channel_order_id,
                        shop_id=partner_store_id,
                        cancel_reason=cancel_reason,
                    )
                logger.info(f"Đã gọi Shopee cancel_order cho đơn {channel_order_id} shop {partner_store_id} ({cancel_reason})")
                return True

            return True
        except Exception as ex:
            logger.error(f"Lỗi khi cập nhật trạng thái đơn {channel_order_id} lên ShopeeMart: {str(ex)}")
            await self._record_operational_error(
                db=db,
                error_code="SHOPEEMART_SYNC_ORDER_STATUS_ERROR",
                message=f"Lỗi gửi cập nhật trạng thái đơn {channel_order_id} sang '{new_status}' lên ShopeeMart: {str(ex)}",
                severity=ErrorSeverity.ERROR,
                endpoint=(
                    "/api/v2/order/cancel_order"
                    if new_status == UnifiedOrderStatus.CANCELLED
                    else "/api/v2/logistics/ship_order"
                ),
                request_payload={"order_id": channel_order_id, "partner_store_id": partner_store_id, "new_status": str(new_status), "error": str(ex)},
            )
            return False

    # ==========================================================================
    # 5. Fallback Order Reconciliation Polling (get_order_list + get_order_detail)
    # ==========================================================================

    async def poll_recent_orders(
        self,
        db: AsyncSession,
        shop_id: Optional[str] = None,
        hours_back: int = 24
    ) -> Dict[str, Any]:
        """
        Query Shopee v2.order.get_order_list for recent orders and ingest any missed orders
        or status updates (fallback reconciliation when webhooks are delayed/missed).
        """
        import time as _time
        now_ts = int(_time.time())
        time_from = now_ts - (max(1, min(hours_back, 336)) * 3600)

        await shopeemart_client.hydrate_from_db(db)

        raw_shops: List[str] = []
        if shop_id:
            raw_shops.append(str(shop_id))
        else:
            stmt = (
                select(StoreChannelMapping)
                .join(Channel)
                .where(Channel.code == "SHOPEEMART", StoreChannelMapping.is_active == True)
            )
            res = await db.execute(stmt)
            for m in res.scalars().all():
                if m.partner_store_id and m.partner_store_id not in raw_shops:
                    raw_shops.append(str(m.partner_store_id))
            if not raw_shops and shopeemart_client.default_shop_id:
                raw_shops.append(str(shopeemart_client.default_shop_id))

        target_shops: List[str] = []
        for rs in raw_shops:
            resolved = shopeemart_client._pick_best_shop_id(rs)
            if resolved and resolved not in target_shops:
                target_shops.append(resolved)

        total_checked = 0
        newly_created = 0
        status_synced = 0
        errors: List[Dict[str, str]] = []
        terminal_db_statuses = {UnifiedOrderStatus.DELIVERED, UnifiedOrderStatus.CANCELLED}
        terminal_shopee_statuses = {"COMPLETED", "CANCELLED", "IN_CANCEL", "TO_RETURN"}

        for s_id in target_shops:
            try:
                order_entries: List[Dict[str, Any]] = []
                seen_order_sns = set()
                cursor: Optional[str] = None
                for _page_idx in range(5):
                    list_kwargs: Dict[str, Any] = {
                        "time_from": time_from,
                        "time_to": now_ts,
                        "page_size": 50,
                        "shop_id": s_id,
                    }
                    if cursor:
                        list_kwargs["cursor"] = cursor
                    try:
                        list_resp = await shopeemart_client.get_order_list(
                            time_range_field="update_time",
                            **list_kwargs,
                        )
                    except Exception as first_ex:
                        if "HTTP Exception" in str(first_ex):
                            raise
                        list_resp = await shopeemart_client.get_order_list(
                            time_range_field="create_time",
                            **list_kwargs,
                        )
                    resp_body = list_resp.get("response") or {}
                    page_entries = resp_body.get("order_list") or []
                    for entry in page_entries:
                        if not isinstance(entry, dict):
                            continue
                        o_sn_key = str(entry.get("order_sn") or "").strip()
                        if not o_sn_key or o_sn_key in seen_order_sns:
                            continue
                        seen_order_sns.add(o_sn_key)
                        order_entries.append(entry)
                    has_more = bool(resp_body.get("more"))
                    next_cursor = str(resp_body.get("next_cursor") or "").strip()
                    if not has_more or not next_cursor or next_cursor == cursor:
                        break
                    cursor = next_cursor

                existing_orders_meta: Dict[str, Tuple[UnifiedOrderStatus, bool]] = {}
                if (
                    order_entries
                    and isinstance(db, AsyncSession)
                    and isinstance(getattr(db, "bind", None), AsyncEngine)
                ):
                    sn_list = [str(e.get("order_sn") or "").strip() for e in order_entries if e.get("order_sn")]
                    if sn_list:
                        status_rows = (
                            await db.execute(
                                select(
                                    UnifiedOrder.channel_order_id,
                                    UnifiedOrder.status,
                                    UnifiedOrder.customer_name,
                                )
                                .join(Channel, Channel.id == UnifiedOrder.channel_id)
                                .where(
                                    Channel.code == self.channel_code,
                                    UnifiedOrder.channel_order_id.in_(sn_list),
                                )
                            )
                        ).all()
                        existing_orders_meta = {
                            str(oid): (st, bool(cname))
                            for oid, st, cname in status_rows
                        }

                poll_status_map = {
                    "UNPAID": UnifiedOrderStatus.PENDING,
                    "READY_TO_SHIP": UnifiedOrderStatus.ACCEPTED,
                    "RETRY_SHIP": UnifiedOrderStatus.ACCEPTED,
                    "PROCESSED": UnifiedOrderStatus.PREPARING,
                    "SHIPPED": UnifiedOrderStatus.PICKED_UP,
                    "TO_CONFIRM_RECEIVE": UnifiedOrderStatus.PICKED_UP,
                    "TO_RETURN": UnifiedOrderStatus.DELIVERED,
                    "COMPLETED": UnifiedOrderStatus.DELIVERED,
                    "CANCELLED": UnifiedOrderStatus.CANCELLED,
                    "IN_CANCEL": UnifiedOrderStatus.CANCELLED,
                }

                for entry in order_entries:
                    o_sn = str(entry.get("order_sn") or "").strip()
                    if not o_sn:
                        continue
                    total_checked += 1
                    raw_entry_status = str(entry.get("order_status") or "").strip().upper()
                    existing_meta = existing_orders_meta.get(o_sn)
                    if existing_meta is not None:
                        db_status, has_customer_meta = existing_meta
                        if (
                            db_status in terminal_db_statuses
                            and raw_entry_status in terminal_shopee_statuses
                        ):
                            continue
                        mapped_entry_status = poll_status_map.get(raw_entry_status)
                        if (
                            has_customer_meta
                            and mapped_entry_status is not None
                            and (
                                db_status == mapped_entry_status
                                or not OrderService.is_valid_transition(db_status, mapped_entry_status)
                            )
                        ):
                            continue
                    synth_payload = json.dumps({
                        "shop_id": s_id,
                        "data": {
                            "order_sn": o_sn,
                            "status": entry.get("order_status"),
                            "shop_id": s_id
                        }
                    }).encode("utf-8")
                    wh_res = await self.handle_order_webhook({}, synth_payload, db)
                    if wh_res.get("code") == 0:
                        if isinstance(db, AsyncSession):
                            try:
                                await db.commit()
                            except Exception:
                                await db.rollback()
                        if wh_res.get("created"):
                            newly_created += 1
                        else:
                            status_synced += 1
                    elif isinstance(db, AsyncSession):
                        try:
                            await db.rollback()
                        except Exception:
                            pass
            except Exception as ex:
                logger.warning(f"Polling ShopeeMart orders for shop {s_id} encountered error: {ex}")
                errors.append({"shop_id": str(s_id), "error": str(ex)})
                await self._record_operational_error(
                    db=db,
                    error_code="SHOPEEMART_ORDER_POLL_ERROR",
                    message=f"Lỗi polling đơn hàng ShopeeMart cho shop {s_id}: {str(ex)}",
                    severity=ErrorSeverity.WARNING,
                    endpoint="/api/v1/shopeemart/orders/poll",
                    request_payload={"shop_id": str(s_id), "hours_back": hours_back},
                )

        return {
            "shops_polled": target_shops,
            "total_checked": total_checked,
            "newly_created": newly_created,
            "status_synced": status_synced,
            "errors": errors,
            "has_errors": len(errors) > 0,
        }

    # ==========================================================================
    # Helper: Record Operational Errors into Live System Status
    # ==========================================================================

    async def _record_operational_error(
        self,
        db: AsyncSession,
        error_code: str,
        message: str,
        severity: ErrorSeverity,
        endpoint: str,
        request_payload: Optional[Dict[str, Any]] = None,
    ):
        """Record operational error in an isolated session so caller sessions are never rolled back."""
        try:
            if isinstance(db, AsyncSession):
                from app.core.database import AsyncSessionLocal
                async with AsyncSessionLocal() as err_session:
                    await error_service.log_error(
                        db=err_session,
                        error_code=error_code,
                        message=message,
                        severity=severity,
                        module="SHOPEEMART",
                        stack_trace=traceback.format_exc(),
                        endpoint=endpoint,
                        http_method="POST",
                        request_payload=request_payload,
                    )
                    await err_session.commit()
                    return
            await error_service.log_error(
                db=db,
                error_code=error_code,
                message=message,
                severity=severity,
                module="SHOPEEMART",
                stack_trace=traceback.format_exc(),
                endpoint=endpoint,
                http_method="POST",
                request_payload=request_payload,
            )
        except Exception as log_ex:
            logger.error(f"Failed to record operational error for ShopeeMart: {log_ex}")
