"""
Shopee Mall (Standard Seller Shop, `SHOPEE`) Catalog, Stock & Price Sync Service.

Completely isolated from ShopeeMart (`SHOPEEMART`) and Haravan (`HARAVAN`):
- Supports user-configurable Single-Warehouse and Multi-Warehouse (`warehouse_store_map`) stock push.
- Supports both `UMP_POSTGRES` (Arito SSOT via `store_inventories`) and `ARITO_DIRECT` (direct Arito SQL `dbo.cttk`, Fail-Closed).
- Enforces `Product.is_active`, `ChannelProductMapping.is_enabled` (`SHOPEE`), virtual stock reservation, and `conversion_rate`.
- Enforces strict price guardrails (`>= 1,000 VND`, max drop % check, skip active promotion items).
- Defaults to Dry-Run unless explicitly enabled (`auto_stock_sync_enabled` / `auto_price_sync_enabled` or `dry_run=False`).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import math
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import pg_advisory_lock
from app.core.exceptions import ValidationError
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity
from app.models.product import ChannelProductMapping, Product
from app.models.shopee_mapping import ShopeeItemMapping, ShopeeSyncSetting
from app.models.store import Store
from app.models.sync_log import SyncLog
from app.modules.shopee.client import ShopeeAPIError, ShopeeMallClient, shopee_mall_client
from app.services.arito_sql_client import AritoSQLClient, AritoSQLError, arito_sql_client
from app.services.error_service import error_service
from app.services.inventory_service import InventoryService
from app.services.poppies_channel_push import (
    MIN_SAFE_CHANNEL_PRICE_VND,
    compute_channel_sellable_stock,
    normalize_conversion_rate,
)
from app.services.poppies_kit_service import (
    compute_kit_component_stock,
    get_kit_metadata,
    is_kit_expired,
    is_marketplace_blocked_kit,
)

logger = logging.getLogger("naman_portal.modules.shopee.catalog_sync")

DEFAULT_SOURCE_STORE_CODES: List[str] = ["10001", "10004", "10005", "10006", "10008"]
VALID_WAREHOUSE_MODES: Tuple[str, ...] = ("SINGLE", "MULTI_WAREHOUSE")
VALID_STOCK_SOURCES: Tuple[str, ...] = ("UMP_POSTGRES", "ARITO_DIRECT")
SHOPEE_SYNC_ADVISORY_LOCK_KEY = 20261216


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _serialize_dt(dt: Optional[datetime]) -> Optional[str]:
    utc_dt = _as_utc(dt)
    return utc_dt.isoformat() if utc_dt is not None else None


def _clean_store_codes(values: Optional[Iterable[Any]]) -> List[str]:
    if values is None:
        return []
    seen: Set[str] = set()
    cleaned: List[str] = []
    for raw in values:
        code = str(raw or "").strip()
        if code and code not in seen:
            seen.add(code)
            cleaned.append(code)
    return cleaned


def _extract_price_and_promo(price_info_list: Any) -> Tuple[Optional[float], bool]:
    """Extract `(original_price, has_ongoing_promotion)` from Shopee v2 `price_info`."""
    if not isinstance(price_info_list, list) or not price_info_list:
        return None, False
    p0 = price_info_list[0]
    if not isinstance(p0, dict):
        return None, False

    orig_price: Optional[float] = None
    cur_price: Optional[float] = None
    for key, target in (("original_price", "orig"), ("current_price", "cur")):
        raw = p0.get(key)
        if raw is not None and not isinstance(raw, bool):
            try:
                val = float(raw)
                if math.isfinite(val) and val > 0:
                    if target == "orig":
                        orig_price = val
                    else:
                        cur_price = val
            except (TypeError, ValueError):
                pass

    promo_id = p0.get("promotion_id")
    has_promo = bool(promo_id and str(promo_id).strip() not in ("0", ""))
    if not has_promo and orig_price is not None and cur_price is not None and cur_price < orig_price - 0.5:
        has_promo = True
    return orig_price if orig_price is not None else cur_price, has_promo


def _extract_stock_info(stock_info_v2: Any) -> Tuple[Optional[int], Dict[str, int]]:
    """Extract `(total_normal_stock, {location_id: stock})` from Shopee v2 `stock_info_v2`."""
    if not isinstance(stock_info_v2, dict):
        return None, {}
    loc_map: Dict[str, int] = {}
    seller_stock = stock_info_v2.get("seller_stock") or []
    total_from_seller = 0
    has_seller_rows = False
    if isinstance(seller_stock, list):
        for row in seller_stock:
            if not isinstance(row, dict):
                continue
            raw_s = row.get("stock")
            if raw_s is None:
                continue
            try:
                qty = max(0, int(raw_s))
            except (TypeError, ValueError):
                continue
            has_seller_rows = True
            total_from_seller += qty
            loc_id = str(row.get("location_id") or "").strip()
            if loc_id:
                loc_map[loc_id] = qty

    summary = stock_info_v2.get("summary_info") or {}
    if isinstance(summary, dict) and summary.get("total_available_stock") is not None:
        try:
            return max(0, int(summary["total_available_stock"])), loc_map
        except (TypeError, ValueError):
            pass

    if has_seller_rows:
        return total_from_seller, loc_map
    return None, loc_map


def serialize_shopee_setting(setting: ShopeeSyncSetting) -> Dict[str, Any]:
    codes = _clean_store_codes(setting.source_store_codes if isinstance(setting.source_store_codes, list) else [])
    if not codes:
        codes = list(DEFAULT_SOURCE_STORE_CODES)
    wmap = setting.warehouse_store_map if isinstance(setting.warehouse_store_map, dict) else {}
    return {
        "id": str(setting.id),
        "shop_id": setting.shop_id,
        "shop_name": setting.shop_name,
        "warehouse_mode": str(setting.warehouse_mode or "SINGLE"),
        "default_location_id": setting.default_location_id,
        "source_store_codes": codes,
        "warehouse_store_map": {str(k): str(v) for k, v in wmap.items() if str(k).strip() and str(v).strip()},
        "stock_source": str(setting.stock_source or "UMP_POSTGRES"),
        "default_order_store_code": str(setting.default_order_store_code or "10008"),
        "auto_stock_sync_enabled": bool(setting.auto_stock_sync_enabled),
        "auto_price_sync_enabled": bool(setting.auto_price_sync_enabled),
        "order_sync_enabled": bool(setting.order_sync_enabled),
        "promo_sync_enabled": bool(setting.promo_sync_enabled),
        "dedupe_haravan_shopee_orders": bool(setting.dedupe_haravan_shopee_orders),
        "max_price_drop_percent": float(setting.max_price_drop_percent or 50.0),
        "stock_sync_interval_seconds": int(setting.stock_sync_interval_seconds or 900),
        "last_catalog_sync_at": _serialize_dt(setting.last_catalog_sync_at),
        "last_stock_sync_at": _serialize_dt(setting.last_stock_sync_at),
        "last_price_sync_at": _serialize_dt(setting.last_price_sync_at),
        "last_order_poll_at": _serialize_dt(setting.last_order_poll_at),
        "last_error": setting.last_error,
        "updated_by": setting.updated_by,
        "updated_at": _serialize_dt(getattr(setting, "updated_at", None)),
    }


def serialize_shopee_mapping(m: ShopeeItemMapping) -> Dict[str, Any]:
    return {
        "id": str(m.id),
        "shop_id": str(m.shop_id),
        "item_id": int(m.item_id),
        "model_id": int(m.model_id),
        "item_sku": m.item_sku,
        "model_sku": m.model_sku,
        "matched_sku": m.matched_sku,
        "product_id": str(m.product_id) if m.product_id else None,
        "item_name": m.item_name,
        "model_name": m.model_name,
        "item_status": str(m.item_status or "NORMAL"),
        "current_shopee_price": m.current_shopee_price,
        "current_shopee_stock": m.current_shopee_stock,
        "location_stocks_json": m.location_stocks_json,
        "has_ongoing_promotion": bool(m.has_ongoing_promotion),
        "sync_eligible": bool(m.sync_eligible),
        "ineligible_reason": m.ineligible_reason,
        "last_pushed_price": m.last_pushed_price,
        "last_pushed_stock": m.last_pushed_stock,
        "last_pushed_at": _serialize_dt(m.last_pushed_at),
        "last_sync_status": m.last_sync_status,
        "last_sync_error": m.last_sync_error,
        "shopee_updated_at": _serialize_dt(m.shopee_updated_at),
    }


class ShopeeCatalogPriceStockService:
    """Service orchestrating Shopee Mall (`SHOPEE`) settings, catalog matching, stock push, and price push."""

    def __init__(
        self,
        client: Optional[ShopeeMallClient] = None,
        arito_client: Optional[AritoSQLClient] = None,
    ) -> None:
        self.client: ShopeeMallClient = client or shopee_mall_client
        self.arito_client: AritoSQLClient = arito_client or arito_sql_client

    # ------------------------------------------------------------------
    # Settings & Mapping Queries
    # ------------------------------------------------------------------
    async def get_or_create_settings(self, db: AsyncSession) -> ShopeeSyncSetting:
        row = (
            await db.execute(select(ShopeeSyncSetting).where(ShopeeSyncSetting.id == "default"))
        ).scalar_one_or_none()
        if row is not None:
            return row

        row = ShopeeSyncSetting(
            id="default",
            shop_id=self.client.get_active_shop_id() or None,
            warehouse_mode="SINGLE",
            source_store_codes=list(DEFAULT_SOURCE_STORE_CODES),
            warehouse_store_map={},
            stock_source="UMP_POSTGRES",
            default_order_store_code="10008",
            auto_stock_sync_enabled=False,
            auto_price_sync_enabled=False,
            order_sync_enabled=False,
            promo_sync_enabled=False,
            dedupe_haravan_shopee_orders=True,
            max_price_drop_percent=50.0,
            stock_sync_interval_seconds=900,
        )
        db.add(row)
        try:
            await db.commit()
            await db.refresh(row)
            return row
        except IntegrityError:
            await db.rollback()
            existing = (
                await db.execute(select(ShopeeSyncSetting).where(ShopeeSyncSetting.id == "default"))
            ).scalar_one()
            return existing

    async def update_settings(
        self,
        db: AsyncSession,
        updates: Dict[str, Any],
        *,
        updated_by: Optional[str] = None,
    ) -> ShopeeSyncSetting:
        setting = await self.get_or_create_settings(db)

        if "warehouse_mode" in updates and updates["warehouse_mode"] is not None:
            mode = str(updates["warehouse_mode"]).strip().upper()
            if mode not in VALID_WAREHOUSE_MODES:
                raise ValidationError(f"warehouse_mode không hợp lệ: {mode}")
            setting.warehouse_mode = mode

        if "stock_source" in updates and updates["stock_source"] is not None:
            src = str(updates["stock_source"]).strip().upper()
            if src not in VALID_STOCK_SOURCES:
                raise ValidationError(f"stock_source không hợp lệ: {src}")
            setting.stock_source = src

        if "shop_id" in updates and updates["shop_id"] is not None:
            clean_sid = self.client._sanitize_shop_id(updates["shop_id"])
            setting.shop_id = clean_sid or None
            if clean_sid:
                self.client.default_shop_id = clean_sid

        if "default_location_id" in updates:
            val = str(updates["default_location_id"] or "").strip()
            setting.default_location_id = val or None

        if "source_store_codes" in updates and updates["source_store_codes"] is not None:
            codes = _clean_store_codes(updates["source_store_codes"])
            if not codes:
                raise ValidationError("Cần chọn ít nhất 1 chi nhánh nguồn cho tồn kho Shopee Mall.")
            setting.source_store_codes = codes

        if "warehouse_store_map" in updates and updates["warehouse_store_map"] is not None:
            raw_map = updates["warehouse_store_map"]
            if not isinstance(raw_map, dict):
                raise ValidationError("warehouse_store_map phải là object {store_code: location_id}.")
            cleaned_map = {
                str(k).strip(): str(v).strip()
                for k, v in raw_map.items()
                if str(k or "").strip() and str(v or "").strip()
            }
            setting.warehouse_store_map = cleaned_map

        if "default_order_store_code" in updates and updates["default_order_store_code"] is not None:
            sc = str(updates["default_order_store_code"]).strip()
            if sc:
                setting.default_order_store_code = sc

        for bool_field in (
            "auto_stock_sync_enabled",
            "auto_price_sync_enabled",
            "order_sync_enabled",
            "promo_sync_enabled",
            "dedupe_haravan_shopee_orders",
        ):
            if bool_field in updates and updates[bool_field] is not None:
                setattr(setting, bool_field, bool(updates[bool_field]))

        if "max_price_drop_percent" in updates and updates["max_price_drop_percent"] is not None:
            pct = float(updates["max_price_drop_percent"])
            if pct < 5.0 or pct > 90.0:
                raise ValidationError("max_price_drop_percent phải nằm trong khoảng 5% - 90%.")
            setting.max_price_drop_percent = pct

        if "stock_sync_interval_seconds" in updates and updates["stock_sync_interval_seconds"] is not None:
            sec = int(updates["stock_sync_interval_seconds"])
            setting.stock_sync_interval_seconds = max(300, min(86400, sec))

        if updated_by:
            setting.updated_by = str(updated_by)[:100]

        await db.commit()
        await db.refresh(setting)
        return setting

    async def get_mapping_stats(self, db: AsyncSession, shop_id: Optional[str] = None) -> Dict[str, int]:
        stmt = select(ShopeeItemMapping)
        if shop_id:
            stmt = stmt.where(ShopeeItemMapping.shop_id == str(shop_id))
        rows = (await db.execute(stmt)).scalars().all()
        total = len(rows)
        matched = sum(1 for r in rows if r.product_id is not None)
        eligible = sum(1 for r in rows if r.sync_eligible and r.product_id is not None)
        promo_locked = sum(1 for r in rows if r.has_ongoing_promotion)
        failed = sum(1 for r in rows if str(r.last_sync_status or "").upper() == "FAILED")
        return {
            "total_variants": total,
            "matched_variants": matched,
            "unmatched_variants": total - matched,
            "eligible_variants": eligible,
            "promo_locked_variants": promo_locked,
            "failed_variants": failed,
        }

    async def list_mappings(
        self,
        db: AsyncSession,
        *,
        page: int = 1,
        page_size: int = 50,
        search: Optional[str] = None,
        matched_only: Optional[bool] = None,
        eligible_only: Optional[bool] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        stmt = select(ShopeeItemMapping)
        if search and search.strip():
            term = f"%{search.strip()}%"
            stmt = stmt.where(
                or_(
                    ShopeeItemMapping.matched_sku.ilike(term),
                    ShopeeItemMapping.item_sku.ilike(term),
                    ShopeeItemMapping.model_sku.ilike(term),
                    ShopeeItemMapping.item_name.ilike(term),
                )
            )
        if matched_only is True:
            stmt = stmt.where(ShopeeItemMapping.product_id.is_not(None))
        elif matched_only is False:
            stmt = stmt.where(ShopeeItemMapping.product_id.is_(None))
        if eligible_only is True:
            stmt = stmt.where(ShopeeItemMapping.sync_eligible.is_(True))
        elif eligible_only is False:
            stmt = stmt.where(ShopeeItemMapping.sync_eligible.is_(False))
        if status and status.strip():
            stmt = stmt.where(ShopeeItemMapping.item_status == status.strip().upper())

        total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0)
        safe_page = max(1, int(page))
        safe_size = max(1, min(200, int(page_size)))
        rows = (
            await db.execute(
                stmt.order_by(ShopeeItemMapping.item_id.asc(), ShopeeItemMapping.model_id.asc())
                .offset((safe_page - 1) * safe_size)
                .limit(safe_size)
            )
        ).scalars().all()
        return {
            "items": [serialize_shopee_mapping(r) for r in rows],
            "total": total,
            "page": safe_page,
            "page_size": safe_size,
        }

    # ------------------------------------------------------------------
    # Catalog Discovery & SKU Matching
    # ------------------------------------------------------------------
    async def _resolve_shopee_channel(self, db: AsyncSession) -> Optional[Channel]:
        return (
            await db.execute(select(Channel).where(Channel.code == "SHOPEE").limit(1))
        ).scalar_one_or_none()

    async def sync_catalog_mappings(
        self,
        db: AsyncSession,
        *,
        shop_id: Optional[str] = None,
        max_pages_per_status: int = 40,
    ) -> Dict[str, Any]:
        """Pull all NORMAL & UNLIST items/models from Shopee Mall and map SKUs to UMP Products."""
        started = time.monotonic()
        setting = await self.get_or_create_settings(db)
        await self.client.hydrate_from_db(db)
        sid = self.client.get_active_shop_id(shop_id or setting.shop_id)
        if not sid:
            raise ValidationError("Chưa cấu hình hoặc chưa kết nối OAuth shop_id cho Shopee Mall.")

        # 1. Discover item_ids across NORMAL and UNLIST (pure HTTP — do NOT hold open DB transaction!)
        await db.rollback()
        all_item_ids: List[int] = []
        seen_ids: Set[int] = set()
        item_status_map: Dict[int, str] = {}

        for status_name in ("NORMAL", "UNLIST"):
            offset = 0
            for _ in range(max_pages_per_status):
                resp = await self.client.get_item_list(
                    shop_id=sid,
                    offset=offset,
                    page_size=100,
                    item_status=status_name,
                )
                body = resp.get("response") or {}
                items = body.get("item") or []
                for it in items:
                    if isinstance(it, dict) and it.get("item_id"):
                        iid = int(it["item_id"])
                        if iid not in seen_ids:
                            seen_ids.add(iid)
                            all_item_ids.append(iid)
                        item_status_map[iid] = str(it.get("item_status") or status_name).upper()
                if not body.get("has_next_page"):
                    break
                next_off = body.get("next_offset")
                offset = int(next_off) if next_off is not None else offset + len(items)
                if not items:
                    break

        # 2. Fetch item base info in batches of 50 & expand models concurrently (pure HTTP, outside DB txn)
        fetched_items: List[Dict[str, Any]] = []
        model_sem = asyncio.Semaphore(8)

        async def _fetch_item_variants(item: Dict[str, Any]) -> Dict[str, Any]:
            item_id = int(item["item_id"])
            item_name = str(item.get("item_name") or "").strip()[:500] or None
            item_sku = str(item.get("item_sku") or "").strip()[:100] or None
            item_status = str(item.get("item_status") or item_status_map.get(item_id, "NORMAL")).upper()
            has_model = bool(item.get("has_model"))

            variant_entries: List[Dict[str, Any]] = []
            if has_model:
                async with model_sem:
                    try:
                        m_resp = await self.client.get_model_list(item_id, shop_id=sid)
                        models = (m_resp.get("response") or {}).get("model") or []
                        for m in models:
                            if not isinstance(m, dict) or not m.get("model_id"):
                                continue
                            price_val, has_promo = _extract_price_and_promo(m.get("price_info"))
                            stock_val, loc_map = _extract_stock_info(m.get("stock_info_v2"))
                            variant_entries.append({
                                "model_id": int(m["model_id"]),
                                "model_sku": str(m.get("model_sku") or "").strip()[:100] or None,
                                "model_name": str(m.get("model_name") or "").strip()[:255] or None,
                                "price": price_val,
                                "stock": stock_val,
                                "loc_map": loc_map,
                                "has_promo": has_promo,
                            })
                    except Exception as ex:
                        logger.warning("Shopee Mall get_model_list failed for item %s: %s", item_id, ex)

            if not variant_entries:
                price_val, has_promo = _extract_price_and_promo(item.get("price_info"))
                stock_val, loc_map = _extract_stock_info(item.get("stock_info_v2"))
                variant_entries.append({
                    "model_id": 0,
                    "model_sku": None,
                    "model_name": None,
                    "price": price_val,
                    "stock": stock_val,
                    "loc_map": loc_map,
                    "has_promo": has_promo,
                })

            return {
                "item_id": item_id,
                "item_name": item_name,
                "item_sku": item_sku,
                "item_status": item_status,
                "variants": variant_entries,
            }

        for idx in range(0, len(all_item_ids), 50):
            batch_ids = all_item_ids[idx : idx + 50]
            base_resp = await self.client.get_item_base_info(batch_ids, shop_id=sid)
            item_list = [
                it for it in ((base_resp.get("response") or {}).get("item_list") or [])
                if isinstance(it, dict) and it.get("item_id")
            ]
            if item_list:
                batch_fetched = await asyncio.gather(*(_fetch_item_variants(it) for it in item_list))
                fetched_items.extend(batch_fetched)

        # 3. Short DB transaction: load Products/Mappings, upsert in memory, commit in < 1s
        setting = await self.get_or_create_settings(db)
        products = (await db.execute(select(Product))).scalars().all()
        prod_by_exact: Dict[str, Product] = {}
        prod_by_upper: Dict[str, Product] = {}
        for p in products:
            if p.sku:
                clean = str(p.sku).strip()
                prod_by_exact[clean] = p
                prod_by_upper[clean.upper()] = p

        existing_rows = (
            await db.execute(select(ShopeeItemMapping).where(ShopeeItemMapping.shop_id == sid))
        ).scalars().all()
        existing_by_key: Dict[Tuple[int, int], ShopeeItemMapping] = {
            (int(r.item_id), int(r.model_id)): r for r in existing_rows
        }

        shopee_channel = await self._resolve_shopee_channel(db)
        cpm_by_product_id: Dict[str, ChannelProductMapping] = {}
        if shopee_channel is not None:
            cpm_rows = (
                await db.execute(
                    select(ChannelProductMapping).where(ChannelProductMapping.channel_id == shopee_channel.id)
                )
            ).scalars().all()
            cpm_by_product_id = {str(r.product_id): r for r in cpm_rows}

        matched_count = 0
        unmatched_count = 0
        upserted_count = 0
        promo_locked_count = 0
        now_utc = datetime.now(timezone.utc)

        for f_item in fetched_items:
            item_id = int(f_item["item_id"])
            item_name = f_item["item_name"]
            item_sku = f_item["item_sku"]
            item_status = f_item["item_status"]

            for ve in f_item["variants"]:
                model_id = int(ve["model_id"])
                candidate_sku = ve["model_sku"] or item_sku
                prod_obj: Optional[Product] = None
                if candidate_sku:
                    prod_obj = prod_by_exact.get(candidate_sku) or prod_by_upper.get(candidate_sku.upper())

                sync_eligible = True
                ineligible_reason: Optional[str] = None
                if prod_obj is None:
                    sync_eligible = False
                    ineligible_reason = "UNMATCHED_SKU"
                    unmatched_count += 1
                else:
                    matched_count += 1
                    if item_status != "NORMAL":
                        sync_eligible = False
                        ineligible_reason = f"ITEM_STATUS_{item_status}"
                    elif not bool(prod_obj.is_active):
                        sync_eligible = False
                        ineligible_reason = "PRODUCT_INACTIVE"
                    elif is_marketplace_blocked_kit(prod_obj, "SHOPEE"):
                        sync_eligible = False
                        ineligible_reason = "SO_CLEARANCE_KIT_BLOCKED"

                if ve["has_promo"]:
                    promo_locked_count += 1

                row = existing_by_key.get((item_id, model_id))
                if row is None:
                    row = ShopeeItemMapping(
                        shop_id=sid,
                        item_id=item_id,
                        model_id=model_id,
                    )
                    db.add(row)
                    existing_by_key[(item_id, model_id)] = row

                row.item_sku = item_sku
                row.model_sku = ve["model_sku"]
                row.matched_sku = prod_obj.sku if prod_obj is not None else candidate_sku
                row.product_id = prod_obj.id if prod_obj is not None else None
                row.item_name = item_name
                row.model_name = ve["model_name"]
                row.item_status = item_status
                row.current_shopee_price = ve["price"]
                row.current_shopee_stock = ve["stock"]
                row.location_stocks_json = ve["loc_map"] or None
                row.has_ongoing_promotion = bool(ve["has_promo"])
                row.sync_eligible = sync_eligible
                row.ineligible_reason = ineligible_reason
                row.shopee_updated_at = now_utc
                upserted_count += 1

                # Link ChannelProductMapping.channel_item_id when empty
                if prod_obj is not None and str(prod_obj.id) in cpm_by_product_id:
                    cpm = cpm_by_product_id[str(prod_obj.id)]
                    if not cpm.channel_item_id:
                        cpm.channel_item_id = str(item_id)

        setting.shop_id = sid
        setting.last_catalog_sync_at = now_utc
        setting.last_error = None

        duration_ms = int((time.monotonic() - started) * 1000)
        sync_log = SyncLog(
            channel_code="SHOPEE",
            sync_type="SHOPEE_CATALOG_SYNC",
            status="SUCCESS",
            total_items=upserted_count,
            success_items=matched_count,
            failed_items=unmatched_count,
            response_payload={
                "shop_id": sid,
                "total_shopee_items": len(all_item_ids),
                "total_variants": upserted_count,
                "matched_variants": matched_count,
                "unmatched_variants": unmatched_count,
                "promo_locked_variants": promo_locked_count,
            },
            duration_ms=duration_ms,
        )
        db.add(sync_log)
        await db.commit()

        return {
            "shop_id": sid,
            "total_shopee_items": len(all_item_ids),
            "total_variants": upserted_count,
            "matched_variants": matched_count,
            "unmatched_variants": unmatched_count,
            "promo_locked_variants": promo_locked_count,
            "duration_ms": duration_ms,
        }

    # ------------------------------------------------------------------
    # Stock Computation & Push (Single & Multi-Warehouse)
    # ------------------------------------------------------------------
    async def _load_branch_available_stock(
        self,
        db: AsyncSession,
        *,
        store_codes: List[str],
        skus: List[str],
        stock_source: str,
    ) -> Dict[Tuple[str, str], float]:
        """Compute per-(sku, store_code) available base-unit stock (on-hand - reserved - safety)."""
        if not store_codes or not skus:
            return {}

        stores = (
            await db.execute(select(Store).where(Store.code.in_(store_codes)))
        ).scalars().all()
        store_id_to_code = {str(s.id): str(s.code) for s in stores}
        if not store_id_to_code:
            return {}

        inv_rows = (
            await db.execute(
                select(StoreInventory).where(
                    StoreInventory.store_id.in_(list(store_id_to_code.keys())),
                    StoreInventory.sku.in_(skus),
                )
            )
        ).scalars().all()

        inv_by_sku_code: Dict[Tuple[str, str], StoreInventory] = {}
        for inv in inv_rows:
            code = store_id_to_code.get(str(inv.store_id))
            if code:
                inv_by_sku_code[(str(inv.sku).strip(), code)] = inv

        arito_on_hand: Optional[Dict[Tuple[str, str], float]] = None
        if stock_source == "ARITO_DIRECT":
            # Strict Fail-Closed: raises AritoSQLError on failure
            arito_on_hand = await self.arito_client.fetch_stock_by_branches(
                branch_codes=store_codes,
                skus=skus if len(skus) <= 500 else None,
            )

        avail_map: Dict[Tuple[str, str], float] = {}
        for sku in skus:
            for code in store_codes:
                inv = inv_by_sku_code.get((sku, code))
                if arito_on_hand is not None:
                    total_stock = float(arito_on_hand.get((sku, code), 0.0))
                else:
                    total_stock = float(inv.total_stock or 0.0) if inv is not None else 0.0
                reserved = float(inv.reserved_stock or 0.0) if inv is not None else 0.0
                safety = float(inv.safety_stock or 0.0) if inv is not None else 0.0
                avail_map[(sku, code)] = float(
                    InventoryService.compute_available_stock(total_stock, reserved, safety)
                )
        return avail_map

    async def sync_stock(
        self,
        db: AsyncSession,
        *,
        dry_run: Optional[bool] = None,
        skus: Optional[Sequence[str]] = None,
        force_all: bool = False,
        triggered_by: str = "MANUAL",
    ) -> Dict[str, Any]:
        """Compute and push sellable stock to Shopee Mall (Single or Multi-Warehouse)."""
        started = time.monotonic()
        setting = await self.get_or_create_settings(db)
        effective_dry_run = (not bool(setting.auto_stock_sync_enabled)) if dry_run is None else bool(dry_run)

        async with pg_advisory_lock(SHOPEE_SYNC_ADVISORY_LOCK_KEY, db) as acquired:
            if not acquired:
                return {"success": True, "skipped": True, "reason": "advisory_lock_busy"}

            await self.client.hydrate_from_db(db)
            sid = self.client.get_active_shop_id(setting.shop_id)
            if not sid and not effective_dry_run:
                raise ValidationError("Chưa kết nối shop_id OAuth cho Shopee Mall.")

            stmt = select(ShopeeItemMapping).where(
                ShopeeItemMapping.product_id.is_not(None),
                ShopeeItemMapping.item_status == "NORMAL",
            )
            if sid:
                stmt = stmt.where(ShopeeItemMapping.shop_id == sid)
            clean_skus = [str(s).strip() for s in (skus or []) if str(s or "").strip()]
            if clean_skus:
                stmt = stmt.where(ShopeeItemMapping.matched_sku.in_(clean_skus))

            mappings = (await db.execute(stmt)).scalars().all()
            if not mappings:
                return {
                    "success": True,
                    "dry_run": effective_dry_run,
                    "evaluated": 0,
                    "changed": 0,
                    "pushed": 0,
                    "failed": 0,
                    "preview": [],
                }

            prod_ids = list({str(m.product_id) for m in mappings if m.product_id})
            products = (
                await db.execute(select(Product).where(Product.id.in_(prod_ids)))
            ).scalars().all()
            prod_by_id = {str(p.id): p for p in products}

            shopee_channel = await self._resolve_shopee_channel(db)
            cpm_by_pid: Dict[str, ChannelProductMapping] = {}
            if shopee_channel is not None:
                cpms = (
                    await db.execute(
                        select(ChannelProductMapping).where(
                            ChannelProductMapping.channel_id == shopee_channel.id,
                            ChannelProductMapping.product_id.in_(prod_ids),
                        )
                    )
                ).scalars().all()
                cpm_by_pid = {str(c.product_id): c for c in cpms}

            warehouse_mode = str(setting.warehouse_mode or "SINGLE").upper()
            wmap = setting.warehouse_store_map if isinstance(setting.warehouse_store_map, dict) else {}
            if warehouse_mode == "MULTI_WAREHOUSE" and wmap:
                target_stores = _clean_store_codes(wmap.keys())
            else:
                warehouse_mode = "SINGLE"
                target_stores = _clean_store_codes(setting.source_store_codes) or list(DEFAULT_SOURCE_STORE_CODES)

            all_target_skus = sorted({str(p.sku).strip() for p in products if p.sku})
            kit_comps_by_sku: Dict[str, List[Dict[str, Any]]] = {}
            extra_comp_skus: Set[str] = set()
            for p in products:
                km = get_kit_metadata(p)
                comps = km.get("components") if isinstance(km, dict) else None
                if isinstance(comps, list) and comps and p.sku:
                    kit_comps_by_sku[str(p.sku).strip()] = comps
                    for comp in comps:
                        c_sku = str(comp.get("sku") or "").strip() if isinstance(comp, dict) else ""
                        if c_sku:
                            extra_comp_skus.add(c_sku)
            query_stock_skus = sorted(set(all_target_skus) | extra_comp_skus)
            stock_source = str(setting.stock_source or "UMP_POSTGRES").upper()
            try:
                avail_by_sku_store = await self._load_branch_available_stock(
                    db,
                    store_codes=target_stores,
                    skus=query_stock_skus,
                    stock_source=stock_source,
                )
            except AritoSQLError as ex:
                setting.last_error = str(ex)
                await error_service.log_error(
                    db=db,
                    error_code="SHOPEE_ARITO_SQL_ERROR",
                    message=f"Dừng đồng bộ tồn Shopee Mall (Fail-Closed): {ex}",
                    severity=ErrorSeverity.CRITICAL,
                    module="SHOPEE",
                )
                await db.commit()
                raise

            # Compute component-based Kit stock per store for `282`/`283`/`284` Kits
            for p in products:
                if not p.sku:
                    continue
                k_sku = str(p.sku).strip()
                comps = kit_comps_by_sku.get(k_sku)
                if not comps:
                    continue
                km = get_kit_metadata(p) or {}
                k_exp = is_kit_expired(km)
                k_branch = str(km.get("branch_code") or "").strip()
                for sc in target_stores:
                    if k_branch and sc != k_branch:
                        avail_by_sku_store[(k_sku, sc)] = 0.0
                    else:
                        comp_avail = {
                            str(c.get("sku") or "").strip(): avail_by_sku_store.get((str(c.get("sku") or "").strip(), sc), 0.0)
                            for c in comps
                            if isinstance(c, dict) and c.get("sku")
                        }
                        avail_by_sku_store[(k_sku, sc)] = compute_kit_component_stock(
                            comps, comp_avail, is_active=bool(p.is_active), is_expired=k_exp
                        )

            # Group stock payloads by item_id
            by_item: Dict[int, List[Tuple[ShopeeItemMapping, List[Dict[str, Any]], int]]] = {}
            preview_rows: List[Dict[str, Any]] = []
            unchanged_count = 0

            from app.services.sync_monitor_service import get_promo_price_lock

            for m in mappings:
                prod = prod_by_id.get(str(m.product_id))
                if prod is None or not prod.sku:
                    continue
                sku = str(prod.sku).strip()
                cpm = cpm_by_pid.get(str(prod.id))
                is_promo_locked = get_promo_price_lock(prod, "SHOPEE", sid) is not None
                is_enabled = (
                    bool(prod.is_active)
                    and (True if cpm is None else bool(cpm.is_enabled))
                    and (not is_promo_locked)
                    and (not is_marketplace_blocked_kit(prod, "SHOPEE"))
                )
                conv_rate = normalize_conversion_rate(getattr(prod, "conversion_rate", 1.0))

                seller_stock_entries: List[Dict[str, Any]] = []
                total_target_qty = 0

                if warehouse_mode == "MULTI_WAREHOUSE":
                    for sc, loc_id in wmap.items():
                        sc_clean = str(sc).strip()
                        loc_clean = str(loc_id).strip()
                        if not sc_clean or not loc_clean:
                            continue
                        raw_avail = avail_by_sku_store.get((sku, sc_clean), 0.0) if is_enabled else 0.0
                        qty = compute_channel_sellable_stock(raw_avail, conv_rate) if is_enabled else 0
                        seller_stock_entries.append({"location_id": loc_clean, "stock": int(qty)})
                        total_target_qty += int(qty)
                else:
                    sum_avail = (
                        sum(avail_by_sku_store.get((sku, sc), 0.0) for sc in target_stores)
                        if is_enabled
                        else 0.0
                    )
                    qty = compute_channel_sellable_stock(sum_avail, conv_rate) if is_enabled else 0
                    entry: Dict[str, Any] = {"stock": int(qty)}
                    if setting.default_location_id:
                        entry["location_id"] = str(setting.default_location_id).strip()
                    seller_stock_entries.append(entry)
                    total_target_qty = int(qty)

                current_qty = m.current_shopee_stock
                if (
                    not force_all
                    and current_qty is not None
                    and int(current_qty) == int(total_target_qty)
                    and warehouse_mode == "SINGLE"
                ):
                    unchanged_count += 1
                    continue

                by_item.setdefault(int(m.item_id), []).append((m, seller_stock_entries, total_target_qty))
                if len(preview_rows) < 200:
                    preview_rows.append({
                        "item_id": int(m.item_id),
                        "model_id": int(m.model_id),
                        "sku": sku,
                        "current_shopee_stock": current_qty,
                        "target_stock": total_target_qty,
                        "seller_stock": seller_stock_entries,
                        "enabled_on_shopee": is_enabled,
                    })

            changed_count = sum(len(v) for v in by_item.values())
            pushed_count = 0
            failed_count = 0
            errors: List[Dict[str, Any]] = []
            now_utc = datetime.now(timezone.utc)

            if not effective_dry_run and by_item:
                for batch_idx, (item_id, entries) in enumerate(by_item.items(), start=1):
                    stock_list_payload = [
                        {"model_id": int(m.model_id), "seller_stock": seller_stock}
                        for m, seller_stock, _ in entries
                    ]
                    try:
                        resp = await self.client.update_stock(item_id, stock_list_payload, shop_id=sid)
                        body = resp.get("response") or {}
                        fail_by_model: Dict[int, str] = {}
                        for f in body.get("failure_list") or []:
                            if isinstance(f, dict):
                                fail_by_model[int(f.get("model_id") or 0)] = str(
                                    f.get("failed_reason") or f.get("fail_reason") or "Shopee update_stock failed"
                                )

                        for m, seller_stock, total_qty in entries:
                            err_msg = fail_by_model.get(int(m.model_id))
                            if err_msg:
                                failed_count += 1
                                m.last_sync_status = "FAILED"
                                m.last_sync_error = err_msg[:500]
                                errors.append({"item_id": item_id, "model_id": int(m.model_id), "sku": m.matched_sku, "error": err_msg})
                            else:
                                pushed_count += 1
                                m.current_shopee_stock = int(total_qty)
                                m.last_pushed_stock = int(total_qty)
                                m.last_pushed_at = now_utc
                                m.last_sync_status = "SUCCESS"
                                m.last_sync_error = None
                                if warehouse_mode == "MULTI_WAREHOUSE":
                                    m.location_stocks_json = {
                                        str(s["location_id"]): int(s["stock"])
                                        for s in seller_stock
                                        if s.get("location_id")
                                    }
                    except Exception as ex:
                        err_text = str(ex)[:500]
                        for m, _, _ in entries:
                            failed_count += 1
                            m.last_sync_status = "FAILED"
                            m.last_sync_error = err_text
                        errors.append({"item_id": item_id, "error": err_text})
                    if batch_idx % 50 == 0:
                        await db.commit()

                setting.last_stock_sync_at = now_utc
                setting.last_error = errors[0]["error"] if errors else None

            duration_ms = int((time.monotonic() - started) * 1000)
            sync_log = SyncLog(
                channel_code="SHOPEE",
                sync_type="SHOPEE_STOCK_DRY_RUN" if effective_dry_run else "SHOPEE_STOCK_SYNC",
                status="SUCCESS" if failed_count == 0 else ("PARTIAL" if pushed_count > 0 else "FAILED"),
                total_items=changed_count,
                success_items=changed_count if effective_dry_run else pushed_count,
                failed_items=failed_count,
                request_payload={
                    "triggered_by": triggered_by,
                    "dry_run": effective_dry_run,
                    "warehouse_mode": warehouse_mode,
                    "stock_source": stock_source,
                    "source_store_codes": target_stores,
                },
                response_payload={
                    "evaluated": len(mappings),
                    "unchanged": unchanged_count,
                    "changed": changed_count,
                    "pushed": pushed_count,
                    "failed": failed_count,
                    "errors": errors[:50],
                },
                error_message=errors[0]["error"] if errors else None,
                duration_ms=duration_ms,
            )
            db.add(sync_log)
            if not effective_dry_run and (changed_count > 0 or failed_count > 0):
                try:
                    from app.services.sync_monitor_service import sync_monitor_service

                    await sync_monitor_service.record_sync_event(
                        db,
                        channel_code="SHOPEE",
                        sync_type="STOCK",
                        status="SUCCESS" if failed_count == 0 else ("PARTIAL" if pushed_count > 0 else "FAILED"),
                        sku_count=changed_count,
                        success_count=pushed_count,
                        failed_count=failed_count,
                        trigger_source=triggered_by,
                        summary_message=(
                            f"Shopee Mall sync tồn: {pushed_count} OK, {failed_count} lỗi"
                            + (f" ({errors[0]['error'][:180]})" if errors else "")
                        ),
                        root_cause_detail=errors[0]["error"] if errors else None,
                        items_sample=errors[:25] if errors else None,
                        duration_ms=duration_ms,
                    )
                except Exception as mon_ex:
                    logger.warning(f"sync_monitor hook failed for SHOPEE STOCK: {mon_ex}")
            await db.commit()

            return {
                "success": failed_count == 0,
                "dry_run": effective_dry_run,
                "warehouse_mode": warehouse_mode,
                "stock_source": stock_source,
                "evaluated": len(mappings),
                "unchanged": unchanged_count,
                "changed": changed_count,
                "pushed": pushed_count,
                "failed": failed_count,
                "errors": errors[:50],
                "preview": preview_rows,
                "duration_ms": duration_ms,
            }

    # ------------------------------------------------------------------
    # Price Computation & Push (with Guardrails)
    # ------------------------------------------------------------------
    async def sync_price(
        self,
        db: AsyncSession,
        *,
        dry_run: Optional[bool] = None,
        skus: Optional[Sequence[str]] = None,
        force_all: bool = False,
        bypass_drop_guard: bool = False,
        triggered_by: str = "MANUAL",
    ) -> Dict[str, Any]:
        """Push Poppies SHOPEE channel prices to Shopee Mall with strict anomaly guardrails."""
        started = time.monotonic()
        setting = await self.get_or_create_settings(db)
        effective_dry_run = (not bool(setting.auto_price_sync_enabled)) if dry_run is None else bool(dry_run)
        max_drop_pct = float(setting.max_price_drop_percent or 50.0)

        async with pg_advisory_lock(SHOPEE_SYNC_ADVISORY_LOCK_KEY, db) as acquired:
            if not acquired:
                return {"success": True, "skipped": True, "reason": "advisory_lock_busy"}

            await self.client.hydrate_from_db(db)
            sid = self.client.get_active_shop_id(setting.shop_id)
            if not sid and not effective_dry_run:
                raise ValidationError("Chưa kết nối shop_id OAuth cho Shopee Mall.")

            stmt = select(ShopeeItemMapping).where(
                ShopeeItemMapping.product_id.is_not(None),
                ShopeeItemMapping.item_status == "NORMAL",
            )
            if sid:
                stmt = stmt.where(ShopeeItemMapping.shop_id == sid)
            clean_skus = [str(s).strip() for s in (skus or []) if str(s or "").strip()]
            if clean_skus:
                stmt = stmt.where(ShopeeItemMapping.matched_sku.in_(clean_skus))

            mappings = (await db.execute(stmt)).scalars().all()
            if not mappings:
                return {
                    "success": True,
                    "dry_run": effective_dry_run,
                    "evaluated": 0,
                    "changed": 0,
                    "pushed": 0,
                    "blocked_anomalies": 0,
                    "skipped_promo_locked": 0,
                    "failed": 0,
                    "preview": [],
                }

            prod_ids = list({str(m.product_id) for m in mappings if m.product_id})
            products = (
                await db.execute(select(Product).where(Product.id.in_(prod_ids)))
            ).scalars().all()
            prod_by_id = {str(p.id): p for p in products}

            shopee_channel = await self._resolve_shopee_channel(db)
            cpm_by_pid: Dict[str, ChannelProductMapping] = {}
            if shopee_channel is not None:
                cpms = (
                    await db.execute(
                        select(ChannelProductMapping).where(
                            ChannelProductMapping.channel_id == shopee_channel.id,
                            ChannelProductMapping.product_id.in_(prod_ids),
                        )
                    )
                ).scalars().all()
                cpm_by_pid = {str(c.product_id): c for c in cpms}

            from app.services.sync_monitor_service import (
                clear_promo_price_lock,
                is_promo_price_lock_error,
                set_promo_price_lock,
            )

            by_item: Dict[int, List[Tuple[ShopeeItemMapping, float]]] = {}
            preview_rows: List[Dict[str, Any]] = []
            blocked_anomalies: List[Dict[str, Any]] = []
            promo_locked_drifted: List[Tuple[ShopeeItemMapping, Product, float]] = []
            promo_locked_warnings: List[Dict[str, Any]] = []
            skipped_promo_locked = 0
            unchanged_count = 0

            for m in mappings:
                prod = prod_by_id.get(str(m.product_id))
                if prod is None or not prod.sku:
                    continue
                if is_marketplace_blocked_kit(prod, "SHOPEE"):
                    continue

                cpm = cpm_by_pid.get(str(prod.id))
                raw_price = (
                    cpm.custom_price
                    if (cpm is not None and cpm.custom_price is not None and float(cpm.custom_price) > 0)
                    else prod.base_price
                )
                conv_rate = normalize_conversion_rate(getattr(prod, "conversion_rate", 1.0))
                target_price = float(round(float(raw_price or 0.0) * conv_rate))

                if bool(m.has_ongoing_promotion):
                    skipped_promo_locked += 1
                    cur_p = m.current_shopee_price
                    if target_price >= float(MIN_SAFE_CHANNEL_PRICE_VND) and cur_p is not None:
                        live_rounded = round(float(cur_p))
                        if live_rounded < target_price:
                            # Live Shopee price is strictly LOWER than Poppies -> risk of selling at a loss -> force OOS
                            promo_locked_drifted.append((m, prod, target_price))
                        elif live_rounded > target_price:
                            # Live Shopee price is higher than Poppies -> skip OOS, alert on System Status only
                            promo_locked_warnings.append({
                                "sku": prod.sku,
                                "item_id": int(m.item_id),
                                "model_id": int(m.model_id),
                                "current_price": float(cur_p),
                                "target_price": target_price,
                                "reason": "PROMO_LOCKED_LIVE_HIGHER_SKIPPED",
                            })
                    continue

                # Guardrail 1: Minimum safe floor (1,000 VND)
                if target_price < float(MIN_SAFE_CHANNEL_PRICE_VND):
                    blocked_anomalies.append({
                        "sku": prod.sku,
                        "item_id": int(m.item_id),
                        "model_id": int(m.model_id),
                        "current_price": m.current_shopee_price,
                        "target_price": target_price,
                        "reason": f"BELOW_MIN_PRICE_{int(MIN_SAFE_CHANNEL_PRICE_VND)}",
                    })
                    continue

                # Guardrail 2: Max sudden drop % vs current live Shopee price
                cur_price = m.current_shopee_price
                if (
                    not bypass_drop_guard
                    and cur_price is not None
                    and float(cur_price) > 0
                    and target_price < float(cur_price)
                ):
                    drop_pct = ((float(cur_price) - target_price) / float(cur_price)) * 100.0
                    if drop_pct > max_drop_pct:
                        blocked_anomalies.append({
                            "sku": prod.sku,
                            "item_id": int(m.item_id),
                            "model_id": int(m.model_id),
                            "current_price": float(cur_price),
                            "target_price": target_price,
                            "drop_percent": round(drop_pct, 2),
                            "reason": f"PRICE_DROP_EXCEEDS_{int(max_drop_pct)}PCT",
                        })
                        continue

                if not force_all and cur_price is not None and abs(target_price - round(float(cur_price))) < 1:
                    unchanged_count += 1
                    clear_promo_price_lock(prod, "SHOPEE", sid)
                    continue

                by_item.setdefault(int(m.item_id), []).append((m, target_price))
                if len(preview_rows) < 200:
                    preview_rows.append({
                        "item_id": int(m.item_id),
                        "model_id": int(m.model_id),
                        "sku": prod.sku,
                        "current_shopee_price": cur_price,
                        "target_price": target_price,
                    })

            if blocked_anomalies:
                await error_service.log_error(
                    db=db,
                    error_code="PRICE_ANOMALY_BLOCKED",
                    message=(
                        f"Đã chặn {len(blocked_anomalies)} SKU đồng bộ giá Shopee Mall do dưới sàn "
                        f"hoặc giảm đột ngột > {max_drop_pct:.0f}%."
                    ),
                    severity=ErrorSeverity.WARNING,
                    module="SHOPEE",
                    request_payload={"blocked_samples": blocked_anomalies[:25]},
                )

            changed_count = sum(len(v) for v in by_item.values())
            pushed_count = 0
            failed_count = 0
            errors: List[Dict[str, Any]] = []
            now_utc = datetime.now(timezone.utc)

            forced_oos_count = 0

            async def _force_shopee_mall_oos(m_obj: ShopeeItemMapping, p_obj: Optional[Product], target_p: float, reason_text: str) -> bool:
                nonlocal forced_oos_count
                set_promo_price_lock(p_obj, "SHOPEE", sid, target_price=target_p, reason=reason_text)
                try:
                    oos_entry: Dict[str, Any] = {"stock": 0}
                    if setting.default_location_id:
                        oos_entry["location_id"] = str(setting.default_location_id).strip()
                    await self.client.update_stock(
                        int(m_obj.item_id),
                        [{"model_id": int(m_obj.model_id), "seller_stock": [oos_entry]}],
                        shop_id=sid,
                    )
                    m_obj.current_shopee_stock = 0
                    m_obj.last_pushed_stock = 0
                    forced_oos_count += 1
                    return True
                except Exception as oos_ex:
                    logger.warning(f"Shopee Mall OOS hold update_stock failed for item {m_obj.item_id}: {oos_ex}")
                    return False

            if not effective_dry_run and promo_locked_drifted:
                for m_lock, p_lock, t_price in promo_locked_drifted:
                    reason_txt = (
                        f"Cannot update price because ongoing promotion is active on Shopee Mall "
                        f"(live={m_lock.current_shopee_price}, target={t_price})"
                    )
                    await _force_shopee_mall_oos(m_lock, p_lock, t_price, reason_txt)
                    m_lock.last_sync_error = reason_txt[:500]

            if not effective_dry_run and by_item:
                for batch_idx, (item_id, entries) in enumerate(by_item.items(), start=1):
                    price_list_payload = [
                        {"model_id": int(m.model_id), "original_price": float(price_val)}
                        for m, price_val in entries
                    ]
                    try:
                        resp = await self.client.update_price(item_id, price_list_payload, shop_id=sid)
                        body = resp.get("response") or {}
                        fail_by_model: Dict[int, str] = {}
                        for f in body.get("failure_list") or []:
                            if isinstance(f, dict):
                                fail_by_model[int(f.get("model_id") or 0)] = str(
                                    f.get("failed_reason") or f.get("fail_reason") or "Shopee update_price failed"
                                )

                        for m, price_val in entries:
                            p_obj = prod_by_id.get(str(m.product_id))
                            err_msg = fail_by_model.get(int(m.model_id))
                            if err_msg:
                                did_oos = False
                                is_underpriced = (
                                    m.current_shopee_price is not None
                                    and float(m.current_shopee_price) < float(price_val)
                                )
                                if is_promo_price_lock_error(err_msg) and is_underpriced:
                                    did_oos = await _force_shopee_mall_oos(m, p_obj, price_val, err_msg)
                                failed_count += 1
                                m.last_sync_status = "FAILED"
                                m.last_sync_error = err_msg[:500]
                                errors.append({
                                    "item_id": item_id,
                                    "model_id": int(m.model_id),
                                    "sku": m.matched_sku,
                                    "expected_price": price_val,
                                    "forced_oos": did_oos,
                                    "error": err_msg,
                                })
                            else:
                                pushed_count += 1
                                m.current_shopee_price = float(price_val)
                                m.last_pushed_price = float(price_val)
                                m.last_pushed_at = now_utc
                                m.last_sync_status = "SUCCESS"
                                m.last_sync_error = None
                                clear_promo_price_lock(p_obj, "SHOPEE", sid)
                    except Exception as ex:
                        err_text = str(ex)[:500]
                        is_plock = is_promo_price_lock_error(err_text)
                        for m, price_val in entries:
                            p_obj = prod_by_id.get(str(m.product_id))
                            did_oos = False
                            is_underpriced = (
                                m.current_shopee_price is not None
                                and float(m.current_shopee_price) < float(price_val)
                            )
                            if is_plock and is_underpriced:
                                did_oos = await _force_shopee_mall_oos(m, p_obj, price_val, err_text)
                            failed_count += 1
                            m.last_sync_status = "FAILED"
                            m.last_sync_error = err_text
                            errors.append({
                                "item_id": item_id,
                                "model_id": int(m.model_id),
                                "sku": m.matched_sku,
                                "forced_oos": did_oos,
                                "error": err_text,
                            })
                    if batch_idx % 50 == 0:
                        await db.commit()

                setting.last_price_sync_at = now_utc
                setting.last_error = errors[0]["error"] if errors else None

            duration_ms = int((time.monotonic() - started) * 1000)
            sync_log = SyncLog(
                channel_code="SHOPEE",
                sync_type="SHOPEE_PRICE_DRY_RUN" if effective_dry_run else "SHOPEE_PRICE_SYNC",
                status="SUCCESS" if failed_count == 0 else ("PARTIAL" if pushed_count > 0 else "FAILED"),
                total_items=changed_count,
                success_items=changed_count if effective_dry_run else pushed_count,
                failed_items=failed_count,
                request_payload={
                    "triggered_by": triggered_by,
                    "dry_run": effective_dry_run,
                    "max_price_drop_percent": max_drop_pct,
                    "bypass_drop_guard": bypass_drop_guard,
                },
                response_payload={
                    "evaluated": len(mappings),
                    "unchanged": unchanged_count,
                    "changed": changed_count,
                    "pushed": pushed_count,
                    "blocked_anomalies": len(blocked_anomalies),
                    "skipped_promo_locked": skipped_promo_locked,
                    "failed": failed_count,
                    "errors": errors[:50],
                },
                error_message=errors[0]["error"] if errors else None,
                duration_ms=duration_ms,
            )
            db.add(sync_log)
            if not effective_dry_run and (
                changed_count > 0
                or failed_count > 0
                or blocked_anomalies
                or forced_oos_count > 0
                or promo_locked_warnings
            ):
                try:
                    from app.services.sync_monitor_service import sync_monitor_service

                    ev_status = (
                        "FAILED"
                        if (failed_count > 0 and pushed_count == 0)
                        else (
                            "PARTIAL"
                            if (failed_count > 0 or blocked_anomalies or forced_oos_count > 0 or promo_locked_warnings)
                            else "SUCCESS"
                        )
                    )
                    err_msg = (
                        errors[0]["error"]
                        if errors
                        else (
                            f"PRICE_ANOMALY_BLOCKED: {len(blocked_anomalies)} SKU bị chặn"
                            if blocked_anomalies
                            else (
                                f"PROMO_PRICE_LOCK: {forced_oos_count} SKU thấp hơn Poppies đã ép hết hàng, "
                                f"{len(promo_locked_warnings)} SKU cao hơn Poppies được bỏ qua."
                                if (forced_oos_count > 0 or promo_locked_warnings)
                                else None
                            )
                        )
                    )
                    await sync_monitor_service.record_sync_event(
                        db,
                        channel_code="SHOPEE",
                        sync_type="PRICE",
                        status=ev_status,
                        sku_count=changed_count + len(blocked_anomalies) + forced_oos_count + len(promo_locked_warnings),
                        success_count=pushed_count,
                        failed_count=failed_count + len(blocked_anomalies),
                        trigger_source=triggered_by,
                        summary_message=(
                            f"Shopee Mall sync giá: {pushed_count} OK, {failed_count} lỗi API, "
                            f"{len(blocked_anomalies)} chặn bất thường"
                            + (
                                f" · Đã tự chuyển hết hàng (tồn=0) {forced_oos_count} SKU do sàn khóa giá CTKM thấp hơn Poppies."
                                if forced_oos_count > 0
                                else ""
                            )
                            + (
                                f" · Bỏ qua {len(promo_locked_warnings)} SKU đang CTKM có giá sàn cao hơn Poppies."
                                if promo_locked_warnings
                                else ""
                            )
                        ),
                        root_cause_detail=err_msg,
                        error_source="UMP_PRICE_GUARD" if (blocked_anomalies and not errors) else None,
                        items_sample=(errors + blocked_anomalies + promo_locked_warnings)[:25]
                        if (errors or blocked_anomalies or promo_locked_warnings)
                        else None,
                        duration_ms=duration_ms,
                    )
                except Exception as mon_ex:
                    logger.warning(f"sync_monitor hook failed for SHOPEE PRICE: {mon_ex}")
            await db.commit()

            return {
                "success": failed_count == 0,
                "dry_run": effective_dry_run,
                "evaluated": len(mappings),
                "unchanged": unchanged_count,
                "changed": changed_count,
                "pushed": pushed_count,
                "blocked_anomalies": len(blocked_anomalies),
                "blocked_samples": blocked_anomalies[:50],
                "skipped_promo_locked": skipped_promo_locked,
                "promo_locked_warnings": len(promo_locked_warnings),
                "promo_locked_warning_samples": promo_locked_warnings[:50],
                "forced_oos_count": forced_oos_count,
                "failed": failed_count,
                "errors": errors[:50],
                "preview": preview_rows,
                "duration_ms": duration_ms,
            }


shopee_catalog_service = ShopeeCatalogPriceStockService()
