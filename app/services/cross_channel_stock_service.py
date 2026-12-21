"""
Cross-Channel Product Stock Inspector & Single-SKU Resync Service.

Provides:
- Fast live inspection of a single SKU's stock across:
  1. Arito ERP SQL Server (`dbo.cttk` live SSOT)
  2. UMP PostgreSQL (`StoreInventory`)
  3. Haravan Website (`GET /inventory_locations.json`)
  4. ShopeeFood (`GET /s2s/dish/get` across 4 stores)
  5. ShopeeMart (`GET /api/v2/product/get_item_base_info` / `get_model_list` across 4 outlet shops)
  6. GrabMart (Push-only partner API — shows UMP governance & expected sellable stock)
  7. Shopee Mall (`SHOPEE` — mapping & OAuth/Dry-Run status)
- Safe single-SKU resync:
  1. Optionally refreshes UMP `StoreInventory` live from Arito SQL Server (`dbo.cttk`, fail-closed).
  2. Pushes exact sellable stock (and optional price) to selected channels (`HARAVAN`, `SHOPEEFOOD`,
     `SHOPEEMART`, `GRABMART`, `SHOPEE`).
  3. Optionally re-inspects live stock right after resync to verify convergence.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.models.channel import Channel
from app.models.haravan_inventory import HaravanVariantMapping
from app.models.inventory import StoreInventory
from app.models.product import ChannelProductMapping, Product
from app.models.shopee_mapping import ShopeeItemMapping
from app.models.store import Store, StoreChannelMapping
from app.modules.grabmart.adapter import GrabMartChannelAdapter
from app.modules.haravan.inventory_sync_service import (
    DEFAULT_SOURCE_STORE_CODES,
    haravan_inventory_sync_service,
)
from app.modules.shopee.adapter import ShopeeMallChannelAdapter
from app.modules.shopee.client import shopee_mall_client
from app.modules.shopeefood.adapter import (
    SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE,
    ShopeeFoodChannelAdapter,
)
from app.modules.shopeefood.service import shopeefood_client
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.modules.shopeemart.service import shopeemart_client
from app.services.arito_sql_client import AritoSQLError, arito_sql_client
from app.services.poppies_channel_push import (
    MIN_SAFE_CHANNEL_PRICE_VND,
    compute_channel_sale_price,
    compute_channel_sellable_stock,
    is_anomalous_channel_price,
)
from app.services.poppies_channels import get_channel_family_codes

logger = logging.getLogger("naman_portal.cross_channel_stock")

SUPPORTED_RESYNC_CHANNELS: Tuple[str, ...] = (
    "HARAVAN",
    "SHOPEEFOOD",
    "SHOPEEMART",
    "GRABMART",
    "SHOPEE",
)

CHANNEL_ALIAS_MAP: Dict[str, str] = {
    "HARAVAN": "HARAVAN",
    "WEB": "HARAVAN",
    "WEBSITE": "HARAVAN",
    "SHOPEEFOOD": "SHOPEEFOOD",
    "SHOPEE_FOOD": "SHOPEEFOOD",
    "FOODY": "SHOPEEFOOD",
    "SHOPEEMART": "SHOPEEMART",
    "SHOPEE_MART": "SHOPEEMART",
    "GRAB": "GRABMART",
    "GRABMART": "GRABMART",
    "GRAB_MART": "GRABMART",
    "SHOPEE": "SHOPEE",
    "SHOPEE_MALL": "SHOPEE",
}

LIVE_CHECK_TIMEOUT_SECONDS = 12.0


def normalize_channel_list(channels: Optional[Sequence[str]]) -> List[str]:
    """Normalize user-provided channel codes to canonical supported resync channels."""
    if not channels:
        return list(SUPPORTED_RESYNC_CHANNELS)
    resolved: List[str] = []
    for raw in channels:
        key = str(raw or "").strip().upper()
        canon = CHANNEL_ALIAS_MAP.get(key)
        if canon and canon not in resolved:
            resolved.append(canon)
    if not resolved:
        raise ValidationError(
            f"Danh sách kênh không hợp lệ. Các kênh hỗ trợ: {', '.join(SUPPORTED_RESYNC_CHANNELS)}."
        )
    return resolved


def _extract_shopee_item_stock(item_info: Dict[str, Any], model_info: Optional[Dict[str, Any]] = None) -> Tuple[Optional[int], str]:
    """Extract live sellable integer stock from Shopee v2 item_base_info / model_list response."""
    source = model_info if isinstance(model_info, dict) else item_info
    if not isinstance(source, dict):
        return None, "UNKNOWN"

    stock_v2 = source.get("stock_info_v2")
    if isinstance(stock_v2, dict):
        summary = stock_v2.get("summary_info")
        if isinstance(summary, dict) and summary.get("total_available_stock") is not None:
            try:
                return int(summary["total_available_stock"]), "stock_info_v2.summary"
            except (TypeError, ValueError):
                pass
        seller_stock = stock_v2.get("seller_stock")
        if isinstance(seller_stock, list) and seller_stock:
            total = 0
            found = False
            for entry in seller_stock:
                if isinstance(entry, dict) and entry.get("stock") is not None:
                    try:
                        total += int(entry["stock"])
                        found = True
                    except (TypeError, ValueError):
                        pass
            if found:
                return total, "stock_info_v2.seller_stock"

    legacy_stock = source.get("stock_info")
    if isinstance(legacy_stock, list) and legacy_stock:
        total = 0
        found = False
        for entry in legacy_stock:
            if isinstance(entry, dict):
                val = entry.get("current_stock")
                if val is None:
                    val = entry.get("normal_stock")
                if val is not None:
                    try:
                        total += int(val)
                        found = True
                    except (TypeError, ValueError):
                        pass
        if found:
            return total, "stock_info"

    return None, "UNAVAILABLE"


def _extract_shopee_item_price(item_info: Dict[str, Any], model_info: Optional[Dict[str, Any]] = None) -> Optional[float]:
    source = model_info if isinstance(model_info, dict) else item_info
    if not isinstance(source, dict):
        return None
    price_info = source.get("price_info")
    if isinstance(price_info, list) and price_info and isinstance(price_info[0], dict):
        raw = price_info[0].get("current_price") or price_info[0].get("original_price")
        if raw is not None:
            try:
                return float(raw)
            except (TypeError, ValueError):
                return None
    return None


class CrossChannelStockService:
    """Inspect live product inventory across all channels and trigger targeted single-SKU resyncs."""

    @staticmethod
    async def search_products(
        db: AsyncSession,
        query: str,
        limit: int = 15,
    ) -> List[Dict[str, Any]]:
        """Autocomplete search for products by SKU, barcode, or Vietnamese product name."""
        q = str(query or "").strip()
        if not q:
            return []
        safe_limit = max(1, min(50, int(limit or 15)))
        like_pat = f"%{q}%"
        stmt = (
            select(
                Product.id,
                Product.sku,
                Product.barcode,
                Product.name,
                Product.unit,
                Product.base_price,
                Product.conversion_rate,
                Product.is_active,
            )
            .where(
                or_(
                    Product.sku.ilike(like_pat),
                    Product.barcode.ilike(like_pat),
                    Product.name.ilike(like_pat),
                )
            )
            .order_by(
                # Prioritize exact SKU match, then active products
                (Product.sku == q).desc(),
                Product.is_active.desc(),
                Product.sku.asc(),
            )
            .limit(safe_limit)
        )
        rows = (await db.execute(stmt)).all()
        return [
            {
                "id": str(r[0]),
                "sku": str(r[1]),
                "barcode": r[2],
                "name": str(r[3] or ""),
                "unit": str(r[4] or ""),
                "base_price": float(r[5] or 0.0),
                "conversion_rate": float(r[6] or 1.0),
                "is_active": bool(r[7]),
            }
            for r in rows
        ]

    @staticmethod
    async def _resolve_product(db: AsyncSession, sku_or_barcode: str) -> Product:
        """Resolve Product by exact SKU or barcode (trimmed)."""
        key = str(sku_or_barcode or "").strip()
        if not key:
            raise ValidationError("Vui lòng nhập mã SKU hoặc mã vạch sản phẩm.")

        prod = (
            await db.execute(select(Product).where(Product.sku == key))
        ).scalar_one_or_none()
        if prod is None:
            prod = (
                await db.execute(select(Product).where(Product.barcode == key))
            ).scalar_one_or_none()
        if prod is None:
            raise NotFoundError("Product", key)
        return prod

    @staticmethod
    async def _load_context(
        db: AsyncSession,
        product: Product,
        allowed_store_codes: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """Load stores, StoreInventory, Channels, StoreChannelMappings, CPMs, Haravan & Shopee mappings."""
        stores = (
            await db.execute(
                select(Store)
                .where(Store.is_active == True)
                .order_by(Store.code.asc())
            )
        ).scalars().all()
        if allowed_store_codes is not None:
            stores = [s for s in stores if str(s.code) in allowed_store_codes]

        store_ids = [s.id for s in stores]
        store_by_id = {str(s.id): s for s in stores}
        store_by_code = {str(s.code): s for s in stores}

        inv_rows: List[StoreInventory] = []
        if store_ids:
            inv_rows = (
                await db.execute(
                    select(StoreInventory).where(
                        StoreInventory.product_id == product.id,
                        StoreInventory.store_id.in_(store_ids),
                    )
                )
            ).scalars().all()
        inv_by_store_id = {str(inv.store_id): inv for inv in inv_rows}

        channels = (await db.execute(select(Channel))).scalars().all()
        ch_by_id = {str(c.id): c for c in channels}

        def _find_channel(canon: str) -> Optional[Channel]:
            family = set(get_channel_family_codes(canon))
            family.add(canon)
            for c in channels:
                if str(c.code or "").upper() == canon:
                    return c
            for c in channels:
                if str(c.code or "").upper() in family:
                    return c
            return None

        ch_by_canon: Dict[str, Optional[Channel]] = {
            "SHOPEEFOOD": _find_channel("SHOPEEFOOD"),
            "SHOPEEMART": _find_channel("SHOPEEMART"),
            "GRABMART": _find_channel("GRAB"),
            "SHOPEE": _find_channel("SHOPEE"),
            "HARAVAN": _find_channel("WEB"),
        }

        scm_rows = (
            await db.execute(
                select(StoreChannelMapping).where(StoreChannelMapping.is_active == True)
            )
        ).scalars().all()

        # Map canonical channel -> {store_code: partner_store_id}
        partner_stores_by_channel: Dict[str, Dict[str, str]] = {
            "SHOPEEFOOD": {},
            "SHOPEEMART": {},
            "GRABMART": {},
            "SHOPEE": {},
        }
        for scm in scm_rows:
            st = store_by_id.get(str(scm.store_id))
            ch = ch_by_id.get(str(scm.channel_id))
            if not st or not ch:
                continue
            c_code = str(ch.code or "").upper()
            canon = CHANNEL_ALIAS_MAP.get(c_code)
            if canon in partner_stores_by_channel and scm.partner_store_id:
                partner_stores_by_channel[canon][str(st.code)] = str(scm.partner_store_id).strip()

        cpm_rows = (
            await db.execute(
                select(ChannelProductMapping).where(
                    ChannelProductMapping.product_id == product.id
                )
            )
        ).scalars().all()
        cpm_by_canon: Dict[str, ChannelProductMapping] = {}
        for m in cpm_rows:
            ch = ch_by_id.get(str(m.channel_id))
            if not ch:
                continue
            canon = CHANNEL_ALIAS_MAP.get(str(ch.code or "").upper())
            if canon and canon not in cpm_by_canon:
                cpm_by_canon[canon] = m

        hrv_mappings = (
            await db.execute(
                select(HaravanVariantMapping)
                .where(HaravanVariantMapping.sku == product.sku)
                .order_by(
                    HaravanVariantMapping.is_published.desc(),
                    HaravanVariantMapping.sync_eligible.desc(),
                    HaravanVariantMapping.id.asc(),
                )
            )
        ).scalars().all()
        hrv_setting = await haravan_inventory_sync_service.get_or_create_settings(db)

        shopee_mappings = (
            await db.execute(
                select(ShopeeItemMapping).where(
                    ShopeeItemMapping.matched_sku == product.sku
                )
            )
        ).scalars().all()

        # Snapshot everything into plain Python dicts before releasing DB transaction
        # so concurrent external HTTP/SQL calls never hold idle DB transactions open.
        stores_snap = [
            {"id": str(s.id), "code": str(s.code), "name": str(s.name)}
            for s in stores
        ]
        inv_snap: Dict[str, Dict[str, Any]] = {}
        for s in stores:
            inv = inv_by_store_id.get(str(s.id))
            if inv is not None:
                inv_snap[str(s.code)] = {
                    "store_id": str(s.id),
                    "store_code": str(s.code),
                    "store_name": str(s.name),
                    "has_record": True,
                    "total_stock": float(inv.total_stock or 0.0),
                    "reserved_stock": float(inv.reserved_stock or 0.0),
                    "available_stock": float(inv.available_stock or 0.0),
                    "safety_stock": float(inv.safety_stock or 0.0),
                    "is_out_of_stock": bool(inv.is_out_of_stock),
                    "updated_at": inv.updated_at.isoformat() if inv.updated_at else None,
                }
            else:
                inv_snap[str(s.code)] = {
                    "store_id": str(s.id),
                    "store_code": str(s.code),
                    "store_name": str(s.name),
                    "has_record": False,
                    "total_stock": 0.0,
                    "reserved_stock": 0.0,
                    "available_stock": 0.0,
                    "safety_stock": 0.0,
                    "is_out_of_stock": True,
                    "updated_at": None,
                }

        cpm_snap: Dict[str, Dict[str, Any]] = {}
        for canon, m in cpm_by_canon.items():
            cpm_snap[canon] = {
                "is_enabled": bool(m.is_enabled),
                "custom_price": float(m.custom_price) if m.custom_price is not None else None,
                "channel_item_id": str(m.channel_item_id).strip() if m.channel_item_id else None,
            }

        ch_meta_snap: Dict[str, Dict[str, Any]] = {}
        for canon, ch in ch_by_canon.items():
            cfg = dict(ch.config or {}) if ch is not None else {}
            ch_meta_snap[canon] = {
                "exists": ch is not None,
                "is_active": bool(ch.is_active) if ch is not None else False,
                "stock_sync_enabled": bool(cfg.get("stock_sync_enabled", True)),
                "has_partner_pricing": bool(cfg.get("has_partner_pricing", False)),
            }

        hrv_snap = {
            "location_id": int(hrv_setting.location_id),
            "location_name": str(hrv_setting.location_name or ""),
            "source_store_codes": list(hrv_setting.source_store_codes or DEFAULT_SOURCE_STORE_CODES),
            "auto_sync_enabled": bool(hrv_setting.auto_sync_enabled),
            "mappings": [
                {
                    "haravan_product_id": int(m.haravan_product_id),
                    "haravan_variant_id": int(m.haravan_variant_id),
                    "title": str(m.product_title or ""),
                    "variant_title": str(m.variant_title or ""),
                    "is_published": bool(m.is_published),
                    "sync_eligible": bool(m.sync_eligible),
                    "last_pushed_qty": m.last_pushed_qty,
                    "last_synced_at": m.last_pushed_at.isoformat() if m.last_pushed_at else None,
                }
                for m in hrv_mappings
            ],
        }

        shopee_snap = [
            {
                "shop_id": str(m.shop_id),
                "item_id": int(m.item_id) if m.item_id else None,
                "model_id": int(m.model_id or 0),
                "item_status": str(m.item_status or ""),
                "sync_enabled": bool(m.sync_eligible),
                "last_synced_stock": m.current_shopee_stock if m.current_shopee_stock is not None else m.last_pushed_stock,
                "last_synced_at": m.last_pushed_at.isoformat() if m.last_pushed_at else None,
            }
            for m in shopee_mappings
        ]

        product_snap = {
            "id": str(product.id),
            "sku": str(product.sku),
            "barcode": product.barcode,
            "name": str(product.name or ""),
            "unit": str(product.unit or ""),
            "base_price": float(product.base_price or 0.0),
            "conversion_rate": float(product.conversion_rate or 1.0),
            "is_active": bool(product.is_active),
            "image_url": product.image_url,
            "metadata_json": dict(product.metadata_json) if isinstance(product.metadata_json, dict) else {},
        }

        # Hydrate ShopeeMart / Shopee OAuth token caches while session is active
        try:
            await shopeemart_client.hydrate_from_db(db)
        except Exception:
            pass
        try:
            await shopee_mall_client.hydrate_from_db(db)
        except Exception:
            pass

        if hasattr(db, "rollback"):
            try:
                await db.rollback()
            except Exception:
                pass

        return {
            "product": product_snap,
            "stores": stores_snap,
            "store_by_code": {s["code"]: s for s in stores_snap},
            "inv_by_store_code": inv_snap,
            "cpm_by_canon": cpm_snap,
            "ch_meta_by_canon": ch_meta_snap,
            "partner_stores_by_channel": partner_stores_by_channel,
            "haravan": hrv_snap,
            "shopee_mappings": shopee_snap,
        }

    @staticmethod
    def _compute_expected_for_channel_store(
        ctx: Dict[str, Any],
        canon_channel: str,
        store_code: str,
    ) -> Dict[str, Any]:
        """Compute expected sellable stock, active flag, and effective price for (channel, store)."""
        prod = ctx["product"]
        inv = ctx["inv_by_store_code"].get(store_code) or {
            "available_stock": 0.0,
            "is_out_of_stock": True,
        }
        cpm = ctx["cpm_by_canon"].get(canon_channel)
        ch_meta = ctx["ch_meta_by_canon"].get(canon_channel) or {}

        is_allowed = bool(prod["is_active"]) and (
            True if cpm is None else bool(cpm["is_enabled"])
        )
        sellable = (
            0
            if (inv["is_out_of_stock"] or not is_allowed)
            else compute_channel_sellable_stock(inv["available_stock"], prod["conversion_rate"])
        )
        raw_price = (
            float(cpm["custom_price"])
            if (ch_meta.get("has_partner_pricing") and cpm and cpm.get("custom_price") is not None)
            else float(prod["base_price"])
        )
        eff_price = compute_channel_sale_price(raw_price, prod["conversion_rate"])
        anomalous, anomaly_reason = is_anomalous_channel_price(
            eff_price, raw_price, prod["conversion_rate"]
        )
        if anomalous and anomaly_reason == "below_min_channel_price":
            sellable = 0

        return {
            "expected_stock": int(sellable),
            "expected_active": bool(sellable > 0),
            "expected_price": int(round(eff_price)) if eff_price >= MIN_SAFE_CHANNEL_PRICE_VND else None,
            "is_allowed": is_allowed,
        }

    @classmethod
    async def inspect_product_stock(
        cls,
        db: AsyncSession,
        sku_or_barcode: str,
        *,
        allowed_store_codes: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """
        Inspect real-time stock of a single product across Arito ERP, UMP DB, and all connected channels.
        Runs external channel lookups concurrently with per-channel error isolation.
        """
        product = await cls._resolve_product(db, sku_or_barcode)
        ctx = await cls._load_context(db, product, allowed_store_codes=allowed_store_codes)
        sku = ctx["product"]["sku"]
        store_codes = [s["code"] for s in ctx["stores"]]

        async def _check_arito() -> Dict[str, Any]:
            t0 = time.perf_counter()
            if not arito_sql_client.is_configured():
                return {
                    "status": "NOT_CONFIGURED",
                    "latency_ms": 0,
                    "stock_by_store": {},
                    "error": "Arito SQL Server chưa được cấu hình.",
                }
            try:
                stock_map = await asyncio.wait_for(
                    arito_sql_client.fetch_stock_by_branches(store_codes, skus=[sku]),
                    timeout=LIVE_CHECK_TIMEOUT_SECONDS,
                )
                by_store = {sc: float(stock_map.get((sku, sc), 0.0)) for sc in store_codes}
                return {
                    "status": "OK",
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "stock_by_store": by_store,
                    "error": None,
                }
            except Exception as ex:
                return {
                    "status": "ERROR",
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "stock_by_store": {},
                    "error": str(ex),
                }

        async def _check_haravan() -> Dict[str, Any]:
            t0 = time.perf_counter()
            hrv = ctx["haravan"]
            mappings = hrv["mappings"]
            loc_id = hrv["location_id"]
            source_stores = [sc for sc in hrv["source_store_codes"] if sc in ctx["inv_by_store_code"]]
            expected_sum = 0
            for sc in source_stores:
                inv = ctx["inv_by_store_code"][sc]
                if not inv["is_out_of_stock"]:
                    expected_sum += compute_channel_sellable_stock(
                        inv["available_stock"], ctx["product"]["conversion_rate"]
                    )
            if not ctx["product"]["is_active"]:
                expected_sum = 0

            if not mappings:
                return {
                    "channel_code": "HARAVAN",
                    "display_name": "Haravan Website",
                    "live_read_supported": True,
                    "can_resync": False,
                    "status": "NOT_LISTED",
                    "has_drift": False,
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "message": "SKU chưa được ánh xạ trong HaravanVariantMapping.",
                    "items": [],
                }

            variant_ids = [m["haravan_variant_id"] for m in mappings]
            try:
                live_map = await asyncio.wait_for(
                    haravan_inventory_sync_service.client.fetch_inventory_locations(loc_id, variant_ids),
                    timeout=LIVE_CHECK_TIMEOUT_SECONDS,
                )
                rows = []
                any_drift = False
                for m in mappings:
                    vid = m["haravan_variant_id"]
                    live_row = live_map.get(vid)
                    live_avail = None
                    if isinstance(live_row, dict):
                        raw_q = live_row.get("qty_available")
                        if raw_q is None:
                            raw_q = live_row.get("qty_onhand")
                        if raw_q is not None:
                            try:
                                live_avail = int(round(float(raw_q)))
                            except (TypeError, ValueError):
                                live_avail = None
                    drift = (live_avail is not None and live_avail != expected_sum)
                    if drift:
                        any_drift = True
                    rows.append({
                        "store_code": f"LOC-{loc_id}",
                        "store_name": hrv["location_name"] or f"Location {loc_id}",
                        "external_id": f"prod={m['haravan_product_id']} / var={vid}",
                        "live_stock": live_avail,
                        "expected_stock": expected_sum,
                        "live_active": m["is_published"],
                        "expected_active": expected_sum > 0,
                        "last_pushed_qty": m["last_pushed_qty"],
                        "last_synced_at": m["last_synced_at"],
                        "has_drift": drift,
                        "status": "DRIFT" if drift else ("SYNCED" if live_avail is not None else "UNKNOWN"),
                    })
                return {
                    "channel_code": "HARAVAN",
                    "display_name": "Haravan Website",
                    "live_read_supported": True,
                    "can_resync": True,
                    "status": "DRIFT" if any_drift else "SYNCED",
                    "has_drift": any_drift,
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "message": (
                        f"Tổng hợp {len(source_stores)} kho ({', '.join(source_stores)}) -> Location {loc_id}"
                    ),
                    "items": rows,
                }
            except Exception as ex:
                return {
                    "channel_code": "HARAVAN",
                    "display_name": "Haravan Website",
                    "live_read_supported": True,
                    "can_resync": True,
                    "status": "ERROR",
                    "has_drift": False,
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "message": f"Lỗi truy vấn Haravan API: {ex}",
                    "items": [],
                }

        async def _check_shopeefood() -> Dict[str, Any]:
            t0 = time.perf_counter()
            partner_map = ctx["partner_stores_by_channel"]["SHOPEEFOOD"]
            target_codes = [
                sc for sc in store_codes
                if sc in partner_map or sc in SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE
            ]
            if not target_codes:
                return {
                    "channel_code": "SHOPEEFOOD",
                    "display_name": "ShopeeFood",
                    "live_read_supported": True,
                    "can_resync": False,
                    "status": "NOT_CONFIGURED",
                    "has_drift": False,
                    "latency_ms": 0,
                    "message": "Không có chi nhánh nào đang kích hoạt ShopeeFood.",
                    "items": [],
                }

            hrv_prod_ids = {str(m["haravan_product_id"]) for m in ctx["haravan"]["mappings"]}
            cpm = ctx["cpm_by_canon"].get("SHOPEEFOOD")
            legacy_ids = set(hrv_prod_ids)
            if cpm and cpm.get("channel_item_id"):
                legacy_ids.add(str(cpm["channel_item_id"]))

            async def _fetch_sf_store(sc: str) -> Dict[str, Any]:
                pid = partner_map.get(sc, sc)
                exp = cls._compute_expected_for_channel_store(ctx, "SHOPEEFOOD", sc)
                st_name = ctx["store_by_code"].get(sc, {}).get("name", sc)
                try:
                    resp = await asyncio.wait_for(
                        shopeefood_client.get_dishes(partner_restaurant_id=pid),
                        timeout=LIVE_CHECK_TIMEOUT_SECONDS,
                    )
                    if not isinstance(resp, dict) or resp.get("result") != "success":
                        return {
                            "store_code": sc,
                            "store_name": st_name,
                            "external_id": None,
                            "live_stock": None,
                            "expected_stock": exp["expected_stock"],
                            "live_active": None,
                            "expected_active": exp["expected_active"],
                            "live_price": None,
                            "expected_price": exp["expected_price"],
                            "has_drift": False,
                            "status": "ERROR",
                            "note": f"API error: {resp.get('result') if isinstance(resp, dict) else resp}",
                        }
                    dishes = (resp.get("reply") or {}).get("dishes") or []
                    hit = next(
                        (d for d in dishes if isinstance(d, dict) and str(d.get("partner_dish_id") or "").strip() == sku),
                        None,
                    )
                    is_legacy_match = False
                    if hit is None and legacy_ids:
                        hit = next(
                            (d for d in dishes if isinstance(d, dict) and str(d.get("partner_dish_id") or "").strip() in legacy_ids),
                            None,
                        )
                        is_legacy_match = hit is not None

                    if hit is None:
                        return {
                            "store_code": sc,
                            "store_name": st_name,
                            "external_id": None,
                            "live_stock": None,
                            "expected_stock": exp["expected_stock"],
                            "live_active": None,
                            "expected_active": exp["expected_active"],
                            "live_price": None,
                            "expected_price": exp["expected_price"],
                            "has_drift": False,
                            "status": "NOT_LISTED",
                            "note": "Chưa có món trên ShopeeFood",
                        }

                    live_active = bool(hit.get("is_active"))
                    live_price = int(round(float(hit.get("price") or 0)))
                    status_drift = live_active != exp["expected_active"]
                    price_drift = (
                        exp["expected_price"] is not None
                        and live_price > 0
                        and live_price != exp["expected_price"]
                    )
                    drift = status_drift or is_legacy_match
                    note_parts = []
                    if is_legacy_match:
                        note_parts.append(f"ID cũ Haravan ({hit.get('partner_dish_id')})")
                    if price_drift:
                        note_parts.append(f"Lệch giá ({live_price:,}đ vs {exp['expected_price']:,}đ)")
                    return {
                        "store_code": sc,
                        "store_name": st_name,
                        "external_id": f"dish={hit.get('dish_id')} / pid={hit.get('partner_dish_id')}",
                        "live_stock": None,
                        "expected_stock": exp["expected_stock"],
                        "live_active": live_active,
                        "expected_active": exp["expected_active"],
                        "live_price": live_price,
                        "expected_price": exp["expected_price"],
                        "has_drift": drift,
                        "status": "DRIFT" if drift else "SYNCED",
                        "note": "; ".join(note_parts) if note_parts else None,
                    }
                except Exception as ex:
                    return {
                        "store_code": sc,
                        "store_name": st_name,
                        "external_id": None,
                        "live_stock": None,
                        "expected_stock": exp["expected_stock"],
                        "live_active": None,
                        "expected_active": exp["expected_active"],
                        "live_price": None,
                        "expected_price": exp["expected_price"],
                        "has_drift": False,
                        "status": "ERROR",
                        "note": str(ex),
                    }

            rows = list(await asyncio.gather(*(_fetch_sf_store(sc) for sc in target_codes)))
            any_drift = any(r["has_drift"] for r in rows)
            any_listed = any(r["status"] in ("SYNCED", "DRIFT") for r in rows)
            any_error = any(r["status"] == "ERROR" for r in rows)
            overall = (
                "DRIFT" if any_drift
                else ("SYNCED" if any_listed else ("ERROR" if any_error else "NOT_LISTED"))
            )
            return {
                "channel_code": "SHOPEEFOOD",
                "display_name": "ShopeeFood",
                "live_read_supported": True,
                "can_resync": any_listed,
                "status": overall,
                "has_drift": any_drift,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "message": "Đối soát trạng thái mở/tắt (is_active) live trên ShopeeFood S2S.",
                "items": rows,
            }

        async def _check_shopeemart() -> Dict[str, Any]:
            t0 = time.perf_counter()
            partner_map = ctx["partner_stores_by_channel"]["SHOPEEMART"]
            target_codes = [sc for sc in store_codes if sc in partner_map]
            if not target_codes or not shopeemart_client.is_configured:
                return {
                    "channel_code": "SHOPEEMART",
                    "display_name": "ShopeeMart",
                    "live_read_supported": True,
                    "can_resync": False,
                    "status": "NOT_CONFIGURED",
                    "has_drift": False,
                    "latency_ms": 0,
                    "message": "ShopeeMart chưa được cấu hình hoặc chưa map chi nhánh.",
                    "items": [],
                }

            meta_json = ctx["product"]["metadata_json"]

            async def _fetch_sm_store(sc: str) -> Dict[str, Any]:
                shop_id = shopeemart_client._pick_best_shop_id(partner_map[sc])
                exp = cls._compute_expected_for_channel_store(ctx, "SHOPEEMART", sc)
                st_name = ctx["store_by_code"].get(sc, {}).get("name", sc)
                item_id = ShopeeMartChannelAdapter._resolve_shop_item_id(meta_json, shop_id)
                model_ids = ShopeeMartChannelAdapter._resolve_shop_model_ids(meta_json, shop_id, sku=sku)
                if not item_id:
                    return {
                        "store_code": sc,
                        "store_name": st_name,
                        "external_id": f"shop={shop_id} (chưa map item_id)",
                        "live_stock": None,
                        "expected_stock": exp["expected_stock"],
                        "live_active": None,
                        "expected_active": exp["expected_active"],
                        "live_price": None,
                        "expected_price": exp["expected_price"],
                        "has_drift": False,
                        "status": "NOT_LISTED",
                        "note": "Chưa có mapping item_id cho gian hàng này",
                    }
                try:
                    base_resp = await asyncio.wait_for(
                        shopeemart_client.get_item_base_info([int(item_id)], shop_id=shop_id),
                        timeout=LIVE_CHECK_TIMEOUT_SECONDS,
                    )
                    item_list = (base_resp.get("response") or {}).get("item_list") or []
                    if not item_list or not isinstance(item_list[0], dict):
                        return {
                            "store_code": sc,
                            "store_name": st_name,
                            "external_id": f"shop={shop_id} / item={item_id}",
                            "live_stock": None,
                            "expected_stock": exp["expected_stock"],
                            "live_active": None,
                            "expected_active": exp["expected_active"],
                            "live_price": None,
                            "expected_price": exp["expected_price"],
                            "has_drift": False,
                            "status": "NOT_LISTED",
                            "note": f"Không tìm thấy item {item_id} trên ShopeeMart ({base_resp.get('error') or 'empty'})",
                        }
                    item_obj = item_list[0]
                    model_obj: Optional[Dict[str, Any]] = None
                    chosen_model_id: Optional[int] = None
                    if item_obj.get("has_model"):
                        m_resp = await asyncio.wait_for(
                            shopeemart_client.get_model_list(int(item_id), shop_id=shop_id),
                            timeout=LIVE_CHECK_TIMEOUT_SECONDS,
                        )
                        models = (m_resp.get("response") or {}).get("model") or []
                        if model_ids:
                            model_obj = next(
                                (m for m in models if isinstance(m, dict) and int(m.get("model_id") or 0) in model_ids),
                                None,
                            )
                        if model_obj is None:
                            model_obj = next(
                                (m for m in models if isinstance(m, dict) and str(m.get("model_sku") or "").strip() == sku),
                                models[0] if models and isinstance(models[0], dict) else None,
                            )
                        if model_obj:
                            chosen_model_id = int(model_obj.get("model_id") or 0)

                    live_stock, _ = _extract_shopee_item_stock(item_obj, model_obj)
                    live_price = _extract_shopee_item_price(item_obj, model_obj)
                    item_status = str(item_obj.get("item_status") or "").upper()
                    live_active = item_status == "NORMAL" and (live_stock is None or live_stock > 0)
                    drift = live_stock is not None and live_stock != exp["expected_stock"]
                    ext_id = f"shop={shop_id} / item={item_id}" + (
                        f" / model={chosen_model_id}" if chosen_model_id else ""
                    )
                    return {
                        "store_code": sc,
                        "store_name": st_name,
                        "external_id": ext_id,
                        "live_stock": live_stock,
                        "expected_stock": exp["expected_stock"],
                        "live_active": live_active,
                        "expected_active": exp["expected_active"],
                        "live_price": int(round(live_price)) if live_price is not None else None,
                        "expected_price": exp["expected_price"],
                        "has_drift": drift,
                        "status": "DRIFT" if drift else ("SYNCED" if live_stock is not None else "UNKNOWN"),
                        "note": f"item_status={item_status}" if item_status and item_status != "NORMAL" else None,
                    }
                except Exception as ex:
                    return {
                        "store_code": sc,
                        "store_name": st_name,
                        "external_id": f"shop={shop_id} / item={item_id}",
                        "live_stock": None,
                        "expected_stock": exp["expected_stock"],
                        "live_active": None,
                        "expected_active": exp["expected_active"],
                        "live_price": None,
                        "expected_price": exp["expected_price"],
                        "has_drift": False,
                        "status": "ERROR",
                        "note": str(ex),
                    }

            rows = list(await asyncio.gather(*(_fetch_sm_store(sc) for sc in target_codes)))
            any_drift = any(r["has_drift"] for r in rows)
            any_listed = any(r["status"] in ("SYNCED", "DRIFT", "UNKNOWN") for r in rows)
            any_error = any(r["status"] == "ERROR" for r in rows)
            overall = (
                "DRIFT" if any_drift
                else ("SYNCED" if any_listed else ("ERROR" if any_error else "NOT_LISTED"))
            )
            return {
                "channel_code": "SHOPEEMART",
                "display_name": "ShopeeMart",
                "live_read_supported": True,
                "can_resync": any_listed,
                "status": overall,
                "has_drift": any_drift,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "message": "Đối soát tồn kho thực tế live từ Shopee Open Platform v2 theo từng outlet.",
                "items": rows,
            }

        async def _check_grabmart() -> Dict[str, Any]:
            partner_map = ctx["partner_stores_by_channel"]["GRABMART"]
            target_codes = [sc for sc in store_codes if sc in partner_map]
            cpm = ctx["cpm_by_canon"].get("GRABMART")
            rows = []
            for sc in target_codes:
                exp = cls._compute_expected_for_channel_store(ctx, "GRABMART", sc)
                st_name = ctx["store_by_code"].get(sc, {}).get("name", sc)
                rows.append({
                    "store_code": sc,
                    "store_name": st_name,
                    "external_id": f"merchant={partner_map[sc]} / item={cpm['channel_item_id'] if (cpm and cpm.get('channel_item_id')) else sku}",
                    "live_stock": None,
                    "expected_stock": exp["expected_stock"],
                    "live_active": None,
                    "expected_active": exp["expected_active"],
                    "live_price": None,
                    "expected_price": exp["expected_price"],
                    "has_drift": False,
                    "status": "PUSH_ONLY",
                    "note": "GrabMart chỉ hỗ trợ đẩy tồn (Push-only), không có API đọc tồn live",
                })
            return {
                "channel_code": "GRABMART",
                "display_name": "GrabMart",
                "live_read_supported": False,
                "can_resync": len(rows) > 0,
                "status": "PUSH_ONLY" if rows else "NOT_CONFIGURED",
                "has_drift": False,
                "latency_ms": 0,
                "message": "GrabMart không có API đọc tồn trực tiếp — bạn có thể bấm Đồng bộ để đẩy tồn mới nhất ngay.",
                "items": rows,
            }

        async def _check_shopee_mall() -> Dict[str, Any]:
            t0 = time.perf_counter()
            settings = get_settings()
            dry_run_mode = bool(getattr(settings, "SHOPEE_DRY_RUN", True))
            mappings = ctx["shopee_mappings"]
            has_tokens = bool(
                shopee_mall_client.is_configured
                and any(
                    isinstance(v, dict) and not v.get("unlinked") and v.get("access_token")
                    for v in getattr(shopee_mall_client, "_token_cache", {}).values()
                )
            )
            if not has_tokens:
                return {
                    "channel_code": "SHOPEE",
                    "display_name": "Shopee Mall",
                    "live_read_supported": True,
                    "can_resync": False,
                    "status": "NOT_CONNECTED",
                    "has_drift": False,
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "message": (
                        "Chưa kết nối OAuth Shopee Mall"
                        + (" (đang ở chế độ Dry-Run)." if dry_run_mode else ".")
                    ),
                    "items": [],
                }
            if not mappings:
                return {
                    "channel_code": "SHOPEE",
                    "display_name": "Shopee Mall",
                    "live_read_supported": True,
                    "can_resync": False,
                    "status": "NOT_LISTED",
                    "has_drift": False,
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "message": "SKU chưa được ánh xạ trên Shopee Mall.",
                    "items": [],
                }

            rows = []
            for m in mappings:
                rows.append({
                    "store_code": f"SHOP-{m['shop_id']}",
                    "store_name": f"Shopee Shop {m['shop_id']}",
                    "external_id": f"item={m['item_id']} / model={m['model_id']}",
                    "live_stock": m["last_synced_stock"],
                    "expected_stock": None,
                    "live_active": m["sync_enabled"],
                    "expected_active": ctx["product"]["is_active"],
                    "last_synced_at": m["last_synced_at"],
                    "has_drift": False,
                    "status": "SYNCED" if m["sync_enabled"] else "NOT_LISTED",
                    "note": "Dry-Run mode" if dry_run_mode else None,
                })
            return {
                "channel_code": "SHOPEE",
                "display_name": "Shopee Mall",
                "live_read_supported": True,
                "can_resync": not dry_run_mode,
                "status": "SYNCED",
                "has_drift": False,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "message": "Đã ánh xạ Shopee Mall." if not dry_run_mode else "Đang ở chế độ Dry-Run.",
                "items": rows,
            }

        arito_res, hrv_res, sf_res, sm_res, gm_res, sp_res = await asyncio.gather(
            _check_arito(),
            _check_haravan(),
            _check_shopeefood(),
            _check_shopeemart(),
            _check_grabmart(),
            _check_shopee_mall(),
        )

        # Build per-store Arito ERP vs UMP DB comparison table
        arito_by_store = arito_res.get("stock_by_store") or {}
        store_rows: List[Dict[str, Any]] = []
        arito_drift_count = 0
        for s in ctx["stores"]:
            sc = s["code"]
            inv = ctx["inv_by_store_code"][sc]
            arito_qty = arito_by_store.get(sc) if arito_res["status"] == "OK" else None
            arito_drift = (
                arito_qty is not None
                and abs(float(arito_qty) - float(inv["total_stock"])) > 1e-3
            )
            if arito_drift:
                arito_drift_count += 1
            sellable = (
                0
                if (inv["is_out_of_stock"] or not ctx["product"]["is_active"])
                else compute_channel_sellable_stock(
                    inv["available_stock"], ctx["product"]["conversion_rate"]
                )
            )
            store_rows.append({
                "store_id": s["id"],
                "store_code": sc,
                "store_name": s["name"],
                "arito_live_stock": arito_qty,
                "ump_total_stock": inv["total_stock"],
                "ump_reserved_stock": inv["reserved_stock"],
                "ump_available_stock": inv["available_stock"],
                "ump_safety_stock": inv["safety_stock"],
                "sellable_stock": sellable,
                "is_out_of_stock": inv["is_out_of_stock"],
                "updated_at": inv["updated_at"],
                "arito_drift": arito_drift,
            })

        channels_list = [hrv_res, sf_res, sm_res, gm_res, sp_res]
        drifted_channels = [c["channel_code"] for c in channels_list if c.get("has_drift")]
        if arito_drift_count > 0:
            drifted_channels = ["ARITO_UMP"] + drifted_channels

        return {
            "product": {
                k: v for k, v in ctx["product"].items() if k != "metadata_json"
            },
            "arito": {
                "status": arito_res["status"],
                "latency_ms": arito_res["latency_ms"],
                "error": arito_res["error"],
                "drift_stores": arito_drift_count,
            },
            "stores": store_rows,
            "channels": channels_list,
            "summary": {
                "total_stores": len(store_rows),
                "arito_drift_stores": arito_drift_count,
                "drifted_channels": drifted_channels,
                "in_sync": len(drifted_channels) == 0,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            },
        }

    @classmethod
    async def resync_product_stock(
        cls,
        db: AsyncSession,
        sku_or_barcode: str,
        *,
        channels: Optional[Sequence[str]] = None,
        store_codes: Optional[Sequence[str]] = None,
        allowed_store_codes: Optional[Set[str]] = None,
        refresh_from_arito: bool = True,
        sync_price: bool = False,
        verify_after: bool = True,
        triggered_by: str = "ADMIN",
    ) -> Dict[str, Any]:
        """
        Resync a single product's inventory across selected channels:
        1. Optionally pulls fresh real-time stock for this SKU from Arito SQL Server (`dbo.cttk`)
           into UMP `StoreInventory` (Fail-Closed on Arito error).
        2. Pushes updated sellable stock to each selected channel.
        3. Optionally runs `inspect_product_stock` after pushing to verify live state.
        """
        target_channels = normalize_channel_list(channels)
        product = await cls._resolve_product(db, sku_or_barcode)
        sku = str(product.sku)

        # Intersect requested store_codes with user's allowed_store_codes (is not None so empty set fails closed!)
        effective_allowed: Optional[Set[str]] = set(allowed_store_codes) if allowed_store_codes is not None else None
        if store_codes:
            req_set = {str(sc).strip() for sc in store_codes if str(sc).strip()}
            if effective_allowed is not None:
                effective_allowed = effective_allowed & req_set
            else:
                effective_allowed = req_set

        arito_refresh_result: Dict[str, Any] = {
            "requested": bool(refresh_from_arito),
            "success": True,
            "updated_stores": 0,
            "stock_by_store": {},
            "error": None,
        }

        # Step 1: Refresh single SKU live from Arito SQL Server into UMP StoreInventory
        if refresh_from_arito:
            all_stores = (
                await db.execute(select(Store).where(Store.is_active == True).order_by(Store.code.asc()))
            ).scalars().all()
            refresh_stores = (
                [s for s in all_stores if str(s.code) in effective_allowed]
                if effective_allowed is not None
                else all_stores
            )
            refresh_codes = [str(s.code) for s in refresh_stores]
            if refresh_codes:
                try:
                    arito_map = await asyncio.wait_for(
                        arito_sql_client.fetch_stock_by_branches(refresh_codes, skus=[sku]),
                        timeout=LIVE_CHECK_TIMEOUT_SECONDS,
                    )
                except (AritoSQLError, Exception) as ex:
                    arito_refresh_result["success"] = False
                    arito_refresh_result["error"] = f"Fail-Closed: Không thể đọc tồn Arito ({ex})"
                    return {
                        "success": False,
                        "sku": sku,
                        "arito_refresh": arito_refresh_result,
                        "channel_results": [],
                        "message": arito_refresh_result["error"],
                    }

                existing_invs = (
                    await db.execute(
                        select(StoreInventory).where(
                            StoreInventory.product_id == product.id,
                            StoreInventory.store_id.in_([s.id for s in refresh_stores]),
                        )
                    )
                ).scalars().all()
                inv_by_sid = {str(inv.store_id): inv for inv in existing_invs}

                updated_cnt = 0
                for st in refresh_stores:
                    sc = str(st.code)
                    live_qty = max(0.0, float(arito_map.get((sku, sc), 0.0)))
                    arito_refresh_result["stock_by_store"][sc] = live_qty
                    inv = inv_by_sid.get(str(st.id))
                    if inv is None:
                        inv = StoreInventory(
                            store_id=st.id,
                            product_id=product.id,
                            sku=sku,
                            total_stock=live_qty,
                            reserved_stock=0.0,
                            available_stock=live_qty,
                            safety_stock=0.0,
                            is_out_of_stock=(live_qty <= 0.0),
                        )
                        db.add(inv)
                        updated_cnt += 1
                    else:
                        reserved = max(0.0, float(inv.reserved_stock or 0.0))
                        safety = max(0.0, float(inv.safety_stock or 0.0))
                        avail = max(0.0, live_qty - reserved - safety)
                        new_oos = avail <= 0.0
                        if (
                            abs(float(inv.total_stock or 0.0) - live_qty) > 1e-6
                            or abs(float(inv.available_stock or 0.0) - avail) > 1e-6
                            or bool(inv.is_out_of_stock) != new_oos
                        ):
                            inv.total_stock = live_qty
                            inv.available_stock = avail
                            inv.is_out_of_stock = new_oos
                            updated_cnt += 1

                await db.commit()
                arito_refresh_result["updated_stores"] = updated_cnt

        # Reload fresh context after Arito update
        ctx = await cls._load_context(db, product, allowed_store_codes=effective_allowed)
        channel_results: List[Dict[str, Any]] = []

        # Step 2: Push to each requested channel
        for ch_code in target_channels:
            if ch_code == "HARAVAN":
                if effective_allowed is not None:
                    channel_results.append({
                        "channel_code": "HARAVAN",
                        "success": False,
                        "skipped": True,
                        "message": "Kênh Haravan đồng bộ tồn tổng toàn chuỗi — bỏ qua khi thao tác trong phạm vi chi nhánh.",
                        "details": {},
                    })
                    continue
                try:
                    hrv_res = await haravan_inventory_sync_service.sync_inventory(
                        db=db,
                        skus=[sku],
                        dry_run=False,
                        force_all=True,
                        fetch_live_haravan=True,
                        triggered_by=triggered_by,
                        reason="cross_channel_single_sku_resync",
                    )
                    channel_results.append({
                        "channel_code": "HARAVAN",
                        "success": bool(hrv_res.get("success", False)),
                        "message": hrv_res.get("message") or f"Haravan sync status={hrv_res.get('status')}",
                        "details": {
                            "updated_variants": hrv_res.get("updated_variants", 0),
                            "unchanged_variants": hrv_res.get("unchanged_variants", 0),
                            "failed_variants": hrv_res.get("failed_variants", 0),
                            "status": hrv_res.get("status"),
                        },
                    })
                except Exception as ex:
                    channel_results.append({
                        "channel_code": "HARAVAN",
                        "success": False,
                        "message": f"Lỗi đồng bộ Haravan: {ex}",
                        "details": {},
                    })
                continue

            if ch_code in ("SHOPEEFOOD", "SHOPEEMART", "GRABMART"):
                partner_map = ctx["partner_stores_by_channel"][ch_code]
                target_store_codes = [s["code"] for s in ctx["stores"] if s["code"] in partner_map]
                if not target_store_codes:
                    channel_results.append({
                        "channel_code": ch_code,
                        "success": False,
                        "skipped": True,
                        "message": f"Không có chi nhánh nào đang map kênh {ch_code}.",
                        "per_store": [],
                    })
                    continue

                if ch_code == "SHOPEEFOOD":
                    adapter = ShopeeFoodChannelAdapter()
                elif ch_code == "SHOPEEMART":
                    adapter = ShopeeMartChannelAdapter()
                else:
                    adapter = GrabMartChannelAdapter()

                cpm = ctx["cpm_by_canon"].get(ch_code)
                per_store_res: List[Dict[str, Any]] = []
                for sc in target_store_codes:
                    st = ctx["store_by_code"][sc]
                    partner_store_id = partner_map[sc]
                    exp = cls._compute_expected_for_channel_store(ctx, ch_code, sc)
                    stock_entry: Dict[str, Any] = {
                        "sku": sku,
                        "available_stock": exp["expected_stock"],
                        "is_out_of_stock": not exp["expected_active"],
                        "_stock_conversion_applied": True,
                        "_price_conversion_applied": True,
                    }
                    if sync_price and exp["expected_price"] is not None:
                        stock_entry["price"] = exp["expected_price"]
                    if cpm and cpm.get("channel_item_id"):
                        stock_entry["channel_item_id"] = cpm["channel_item_id"]

                    try:
                        sync_res = await adapter.sync_inventory(
                            store_id=st["id"],
                            partner_store_id=partner_store_id,
                            stock_items=[stock_entry],
                            db=db,
                        )
                        per_store_res.append({
                            "store_code": sc,
                            "partner_store_id": partner_store_id,
                            "success": bool(sync_res.success),
                            "pushed_stock": exp["expected_stock"],
                            "pushed_active": exp["expected_active"],
                            "message": sync_res.message,
                        })
                    except Exception as ex:
                        per_store_res.append({
                            "store_code": sc,
                            "partner_store_id": partner_store_id,
                            "success": False,
                            "pushed_stock": exp["expected_stock"],
                            "pushed_active": exp["expected_active"],
                            "message": str(ex),
                        })

                ok_cnt = sum(1 for r in per_store_res if r["success"])
                channel_results.append({
                    "channel_code": ch_code,
                    "success": ok_cnt == len(per_store_res),
                    "message": f"Đồng bộ thành công {ok_cnt}/{len(per_store_res)} chi nhánh.",
                    "per_store": per_store_res,
                })
                continue

            if ch_code == "SHOPEE":
                if effective_allowed is not None:
                    channel_results.append({
                        "channel_code": "SHOPEE",
                        "success": False,
                        "skipped": True,
                        "message": "Kênh Shopee Mall dùng tồn tổng toàn chuỗi — bỏ qua khi thao tác trong phạm vi chi nhánh.",
                        "per_store": [],
                    })
                    continue
                settings = get_settings()
                if bool(getattr(settings, "SHOPEE_DRY_RUN", True)) or not shopee_mall_client.is_configured:
                    channel_results.append({
                        "channel_code": "SHOPEE",
                        "success": False,
                        "skipped": True,
                        "message": "Shopee Mall đang ở chế độ Dry-Run hoặc chưa liên kết OAuth.",
                        "per_store": [],
                    })
                else:
                    adapter = ShopeeMallChannelAdapter()
                    per_store_res = []
                    for m in ctx["shopee_mappings"]:
                        shop_id = m["shop_id"]
                        total_avail = sum(
                            cls._compute_expected_for_channel_store(ctx, "SHOPEE", s["code"])["expected_stock"]
                            for s in ctx["stores"]
                        )
                        try:
                            sync_res = await adapter.sync_inventory(
                                store_id="ALL",
                                partner_store_id=shop_id,
                                stock_items=[{
                                    "sku": sku,
                                    "available_stock": total_avail,
                                    "is_out_of_stock": total_avail <= 0,
                                    "_stock_conversion_applied": True,
                                }],
                                db=db,
                            )
                            per_store_res.append({
                                "store_code": f"SHOP-{shop_id}",
                                "partner_store_id": shop_id,
                                "success": bool(sync_res.success),
                                "pushed_stock": total_avail,
                                "message": sync_res.message,
                            })
                        except Exception as ex:
                            per_store_res.append({
                                "store_code": f"SHOP-{shop_id}",
                                "partner_store_id": shop_id,
                                "success": False,
                                "message": str(ex),
                            })
                    ok_cnt = sum(1 for r in per_store_res if r["success"])
                    channel_results.append({
                        "channel_code": "SHOPEE",
                        "success": len(per_store_res) > 0 and ok_cnt == len(per_store_res),
                        "message": (
                            f"Đồng bộ thành công {ok_cnt}/{len(per_store_res)} shop Shopee Mall."
                            if per_store_res
                            else "SKU chưa được ánh xạ trên Shopee Mall."
                        ),
                        "per_store": per_store_res,
                    })

        # Step 3: Optional post-sync live inspection so caller sees real post-sync state
        snapshot_after: Optional[Dict[str, Any]] = None
        if verify_after:
            try:
                snapshot_after = await cls.inspect_product_stock(
                    db,
                    sku,
                    allowed_store_codes=allowed_store_codes,
                )
            except Exception as ex:
                logger.warning(f"Post-resync inspection failed for SKU {sku}: {ex}")

        non_skipped = [r for r in channel_results if not r.get("skipped")]
        overall_ok = all(r["success"] for r in non_skipped) if non_skipped else arito_refresh_result["success"]
        ok_channels = [r["channel_code"] for r in non_skipped if r["success"]]
        fail_channels = [r["channel_code"] for r in non_skipped if not r["success"]]
        msg_parts = []
        if refresh_from_arito:
            msg_parts.append(f"Arito -> UMP ({arito_refresh_result['updated_stores']} CN đổi tồn)")
        if ok_channels:
            msg_parts.append(f"Thành công: {', '.join(ok_channels)}")
        if fail_channels:
            msg_parts.append(f"Lỗi: {', '.join(fail_channels)}")

        return {
            "success": overall_ok,
            "sku": sku,
            "product_name": ctx["product"]["name"],
            "arito_refresh": arito_refresh_result,
            "channel_results": channel_results,
            "snapshot_after": snapshot_after,
            "message": " · ".join(msg_parts) if msg_parts else f"Hoàn tất xử lý SKU {sku}.",
        }


cross_channel_stock_service = CrossChannelStockService()
