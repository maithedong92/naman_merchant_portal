"""
Real-Time Outbound Propagation from Poppies ERP Channel Governance to External Platform Adapters
(`GRAB` -> GrabMart, `SHOPEEFOOD` -> ShopeeFood, `SHOPEE` -> ShopeeMart).
"""

import asyncio
import inspect
import logging
import math
from typing import Any, Dict, List, Optional, Set, Tuple
from sqlalchemy import select
from sqlalchemy.exc import InvalidRequestError, PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.product import ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.services.channel_registry import channel_registry
from app.services.poppies_channels import (
    get_canonical_channel_meta,
    get_channel_family_codes,
    normalize_channel_code,
)
from app.services.poppies_kit_service import is_marketplace_blocked_kit

logger = logging.getLogger("naman_portal.poppies_channel_push")

MIN_SAFE_CHANNEL_PRICE_VND: float = 1000.0
MENU_SYNC_DEBOUNCE_SECONDS: float = 20.0
MAX_MENU_DEBOUNCE_DEFERRALS: int = 6

_DEBOUNCED_MENU_SYNC_TASKS: Dict[Tuple[str, str], asyncio.Task] = {}
_DEBOUNCED_MENU_SYNC_DIRTY: Set[Tuple[str, str]] = set()


def normalize_conversion_rate(val: Any) -> float:
    """
    Normalize a SKU conversion rate to a positive finite float (4 decimal places).
    Falls back safely to 1.0 for None, bool, non-numeric, NaN/Inf, or <= 0 values.
    """
    if val is None or isinstance(val, bool):
        return 1.0
    try:
        num = float(val)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(num) or num <= 0.0:
        return 1.0
    rounded = round(num, 4)
    return rounded if rounded > 0.0 else 1.0


def normalize_optional_channel_name(val: Any, max_len: int = 255) -> Optional[str]:
    """Return trimmed non-empty string up to `max_len`, or None when unset/blank."""
    if val is None or isinstance(val, bool):
        return None
    cleaned = str(val).strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def resolve_channel_product_names(
    product: Any, mapping: Optional[Any] = None
) -> Tuple[str, Optional[str]]:
    """
    Resolve `(effective_name_vi, effective_name_en)` for a channel listing.
    Precedence: `mapping.custom_name_vi -> product.name (erpName) -> product.sku`,
    plus optional `mapping.custom_name_en`.
    """
    erp_name = normalize_optional_channel_name(getattr(product, "name", None))
    sku = str(getattr(product, "sku", "") or "").strip()
    custom_vi = normalize_optional_channel_name(
        getattr(mapping, "custom_name_vi", None) if mapping is not None else None
    )
    custom_en = normalize_optional_channel_name(
        getattr(mapping, "custom_name_en", None) if mapping is not None else None
    )
    effective_vi = custom_vi or erp_name or sku
    return effective_vi, custom_en


def compute_channel_sale_price(erp_price: Any, conversion_rate: Any) -> float:
    """
    Compute channel sale price by multiplying original ERP price by conversion_rate.
    Returns 0.0 if erp_price is missing, non-numeric, non-finite, or <= 0.
    """
    if erp_price is None or isinstance(erp_price, bool):
        return 0.0
    try:
        base = float(erp_price or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(base) or base <= 0.0:
        return 0.0
    return round(base * normalize_conversion_rate(conversion_rate), 2)


def compute_channel_sellable_stock(available_stock: Any, conversion_rate: Any) -> int:
    """
    Convert physical store stock (in ERP base unit, e.g. KG) into sellable channel
    packs (`floor(available_stock / conversion_rate)`). Returns 0 for invalid or <= 0 inputs.
    """
    if available_stock is None or isinstance(available_stock, bool):
        return 0
    try:
        avail = float(available_stock)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(avail) or avail <= 0.0:
        return 0
    rate = normalize_conversion_rate(conversion_rate)
    # Epsilon avoids float representation underflow such as 0.3 / 0.1 == 2.9999999999999996
    return max(0, int(math.floor((avail / rate) + 1e-9)))


def is_anomalous_channel_price(
    eff_price: Any,
    raw_erp_price: Any = None,
    conversion_rate: Any = 1.0,
) -> Tuple[bool, Optional[str]]:
    """
    Detect dangerously low outbound channel prices (< MIN_SAFE_CHANNEL_PRICE_VND).
    Returns `(True, reason)` when positive effective price falls below floor.
    """
    if eff_price is None or isinstance(eff_price, bool):
        return False, None
    try:
        eff = float(eff_price)
    except (TypeError, ValueError):
        return False, None
    if not math.isfinite(eff) or eff <= 0.0:
        return False, None
    if eff >= MIN_SAFE_CHANNEL_PRICE_VND:
        return False, None

    raw_p = 0.0
    if raw_erp_price is not None and not isinstance(raw_erp_price, bool):
        try:
            parsed_raw = float(raw_erp_price)
            if math.isfinite(parsed_raw):
                raw_p = parsed_raw
        except (TypeError, ValueError):
            raw_p = 0.0

    if raw_p >= 5000.0 and normalize_conversion_rate(conversion_rate) < 1.0:
        return True, "conversion_rate_price_floor"
    return True, "below_min_channel_price"


async def log_price_anomalies_blocked(
    db: Any,
    module: str,
    endpoint: str,
    http_method: str,
    anomalies: List[Dict[str, Any]],
    store_id: Optional[str] = None,
    log_fn: Any = None,
) -> None:
    """Record a non-blocking PRICE_ANOMALY_BLOCKED incident in operational logs for admin visibility."""
    if not anomalies or db is None:
        return
    try:
        from app.models.operational_error import ErrorSeverity

        target_log_fn = log_fn
        if target_log_fn is None:
            from app.services.error_service import error_service

            target_log_fn = error_service.log_error

        sample = anomalies[:5]
        skus_preview = ", ".join(str(a.get("sku") or "") for a in sample)
        store_hint = f" (Store {store_id})" if store_id else ""
        msg = (
            f"Chặn đẩy {len(anomalies)} SKU có giá bất thường (< {int(MIN_SAFE_CHANNEL_PRICE_VND):,}đ) "
            f"lên {module}{store_hint}: {skus_preview}"
        )
        res = target_log_fn(
            db=db,
            error_code="PRICE_ANOMALY_BLOCKED",
            message=msg,
            severity=ErrorSeverity.WARNING,
            module=module,
            endpoint=endpoint,
            http_method=http_method,
            request_payload={"count": len(anomalies), "samples": sample},
        )
        if inspect.isawaitable(res):
            await res
    except Exception as log_ex:
        logger.warning(f"Không thể ghi log PRICE_ANOMALY_BLOCKED ({module}): {log_ex}")


async def _safe_execute(db: Any, stmt: Any) -> Any:
    """Execute a SQLAlchemy select safely, recovering once from invalidated transactions."""
    try:
        return await db.execute(stmt)
    except (StopAsyncIteration, StopIteration):
        return None
    except (PendingRollbackError, InvalidRequestError) as tx_err:
        err_l = str(tx_err).lower()
        if "rolled back" in err_l or "invalid transaction" in err_l or isinstance(tx_err, PendingRollbackError):
            if hasattr(db, "rollback"):
                try:
                    await db.rollback()
                except Exception:
                    pass
            return await db.execute(stmt)
        raise


async def _extract_orm_scalars(db_res: Any, expected_type: type) -> List[Any]:
    """
    Safely extract real SQLAlchemy ORM instances from a `db.execute(...)` result.
    Returns `[]` cleanly when `db` is an unconfigured `AsyncMock`/`MagicMock` in unit tests.
    """
    if db_res is None or not hasattr(db_res, "scalars"):
        return []
    try:
        scalars_obj = db_res.scalars()
        if inspect.iscoroutine(scalars_obj):
            scalars_obj = await scalars_obj
        if scalars_obj is None or not hasattr(scalars_obj, "all"):
            return []
        raw_items = scalars_obj.all()
        if inspect.iscoroutine(raw_items):
            raw_items = await raw_items
        if not isinstance(raw_items, (list, tuple, set)):
            return []
        return [item for item in raw_items if isinstance(item, expected_type)]
    except Exception:
        return []


def _get_Extended_family_codes(canonical_code: str) -> List[str]:
    """Return ordered list `[canonical_code, *aliases, adapter_code]` without duplicates."""
    family = list(get_channel_family_codes(canonical_code))
    adapter = channel_registry.get(canonical_code)
    if adapter:
        adp_code = adapter.channel_code.upper()
        if adp_code not in family:
            family.append(adp_code)
    return family


async def load_channel_governance_for_products(
    db: Optional[AsyncSession],
    raw_channel_code: str,
    product_ids: Optional[List[str]] = None,
) -> Tuple[bool, bool, Dict[str, ChannelProductMapping]]:
    """
    Load `(is_channel_active, has_partner_pricing, mapping_by_product_id)` for a channel.
    Enforces:
    - Section 2.2: Canonical channel `is_active = False` overrides any active legacy alias.
    - Section 3.1: `has_partner_pricing` determines whether `custom_price` or `STORE` base_price applies.
    """
    canon_code = normalize_channel_code(raw_channel_code)
    meta = get_canonical_channel_meta(canon_code) or {}
    default_active = bool(meta.get("is_active", True))
    default_hpp = bool(meta.get("has_partner_pricing", False))

    if db is None:
        return default_active, default_hpp, {}

    family_codes = _get_Extended_family_codes(canon_code)
    ch_stmt = select(Channel).where(Channel.code.in_(family_codes))
    ch_rows = await _extract_orm_scalars(await _safe_execute(db, ch_stmt), Channel)
    if not ch_rows:
        return default_active, default_hpp, {}

    ch_by_code: Dict[str, Channel] = {c.code.upper(): c for c in ch_rows if c.code}
    ch_by_id: Dict[str, Channel] = {str(c.id): c for c in ch_rows if c.id}

    canon_ch = ch_by_code.get(canon_code)
    if canon_ch is not None:
        is_channel_active = bool(canon_ch.is_active)
        ch_cfg = canon_ch.config or {}
    else:
        alias_chs = [ch_by_code[c] for c in family_codes[1:] if c in ch_by_code]
        is_channel_active = (
            any(bool(c.is_active) for c in alias_chs) if alias_chs else default_active
        )
        ch_cfg = (alias_chs[0].config or {}) if alias_chs else {}

    has_partner_pricing = bool(ch_cfg.get("has_partner_pricing", default_hpp))

    if product_ids is not None and len(product_ids) == 0:
        return is_channel_active, has_partner_pricing, {}

    map_stmt = (
        select(ChannelProductMapping)
        .options(defer(ChannelProductMapping.channel_sync_payload))
        .where(ChannelProductMapping.channel_id.in_(list(ch_by_id.keys())))
    )
    filter_set: Optional[Set[str]] = None
    if product_ids:
        if len(product_ids) <= 5000:
            map_stmt = map_stmt.where(ChannelProductMapping.product_id.in_(product_ids))
        else:
            filter_set = set(product_ids)

    map_rows = await _extract_orm_scalars(await _safe_execute(db, map_stmt), ChannelProductMapping)

    # Prefer Canonical channel mapping over alias channel mapping per product_id
    mapping_by_pid: Dict[str, ChannelProductMapping] = {}
    for m in map_rows:
        pid = str(m.product_id)
        if filter_set is not None and pid not in filter_set:
            continue
        ch_obj = ch_by_id.get(str(m.channel_id))
        is_canon_map = bool(ch_obj and ch_obj.code and ch_obj.code.upper() == canon_code)
        if pid not in mapping_by_pid or is_canon_map:
            mapping_by_pid[pid] = m

    return is_channel_active, has_partner_pricing, mapping_by_pid


async def apply_channel_governance_to_stock_items(
    db: Optional[AsyncSession],
    raw_channel_code: str,
    stock_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Enforce Poppies ERP channel publish (`is_enabled`, `Channel.is_active`) and `custom_price`
    on outbound `stock_items` before sending to GrabMart / ShopeeFood / ShopeeMart.
    Prevents routine store stock syncs from accidentally reopening banned/unpublished SKUs.
    """
    if db is None or not stock_items:
        return stock_items

    skus = [str(it.get("sku") or "").strip() for it in stock_items if it.get("sku")]
    if not skus:
        return stock_items

    unique_skus = list(dict.fromkeys(skus))
    prods: List[Product] = []
    for chunk_start in range(0, len(unique_skus), 1000):
        sku_chunk = unique_skus[chunk_start : chunk_start + 1000]
        prod_stmt = select(Product).where(Product.sku.in_(sku_chunk))
        chunk_prods = await _extract_orm_scalars(await _safe_execute(db, prod_stmt), Product)
        if chunk_prods:
            prods.extend(chunk_prods)
    if not prods:
        return stock_items

    prod_by_sku: Dict[str, Product] = {p.sku: p for p in prods}
    is_ch_active, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
        db=db,
        raw_channel_code=raw_channel_code,
        product_ids=[str(p.id) for p in prods],
    )

    adjusted: List[Dict[str, Any]] = []
    for raw_item in stock_items:
        item = dict(raw_item)
        already_converted = bool(item.pop("_price_conversion_applied", False))
        already_stock_converted = bool(item.pop("_stock_conversion_applied", False))
        existing_anomaly = item.pop("_price_anomaly", None)

        sku_str = str(item.get("sku") or "").strip()
        prod = prod_by_sku.get(sku_str)
        if not prod:
            if isinstance(existing_anomaly, dict):
                item["_price_anomaly"] = existing_anomaly
            adjusted.append(item)
            continue

        mapping = map_by_pid.get(str(prod.id))
        if mapping is not None:
            mapped_cid = str(getattr(mapping, "channel_item_id", "") or "").strip()
            if mapped_cid and not str(item.get("channel_item_id") or "").strip():
                item["channel_item_id"] = mapped_cid
        is_sku_published = bool(
            prod.is_active
            and is_ch_active
            and (mapping.is_enabled if mapping is not None else True)
            and (not is_marketplace_blocked_kit(prod, raw_channel_code))
        )

        conv_rate = normalize_conversion_rate(getattr(prod, "conversion_rate", 1.0))

        if not is_sku_published:
            item["is_out_of_stock"] = True
            item["available_stock"] = 0
            item["price"] = None
            adjusted.append(item)
            continue
        elif item.get("available_stock") is not None and not already_stock_converted:
            sellable_qty = compute_channel_sellable_stock(item["available_stock"], conv_rate)
            item["available_stock"] = sellable_qty
            if sellable_qty <= 0:
                item["is_out_of_stock"] = True
                item["available_stock"] = 0

        has_custom_override = bool(
            has_partner_pricing and mapping and mapping.custom_price is not None and float(mapping.custom_price) > 0
        )
        raw_erp_price = (
            float(mapping.custom_price)
            if has_custom_override
            else float(prod.base_price or 0.0)
        )
        eff_price = compute_channel_sale_price(raw_erp_price, conv_rate)
        if has_custom_override and eff_price > 0:
            item["price"] = eff_price
        elif item.get("price") is None and eff_price > 0:
            item["price"] = eff_price
        elif item.get("price") is not None and conv_rate != 1.0 and not already_converted:
            item["price"] = compute_channel_sale_price(item["price"], conv_rate)

        anomalous, anomaly_reason = is_anomalous_channel_price(
            item.get("price"), raw_erp_price, conv_rate
        )
        if anomalous:
            blocked_price = float(item["price"])
            item["_price_anomaly"] = {
                "sku": sku_str,
                "blocked_price": blocked_price,
                "raw_erp_price": raw_erp_price,
                "conversion_rate": conv_rate,
                "reason": anomaly_reason,
            }
            item["price"] = None
            logger.warning(
                f"Price Floor Guard ({raw_channel_code}): chặn đẩy giá bất thường {blocked_price}đ "
                f"cho SKU '{sku_str}' (erp={raw_erp_price}, conv={conv_rate}, reason={anomaly_reason})."
            )
            if anomaly_reason == "below_min_channel_price":
                item["is_out_of_stock"] = True
                item["available_stock"] = 0
        elif isinstance(existing_anomaly, dict):
            item["_price_anomaly"] = existing_anomaly

        adjusted.append(item)

    return adjusted


async def propagate_skus_to_external_channel(
    db: Optional[AsyncSession],
    raw_channel_code: str,
    skus: List[str],
    branch_code: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Immediately push SKU publish ON/OFF & effective price changes to the external platform adapter
    (`GRAB` -> GrabMart, `SHOPEEFOOD` -> ShopeeFood, `SHOPEE` -> ShopeeMart) across active mapped stores.
    """
    if db is None or not skus:
        return []

    canon_code = normalize_channel_code(raw_channel_code)
    adapter = channel_registry.get(canon_code)
    if adapter is None:
        return []

    clean_skus = list(dict.fromkeys(str(s).strip() for s in skus if str(s).strip()))
    if not clean_skus:
        return []

    family_codes = _get_Extended_family_codes(canon_code)
    scm_stmt = (
        select(StoreChannelMapping)
        .join(Channel, Channel.id == StoreChannelMapping.channel_id)
        .join(Store, Store.id == StoreChannelMapping.store_id)
        .where(
            StoreChannelMapping.is_active == True,
            Store.is_active == True,
            Channel.code.in_(family_codes),
        )
    )
    if branch_code and branch_code.strip().upper() != "ALL":
        scm_stmt = scm_stmt.where(Store.code == branch_code.strip())

    scm_rows = await _extract_orm_scalars(await _safe_execute(db, scm_stmt), StoreChannelMapping)
    if not scm_rows:
        return []

    # Deduplicate outlets by (store_id, partner_store_id)
    seen_outlets: Set[Tuple[str, str]] = set()
    outlets: List[Tuple[str, str]] = []
    for scm in scm_rows:
        key = (str(scm.store_id), str(scm.partner_store_id))
        if key not in seen_outlets:
            seen_outlets.add(key)
            outlets.append(key)

    prods: List[Product] = []
    for chunk_start in range(0, len(clean_skus), 1000):
        sku_chunk = clean_skus[chunk_start : chunk_start + 1000]
        prod_stmt = select(Product).where(Product.sku.in_(sku_chunk))
        chunk_prods = await _extract_orm_scalars(await _safe_execute(db, prod_stmt), Product)
        if chunk_prods:
            prods.extend(chunk_prods)
    if not prods:
        return []

    # Snapshot plain Python primitives before any adapter.sync_inventory call
    # so a session rollback inside one outlet's adapter never causes MissingGreenlet on the next outlet.
    prod_snapshots: List[Dict[str, Any]] = [
        {
            "id": str(p.id),
            "sku": str(p.sku),
            "is_active": bool(p.is_active),
            "base_price": float(p.base_price or 0.0),
            "conversion_rate": normalize_conversion_rate(getattr(p, "conversion_rate", 1.0)),
            "is_marketplace_blocked": is_marketplace_blocked_kit(p, canon_code),
        }
        for p in prods
    ]
    prod_ids = [ps["id"] for ps in prod_snapshots]
    store_ids = list({st_id for st_id, _ in outlets})

    is_ch_active, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
        db=db,
        raw_channel_code=canon_code,
        product_ids=prod_ids,
    )
    map_snapshots: Dict[str, Dict[str, Any]] = {
        pid: {
            "is_enabled": bool(m.is_enabled),
            "custom_price": float(m.custom_price) if m.custom_price is not None else None,
            "channel_item_id": (
                str(m.channel_item_id).strip()
                if getattr(m, "channel_item_id", None)
                else None
            ),
        }
        for pid, m in map_by_pid.items()
    }

    inv_stmt = select(StoreInventory).where(
        StoreInventory.store_id.in_(store_ids),
        StoreInventory.product_id.in_(prod_ids),
    )
    inv_rows = await _extract_orm_scalars(await _safe_execute(db, inv_stmt), StoreInventory)
    inv_by_store_prod: Dict[Tuple[str, str], Dict[str, Any]] = {
        (str(inv.store_id), str(inv.product_id)): {
            "available_stock": float(inv.available_stock or 0.0),
            "is_out_of_stock": bool(inv.is_out_of_stock),
        }
        for inv in inv_rows
    }

    if adapter.channel_code == "SHOPEEMART" and len(prod_snapshots) <= 20 and hasattr(adapter, "ensure_sku_listed_on_shopee"):
        prod_by_id: Dict[str, Product] = {str(p.id): p for p in prods}
        for ps in prod_snapshots:
            pid = ps["id"]
            mapping = map_snapshots.get(pid)
            is_allowed = bool(
                ps["is_active"]
                and is_ch_active
                and (mapping["is_enabled"] if mapping is not None else True)
                and (not ps.get("is_marketplace_blocked", False))
            )
            raw_erp_price = (
                float(mapping["custom_price"])
                if (has_partner_pricing and mapping and mapping["custom_price"] is not None)
                else ps["base_price"]
            )
            eff_price = compute_channel_sale_price(raw_erp_price, ps["conversion_rate"])
            if not is_allowed or eff_price < MIN_SAFE_CHANNEL_PRICE_VND:
                continue

            prod_obj = prod_by_id.get(pid)
            if prod_obj is None:
                continue

            prod_meta = getattr(prod_obj, "metadata_json", None)
            needs_listing = any(
                str(psid).strip().isdigit()
                and not adapter._resolve_shop_item_id(prod_meta, str(psid).strip())
                for _, psid in outlets
            )
            if not needs_listing:
                continue

            img_url = str(getattr(prod_obj, "image_url", "") or "").strip()
            blocked_img = (
                str(prod_meta.get("shopee_autolist_blocked_image_url") or "").strip()
                if isinstance(prod_meta, dict)
                else ""
            )
            if not img_url or (blocked_img and blocked_img == img_url):
                logger.info(
                    f"Bỏ qua tự động tạo mới SKU '{ps['sku']}' lên ShopeeMart do thiếu ảnh hoặc ảnh đã bị sàn từ chối trước đó."
                )
                continue

            stock_by_store_id: Dict[str, int] = {}
            for st_id, _ in outlets:
                inv = inv_by_store_prod.get((st_id, pid))
                stock_by_store_id[st_id] = (
                    compute_channel_sellable_stock(inv["available_stock"], ps["conversion_rate"])
                    if (inv and not inv["is_out_of_stock"] and inv["available_stock"] > 0)
                    else 0
                )
            try:
                await adapter.ensure_sku_listed_on_shopee(
                    product=prod_obj,
                    db=db,
                    outlet_targets=outlets,
                    effective_price=eff_price,
                    mapping=map_by_pid.get(pid),
                    stock_by_store_id=stock_by_store_id,
                )
            except Exception as list_ex:
                err_low = str(list_ex).lower()
                if any(k in err_low for k in ("image is required", "image is invalid", "not supported")):
                    try:
                        from sqlalchemy.orm.attributes import flag_modified

                        new_meta = dict(prod_meta) if isinstance(prod_meta, dict) else {}
                        new_meta["shopee_autolist_blocked_image_url"] = img_url
                        prod_obj.metadata_json = new_meta
                        flag_modified(prod_obj, "metadata_json")
                        await db.commit()
                    except Exception:
                        pass
                logger.warning(
                    f"Không thể tự động tạo/publish SKU '{ps['sku']}' lên ShopeeMart: {list_ex}"
                )
                try:
                    from app.services.sync_monitor_service import sync_monitor_service

                    await sync_monitor_service.record_sync_event(
                        db=None,
                        channel_code="SHOPEEMART",
                        store_code="ALL",
                        sync_type="AUTOLIST",
                        status="FAILED",
                        sku=ps["sku"],
                        sku_count=1,
                        success_count=0,
                        failed_count=1,
                        trigger_source="POPPIES_CHANNEL_PUSH",
                        summary_message=f"Không thể tự động tạo/publish SKU '{ps['sku']}' lên ShopeeMart",
                        root_cause_detail=str(list_ex),
                        items_sample=[{"sku": ps["sku"], "error_message": str(list_ex)[:300]}],
                        endpoint="/api/v2/product/add_item",
                    )
                except Exception:
                    pass

    sync_summaries: List[Dict[str, Any]] = []
    for store_id, partner_store_id in outlets:
        stock_items: List[Dict[str, Any]] = []
        for ps in prod_snapshots:
            pid = ps["id"]
            mapping = map_snapshots.get(pid)
            is_allowed = bool(
                ps["is_active"]
                and is_ch_active
                and (mapping["is_enabled"] if mapping is not None else True)
                and (not ps.get("is_marketplace_blocked", False))
            )
            inv = inv_by_store_prod.get((store_id, pid))
            phys_avail = (
                inv["available_stock"]
                if (inv and not inv["is_out_of_stock"] and inv["available_stock"] > 0)
                else 0.0
            )
            sellable_stock = (
                compute_channel_sellable_stock(phys_avail, ps["conversion_rate"])
                if is_allowed
                else 0
            )
            eff_oos = (not is_allowed) or (sellable_stock <= 0)
            raw_erp_price = (
                float(mapping["custom_price"])
                if (has_partner_pricing and mapping and mapping["custom_price"] is not None)
                else ps["base_price"]
            )
            eff_price = compute_channel_sale_price(raw_erp_price, ps["conversion_rate"])
            anomalous, anomaly_reason = is_anomalous_channel_price(
                eff_price, raw_erp_price, ps["conversion_rate"]
            )

            stock_entry: Dict[str, Any] = {
                "sku": ps["sku"],
                "available_stock": 0 if (anomalous and anomaly_reason == "below_min_channel_price") else sellable_stock,
                "is_out_of_stock": True if (anomalous and anomaly_reason == "below_min_channel_price") else eff_oos,
                "price": None if (anomalous or eff_price <= 0) else eff_price,
                "_price_conversion_applied": True,
                "_stock_conversion_applied": True,
            }
            if mapping and mapping.get("channel_item_id"):
                stock_entry["channel_item_id"] = mapping["channel_item_id"]
            if anomalous:
                stock_entry["_price_anomaly"] = {
                    "sku": ps["sku"],
                    "blocked_price": eff_price,
                    "raw_erp_price": raw_erp_price,
                    "conversion_rate": ps["conversion_rate"],
                    "reason": anomaly_reason,
                }
            stock_items.append(stock_entry)

        try:
            res = await adapter.sync_inventory(
                store_id=store_id,
                partner_store_id=partner_store_id,
                stock_items=stock_items,
                db=db,
            )
            sync_summaries.append(
                {
                    "channel_code": canon_code,
                    "adapter": adapter.channel_code,
                    "store_id": store_id,
                    "partner_store_id": partner_store_id,
                    "success": res.success,
                    "total_synced": res.total_synced,
                    "message": res.message,
                }
            )
            try:
                from app.services.sync_monitor_service import sync_monitor_service

                # ShopeeMart PRICE-only failures are already recorded as dedicated PRICE events inside adapter
                is_sm_price_only = (
                    adapter.channel_code == "SHOPEEMART"
                    and not res.success
                    and isinstance(res.details, dict)
                    and int(res.details.get("price_errors_count") or 0) > 0
                    and all(" (price): " in str(e) for e in (res.details.get("errors") or []))
                )
                if not is_sm_price_only:
                    await sync_monitor_service.record_sync_event(
                        db=None,
                        channel_code=canon_code,
                        store_code=str(partner_store_id),
                        sync_type="STOCK",
                        status="SUCCESS" if res.success else "FAILED",
                        sku=(stock_items[0]["sku"] if len(stock_items) == 1 else None),
                        sku_count=len(stock_items),
                        success_count=int(res.total_synced or 0),
                        failed_count=0 if res.success else max(1, int(getattr(res, "failed_count", 0) or 1)),
                        trigger_source="POPPIES_CHANNEL_PUSH",
                        summary_message=str(res.message or f"Đồng bộ tồn/giá {canon_code} (store={partner_store_id})"),
                        root_cause_detail=(None if res.success else str(res.message or "")),
                        items_sample=[
                            {"sku": it["sku"], "stock": it.get("available_stock"), "price": it.get("price")}
                            for it in stock_items[:20]
                        ],
                    )
            except Exception:
                pass
        except Exception as ex:
            logger.error(
                f"Lỗi đồng bộ tự động SKU lên kênh {canon_code} (store={partner_store_id}): {ex}"
            )
            try:
                from app.services.sync_monitor_service import sync_monitor_service

                await sync_monitor_service.record_sync_event(
                    db=None,
                    channel_code=canon_code,
                    store_code=str(partner_store_id),
                    sync_type="STOCK",
                    status="FAILED",
                    sku=(stock_items[0]["sku"] if stock_items else None),
                    sku_count=len(stock_items),
                    success_count=0,
                    failed_count=len(stock_items) or 1,
                    trigger_source="POPPIES_CHANNEL_PUSH",
                    summary_message=f"Lỗi đồng bộ SKU lên kênh {canon_code} (store={partner_store_id}): {ex}",
                    root_cause_detail=str(ex),
                    items_sample=[{"sku": it["sku"], "error_message": str(ex)[:300]} for it in stock_items[:20]],
                )
            except Exception:
                pass
            sync_summaries.append(
                {
                    "channel_code": canon_code,
                    "adapter": adapter.channel_code,
                    "store_id": store_id,
                    "partner_store_id": partner_store_id,
                    "success": False,
                    "total_synced": 0,
                    "message": str(ex),
                }
            )

    return sync_summaries


async def _debounced_menu_sync_runner(
    canon_code: str,
    norm_branch: str,
    delay_seconds: float,
) -> None:
    """Wait for a quiet window after burst edits, then run one isolated-session menu sync."""
    key = (canon_code, norm_branch)
    target_branch = None if norm_branch == "ALL" else norm_branch
    try:
        while key in _DEBOUNCED_MENU_SYNC_DIRTY:
            _DEBOUNCED_MENU_SYNC_DIRTY.discard(key)
            for _ in range(MAX_MENU_DEBOUNCE_DEFERRALS):
                if delay_seconds > 0:
                    await asyncio.sleep(delay_seconds)
                if key not in _DEBOUNCED_MENU_SYNC_DIRTY:
                    break
                _DEBOUNCED_MENU_SYNC_DIRTY.discard(key)
            await propagate_channel_menu_to_external_channel(
                db=None,
                raw_channel_code=canon_code,
                branch_code=target_branch,
                use_isolated_sessions=True,
            )
    except asyncio.CancelledError:
        raise
    except Exception as ex:
        logger.error(
            f"Lỗi debounced background menu sync cho kênh {canon_code} (branch={norm_branch}): {ex}"
        )
    finally:
        current = asyncio.current_task()
        if _DEBOUNCED_MENU_SYNC_TASKS.get(key) is current:
            _DEBOUNCED_MENU_SYNC_TASKS.pop(key, None)


def schedule_debounced_menu_sync(
    raw_channel_code: str,
    branch_code: Optional[str] = None,
    delay_seconds: Optional[float] = None,
) -> bool:
    """
    Coalesce burst channel updates into a single deferred background menu sync.
    Returns True if a new debounced task was scheduled, False if coalesced or no loop is active.
    """
    canon_code = normalize_channel_code(raw_channel_code)
    norm_branch = (branch_code or "ALL").strip().upper() or "ALL"
    key = (canon_code, norm_branch)
    _DEBOUNCED_MENU_SYNC_DIRTY.add(key)

    existing = _DEBOUNCED_MENU_SYNC_TASKS.get(key)
    if existing is not None and not existing.done():
        return False

    eff_delay = (
        MENU_SYNC_DEBOUNCE_SECONDS
        if delay_seconds is None
        else max(0.0, float(delay_seconds))
    )
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _DEBOUNCED_MENU_SYNC_DIRTY.discard(key)
        return False

    task = loop.create_task(_debounced_menu_sync_runner(canon_code, norm_branch, eff_delay))
    _DEBOUNCED_MENU_SYNC_TASKS[key] = task
    return True


async def cancel_pending_debounced_menu_syncs() -> None:
    """Cancel and await all pending debounced menu sync background tasks."""
    _DEBOUNCED_MENU_SYNC_DIRTY.clear()
    tasks = list(_DEBOUNCED_MENU_SYNC_TASKS.values())
    _DEBOUNCED_MENU_SYNC_TASKS.clear()
    for t in tasks:
        if not t.done():
            t.cancel()
    for t in tasks:
        if not t.done():
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass


async def propagate_channel_menu_to_external_channel(
    db: Optional[AsyncSession],
    raw_channel_code: str,
    branch_code: Optional[str] = None,
    use_isolated_sessions: bool = False,
) -> List[Dict[str, Any]]:
    """
    Trigger full store menu re-sync on external platform (`GRAB`, `SHOPEEFOOD`, `SHOPEE`)
    when channel-level policy (`is_active` or `has_partner_pricing`) changes.
    """
    if db is None and not use_isolated_sessions:
        return []

    canon_code = normalize_channel_code(raw_channel_code)
    adapter = channel_registry.get(canon_code)
    if adapter is None:
        return []

    family_codes = _get_Extended_family_codes(canon_code)
    scm_stmt = (
        select(StoreChannelMapping)
        .join(Channel, Channel.id == StoreChannelMapping.channel_id)
        .join(Store, Store.id == StoreChannelMapping.store_id)
        .where(
            StoreChannelMapping.is_active == True,
            Store.is_active == True,
            Channel.code.in_(family_codes),
        )
    )
    if branch_code and branch_code.strip().upper() != "ALL":
        scm_stmt = scm_stmt.where(Store.code == branch_code.strip())

    if use_isolated_sessions:
        from app.core.database import AsyncSessionLocal

        async with AsyncSessionLocal() as lookup_db:
            scm_rows = await _extract_orm_scalars(
                await _safe_execute(lookup_db, scm_stmt), StoreChannelMapping
            )
    else:
        scm_rows = await _extract_orm_scalars(
            await _safe_execute(db, scm_stmt), StoreChannelMapping
        )

    seen_outlets: Set[Tuple[str, str]] = set()
    outlet_targets: List[Tuple[str, str]] = []
    for scm in scm_rows:
        target_pair = (str(scm.store_id), str(scm.partner_store_id))
        if target_pair in seen_outlets:
            continue
        seen_outlets.add(target_pair)
        outlet_targets.append(target_pair)

    if not outlet_targets:
        return []

    summaries: List[Dict[str, Any]] = []
    for target_store_id, target_partner_store_id in outlet_targets:
        try:
            if use_isolated_sessions:
                from app.core.database import AsyncSessionLocal

                async with AsyncSessionLocal() as outlet_db:
                    res = await adapter.sync_menu(
                        store_id=target_store_id,
                        partner_store_id=target_partner_store_id,
                        db=outlet_db,
                    )
                    if outlet_db.in_transaction():
                        if outlet_db.is_active:
                            await outlet_db.commit()
                        else:
                            await outlet_db.rollback()
            else:
                res = await adapter.sync_menu(
                    store_id=target_store_id,
                    partner_store_id=target_partner_store_id,
                    db=db,
                )
                if db is not None and not getattr(db, "is_active", True) and hasattr(db, "rollback"):
                    try:
                        await db.rollback()
                    except Exception:
                        pass
            summaries.append(
                {
                    "channel_code": canon_code,
                    "adapter": adapter.channel_code,
                    "store_id": target_store_id,
                    "partner_store_id": target_partner_store_id,
                    "success": res.success,
                    "total_synced": res.total_synced,
                    "message": res.message,
                }
            )
            try:
                from app.services.sync_monitor_service import sync_monitor_service

                await sync_monitor_service.record_sync_event(
                    db=None,
                    channel_code=canon_code,
                    store_code=str(target_partner_store_id),
                    sync_type="MENU",
                    status="SUCCESS" if res.success else "FAILED",
                    sku_count=int(res.total_synced or 0),
                    success_count=int(res.total_synced or 0) if res.success else 0,
                    failed_count=0 if res.success else max(1, int(getattr(res, "failed_count", 0) or 1)),
                    trigger_source="POPPIES_MENU_PUSH",
                    summary_message=str(res.message or f"Đồng bộ menu {canon_code} (store={target_partner_store_id})"),
                    root_cause_detail=(None if res.success else str(res.message or "")),
                )
            except Exception:
                pass
        except Exception as ex:
            logger.error(f"Lỗi đồng bộ menu kênh {canon_code} (store={target_partner_store_id}): {ex}")
            try:
                from app.services.sync_monitor_service import sync_monitor_service

                await sync_monitor_service.record_sync_event(
                    db=None,
                    channel_code=canon_code,
                    store_code=str(target_partner_store_id),
                    sync_type="MENU",
                    status="FAILED",
                    sku_count=0,
                    success_count=0,
                    failed_count=1,
                    trigger_source="POPPIES_MENU_PUSH",
                    summary_message=f"Lỗi đồng bộ menu kênh {canon_code} (store={target_partner_store_id}): {ex}",
                    root_cause_detail=str(ex),
                )
            except Exception:
                pass
            if not use_isolated_sessions and db is not None and not getattr(db, "is_active", True) and hasattr(db, "rollback"):
                try:
                    await db.rollback()
                except Exception:
                    pass
            summaries.append(
                {
                    "channel_code": canon_code,
                    "adapter": adapter.channel_code,
                    "store_id": target_store_id,
                    "partner_store_id": target_partner_store_id,
                    "success": False,
                    "total_synced": 0,
                    "message": str(ex) or type(ex).__name__,
                }
            )

    return summaries


async def _propagate_shopeemart_names(
    db: AsyncSession,
    adapter: Any,
    canon_code: str,
    clean_skus: List[str],
    branch_code: Optional[str],
) -> List[Dict[str, Any]]:
    """Push updated bilingual VI titles to mapped ShopeeMart items when live-configured."""
    from app.modules.shopeemart.service import shopeemart_client
    from app.services.channel_service import channel_service

    enabled = await channel_service.is_feature_enabled(adapter.channel_code, "menu_sync_enabled", db)
    if not enabled or not shopeemart_client.is_configured or len(clean_skus) > 200:
        return []

    family_codes = _get_Extended_family_codes(canon_code)
    scm_stmt = (
        select(StoreChannelMapping)
        .join(Channel, Channel.id == StoreChannelMapping.channel_id)
        .join(Store, Store.id == StoreChannelMapping.store_id)
        .where(
            StoreChannelMapping.is_active == True,
            Store.is_active == True,
            Channel.code.in_(family_codes),
        )
    )
    if branch_code and branch_code.strip().upper() != "ALL":
        scm_stmt = scm_stmt.where(Store.code == branch_code.strip())
    scm_rows = await _extract_orm_scalars(await _safe_execute(db, scm_stmt), StoreChannelMapping)
    if not scm_rows:
        return []

    prods = await _extract_orm_scalars(
        await _safe_execute(db, select(Product).where(Product.sku.in_(clean_skus[:200]))),
        Product,
    )
    if not prods:
        return []

    _, _, map_by_pid = await load_channel_governance_for_products(
        db=db,
        raw_channel_code=canon_code,
        product_ids=[str(p.id) for p in prods],
    )
    await shopeemart_client.hydrate_from_db(db)

    raw_mart_shop_id = shopeemart_client.get_mart_shop_id()
    mart_shop_id = raw_mart_shop_id.strip() if isinstance(raw_mart_shop_id, str) else ""
    summaries: List[Dict[str, Any]] = []

    if mart_shop_id:
        # ShopeeMart Instant Mart rule: ONLY the parent Mart Shop can modify `item_name`
        # (Outlet shops return `product.error_busi: The outlet shop is unable to modify the item name`).
        # ShopeeMart cascades the Mart item_name change to all linked Outlets automatically.
        updated = 0
        errors: List[str] = []
        updated_skus: List[str] = []
        for p in prods:
            meta = getattr(p, "metadata_json", None)
            mart_iid = None
            if isinstance(meta, dict):
                raw_mid = meta.get("shopee_mart_item_id")
                if raw_mid:
                    try:
                        mart_iid = int(raw_mid)
                    except (TypeError, ValueError):
                        mart_iid = None
                if not mart_iid:
                    by_shop = meta.get("shopee_items_by_shop") if isinstance(meta.get("shopee_items_by_shop"), dict) else {}
                    if by_shop.get(mart_shop_id):
                        try:
                            mart_iid = int(by_shop[mart_shop_id])
                        except (TypeError, ValueError):
                            mart_iid = None
            if not mart_iid:
                continue
            eff_vi, _ = resolve_channel_product_names(p, map_by_pid.get(str(p.id)))
            clean_name = eff_vi.strip()
            if len(clean_name) < 10:
                clean_name = f"{clean_name} - Nam An Market"
            clean_name = clean_name[:120]
            try:
                await shopeemart_client.update_item(
                    shop_id=mart_shop_id,
                    item_id=int(mart_iid),
                    update_data={"item_name": clean_name},
                )
                updated += 1
                updated_skus.append(str(p.sku))
            except Exception as item_ex:
                errors.append(f"{p.sku}: {item_ex}")

        summaries.append(
            {
                "channel_code": canon_code,
                "adapter": adapter.channel_code,
                "store_id": "MART",
                "partner_store_id": mart_shop_id,
                "success": not bool(errors),
                "total_synced": updated,
                "message": (
                    f"Cập nhật tên {updated} sản phẩm trên ShopeeMart Mart Shop #{mart_shop_id} (tự đồng bộ xuống các Outlet)"
                    if not errors
                    else "; ".join(errors[:3])
                ),
            }
        )
        try:
            from app.services.sync_monitor_service import sync_monitor_service

            await sync_monitor_service.record_sync_event(
                db=None,
                channel_code="SHOPEEMART",
                store_code=f"MART:{mart_shop_id}",
                sync_type="NAME",
                status="SUCCESS" if not errors else ("PARTIAL" if updated > 0 else "FAILED"),
                sku=(clean_skus[0] if len(clean_skus) == 1 else None),
                sku_count=updated + len(errors),
                success_count=updated,
                failed_count=len(errors),
                trigger_source="POPPIES_NAME_PUSH",
                summary_message=(
                    f"Cập nhật tên {updated} sản phẩm ShopeeMart trên Mart Shop #{mart_shop_id}"
                    if not errors
                    else f"Lỗi cập nhật tên ShopeeMart Mart Shop #{mart_shop_id} ({len(errors)} lỗi, {updated} thành công): {errors[0]}"
                ),
                root_cause_detail=("; ".join(errors[:3]) if errors else None),
                items_sample=[{"error_message": e[:300]} for e in errors[:20]] if errors else [{"sku": s} for s in updated_skus[:20]],
                endpoint="/api/v2/product/update_item",
            )
        except Exception:
            pass
        return summaries

    seen_shops: Set[Tuple[str, str]] = set()
    for scm in scm_rows:
        eff_shop_id = shopeemart_client._pick_best_shop_id(str(scm.partner_store_id))
        shop_key = (str(scm.store_id), str(eff_shop_id or scm.partner_store_id))
        if shop_key in seen_shops or not eff_shop_id:
            continue
        seen_shops.add(shop_key)

        updated = 0
        errors: List[str] = []
        for p in prods:
            item_id = adapter._resolve_shop_item_id(getattr(p, "metadata_json", None), eff_shop_id)
            if not item_id:
                continue
            eff_vi, _ = resolve_channel_product_names(p, map_by_pid.get(str(p.id)))
            clean_name = eff_vi.strip()
            if len(clean_name) < 10:
                clean_name = f"{clean_name} - Nam An Market"
            clean_name = clean_name[:120]
            try:
                await shopeemart_client.update_item(
                    shop_id=str(eff_shop_id),
                    item_id=int(item_id),
                    update_data={"item_name": clean_name},
                )
                updated += 1
            except Exception as item_ex:
                errors.append(f"{p.sku}: {item_ex}")

        summaries.append(
            {
                "channel_code": canon_code,
                "adapter": adapter.channel_code,
                "store_id": str(scm.store_id),
                "partner_store_id": str(eff_shop_id),
                "success": not bool(errors),
                "total_synced": updated,
                "message": (
                    f"Cập nhật tên {updated} sản phẩm ShopeeMart"
                    if not errors
                    else "; ".join(errors[:3])
                ),
            }
        )
        try:
            from app.services.sync_monitor_service import sync_monitor_service

            await sync_monitor_service.record_sync_event(
                db=None,
                channel_code="SHOPEEMART",
                store_code=str(eff_shop_id),
                sync_type="NAME",
                status="SUCCESS" if not errors else ("PARTIAL" if updated > 0 else "FAILED"),
                sku=(clean_skus[0] if len(clean_skus) == 1 else None),
                sku_count=updated + len(errors),
                success_count=updated,
                failed_count=len(errors),
                trigger_source="POPPIES_NAME_PUSH",
                summary_message=(
                    f"Cập nhật tên {updated} sản phẩm ShopeeMart (shop #{eff_shop_id})"
                    if not errors
                    else f"Lỗi cập nhật tên ShopeeMart ({len(errors)} lỗi, {updated} thành công): {errors[0]}"
                ),
                root_cause_detail=("; ".join(errors[:3]) if errors else None),
                items_sample=[{"error_message": e[:300]} for e in errors[:20]] if errors else None,
                endpoint="/api/v2/product/update_item",
            )
        except Exception:
            pass
    return summaries


async def _propagate_shopeefood_names(
    db: AsyncSession,
    clean_skus: List[str],
    branch_code: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Push updated product names directly to ShopeeFood via `POST /s2s/dish/bulk_update`."""
    from app.modules.shopeefood.adapter import (
        SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE,
        _sync_shopeefood_dishes_batched,
    )
    from app.modules.shopeefood.service import shopeefood_client

    prods = await _extract_orm_scalars(
        await _safe_execute(db, select(Product).where(Product.sku.in_(clean_skus))),
        Product,
    )
    if not prods:
        return []

    _, has_partner_pricing, map_by_pid = await load_channel_governance_for_products(
        db=db,
        raw_channel_code="SHOPEEFOOD",
        product_ids=[str(p.id) for p in prods],
    )

    dishes_payload: List[Dict[str, Any]] = []
    for p in prods:
        mapping = map_by_pid.get(str(p.id))
        eff_vi, eff_en = resolve_channel_product_names(p, mapping)
        raw_p = (
            float(mapping.custom_price)
            if (has_partner_pricing and mapping is not None and mapping.custom_price is not None and float(mapping.custom_price) > 0)
            else float(p.base_price or 0.0)
        )
        eff_p = compute_channel_sale_price(raw_p, getattr(p, "conversion_rate", 1.0))
        entry: Dict[str, Any] = {
            "partner_dish_id": str(p.sku).strip(),
            "name": eff_vi.strip()[:120],
        }
        if eff_en:
            entry["name_en"] = eff_en.strip()[:120]
        if eff_p >= MIN_SAFE_CHANNEL_PRICE_VND:
            entry["price"] = int(round(eff_p))
        dishes_payload.append(entry)

    if not dishes_payload:
        return []

    target_stores = (
        [branch_code.strip()]
        if branch_code and branch_code.strip().upper() != "ALL"
        else list(SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE.keys())
    )
    summaries: List[Dict[str, Any]] = []
    for st_code in target_stores:
        try:
            ok, ok_cnt, failed_ids, resp, _, skipped_cnt = await _sync_shopeefood_dishes_batched(
                shopeefood_client.bulk_update_dishes,
                st_code,
                dishes_payload,
            )
            err_msg = None if ok else str((resp.get("error") or resp.get("result") or "ShopeeFood bulk_update failed") if isinstance(resp, dict) else resp)
            summaries.append({
                "channel_code": "SHOPEEFOOD",
                "adapter": "SHOPEEFOOD",
                "store_id": st_code,
                "partner_store_id": st_code,
                "success": ok,
                "total_synced": ok_cnt,
                "message": (
                    f"Cập nhật tên {ok_cnt} món trên ShopeeFood CN {st_code}"
                    + (f" (bỏ qua {skipped_cnt} SKU chưa có trên ShopeeFood)" if skipped_cnt else "")
                    if ok
                    else f"Lỗi cập nhật tên ShopeeFood CN {st_code}: {err_msg}"
                ),
            })
            try:
                from app.services.sync_monitor_service import sync_monitor_service

                await sync_monitor_service.record_sync_event(
                    db=None,
                    channel_code="SHOPEEFOOD",
                    store_code=st_code,
                    sync_type="NAME",
                    status="SUCCESS" if ok else ("PARTIAL" if ok_cnt > 0 else "FAILED"),
                    sku=(clean_skus[0] if len(clean_skus) == 1 else None),
                    sku_count=len(dishes_payload),
                    success_count=ok_cnt,
                    failed_count=len(failed_ids),
                    trigger_source="POPPIES_NAME_PUSH",
                    summary_message=summaries[-1]["message"],
                    root_cause_detail=err_msg,
                    items_sample=[{"sku": fid} for fid in failed_ids[:20]] if failed_ids else None,
                    endpoint="/s2s/dish/bulk_update",
                )
            except Exception:
                pass
        except Exception as ex:
            summaries.append({
                "channel_code": "SHOPEEFOOD",
                "adapter": "SHOPEEFOOD",
                "store_id": st_code,
                "partner_store_id": st_code,
                "success": False,
                "total_synced": 0,
                "message": f"Lỗi cập nhật tên ShopeeFood CN {st_code}: {ex}",
            })
    return summaries


async def propagate_channel_names_to_external_channel(
    db: Optional[AsyncSession],
    raw_channel_code: str,
    skus: List[str],
    branch_code: Optional[str] = None,
    defer_menu_sync: bool = False,
) -> List[Dict[str, Any]]:
    """
    Evict cached menus and trigger external channel catalog/title refresh after bilingual
    `CHANNEL_NAME_UPDATED` updates on `GRAB`, `SHOPEEFOOD`, or `SHOPEEMART`.
    """
    if db is None or not skus:
        return []

    clean_skus = list(dict.fromkeys(str(s).strip() for s in skus if str(s).strip()))
    if not clean_skus:
        return []

    canon_code = normalize_channel_code(raw_channel_code)
    adapter = channel_registry.get(canon_code)
    if adapter is None:
        return []

    if canon_code in ("GRAB", "SHOPEEFOOD"):
        family_codes = _get_Extended_family_codes(canon_code)
        scm_stmt = (
            select(StoreChannelMapping)
            .join(Channel, Channel.id == StoreChannelMapping.channel_id)
            .join(Store, Store.id == StoreChannelMapping.store_id)
            .where(
                StoreChannelMapping.is_active == True,
                Store.is_active == True,
                Channel.code.in_(family_codes),
            )
        )
        if branch_code and branch_code.strip().upper() != "ALL":
            scm_stmt = scm_stmt.where(Store.code == branch_code.strip())
        scm_rows = await _extract_orm_scalars(await _safe_execute(db, scm_stmt), StoreChannelMapping)
        if hasattr(adapter, "invalidate_cached_menu") and scm_rows:
            keys_to_evict: List[str] = []
            for scm in scm_rows:
                ps_id = str(scm.partner_store_id or "").strip()
                if ps_id:
                    keys_to_evict.append(ps_id)
            if canon_code == "GRAB" and keys_to_evict:
                from app.modules.grabmart.adapter import resolve_grab_outlet_ids

                for ps_id in list(keys_to_evict):
                    gm_id, pm_id = resolve_grab_outlet_ids(ps_id)
                    keys_to_evict.extend([gm_id, pm_id])
            adapter.invalidate_cached_menu(*keys_to_evict)
        if canon_code == "SHOPEEFOOD" and not defer_menu_sync:
            sf_name_res = await _propagate_shopeefood_names(
                db=db,
                clean_skus=clean_skus,
                branch_code=branch_code,
            )
            if sf_name_res:
                return sf_name_res
        if defer_menu_sync:
            scheduled = schedule_debounced_menu_sync(canon_code, branch_code)
            return [
                {
                    "channel_code": canon_code,
                    "adapter": adapter.channel_code,
                    "store_id": None,
                    "partner_store_id": branch_code or "ALL",
                    "success": True,
                    "deferred": True,
                    "scheduled": scheduled,
                    "total_synced": len(clean_skus),
                    "message": "Đã làm mới cache và lên lịch đồng bộ menu tổng hợp.",
                }
            ]
        return await propagate_channel_menu_to_external_channel(
            db=db, raw_channel_code=canon_code, branch_code=branch_code
        )

    if canon_code == "SHOPEEMART":
        return await _propagate_shopeemart_names(
            db=db,
            adapter=adapter,
            canon_code=canon_code,
            clean_skus=clean_skus,
            branch_code=branch_code,
        )

    return []
