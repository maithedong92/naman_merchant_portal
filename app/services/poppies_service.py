"""
Poppies ERP Master Data & CTTK Multi-Store Inventory Synchronization Service.
Combines Master Data / CTTK pull sync with Canonical 13-Channel Pricing Governance.
"""

from datetime import datetime, timezone
import gc
import logging
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import flag_modified

from app.core.database import AsyncSessionLocal
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity
from app.models.product import Category, ChannelProductMapping, Product
from app.models.store import Store
from app.services.arito_sql_client import AritoSQLError, arito_sql_client
from app.services.error_service import error_service
from app.services.inventory_service import InventoryService
from app.services.poppies_channels import (
    CANONICAL_CHANNEL_META_MAP,
    CHANNEL_CODE_ALIASES,
    POPPIES_STANDARD_CHANNELS,
    consolidate_channel_records,
    get_canonical_channel_meta,
    get_channel_family_codes,
    is_valid_channel_code,
    normalize_channel_code,
    slugify_category_code,
)
from app.services.poppies_channel_push import (
    normalize_conversion_rate,
    normalize_optional_channel_name,
    propagate_channel_menu_to_external_channel,
    propagate_channel_names_to_external_channel,
    propagate_skus_to_external_channel,
)
from app.services.poppies_client import PoppiesClient, PoppiesUpstreamError
from app.services.poppies_kit_service import (
    classify_kit_prefix,
    poppies_kit_service,
)
from app.services.poppies_matching import PoppiesMatchingMixin
from app.services.poppies_pricing_sync import PoppiesPricingGovernanceMixin

logger = logging.getLogger("naman_portal.poppies_service")

__all__ = [
    "POPPIES_STANDARD_CHANNELS",
    "CHANNEL_CODE_ALIASES",
    "CANONICAL_CHANNEL_META_MAP",
    "normalize_channel_code",
    "get_canonical_channel_meta",
    "get_channel_family_codes",
    "consolidate_channel_records",
    "slugify_category_code",
    "PoppiesClient",
    "PoppiesUpstreamError",
    "PoppiesMasterDataSyncService",
    "poppies_service",
]


def _extract_snapshot_conversion_rates(
    snap: Dict[str, Any]
) -> Dict[str, Tuple[float, str]]:
    """
    Extract `{sku: (normalized_conversion_rate, conversion_rate_source)}` from a
    Poppies pricing snapshot (`conversion_rates` / `conversionRates` map, `prices`, or `items`).
    """
    conv_map: Dict[str, Tuple[float, str]] = {}

    for map_key in ("conversion_rates", "conversionRates"):
        raw_map = snap.get(map_key)
        if isinstance(raw_map, dict):
            for sku_k, val in raw_map.items():
                sku_str = str(sku_k or "").strip()
                if not sku_str:
                    continue
                if isinstance(val, dict):
                    raw_r = val.get("conversion_rate", val.get("conversionRate"))
                    raw_src = val.get("conversion_rate_source", val.get("conversionRateSource"))
                else:
                    raw_r = val
                    raw_src = None
                if raw_r is not None:
                    src = str(raw_src or "DEFAULT").strip().upper()[:32] or "DEFAULT"
                    conv_map[sku_str] = (normalize_conversion_rate(raw_r), src)

    for prices_key in ("prices", "price_map"):
        raw_prices = snap.get(prices_key)
        if isinstance(raw_prices, dict):
            for sku_k, val in raw_prices.items():
                sku_str = str(sku_k or "").strip()
                if not sku_str or not isinstance(val, dict):
                    continue
                raw_r = val.get("conversion_rate")
                if raw_r is None:
                    raw_r = val.get("conversionRate")
                if raw_r is not None:
                    raw_src = val.get("conversion_rate_source") or val.get("conversionRateSource")
                    src = str(raw_src or "DEFAULT").strip().upper()[:32] or "DEFAULT"
                    conv_map[sku_str] = (normalize_conversion_rate(raw_r), src)

    raw_items = snap.get("items")
    if isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            sku_str = str(item.get("sku") or item.get("skuCode") or "").strip()
            if not sku_str:
                continue
            raw_r = item.get("conversion_rate")
            if raw_r is None:
                raw_r = item.get("conversionRate")
            if raw_r is not None:
                raw_src = item.get("conversion_rate_source") or item.get("conversionRateSource")
                src = str(raw_src or "DEFAULT").strip().upper()[:32] or "DEFAULT"
                conv_map[sku_str] = (normalize_conversion_rate(raw_r), src)

    return conv_map


def _extract_item_channel_names(
    item: Dict[str, Any]
) -> Dict[str, Tuple[Optional[str], Optional[str], str]]:
    """
    Extract `{canonical_channel_code: (custom_vi, custom_en, action)}` from a Poppies
    master-data item (`item.channelNames` or `item.ecommerce.channelNames`).
    Returns an empty dict when absent or empty so callers NEVER overwrite local custom overrides.
    """
    out: Dict[str, Tuple[Optional[str], Optional[str], str]] = {}
    ecommerce = item.get("ecommerce") if isinstance(item.get("ecommerce"), dict) else {}
    sources = [ecommerce.get("channelNames"), item.get("channelNames")]
    for raw_map in sources:
        if not isinstance(raw_map, dict) or not raw_map:
            continue
        for raw_ch, entry in raw_map.items():
            ch_str = str(raw_ch or "").strip()
            if not ch_str or not is_valid_channel_code(ch_str) or not isinstance(entry, dict):
                continue
            canon_ch = normalize_channel_code(ch_str)
            vi_v = normalize_optional_channel_name(
                entry.get("vi")
                if "vi" in entry
                else (
                    entry.get("customNameVi")
                    if "customNameVi" in entry
                    else entry.get("custom_name_vi")
                )
            )
            en_v = normalize_optional_channel_name(
                entry.get("en")
                if "en" in entry
                else (
                    entry.get("customNameEn")
                    if "customNameEn" in entry
                    else entry.get("custom_name_en")
                )
            )
            act_v = str(entry.get("action") or "").strip().upper()
            is_reset = (act_v == "RESET") or (vi_v is None and en_v is None)
            out[canon_ch] = (
                (None, None, "RESET")
                if is_reset
                else (vi_v, en_v, act_v or "UPDATE")
            )
    return out


class _SnapshotCapturingClient:
    """Async-safe proxy around PoppiesClient that captures the raw snapshot dict."""

    def __init__(self, inner: PoppiesClient):
        self._inner = inner
        self.last_snap: Optional[Dict[str, Any]] = None

    async def get_pricing_snapshot(self, **kwargs: Any) -> Dict[str, Any]:
        snap = await self._inner.get_pricing_snapshot(**kwargs)
        self.last_snap = snap
        return snap

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _ServiceClientProxy:
    """Delegate attribute access to PoppiesMasterDataSyncService while swapping `client`."""

    def __init__(self, service: "PoppiesMasterDataSyncService", client: _SnapshotCapturingClient):
        self._service = service
        self.client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._service, name)


class PoppiesMasterDataSyncService(PoppiesMatchingMixin, PoppiesPricingGovernanceMixin):
    """
    Service responsible for pulling Poppies ERP Master Data (Products, Prices, Categories),
    CTTK Multi-Store Inventory, and Multi-Channel Pricing Snapshots into NAM-UMP.
    """

    def __init__(self):
        self.client = PoppiesClient()
        self.arito_sql_client = arito_sql_client

    async def check_health(self) -> Dict[str, Any]:
        """Get live health status of Poppies Master Data Gateway."""
        return await self.client.get_health()

    async def sync_channel_pricing_snapshot(
        self,
        db: AsyncSession,
        branch_code: str = "10001",
        channel_code: str = "STORE",
        since_version: Optional[str] = None,
        fmt: str = "map",
        auto_propagate: bool = True,
        prefer_price_book: bool = False,
    ) -> Dict[str, Any]:
        """
        Extend `PoppiesPricingGovernanceMixin.sync_channel_pricing_snapshot` to persist
        `Product.conversion_rate` and `Product.conversion_rate_source` from UMP snapshots
        without altering `Product.base_price` or `ChannelProductMapping.custom_price`.
        """
        capturing_client = _SnapshotCapturingClient(self.client)
        proxy_self = _ServiceClientProxy(self, capturing_client)
        result = await PoppiesPricingGovernanceMixin.sync_channel_pricing_snapshot(
            proxy_self,  # type: ignore[arg-type]
            db=db,
            branch_code=branch_code,
            channel_code=channel_code,
            since_version=since_version,
            fmt=fmt,
            auto_propagate=auto_propagate,
            prefer_price_book=prefer_price_book,
        )

        snap = capturing_client.last_snap
        if not isinstance(snap, dict):
            return result

        conv_map = _extract_snapshot_conversion_rates(snap)
        if not conv_map:
            return result

        target_skus = list(conv_map.keys())
        conv_changed_skus: List[str] = []
        for idx in range(0, len(target_skus), 2000):
            chunk = target_skus[idx : idx + 2000]
            prod_res = await db.execute(
                select(Product)
                .where(Product.sku.in_(chunk))
                .options(
                    defer(Product.metadata_json),
                    defer(Product.description),
                    defer(Product.image_url),
                )
            )
            for prod in prod_res.scalars().all():
                new_rate, new_src = conv_map[prod.sku]
                cur_rate = normalize_conversion_rate(getattr(prod, "conversion_rate", 1.0))
                cur_src = getattr(prod, "conversion_rate_source", "DEFAULT") or "DEFAULT"
                if abs(cur_rate - new_rate) >= 0.0001 or cur_src != new_src:
                    prod.conversion_rate = new_rate
                    prod.conversion_rate_source = new_src
                    conv_changed_skus.append(str(prod.sku))

        if conv_changed_skus:
            await db.commit()
            try:
                from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

                haravan_inventory_sync_service.schedule_debounced_skus(conv_changed_skus)
            except Exception:
                pass
            if auto_propagate:
                canon_code = normalize_channel_code(channel_code)
                if canon_code == "STORE":
                    for ext_ch in ("GRAB", "SHOPEEFOOD", "SHOPEEMART"):
                        if len(conv_changed_skus) > 200:
                            await propagate_channel_menu_to_external_channel(
                                db=db, raw_channel_code=ext_ch, branch_code=branch_code
                            )
                        else:
                            await propagate_skus_to_external_channel(
                                db=db,
                                raw_channel_code=ext_ch,
                                skus=conv_changed_skus,
                                branch_code=branch_code,
                            )
                elif len(conv_changed_skus) > 200:
                    await propagate_channel_menu_to_external_channel(
                        db=db, raw_channel_code=canon_code, branch_code=branch_code
                    )
                else:
                    await propagate_skus_to_external_channel(
                        db=db,
                        raw_channel_code=canon_code,
                        skus=conv_changed_skus,
                        branch_code=branch_code,
                    )

        result["conversion_rates_updated"] = len(conv_changed_skus)
        return result

    async def sync_master_data_from_poppies(
        self,
        db: AsyncSession,
        branch_code: str = "10001",
        status_filter: str = "01",
        limit: int = 250,
        offset: int = 0,
        fetch_all: bool = False,
        max_pages: int = 100,
        auto_propagate: bool = True,
    ) -> Dict[str, Any]:
        """
        Pull SKU snapshot from Poppies ERP and synchronize into local PostgreSQL database.
        Inserts/updates:
        1. Categories (categories)
        2. Master Products (products) — supports single status ('01'), CSV ('01,03'), or 'ALL' ('01','03','02')
        3. Multi-Store Physical Inventories (store_inventories) for 10001, 10004, 10005, 10006
        """
        start_time = datetime.now(timezone.utc)
        raw_sf = str(status_filter or "01").strip()
        if raw_sf.upper() == "ALL":
            status_filters = ["01", "03", "02"]
        else:
            status_filters = [tok.strip() for tok in raw_sf.split(",") if tok.strip()] or ["01"]

        logger.info(
            f"Starting Poppies Master Data sync: branch={branch_code}, status={status_filters}, "
            f"limit={limit}, offset={offset}, fetch_all={fetch_all}"
        )

        # 1. Stream each Poppies snapshot page one-by-one so large catalogs (01/03/02 = 30k+ SKUs)
        #    never load all Product/StoreInventory rows into RAM simultaneously (prevents container OOM).
        total_fetched = 0
        page_count = 0
        products_created = 0
        products_updated = 0
        categories_created = 0
        inventories_updated = 0
        channel_names_updated = 0
        price_or_conv_changed_skus: List[str] = []

        store_id_by_code: Optional[Dict[str, Any]] = None
        cat_id_by_code: Dict[str, Any] = {}
        cat_id_by_name: Dict[str, Any] = {}

        for sf in status_filters:
            current_offset = offset if len(status_filters) == 1 else 0
            while True:
                page_count += 1
                logger.info(
                    f"Fetching Poppies snapshot page {page_count}: status={sf}, offset={current_offset}, limit={limit}"
                )

                try:
                    snap_res = await self.client.get_snapshot(
                        branch_code=branch_code,
                        status_filter=sf,
                        limit=limit,
                        offset=current_offset,
                    )
                except Exception as ex:
                    if page_count == 1:
                        logger.warning(
                            f"Poppies master-data/snapshot unavailable ({ex}); "
                            "falling back to STORE pricing snapshot + CTTK records."
                        )
                        return await self.sync_catalog_from_store_pricing_snapshot(
                            db=db, branch_code=branch_code
                        )
                    logger.error(f"Failed to fetch Poppies snapshot status={sf} offset={current_offset}: {ex}")
                    raise

                items: List[Dict[str, Any]] = snap_res.get("items", [])
                if not items:
                    break

                total_fetched += len(items)
                batch_offset = current_offset
                total_available = snap_res.get("total") or snap_res.get("count") or len(items)

                # Load tiny reference caches once (as plain IDs so per-page commits never expire them)
                if store_id_by_code is None:
                    stores_res = await db.execute(select(Store).order_by(Store.code))
                    store_id_by_code = {s.code: s.id for s in stores_res.scalars().all()}

                    cat_res = await db.execute(select(Category))
                    existing_categories = cat_res.scalars().all()
                    cat_id_by_code = {c.code: c.id for c in existing_categories}
                    cat_id_by_name = {c.name.strip().lower(): c.id for c in existing_categories}

                page_skus = sorted(
                    {
                        str(it.get("skuCode") or "").strip()
                        for it in items
                        if str(it.get("skuCode") or "").strip()
                    }
                )

                prod_stmt = select(Product)
                if page_skus:
                    prod_stmt = prod_stmt.where(Product.sku.in_(page_skus))
                prod_res_page = await db.execute(prod_stmt)
                prod_cache: Dict[str, Product] = {p.sku: p for p in prod_res_page.scalars().all()}

                inv_stmt = select(StoreInventory)
                if page_skus:
                    inv_stmt = inv_stmt.where(StoreInventory.sku.in_(page_skus))
                inv_res_page = await db.execute(
                    inv_stmt
                    .order_by(StoreInventory.store_id.asc(), StoreInventory.sku.asc())
                    .with_for_update()
                )
                inv_cache: Dict[Tuple[str, str], StoreInventory] = {
                    (str(i.store_id), str(i.product_id)): i for i in inv_res_page.scalars().all()
                }
                pending_channel_names: Dict[Tuple[str, str], Tuple[Optional[str], Optional[str], str]] = {}

                for item in items:
                    sku_code = str(item.get("skuCode") or "").strip()
                    if not sku_code:
                        continue

                    product_name = str(
                        item.get("productName") or item.get("shortName") or sku_code
                    ).strip()
                    raw_barcode = str(item.get("barcode") or "").strip()
                    barcodes_list = item.get("barcodes", [])
                    if not raw_barcode and barcodes_list and isinstance(barcodes_list, list):
                        raw_barcode = str(barcodes_list[0].get("barcode") or "").strip()

                    unit_name = str(item.get("unitName") or "Cái").strip() or "Cái"
                    pricing = item.get("pricing") or {}
                    base_price = max(
                        0.0,
                        float(
                            pricing.get("baseSalePriceVat") or pricing.get("baseNetSalePrice") or 0.0
                        ),
                    )

                    ecommerce = item.get("ecommerce") or {}
                    image_url = ecommerce.get("imageUrl")

                    raw_conv_rate = item.get("conversionRate")
                    if raw_conv_rate is None:
                        raw_conv_rate = item.get("conversion_rate")
                    if raw_conv_rate is None and isinstance(ecommerce, dict):
                        raw_conv_rate = ecommerce.get("conversionRate")
                        if raw_conv_rate is None:
                            raw_conv_rate = ecommerce.get("conversion_rate")

                    raw_conv_source = item.get("conversionRateSource") or item.get("conversion_rate_source")
                    if raw_conv_source is None and isinstance(ecommerce, dict):
                        raw_conv_source = ecommerce.get("conversionRateSource") or ecommerce.get(
                            "conversion_rate_source"
                        )
                    conv_source = str(raw_conv_source or "DEFAULT").strip().upper()[:32] or "DEFAULT"

                    # Poppies status contract: '01' (Kinh doanh) & '03' (Khóa Mua — bán nốt tồn) are sellable; '02' (Khóa) is inactive
                    raw_status = str(item.get("status") or "01").strip()
                    is_active = raw_status in ("01", "03")
                    is_fresh = bool(item.get("isFresh", False))

                    # Category Resolution
                    cat_name = str(item.get("categoryName") or "Bách Hóa Tổng Hợp").strip()
                    cat_code = slugify_category_code(cat_name)
                    category_id = cat_id_by_code.get(cat_code) or cat_id_by_name.get(cat_name.lower())

                    if category_id is None:
                        category = Category(
                            code=cat_code,
                            name=cat_name,
                            sequence=len(cat_id_by_code) + 1,
                        )
                        db.add(category)
                        await db.flush()
                        category_id = category.id
                        cat_id_by_code[cat_code] = category_id
                        cat_id_by_name[cat_name.lower()] = category_id
                        categories_created += 1

                    product = prod_cache.get(sku_code)

                    metadata = {
                        "status": raw_status,
                        "statusLabel": item.get("statusLabel"),
                        "posCode": item.get("posCode"),
                        "codeType": item.get("codeType"),
                        "isFresh": is_fresh,
                        "brandName": item.get("brandName"),
                        "subcategoryName": item.get("subcategoryName"),
                        "countryOrigin": item.get("countryOrigin"),
                        "weightVolume": item.get("weightVolume"),
                        "pricing": pricing,
                        "tthh": item.get("tthh"),
                        "ecommerce": ecommerce,
                        "synced_from_poppies_at": datetime.now(timezone.utc).isoformat(),
                    }

                    if not product:
                        product = Product(
                            sku=sku_code,
                            barcode=raw_barcode or None,
                            name=product_name,
                            description=item.get("shortName") or product_name,
                            unit=unit_name,
                            base_price=base_price,
                            conversion_rate=normalize_conversion_rate(raw_conv_rate),
                            conversion_rate_source=conv_source,
                            image_url=image_url,
                            category_id=category_id,
                            is_active=is_active,
                            metadata_json=metadata,
                        )
                        db.add(product)
                        await db.flush()
                        prod_cache[sku_code] = product
                        products_created += 1
                    else:
                        old_base_price = float(product.base_price or 0.0)
                        old_conv_rate = normalize_conversion_rate(getattr(product, "conversion_rate", 1.0))
                        new_conv_rate = (
                            normalize_conversion_rate(raw_conv_rate)
                            if raw_conv_rate is not None
                            else old_conv_rate
                        )
                        product.barcode = raw_barcode or product.barcode
                        product.name = product_name
                        product.unit = unit_name
                        product.base_price = base_price
                        if raw_conv_rate is not None:
                            product.conversion_rate = new_conv_rate
                            product.conversion_rate_source = conv_source
                        if (
                            abs(old_base_price - float(base_price or 0.0)) >= 1.0
                            or abs(old_conv_rate - new_conv_rate) >= 0.0001
                        ):
                            price_or_conv_changed_skus.append(sku_code)
                        if image_url:
                            product.image_url = image_url
                        product.category_id = category_id
                        product.is_active = is_active
                        existing_meta = (
                            dict(product.metadata_json)
                            if isinstance(product.metadata_json, dict)
                            else {}
                        )
                        existing_meta.update(metadata)
                        product.metadata_json = existing_meta
                        try:
                            flag_modified(product, "metadata_json")
                        except Exception:
                            pass
                        products_updated += 1

                    for ch_k, ch_vals in _extract_item_channel_names(item).items():
                        pending_channel_names[(sku_code, ch_k)] = ch_vals

                    # Seed missing StoreInventory rows only (do NOT overwrite existing Arito stock from Poppies).
                    tthh_info = item.get("tthh") or {}
                    khoa_rieng_dict = tthh_info.get("khoaRieng") or {}

                    for sc, store_id_val in store_id_by_code.items():
                        is_branch_locked = bool(khoa_rieng_dict.get(sc, False))

                        inv_key = (str(store_id_val), str(product.id))
                        store_inv = inv_cache.get(inv_key)

                        if not store_inv:
                            default_safety = round(
                                2.0 * normalize_conversion_rate(getattr(product, "conversion_rate", 1.0)),
                                4,
                            )
                            store_inv = StoreInventory(
                                store_id=store_id_val,
                                product_id=product.id,
                                sku=product.sku,
                                total_stock=0.0,
                                reserved_stock=0.0,
                                available_stock=0.0,
                                safety_stock=default_safety,
                                is_out_of_stock=True,
                                last_synced_at=datetime.now(timezone.utc),
                            )
                            db.add(store_inv)
                            inv_cache[inv_key] = store_inv
                            inventories_updated += 1
                        elif is_branch_locked or not is_active:
                            if float(store_inv.available_stock or 0.0) > 0.0 or not store_inv.is_out_of_stock:
                                store_inv.available_stock = 0.0
                                store_inv.is_out_of_stock = True
                                store_inv.last_synced_at = datetime.now(timezone.utc)
                                inventories_updated += 1

                if pending_channel_names:
                    page_ch_updated, _ = await self._apply_channel_name_updates_to_mappings(
                        db=db,
                        prod_by_sku=prod_cache,
                        updates=pending_channel_names,
                    )
                    channel_names_updated += page_ch_updated

                await db.commit()
                logger.info(
                    f"Committed Poppies batch: status={sf}, offset={batch_offset}, items={len(items)}, "
                    f"total_fetched={total_fetched}/{total_available}"
                )

                raw_total = snap_res.get("total")
                has_explicit_total = raw_total is not None and int(raw_total) > 0
                reached_total = has_explicit_total and (current_offset + len(items)) >= int(raw_total)
                reached_short_page = (not has_explicit_total) and (len(items) < limit)
                next_offset = current_offset + len(items)

                # Free page ORM objects before pulling the next page
                prod_cache.clear()
                inv_cache.clear()
                pending_channel_names.clear()
                if fetch_all:
                    try:
                        db.expunge_all()
                    except Exception:
                        pass
                    gc.collect()

                if (
                    not fetch_all
                    or page_count >= max_pages
                    or reached_total
                    or reached_short_page
                ):
                    break

                current_offset = next_offset
            if page_count >= max_pages:
                break

        unique_price_conv_changed = list(dict.fromkeys(price_or_conv_changed_skus))
        propagated_channels: List[str] = []
        if unique_price_conv_changed and auto_propagate:
            logger.info(
                f"Poppies Master Data sync detected {len(unique_price_conv_changed)} SKUs with changed "
                f"base_price or conversion_rate -> auto-propagating to external channels."
            )
            try:
                from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

                haravan_inventory_sync_service.schedule_debounced_skus(unique_price_conv_changed)
            except Exception:
                pass
            for ext_ch in ("GRAB", "SHOPEEFOOD", "SHOPEEMART"):
                try:
                    if len(unique_price_conv_changed) > 200:
                        await propagate_channel_menu_to_external_channel(
                            db=db, raw_channel_code=ext_ch, branch_code=None
                        )
                    else:
                        await propagate_skus_to_external_channel(
                            db=db,
                            raw_channel_code=ext_ch,
                            skus=unique_price_conv_changed,
                            branch_code=None,
                        )
                    propagated_channels.append(ext_ch)
                except Exception as prop_ex:
                    logger.warning(
                        f"Auto-propagate after master data price/conversion_rate change failed on {ext_ch}: {prop_ex}"
                    )

        elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
        result_summary = {
            "success": True,
            "branch_code": branch_code,
            "status_filter": status_filter,
            "total_fetched": total_fetched,
            "products_created": products_created,
            "products_updated": products_updated,
            "price_or_conv_changed": len(unique_price_conv_changed),
            "propagated_channels": propagated_channels,
            "categories_created": categories_created,
            "inventories_updated": inventories_updated,
            "channel_names_updated": channel_names_updated,
            "elapsed_seconds": round(elapsed, 2),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        logger.info(f"Completed Poppies Master Data sync: {result_summary}")
        return result_summary

    async def _log_arito_stock_error_isolated(
        self,
        *,
        db: AsyncSession,
        message: str,
        store_code: Optional[str],
        target_branches: List[str],
    ) -> None:
        """Record ARITO_STOCK_SYNC_ERROR in an isolated session when on a real DB engine."""
        if not isinstance(getattr(db, "bind", None), AsyncEngine):
            return
        try:
            async with AsyncSessionLocal() as err_db:
                await error_service.log_error(
                    db=err_db,
                    error_code="ARITO_STOCK_SYNC_ERROR",
                    message=message,
                    severity=ErrorSeverity.ERROR,
                    module="INVENTORY",
                    endpoint="arito:dbo.cttk",
                    http_method="SQL",
                    request_payload={
                        "store_code": store_code,
                        "target_branches": target_branches,
                    },
                )
        except Exception as log_ex:
            logger.warning("Could not log ARITO_STOCK_SYNC_ERROR: %s", log_ex)

    async def _resolve_arito_stock_error_isolated(self, *, db: AsyncSession) -> None:
        """Auto-resolve ARITO_STOCK_SYNC_ERROR after a successful Arito SQL stock sync."""
        if not isinstance(getattr(db, "bind", None), AsyncEngine):
            return
        try:
            async with AsyncSessionLocal() as err_db:
                await error_service.auto_resolve_by_code(
                    db=err_db,
                    module="INVENTORY",
                    error_code="ARITO_STOCK_SYNC_ERROR",
                    resolution_notes="Đồng bộ tồn kho trực tiếp từ Arito SQL Server (dbo.cttk) đã khôi phục thành công.",
                )
                await err_db.commit()
        except Exception as res_ex:
            logger.warning("Could not auto-resolve ARITO_STOCK_SYNC_ERROR: %s", res_ex)

    async def sync_stock_cttk_realtime(
        self,
        db: AsyncSession,
        store_code: Optional[str] = None,
        create_missing_inventories: bool = False,
        batch_size: int = 5000,
    ) -> Dict[str, Any]:
        """
        Single-Source-of-Truth real-time stock synchronization directly from Arito SQL Server
        (`dbo.cttk WITH (NOLOCK)`). Strictly FAIL-CLOSED: if Arito SQL is unreachable, returns
        an error, or returns an unexpectedly empty snapshot, existing `store_inventories` rows
        are preserved untouched (no fallback to Poppies CTTK, no accidental zeroing).
        """
        start_time = datetime.now(timezone.utc)
        logger.info(f"Starting Arito direct CTTK stock sync for store={store_code}")

        stores_stmt = select(Store).order_by(Store.code)
        stores_res = await db.execute(stores_stmt)
        all_stores = stores_res.scalars().all()
        store_map_by_code: Dict[str, Store] = {s.code: s for s in all_stores}
        store_code_by_id: Dict[str, str] = {str(s.id): s.code for s in all_stores}

        if store_code:
            clean_sc = str(store_code).strip()
            target_branch_codes = [clean_sc] if clean_sc else []
        else:
            target_branch_codes = [s.code for s in all_stores if getattr(s, "is_active", True)]
            if not target_branch_codes:
                target_branch_codes = list(store_map_by_code.keys())

        if not target_branch_codes:
            elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
            return {
                "success": True,
                "source": "ARITO_DIRECT",
                "fail_closed": False,
                "store_code": store_code,
                "total_cttk_records": 0,
                "inventories_updated": 0,
                "availability_changed_skus": [],
                "quantity_changed_skus": [],
                "elapsed_seconds": round(elapsed, 2),
            }

        # Read Arito SQL Server (dbo.cttk WITH (NOLOCK)) — FAIL-CLOSED on any error.
        try:
            global_sums = await self.arito_sql_client.fetch_stock_by_branches(
                branch_codes=target_branch_codes,
                skus=None,
            )
        except AritoSQLError as exc:
            err_msg = str(exc)
            logger.error("FAIL-CLOSED: Arito SQL stock sync failed (store=%s): %s", store_code, err_msg)
            await self._log_arito_stock_error_isolated(
                db=db,
                message=f"Đồng bộ tồn kho UMP (Arito Direct) bị dừng an toàn (Fail-Closed): {err_msg}",
                store_code=store_code,
                target_branches=target_branch_codes,
            )
            elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
            return {
                "success": False,
                "source": "ARITO_DIRECT",
                "fail_closed": True,
                "store_code": store_code,
                "error": err_msg,
                "total_cttk_records": 0,
                "inventories_updated": 0,
                "availability_changed_skus": [],
                "quantity_changed_skus": [],
                "elapsed_seconds": round(elapsed, 2),
            }

        total_records_processed = len(global_sums)
        if not global_sums:
            err_msg = (
                f"Arito SQL trả về 0 dòng tồn kho cho chi nhánh {target_branch_codes} "
                "(Fail-Closed: giữ nguyên tồn kho hiện tại)."
            )
            logger.warning("FAIL-CLOSED: %s", err_msg)
            await self._log_arito_stock_error_isolated(
                db=db,
                message=err_msg,
                store_code=store_code,
                target_branches=target_branch_codes,
            )
            elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
            return {
                "success": False,
                "source": "ARITO_DIRECT",
                "fail_closed": True,
                "store_code": store_code,
                "error": err_msg,
                "total_cttk_records": 0,
                "inventories_updated": 0,
                "availability_changed_skus": [],
                "quantity_changed_skus": [],
                "elapsed_seconds": round(elapsed, 2),
            }

        affected_skus = list({sku for (sku, _sc) in global_sums.keys()})
        target_store_ids = [
            store_map_by_code[sc].id
            for sc in target_branch_codes
            if sc in store_map_by_code
        ]

        prod_by_sku: Dict[str, Product] = {}
        if create_missing_inventories and affected_skus:
            for idx in range(0, len(affected_skus), 10000):
                sku_chunk = affected_skus[idx : idx + 10000]
                prod_res = await db.execute(
                    select(Product)
                    .where(Product.sku.in_(sku_chunk))
                    .options(
                        defer(Product.metadata_json),
                        defer(Product.description),
                        defer(Product.image_url),
                    )
                )
                for p in prod_res.scalars().all():
                    prod_by_sku[p.sku] = p

        inv_by_store_sku: Dict[Tuple[str, str], StoreInventory] = {}
        is_real_engine = isinstance(getattr(db, "bind", None), AsyncEngine)
        if target_store_ids and affected_skus:
            for idx in range(0, len(affected_skus), 10000):
                sku_chunk = affected_skus[idx : idx + 10000]
                where_clause = (
                    or_(StoreInventory.sku.in_(sku_chunk), StoreInventory.total_stock > 0)
                    if (is_real_engine and idx == 0)
                    else StoreInventory.sku.in_(sku_chunk)
                )
                inv_res = await db.execute(
                    select(StoreInventory)
                    .where(
                        StoreInventory.store_id.in_(target_store_ids),
                        where_clause,
                    )
                    .order_by(StoreInventory.store_id, StoreInventory.sku)
                    .with_for_update()
                )
                for i in inv_res.scalars().all():
                    inv_by_store_sku[(str(i.store_id), i.sku)] = i

        now_utc = datetime.now(timezone.utc)
        stock_updated_count = 0
        availability_changed_skus: List[str] = []
        seen_changed_skus = set()
        quantity_changed_skus: List[str] = []
        seen_qty_changed_skus = set()

        for (sku, sc), total_sl in global_sums.items():
            store_obj = store_map_by_code.get(sc)
            if not store_obj:
                continue

            inv = inv_by_store_sku.get((str(store_obj.id), sku))
            if inv:
                prev_oos = bool(inv.is_out_of_stock)
                prev_avail = float(inv.available_stock or 0.0)
                new_total = max(0.0, float(total_sl or 0.0))
                new_avail = InventoryService.compute_available_stock(
                    new_total,
                    float(inv.reserved_stock or 0.0),
                    float(inv.safety_stock or 0.0),
                )
                new_oos = new_avail <= 0.0
                if (
                    abs(new_total - float(inv.total_stock or 0.0)) >= 0.001
                    or abs(new_avail - prev_avail) >= 0.001
                    or new_oos != prev_oos
                ):
                    inv.total_stock = new_total
                    inv.available_stock = new_avail
                    inv.is_out_of_stock = new_oos
                    inv.last_synced_at = now_utc
                    stock_updated_count += 1
                    if sku not in seen_qty_changed_skus:
                        seen_qty_changed_skus.add(sku)
                        quantity_changed_skus.append(sku)
                    if (new_oos != prev_oos or abs(new_avail - prev_avail) >= 1.0) and sku not in seen_changed_skus:
                        seen_changed_skus.add(sku)
                        availability_changed_skus.append(sku)
            elif create_missing_inventories and sku in prod_by_sku:
                p_obj = prod_by_sku[sku]
                new_total = max(0.0, float(total_sl or 0.0))
                safety = round(2.0 * normalize_conversion_rate(getattr(p_obj, "conversion_rate", 1.0)), 4)
                avail = InventoryService.compute_available_stock(new_total, 0.0, safety)
                new_inv = StoreInventory(
                    store_id=store_obj.id,
                    product_id=p_obj.id,
                    sku=sku,
                    total_stock=new_total,
                    reserved_stock=0.0,
                    available_stock=avail,
                    safety_stock=safety,
                    is_out_of_stock=(avail <= 0.0),
                    last_synced_at=now_utc,
                )
                db.add(new_inv)
                inv_by_store_sku[(str(store_obj.id), sku)] = new_inv
                stock_updated_count += 1
                if sku not in seen_qty_changed_skus:
                    seen_qty_changed_skus.add(sku)
                    quantity_changed_skus.append(sku)

        # Reconcile SKUs that previously had positive stock in DB but disappeared from Arito dbo.cttk.
        # Virtual Poppies Kit/SO SKUs (281-284) derive stock from component SKUs below, never zero them here.
        for (st_id_str, sku), inv in inv_by_store_sku.items():
            sc = store_code_by_id.get(st_id_str)
            if not sc or (sku, sc) in global_sums or classify_kit_prefix(sku) is not None:
                continue
            prev_total = float(inv.total_stock or 0.0)
            prev_avail = float(inv.available_stock or 0.0)
            prev_oos = bool(inv.is_out_of_stock)
            if prev_total <= 0.0 and prev_avail <= 0.0 and prev_oos:
                continue
            inv.total_stock = 0.0
            inv.available_stock = 0.0
            inv.is_out_of_stock = True
            inv.last_synced_at = now_utc
            stock_updated_count += 1
            if sku not in seen_qty_changed_skus:
                seen_qty_changed_skus.add(sku)
                quantity_changed_skus.append(sku)
            if (not prev_oos or prev_avail >= 1.0) and sku not in seen_changed_skus:
                seen_changed_skus.add(sku)
                availability_changed_skus.append(sku)

        if stock_updated_count > 0:
            await db.commit()

        # Recalculate derived Poppies Kit/SO (`281`-`284`) inventories from updated component SKUs
        kit_recalc_updated = 0
        try:
            kit_recalc = await poppies_kit_service.recalculate_kits_stock(
                db=db,
                store_ids=target_store_ids,
                changed_component_skus=quantity_changed_skus if (quantity_changed_skus and not create_missing_inventories) else None,
            )
            kit_recalc_updated = int(kit_recalc.get("inventories_updated", 0))
            if kit_recalc_updated > 0:
                await db.commit()
            for mp_kit_sku in kit_recalc.get("marketplace_eligible_changed_skus") or []:
                if mp_kit_sku not in seen_qty_changed_skus:
                    seen_qty_changed_skus.add(mp_kit_sku)
                    quantity_changed_skus.append(mp_kit_sku)
                if mp_kit_sku not in seen_changed_skus:
                    seen_changed_skus.add(mp_kit_sku)
                    availability_changed_skus.append(mp_kit_sku)
        except Exception as kit_ex:
            logger.warning(f"Bỏ qua tính lại tồn kho Kit sau đồng bộ CTTK (non-blocking): {kit_ex}")

        await self._resolve_arito_stock_error_isolated(db=db)

        if quantity_changed_skus:
            try:
                from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

                haravan_inventory_sync_service.schedule_debounced_skus(quantity_changed_skus)
            except Exception:
                pass

        elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
        return {
            "success": True,
            "source": "ARITO_DIRECT",
            "fail_closed": False,
            "store_code": store_code,
            "total_cttk_records": total_records_processed,
            "inventories_updated": stock_updated_count + kit_recalc_updated,
            "kit_inventories_updated": kit_recalc_updated,
            "availability_changed_skus": availability_changed_skus,
            "quantity_changed_skus": quantity_changed_skus,
            "elapsed_seconds": round(elapsed, 2),
        }

    async def _apply_channel_name_updates_to_mappings(
        self,
        db: AsyncSession,
        prod_by_sku: Dict[str, Product],
        updates: Dict[Tuple[str, str], Tuple[Optional[str], Optional[str], str]],
    ) -> Tuple[int, Dict[str, List[str]]]:
        """Upsert `custom_name_vi` / `custom_name_en` on ChannelProductMapping while preserving price & enablement."""
        if not updates or not prod_by_sku:
            return 0, {}

        target_channels = list(dict.fromkeys(ch for _, ch in updates.keys()))
        channel_cache: Dict[str, Channel] = {}
        if target_channels:
            ch_res = await db.execute(select(Channel).where(Channel.code.in_(target_channels)))
            for ch in ch_res.scalars().all():
                if ch.code:
                    channel_cache[ch.code.upper()] = ch
        for canon_ch in target_channels:
            if canon_ch not in channel_cache:
                channel_cache[canon_ch] = await self._get_or_create_channel(db, canon_ch)

        prod_ids = [str(p.id) for p in prod_by_sku.values()]
        chan_ids = [str(c.id) for c in channel_cache.values()]
        existing_mappings: Dict[Tuple[str, str], ChannelProductMapping] = {}
        if prod_ids and chan_ids:
            m_res = await db.execute(
                select(ChannelProductMapping).where(
                    ChannelProductMapping.product_id.in_(prod_ids),
                    ChannelProductMapping.channel_id.in_(chan_ids),
                )
            )
            for m in m_res.scalars().all():
                existing_mappings[(str(m.product_id), str(m.channel_id))] = m

        updated_count = 0
        changed_by_channel: Dict[str, List[str]] = {}
        for (sku, canon_ch), (vi_val, en_val, action) in updates.items():
            prod = prod_by_sku.get(sku)
            ch_obj = channel_cache.get(canon_ch)
            if not prod or not ch_obj:
                continue

            pair_key = (str(prod.id), str(ch_obj.id))
            mapping = existing_mappings.get(pair_key)
            is_reset = (action == "RESET") or (vi_val is None and en_val is None)
            target_vi = None if is_reset else normalize_optional_channel_name(vi_val)
            target_en = None if is_reset else normalize_optional_channel_name(en_val)

            if mapping is None:
                if is_reset:
                    continue
                mapping = ChannelProductMapping(
                    product_id=prod.id,
                    channel_id=ch_obj.id,
                    custom_price=None,
                    custom_name_vi=target_vi,
                    custom_name_en=target_en,
                    is_enabled=bool(prod.is_active),
                )
                db.add(mapping)
                existing_mappings[pair_key] = mapping
                updated_count += 1
                changed_by_channel.setdefault(canon_ch, []).append(sku)
            elif mapping.custom_name_vi != target_vi or mapping.custom_name_en != target_en:
                mapping.custom_name_vi = target_vi
                mapping.custom_name_en = target_en
                updated_count += 1
                changed_by_channel.setdefault(canon_ch, []).append(sku)

        return updated_count, changed_by_channel

    async def sync_channel_names_from_poppies(
        self,
        db: AsyncSession,
        channel_code: Optional[str] = None,
        skus: Optional[List[str]] = None,
        since: Optional[str] = None,
        only_custom: bool = True,
        auto_propagate: bool = False,
    ) -> Dict[str, Any]:
        """Pull bilingual channel names from `GET /api/v1/ump/channel-names` and apply to local mappings."""
        pulled_items: List[Dict[str, Any]] = []
        offset = 0
        limit = 500
        norm_filter_ch = normalize_channel_code(channel_code) if channel_code else None
        for _ in range(50):
            resp = await self.client.get_channel_names(
                channel_code=norm_filter_ch,
                skus=skus,
                since=since,
                only_custom=only_custom,
                limit=limit,
                offset=offset,
            )
            batch = resp.get("items") or resp.get("channel_names") or []
            if not isinstance(batch, list) or not batch:
                break
            pulled_items.extend(batch)
            total = int(resp.get("total") or 0)
            offset += len(batch)
            if len(batch) < limit or (total > 0 and offset >= total):
                break

        updates: Dict[Tuple[str, str], Tuple[Optional[str], Optional[str], str]] = {}
        for row in pulled_items:
            if not isinstance(row, dict):
                continue
            sku_val = str(row.get("sku") or row.get("skuCode") or "").strip()
            if not sku_val:
                continue
            raw_ch = str(row.get("channelCode") or row.get("channel_code") or "").strip()
            if not raw_ch or not is_valid_channel_code(raw_ch):
                continue
            canon_ch = normalize_channel_code(raw_ch)
            vi_v = normalize_optional_channel_name(
                row.get("customNameVi") if "customNameVi" in row else row.get("custom_name_vi")
            )
            en_v = normalize_optional_channel_name(
                row.get("customNameEn") if "customNameEn" in row else row.get("custom_name_en")
            )
            act_v = "RESET" if (vi_v is None and en_v is None) else "UPDATE"
            updates[(sku_val, canon_ch)] = (vi_v, en_v, act_v)

        if not updates:
            return {
                "success": True,
                "fetched_count": len(pulled_items),
                "updated_count": 0,
                "external_channel_sync": [],
            }

        target_skus = list(dict.fromkeys(sku for sku, _ in updates.keys()))
        prod_by_sku: Dict[str, Product] = {}
        for idx in range(0, len(target_skus), 1000):
            chunk = target_skus[idx : idx + 1000]
            p_res = await db.execute(select(Product).where(Product.sku.in_(chunk)))
            for p in p_res.scalars().all():
                prod_by_sku[str(p.sku)] = p

        updated_count, changed_by_channel = await self._apply_channel_name_updates_to_mappings(
            db=db,
            prod_by_sku=prod_by_sku,
            updates=updates,
        )
        if updated_count > 0:
            await db.commit()

        ext_sync: List[Dict[str, Any]] = []
        if auto_propagate and changed_by_channel:
            for canon_ch, ch_skus in changed_by_channel.items():
                ext_sync.extend(
                    await propagate_channel_names_to_external_channel(
                        db=db,
                        raw_channel_code=canon_ch,
                        skus=ch_skus,
                    )
                )

        return {
            "success": True,
            "fetched_count": len(pulled_items),
            "updated_count": updated_count,
            "external_channel_sync": ext_sync,
        }

    async def sync_kits_from_poppies(
        self,
        db: AsyncSession,
        *,
        category: str = "POPPIES",
        since: Optional[str] = None,
        include_inactive: bool = False,
        limit: int = 100,
        auto_propagate: bool = True,
    ) -> Dict[str, Any]:
        """Pull Poppies ERP V2 Kit/SO (`281`-`284`) catalog via `GET /api/v1/ump/kits`."""
        return await poppies_kit_service.sync_kits_from_poppies(
            db=db,
            client=self.client,
            category=category,
            since=since,
            include_inactive=include_inactive,
            limit=limit,
            auto_propagate=auto_propagate,
        )

    async def list_local_kits(
        self,
        db: AsyncSession,
        *,
        category: Optional[str] = None,
        include_inactive: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """List synced Poppies Kit/SO (`281`-`284`) products in local UMP catalog."""
        return await poppies_kit_service.list_local_kits(
            db=db,
            category=category,
            include_inactive=include_inactive,
            limit=limit,
            offset=offset,
        )


poppies_service = PoppiesMasterDataSyncService()
