"""
Poppies ERP V2 Kit / SO 4-Prefix Architecture (`281`–`284`) Integration Service.

Implements the NAM-UMP side of Poppies Agent Bridge contract `INQ-20261228-0048`:
- 4 dedicated 12-digit prefixes (0% overlap with legacy Daisy `280001..280003`):
  * `281xxxxxxxxx` -> `SO` (in-store clearance / near-expiry, `publishOnMarketplacesDefault = False`)
  * `282xxxxxxxxx` -> `COMBO` (`publishOnMarketplacesDefault = True`)
  * `283xxxxxxxxx` -> `GIFT_SET` (`publishOnMarketplacesDefault = True`)
  * `284xxxxxxxxx` -> `TRIAL` (`publishOnMarketplacesDefault = True`)
- Hard marketplace publish guard so `281` (`SO`) clearance codes NEVER auto-publish or
  push sellable stock to marketplaces (ShopeeMart, ShopeeFood, GrabMart, Haravan, Shopee Mall,
  Lazada, TikTok).
- Component-based stock calculation (`min(floor(component_avail / component_qty))`) using
  `Decimal` precision (`0.001` kg tolerance for weighted items, `QTY = 1` for non-KG items)
  and `Decimal ROUND_HALF_UP` price normalization.
- Virtual stock reservation expansion so ordering a `282`/`283`/`284` Kit reserves/releases
  the exact component SKUs and recalculates dependent Kit inventories atomically.
"""

from __future__ import annotations

from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
import math
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import inspect as sa_inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.product import ChannelProductMapping, Product
from app.models.store import Store
from app.services.poppies_channels import normalize_channel_code

logger = logging.getLogger("naman_portal.poppies_kit")

VN_TZ = timezone(timedelta(hours=7))

KIT_PREFIX_CATEGORY_MAP: Dict[str, str] = {
    "281": "SO",
    "282": "COMBO",
    "283": "GIFT_SET",
    "284": "TRIAL",
}

VALID_KIT_CATEGORIES: frozenset[str] = frozenset(KIT_PREFIX_CATEGORY_MAP.values())
VALID_PULL_KIT_CATEGORIES: frozenset[str] = frozenset(
    {"POPPIES", "SO", "COMBO", "GIFT_SET", "TRIAL", "LEGACY_DAISY", "ALL"}
)

KIT_WEBHOOK_TYPES: frozenset[str] = frozenset(
    {
        "KIT_SO_ISSUED",
        "KIT_SO_RENEWED",
        "KIT_CREATED",
        "KIT_UPDATED",
        "KIT_SO_SYNC_RETRY",
        "KIT_COMPONENT_PRICE_CHANGED",
    }
)

# Online marketplaces where `281` (SO) clearance codes MUST NOT auto-publish
MARKETPLACE_CHANNEL_CODES: frozenset[str] = frozenset(
    {
        "GRAB",
        "GRABMART",
        "SHOPEEFOOD",
        "SHOPEE_FOOD",
        "FOODY",
        "SHOPEEMART",
        "SHOPEE_MART",
        "SHOPEE",
        "SHOPEE_MALL",
        "WEB",
        "HARAVAN",
        "WEBSITE",
        "LAZADA",
        "TIKTOK",
        "BEFOOD",
    }
)

MARKETPLACE_CANONICAL_CODES: Tuple[str, ...] = (
    "GRAB",
    "SHOPEEFOOD",
    "SHOPEEMART",
    "SHOPEE",
    "WEB",
    "LAZADA",
    "TIKTOK",
)

PROPAGATED_EXTERNAL_CHANNELS: Tuple[str, ...] = ("GRAB", "SHOPEEFOOD", "SHOPEEMART")

_KIT_12_DIGIT_RE = re.compile(r"^(28[1-4])\d{9}$")
_QTY_TOLERANCE = Decimal("0.0000001")
_QTY_QUANT = Decimal("0.001")
_VND_QUANT = Decimal("1")

_CATEGORY_ALIASES: Dict[str, str] = {
    "SO": "SO",
    "CLEARANCE": "SO",
    "KIT_SO": "SO",
    "SALE_OFF": "SO",
    "COMBO": "COMBO",
    "KIT_COMBO": "COMBO",
    "GIFT_SET": "GIFT_SET",
    "GIFTSET": "GIFT_SET",
    "GIFT": "GIFT_SET",
    "TRIAL": "TRIAL",
    "SAMPLING": "TRIAL",
}


# ---------------------------------------------------------------------------
# Pure Domain Helpers (Deterministic & Side-Effect Free)
# ---------------------------------------------------------------------------


def classify_kit_prefix(sku: Any) -> Optional[str]:
    """
    Classify a 12-digit Poppies V2 Kit/SO SKU (`281`–`284`).
    Returns `SO` | `COMBO` | `GIFT_SET` | `TRIAL`, or `None` for regular / legacy Daisy (`280...`) SKUs.
    """
    clean = str(sku or "").strip()
    match = _KIT_12_DIGIT_RE.match(clean)
    if not match:
        return None
    return KIT_PREFIX_CATEGORY_MAP.get(match.group(1))


def normalize_kit_category(raw_category: Any, sku: Any = None) -> Optional[str]:
    """Resolve canonical kit category (`SO`, `COMBO`, `GIFT_SET`, `TRIAL`) with prefix fallback."""
    if raw_category is not None and not isinstance(raw_category, bool):
        key = str(raw_category).strip().upper().replace("-", "_").replace(" ", "_")
        if key in _CATEGORY_ALIASES:
            return _CATEGORY_ALIASES[key]
    return classify_kit_prefix(sku)


def is_marketplace_channel(channel_code: Optional[str]) -> bool:
    """Return True when `channel_code` targets an online marketplace rather than physical `STORE`."""
    if not channel_code:
        return True
    raw = str(channel_code).strip().upper()
    if raw in ("STORE", "POS", "INTERNAL", "WHOLESALE", "B2B"):
        return False
    if raw in MARKETPLACE_CHANNEL_CODES:
        return True
    canon = normalize_channel_code(raw)
    return canon in MARKETPLACE_CHANNEL_CODES


def get_kit_metadata(product_or_meta: Any) -> Optional[Dict[str, Any]]:
    """
    Safely extract `poppies_kit` dict from a `Product` instance or metadata dict.
    Never triggers lazy SQLAlchemy I/O if `metadata_json` was explicitly deferred.
    """
    if product_or_meta is None:
        return None
    if isinstance(product_or_meta, dict):
        if isinstance(product_or_meta.get("poppies_kit"), dict):
            return product_or_meta["poppies_kit"]
        if "kit_category" in product_or_meta or "kit_id" in product_or_meta:
            return product_or_meta
        return None
    try:
        state = sa_inspect(product_or_meta, raiseerr=False)
        if state is not None and "metadata_json" in getattr(state, "unloaded", ()):
            return None
    except Exception:
        pass
    try:
        meta = getattr(product_or_meta, "metadata_json", None)
    except Exception:
        return None
    if isinstance(meta, dict) and isinstance(meta.get("poppies_kit"), dict):
        return meta["poppies_kit"]
    return None


def parse_kit_datetime(raw: Any, *, end_of_day_for_date: bool = False) -> Optional[datetime]:
    """
    Parse ISO-8601 date or datetime into UTC-aware `datetime`.
    Date-only `YYYY-MM-DD` values use Vietnam timezone (`UTC+7`) start or end of day.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, date):
        t = dt_time(23, 59, 59, 999999) if end_of_day_for_date else dt_time(0, 0, 0)
        return datetime.combine(raw, t, tzinfo=VN_TZ).astimezone(timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            d = date.fromisoformat(text)
            t = dt_time(23, 59, 59, 999999) if end_of_day_for_date else dt_time(0, 0, 0)
            return datetime.combine(d, t, tzinfo=VN_TZ).astimezone(timezone.utc)
        except ValueError:
            return None
    try:
        cleaned = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=VN_TZ)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def is_kit_expired(kit_meta: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> bool:
    """Return True if a kit's `to_date` is strictly in the past."""
    if not isinstance(kit_meta, dict):
        return False
    raw_to = (
        kit_meta.get("to_date")
        or kit_meta.get("toDate")
        or kit_meta.get("valid_to")
        or kit_meta.get("validTo")
    )
    expiry_dt = parse_kit_datetime(raw_to, end_of_day_for_date=True)
    if expiry_dt is None:
        return False
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    return ref_now > expiry_dt


def is_so_kit_sku(sku: Any, metadata: Optional[Dict[str, Any]] = None) -> bool:
    """Return True if the SKU or metadata identifies a `281` (`SO`) clearance kit."""
    if classify_kit_prefix(sku) == "SO":
        return True
    kit_meta = get_kit_metadata(metadata)
    if kit_meta and normalize_kit_category(kit_meta.get("kit_category"), sku) == "SO":
        return True
    return False


def is_marketplace_blocked_kit(
    product_or_sku: Any,
    channel_code: Optional[str] = None,
    *,
    metadata: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> bool:
    """
    Hard guard preventing `281` (`SO`) clearance codes, `publishOnMarketplacesDefault=False`
    kits, and expired kits from ever being auto-published or pushed as sellable to marketplaces.
    Always returns `False` for physical `STORE` / `POS` channels.
    """
    if channel_code is not None and not is_marketplace_channel(channel_code):
        return False

    if isinstance(product_or_sku, str):
        sku = product_or_sku.strip()
        kit_meta = get_kit_metadata(metadata)
    else:
        sku = str(getattr(product_or_sku, "sku", "") or "").strip()
        kit_meta = get_kit_metadata(metadata) if metadata is not None else get_kit_metadata(product_or_sku)

    # 1. Hard `281` SO prefix / category block (in-store near-expiry clearance only)
    if is_so_kit_sku(sku, kit_meta):
        if kit_meta and kit_meta.get("marketplace_override_enabled") is True:
            return is_kit_expired(kit_meta, now=now)
        return True

    # 2. Explicit `publishOnMarketplacesDefault = False` from Poppies
    if kit_meta is not None:
        if kit_meta.get("publish_on_marketplaces_default") is False:
            if kit_meta.get("marketplace_override_enabled") is not True:
                return True
        if is_kit_expired(kit_meta, now=now):
            return True

    return False


def round_vnd_decimal(val: Any) -> float:
    """Normalize VND price with exact `Decimal ROUND_HALF_UP` (matches Poppies ERP spec)."""
    if val is None or isinstance(val, bool):
        return 0.0
    try:
        dec = Decimal(str(val).strip())
    except (InvalidOperation, ValueError, TypeError):
        return 0.0
    if not dec.is_finite() or dec <= 0:
        return 0.0
    return float(dec.quantize(_VND_QUANT, rounding=ROUND_HALF_UP))


def _to_decimal_qty(val: Any) -> Optional[Decimal]:
    if val is None or isinstance(val, bool):
        return None
    try:
        dec = Decimal(str(val).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return dec.quantize(_QTY_QUANT, rounding=ROUND_HALF_UP)


def _is_kg_unit(unit: Optional[str]) -> bool:
    u = str(unit or "").strip().lower()
    return u in ("kg", "kgs", "kilogram", "kilograms", "ký", "ky")


def parse_kit_components(raw: Dict[str, Any], kit_category: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Extract normalized component BOM `[{sku, qty, qty_decimal, unit, is_kg}]` from a Poppies Kit payload.
    Merges duplicate component SKUs via exact `Decimal` addition (`0.001` precision).
    """
    raw_list: Any = None
    for key in ("components", "kit_components", "kitComponents", "bom", "items", "lines"):
        cand = raw.get(key)
        if isinstance(cand, list) and cand:
            raw_list = cand
            break

    entries: List[Dict[str, Any]] = []
    if isinstance(raw_list, list):
        entries = [e for e in raw_list if isinstance(e, dict)]
    else:
        # Fallback for single-component flat SO payloads
        flat_sku = (
            raw.get("component_sku")
            or raw.get("componentSku")
            or raw.get("source_sku")
            or raw.get("sourceSku")
            or raw.get("parent_sku")
            or raw.get("parentSku")
            or raw.get("base_sku")
            or raw.get("baseSku")
        )
        if flat_sku:
            entries = [
                {
                    "sku": flat_sku,
                    "qty": raw.get(
                        "component_qty",
                        raw.get(
                            "componentQty",
                            raw.get("weight_kg", raw.get("weightKg", raw.get("qty", raw.get("quantity", 1)))),
                        ),
                    ),
                    "unit": raw.get("component_unit") or raw.get("componentUnit") or raw.get("unit"),
                    "is_kg": raw.get("is_kg", raw.get("isKg", raw.get("is_weighted", raw.get("isWeighted")))),
                }
            ]

    merged_qty: Dict[str, Decimal] = {}
    meta_by_sku: Dict[str, Dict[str, Any]] = {}
    order_skus: List[str] = []

    for comp in entries:
        comp_sku = str(
            comp.get("sku")
            or comp.get("skuCode")
            or comp.get("component_sku")
            or comp.get("componentSku")
            or comp.get("child_sku")
            or comp.get("childSku")
            or comp.get("item_code")
            or comp.get("itemCode")
            or ""
        ).strip()
        if not comp_sku:
            continue

        unit = str(comp.get("unit") or comp.get("uom") or comp.get("unitName") or "").strip() or None
        raw_is_kg = comp.get("is_kg", comp.get("isKg", comp.get("is_weighted", comp.get("isWeighted"))))
        is_kg = bool(raw_is_kg) if raw_is_kg is not None else _is_kg_unit(unit)

        raw_qty = None
        for qk in ("qty", "quantity", "component_qty", "componentQty", "weight_kg", "weightKg", "conversionRate", "conversion_rate"):
            if comp.get(qk) is not None:
                raw_qty = comp.get(qk)
                break

        qty_dec = _to_decimal_qty(raw_qty)
        if qty_dec is None:
            qty_dec = Decimal("1.000")
        # Per spec: non-KG SO clearance codes always issue shared kit with QTY = 1
        if kit_category == "SO" and not is_kg and len(entries) == 1:
            qty_dec = Decimal("1.000")

        if comp_sku not in merged_qty:
            merged_qty[comp_sku] = qty_dec
            order_skus.append(comp_sku)
            meta_by_sku[comp_sku] = {
                "unit": unit,
                "is_kg": is_kg,
                "name": str(comp.get("name") or comp.get("productName") or "").strip() or None,
            }
        else:
            merged_qty[comp_sku] = (merged_qty[comp_sku] + qty_dec).quantize(_QTY_QUANT, rounding=ROUND_HALF_UP)

    result: List[Dict[str, Any]] = []
    for c_sku in order_skus:
        q_dec = merged_qty[c_sku]
        info = meta_by_sku[c_sku]
        item: Dict[str, Any] = {
            "sku": c_sku,
            "qty": float(q_dec),
            "qty_decimal": format(q_dec.normalize(), "f") if q_dec != q_dec.to_integral() else str(int(q_dec)),
            "is_kg": bool(info["is_kg"]),
        }
        if info["unit"]:
            item["unit"] = info["unit"]
        if info["name"]:
            item["name"] = info["name"]
        result.append(item)
    return result


def parse_kit_payload(
    raw: Dict[str, Any],
    *,
    fallback_kit_id: Optional[str] = None,
    fallback_category: Optional[str] = None,
    fallback_to_date: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Defensively normalize any Poppies Kit/SO API response or Webhook `kit_snapshot`
    (supporting both `snake_case` and `camelCase` field conventions).
    """
    src = raw
    if isinstance(raw, dict):
        for wrap_key in ("kit", "item", "data"):
            nested = raw.get(wrap_key)
            if isinstance(nested, dict) and any(
                k in nested for k in ("kit_id", "kitId", "kit_code", "kitCode", "sku", "skuCode")
            ):
                src = nested
                break

    if not isinstance(src, dict):
        raise ValueError("Dữ liệu Kit từ Poppies không hợp lệ.")

    kit_id = str(
        src.get("kit_id")
        or src.get("kitId")
        or src.get("kit_code")
        or src.get("kitCode")
        or src.get("sku")
        or src.get("skuCode")
        or src.get("code")
        or fallback_kit_id
        or ""
    ).strip()
    if not kit_id:
        raise ValueError("Thiếu mã kit_id trong dữ liệu Poppies Kit.")

    kit_category = normalize_kit_category(
        src.get("kit_category")
        or src.get("kitCategory")
        or src.get("category")
        or src.get("kit_type")
        or src.get("kitType")
        or fallback_category,
        sku=kit_id,
    )

    # Publish-on-marketplaces default rule:
    # - `SO` (`281`): ALWAYS defaults to False (in-store clearance only)
    # - `COMBO` (`282`), `GIFT_SET` (`283`), `TRIAL` (`284`): defaults to True
    raw_pub = None
    for pk in (
        "publish_on_marketplaces_default",
        "publishOnMarketplacesDefault",
        "publish_marketplaces_default",
        "publishMarketplacesDefault",
    ):
        if pk in src and src[pk] is not None:
            raw_pub = bool(src[pk])
            break

    if kit_category == "SO":
        publish_on_marketplaces_default = False
    elif raw_pub is not None:
        publish_on_marketplaces_default = raw_pub
    else:
        publish_on_marketplaces_default = kit_category in ("COMBO", "GIFT_SET", "TRIAL")

    raw_name = str(
        src.get("name")
        or src.get("kit_name")
        or src.get("kitName")
        or src.get("product_name")
        or src.get("productName")
        or src.get("title")
        or ""
    ).strip()
    name = (raw_name or f"Kit {kit_id}")[:255]

    barcode = str(src.get("barcode") or src.get("barCode") or src.get("ean") or kit_id).strip()[:100]
    unit = str(
        src.get("unit")
        or src.get("uom")
        or src.get("unit_name")
        or src.get("unitName")
        or ("Gói" if kit_category == "SO" else "Bộ")
    ).strip()[:50]

    sale_price = 0.0
    for price_k in (
        "sale_price",
        "salePrice",
        "effective_price",
        "effectivePrice",
        "kit_price",
        "kitPrice",
        "price",
        "base_sale_price_vat",
        "baseSalePriceVat",
        "base_price",
        "basePrice",
    ):
        cand_p = round_vnd_decimal(src.get(price_k))
        if cand_p > 0:
            sale_price = cand_p
            break

    original_price = 0.0
    for op_k in ("original_price", "originalPrice", "list_price", "listPrice", "regular_price", "regularPrice"):
        cand_op = round_vnd_decimal(src.get(op_k))
        if cand_op > 0:
            original_price = cand_op
            break

    from_date = (
        src.get("from_date")
        or src.get("fromDate")
        or src.get("valid_from")
        or src.get("validFrom")
    )
    to_date = (
        src.get("to_date")
        or src.get("toDate")
        or src.get("valid_to")
        or src.get("validTo")
        or src.get("expired_at")
        or src.get("expiredAt")
        or fallback_to_date
    )

    raw_active = src.get("is_active", src.get("isActive"))
    status_str = str(src.get("status") or "").strip().upper()
    if raw_active is not None:
        is_active = bool(raw_active)
    elif status_str in ("INACTIVE", "EXPIRED", "CANCELLED", "DISABLED", "DELETED", "ARCHIVED"):
        is_active = False
    else:
        is_active = True

    expired = is_kit_expired({"to_date": to_date}, now=now)
    components = parse_kit_components(src, kit_category=kit_category)

    branch_code = str(
        src.get("branch_code")
        or src.get("branchCode")
        or src.get("store_code")
        or src.get("storeCode")
        or ""
    ).strip() or None
    if branch_code and branch_code.upper() == "ALL":
        branch_code = None

    image_url = str(src.get("image_url") or src.get("imageUrl") or "").strip() or None
    description = str(src.get("description") or "").strip() or None

    return {
        "kit_id": kit_id,
        "kit_category": kit_category or "UNKNOWN",
        "name": name,
        "barcode": barcode,
        "unit": unit,
        "sale_price": sale_price,
        "original_price": original_price,
        "publish_on_marketplaces_default": publish_on_marketplaces_default,
        "from_date": str(from_date).strip() if from_date else None,
        "to_date": str(to_date).strip() if to_date else None,
        "is_active": is_active,
        "is_expired": expired,
        "effective_active": bool(is_active and not expired),
        "branch_code": branch_code,
        "components": components,
        "image_url": image_url,
        "description": description,
    }


def compute_kit_component_stock(
    components: Sequence[Dict[str, Any]],
    component_available_by_sku: Dict[str, float],
    *,
    is_active: bool = True,
    is_expired: bool = False,
) -> float:
    """
    Calculate sellable integer Kit stock at 1 store from component available stocks:
    `min(floor((component_available + 1e-7) / component_qty))` across all BOM components.
    Uses `Decimal` to preserve exact `0.001` kg precision for weighted components.
    """
    if not is_active or is_expired or not components:
        return 0.0

    min_kits: Optional[int] = None
    for comp in components:
        if not isinstance(comp, dict):
            continue
        comp_sku = str(comp.get("sku") or "").strip()
        if not comp_sku:
            return 0.0
        req_dec = _to_decimal_qty(comp.get("qty_decimal", comp.get("qty")))
        if req_dec is None or req_dec <= 0:
            return 0.0

        raw_avail = component_available_by_sku.get(comp_sku, 0.0)
        if raw_avail is None or isinstance(raw_avail, bool):
            return 0.0
        try:
            avail_f = float(raw_avail)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(avail_f) or avail_f <= 0.0:
            return 0.0

        avail_dec = Decimal(str(avail_f))
        possible = int((avail_dec + _QTY_TOLERANCE) // req_dec)
        if possible <= 0:
            return 0.0
        if min_kits is None or possible < min_kits:
            min_kits = possible

    return float(max(0, min_kits or 0))


def expand_qty_map_for_kits(
    sku_qty_map: Dict[str, float],
    kit_products_by_sku: Dict[str, Any],
) -> Tuple[Dict[str, float], List[str]]:
    """
    Replace component-backed Kit SKUs in an order's virtual stock reservation map with their
    exact component SKUs (`order_qty * component.qty` in `Decimal`, 4 decimal places).

    Returns `(expanded_qty_map, affected_component_skus)`.
    Regular SKUs and Kits without component metadata pass through untouched.
    """
    if not sku_qty_map:
        return {}, []

    expanded_dec: Dict[str, Decimal] = {}
    affected_components: Set[str] = set()

    for sku, raw_qty in sku_qty_map.items():
        sku_clean = str(sku or "").strip()
        if not sku_clean or raw_qty is None or isinstance(raw_qty, bool):
            continue
        try:
            q_val = float(raw_qty)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(q_val) or q_val <= 0.0:
            continue

        order_q_dec = Decimal(str(q_val))
        prod = kit_products_by_sku.get(sku_clean)
        kit_meta = get_kit_metadata(prod) if prod is not None else None
        comps = kit_meta.get("components") if isinstance(kit_meta, dict) else None

        if isinstance(comps, list) and comps:
            valid_comp_added = False
            for comp in comps:
                if not isinstance(comp, dict):
                    continue
                c_sku = str(comp.get("sku") or "").strip()
                c_qty = _to_decimal_qty(comp.get("qty_decimal", comp.get("qty")))
                if not c_sku or c_qty is None:
                    continue
                deduct_dec = (order_q_dec * c_qty).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                if deduct_dec > 0:
                    expanded_dec[c_sku] = expanded_dec.get(c_sku, Decimal("0")) + deduct_dec
                    affected_components.add(c_sku)
                    valid_comp_added = True
            if valid_comp_added:
                continue

        expanded_dec[sku_clean] = expanded_dec.get(sku_clean, Decimal("0")) + order_q_dec

    expanded_float = {
        k: round(float(v), 4)
        for k, v in expanded_dec.items()
        if v > 0
    }
    return expanded_float, sorted(affected_components)


# ---------------------------------------------------------------------------
# Async DB Orchestration Service
# ---------------------------------------------------------------------------


def _safe_flag_modified(instance: Any, attr_name: str) -> None:
    try:
        flag_modified(instance, attr_name)
    except Exception:
        pass


class PoppiesKitService:
    """Orchestrates Kit/SO (`281`–`284`) persistence, marketplace blocking, and BOM stock sync."""

    @staticmethod
    def _kit_prefix_filter():
        return or_(
            Product.sku.like("281%"),
            Product.sku.like("282%"),
            Product.sku.like("283%"),
            Product.sku.like("284%"),
        )

    async def expand_order_qty_map_with_db(
        self,
        db: AsyncSession,
        sku_qty_map: Dict[str, float],
    ) -> Tuple[Dict[str, float], List[str]]:
        """
        Look up any `281`–`284` Kit SKUs in `sku_qty_map` and expand them to component SKUs
        for virtual stock reservation. Zero extra DB queries if no `281`–`284` SKUs are present.
        """
        if not sku_qty_map or not isinstance(db, AsyncSession):
            return dict(sku_qty_map or {}), []

        candidate_kit_skus = [s for s in sku_qty_map.keys() if classify_kit_prefix(s) is not None]
        if not candidate_kit_skus:
            return dict(sku_qty_map), []

        rows = (
            await db.execute(select(Product).where(Product.sku.in_(candidate_kit_skus)))
        ).scalars().all()
        kit_products_by_sku = {str(p.sku).strip(): p for p in rows if getattr(p, "sku", None)}
        if not kit_products_by_sku:
            return dict(sku_qty_map), []

        return expand_qty_map_for_kits(sku_qty_map, kit_products_by_sku)

    async def upsert_kit_from_snapshot(
        self,
        db: AsyncSession,
        raw_kit: Dict[str, Any],
        *,
        fallback_kit_id: Optional[str] = None,
        fallback_category: Optional[str] = None,
        fallback_to_date: Optional[str] = None,
        source_event_timestamp: Optional[str] = None,
        event_id: Optional[str] = None,
        event_type: Optional[str] = None,
        recalculate_stock: bool = True,
    ) -> Dict[str, Any]:
        """
        Upsert 1 Poppies Kit/SO (`281`–`284`) into `products`, enforce strict marketplace
        publish governance (`281` SO -> `is_enabled=False` on all marketplaces), and
        recalculate derived per-store Kit stock from component `StoreInventory`.
        Does NOT commit (caller controls atomic transaction with WebhookAuditLog / batch sync).
        """
        now_utc = datetime.now(timezone.utc)
        parsed = parse_kit_payload(
            raw_kit,
            fallback_kit_id=fallback_kit_id,
            fallback_category=fallback_category,
            fallback_to_date=fallback_to_date,
            now=now_utc,
        )
        kit_id = parsed["kit_id"]
        kit_category = parsed["kit_category"]

        product = (
            await db.execute(select(Product).where(Product.sku == kit_id))
        ).scalar_one_or_none()

        # Out-of-order protection when event timestamp is provided
        incoming_dt = parse_kit_datetime(source_event_timestamp)
        if product is not None and incoming_dt is not None:
            existing_km = get_kit_metadata(product) or {}
            prev_dt = parse_kit_datetime(existing_km.get("source_event_timestamp"))
            if prev_dt is not None and incoming_dt < prev_dt:
                return {
                    "success": True,
                    "kit_id": kit_id,
                    "kit_category": kit_category,
                    "skipped_out_of_order": True,
                    "marketplace_blocked": is_marketplace_blocked_kit(product, now=now_utc),
                    "marketplace_deactivated": False,
                    "stock_updated_stores": 0,
                }

        created = False
        if product is None:
            product = Product(
                sku=kit_id,
                barcode=parsed["barcode"],
                name=parsed["name"],
                unit=parsed["unit"],
                base_price=parsed["sale_price"],
                conversion_rate=1.0,
                conversion_rate_source="KIT",
                image_url=parsed["image_url"],
                description=parsed["description"],
                is_active=parsed["effective_active"],
                metadata_json={},
            )
            db.add(product)
            await db.flush()
            created = True
        else:
            if parsed["name"] and parsed["name"] != f"Kit {kit_id}":
                product.name = parsed["name"]
            if parsed["barcode"]:
                product.barcode = parsed["barcode"]
            if parsed["unit"]:
                product.unit = parsed["unit"]
            if parsed["sale_price"] > 0:
                product.base_price = parsed["sale_price"]
            if parsed["image_url"]:
                product.image_url = parsed["image_url"]
            if parsed["description"] is not None:
                product.description = parsed["description"]
            # Kit base_price & derived StoreInventory are already in Kit units -> conversion_rate = 1.0
            product.conversion_rate = 1.0
            product.conversion_rate_source = "KIT"
            product.is_active = parsed["effective_active"]

        existing_meta = dict(product.metadata_json) if isinstance(product.metadata_json, dict) else {}
        prev_km = dict(existing_meta.get("poppies_kit")) if isinstance(existing_meta.get("poppies_kit"), dict) else {}
        # Preserve existing components if a lightweight renew webhook omitted them
        effective_components = parsed["components"] if parsed["components"] else list(prev_km.get("components") or [])

        kit_meta_record: Dict[str, Any] = {
            **prev_km,
            "kit_id": kit_id,
            "kit_category": kit_category,
            "publish_on_marketplaces_default": bool(parsed["publish_on_marketplaces_default"]),
            "from_date": parsed["from_date"] if parsed["from_date"] is not None else prev_km.get("from_date"),
            "to_date": parsed["to_date"] if parsed["to_date"] is not None else prev_km.get("to_date"),
            "is_active": bool(parsed["is_active"]),
            "branch_code": parsed["branch_code"] if parsed["branch_code"] is not None else prev_km.get("branch_code"),
            "components": effective_components,
            "sale_price": parsed["sale_price"] if parsed["sale_price"] > 0 else prev_km.get("sale_price", 0.0),
            "original_price": parsed["original_price"] if parsed["original_price"] > 0 else prev_km.get("original_price", 0.0),
            "synced_at": now_utc.isoformat(),
        }
        if incoming_dt is not None:
            kit_meta_record["source_event_timestamp"] = incoming_dt.isoformat()
        if event_id:
            kit_meta_record["last_event_id"] = str(event_id)
        if event_type:
            kit_meta_record["last_event_type"] = str(event_type).upper()

        existing_meta["poppies_kit"] = kit_meta_record
        product.metadata_json = existing_meta
        _safe_flag_modified(product, "metadata_json")

        # Enforce Marketplace Publish Governance
        marketplace_blocked = is_marketplace_blocked_kit(product, now=now_utc)
        marketplace_deactivated = False
        marketplace_channels = (
            await db.execute(
                select(Channel).where(Channel.code.in_(list(MARKETPLACE_CANONICAL_CODES)))
            )
        ).scalars().all()

        if marketplace_channels:
            ch_ids = [c.id for c in marketplace_channels]
            existing_cpms = {
                str(m.channel_id): m
                for m in (
                    await db.execute(
                        select(ChannelProductMapping).where(
                            ChannelProductMapping.product_id == product.id,
                            ChannelProductMapping.channel_id.in_(ch_ids),
                        )
                    )
                ).scalars().all()
            }

            if marketplace_blocked:
                block_reason = (
                    "so_clearance_prefix_281"
                    if is_so_kit_sku(kit_id, kit_meta_record)
                    else ("kit_expired" if is_kit_expired(kit_meta_record, now=now_utc) else "publish_on_marketplaces_default_false")
                )
                for ch in marketplace_channels:
                    m = existing_cpms.get(str(ch.id))
                    payload_patch = {
                        "blocked_by_kit_policy": True,
                        "kit_category": kit_category,
                        "kit_block_reason": block_reason,
                        "updated_at": now_utc.isoformat(),
                    }
                    if m is None:
                        db.add(
                            ChannelProductMapping(
                                product_id=product.id,
                                channel_id=ch.id,
                                is_enabled=False,
                                channel_sync_payload=payload_patch,
                            )
                        )
                    else:
                        if m.is_enabled is not False:
                            marketplace_deactivated = True
                        m.is_enabled = False
                        merged_payload = dict(m.channel_sync_payload) if isinstance(m.channel_sync_payload, dict) else {}
                        merged_payload.update(payload_patch)
                        m.channel_sync_payload = merged_payload
                        _safe_flag_modified(m, "channel_sync_payload")
            else:
                # Re-enable mappings that were ONLY disabled by an earlier kit policy (e.g. expired then renewed)
                # NEVER override an explicit Poppies snapshot exclusion (`blocked_by_snapshot=True`).
                for ch in marketplace_channels:
                    m = existing_cpms.get(str(ch.id))
                    if m is None or m.is_enabled is True:
                        continue
                    mp = dict(m.channel_sync_payload) if isinstance(m.channel_sync_payload, dict) else {}
                    if mp.get("blocked_by_kit_policy") is True and mp.get("blocked_by_snapshot") is not True:
                        m.is_enabled = True
                        mp["blocked_by_kit_policy"] = False
                        mp["unblocked_by_kit_at"] = now_utc.isoformat()
                        m.channel_sync_payload = mp
                        _safe_flag_modified(m, "channel_sync_payload")

        # Recalculate derived per-store stock from component SKUs
        stock_res: Dict[str, Any] = {
            "inventories_updated": 0,
            "availability_changed_skus": [],
            "quantity_changed_skus": [],
            "marketplace_eligible_changed_skus": [],
        }
        if recalculate_stock and effective_components:
            target_store_ids: Optional[List[str]] = None
            if kit_meta_record.get("branch_code"):
                st = (
                    await db.execute(
                        select(Store).where(Store.code == str(kit_meta_record["branch_code"]))
                    )
                ).scalar_one_or_none()
                if st is not None:
                    target_store_ids = [str(st.id)]
            stock_res = await self.recalculate_kits_stock(
                db,
                store_ids=target_store_ids,
                kit_skus=[kit_id],
            )

        return {
            "success": True,
            "created": created,
            "kit_id": kit_id,
            "kit_category": kit_category,
            "effective_active": bool(product.is_active),
            "publish_on_marketplaces_default": bool(kit_meta_record["publish_on_marketplaces_default"]),
            "marketplace_blocked": marketplace_blocked,
            "marketplace_deactivated": marketplace_deactivated,
            "components_count": len(effective_components),
            "stock_updated_stores": int(stock_res.get("inventories_updated", 0)),
            "marketplace_eligible_changed": kit_id in set(stock_res.get("marketplace_eligible_changed_skus") or []),
            "skipped_out_of_order": False,
        }

    async def recalculate_kits_stock(
        self,
        db: AsyncSession,
        *,
        store_ids: Optional[Sequence[str]] = None,
        changed_component_skus: Optional[Sequence[str]] = None,
        kit_skus: Optional[Sequence[str]] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Recalculate derived `StoreInventory` for Poppies Kit/SO (`281`–`284`) products from
        their component SKUs' `StoreInventory.available_stock`.
        Does NOT commit (caller commits atomically).
        """
        if not isinstance(db, AsyncSession):
            return {
                "kits_evaluated": 0,
                "inventories_updated": 0,
                "availability_changed_skus": [],
                "quantity_changed_skus": [],
                "marketplace_eligible_changed_skus": [],
                "marketplace_changed_stock_items_by_store": {},
            }

        now_utc = now or datetime.now(timezone.utc)

        prod_stmt = select(Product).where(self._kit_prefix_filter())
        if kit_skus is not None:
            clean_kits = [str(s).strip() for s in kit_skus if str(s or "").strip()]
            if not clean_kits:
                return {
                    "kits_evaluated": 0,
                    "inventories_updated": 0,
                    "availability_changed_skus": [],
                    "quantity_changed_skus": [],
                    "marketplace_eligible_changed_skus": [],
                    "marketplace_changed_stock_items_by_store": {},
                }
            prod_stmt = select(Product).where(Product.sku.in_(clean_kits))

        kit_products = list((await db.execute(prod_stmt)).scalars().all())
        if not kit_products:
            return {
                "kits_evaluated": 0,
                "inventories_updated": 0,
                "availability_changed_skus": [],
                "quantity_changed_skus": [],
                "marketplace_eligible_changed_skus": [],
                "marketplace_changed_stock_items_by_store": {},
            }

        changed_comp_set: Optional[Set[str]] = (
            {str(s).strip() for s in changed_component_skus if str(s or "").strip()}
            if changed_component_skus is not None
            else None
        )

        # Filter to kits that have component BOMs (and match changed_component_skus if provided)
        target_kits: List[Tuple[Product, Dict[str, Any], List[Dict[str, Any]]]] = []
        needed_component_skus: Set[str] = set()
        for kp in kit_products:
            km = get_kit_metadata(kp)
            if not isinstance(km, dict):
                continue
            comps = km.get("components")
            if not isinstance(comps, list) or not comps:
                continue
            comp_skus = {str(c.get("sku") or "").strip() for c in comps if isinstance(c, dict) and c.get("sku")}
            if not comp_skus:
                continue
            if changed_comp_set is not None and comp_skus.isdisjoint(changed_comp_set):
                continue
            target_kits.append((kp, km, comps))
            needed_component_skus.update(comp_skus)

        if not target_kits:
            return {
                "kits_evaluated": 0,
                "inventories_updated": 0,
                "availability_changed_skus": [],
                "quantity_changed_skus": [],
                "marketplace_eligible_changed_skus": [],
                "marketplace_changed_stock_items_by_store": {},
            }

        if store_ids is not None:
            resolved_store_ids = [str(sid) for sid in store_ids if sid]
            stores = list(
                (await db.execute(select(Store).where(Store.id.in_(resolved_store_ids)))).scalars().all()
            ) if resolved_store_ids else []
        else:
            stores = list(
                (await db.execute(select(Store).where(Store.is_active == True))).scalars().all()
            )
            resolved_store_ids = [str(s.id) for s in stores]

        if not resolved_store_ids:
            return {
                "kits_evaluated": len(target_kits),
                "inventories_updated": 0,
                "availability_changed_skus": [],
                "quantity_changed_skus": [],
                "marketplace_eligible_changed_skus": [],
                "marketplace_changed_stock_items_by_store": {},
            }

        store_code_by_id = {str(s.id): str(s.code) for s in stores}

        # Batch-load component StoreInventory
        comp_avail_by_store: Dict[str, Dict[str, float]] = {sid: {} for sid in resolved_store_ids}
        comp_sku_list = sorted(needed_component_skus)
        for idx in range(0, len(comp_sku_list), 1000):
            chunk = comp_sku_list[idx : idx + 1000]
            comp_invs = (
                await db.execute(
                    select(StoreInventory).where(
                        StoreInventory.store_id.in_(resolved_store_ids),
                        StoreInventory.sku.in_(chunk),
                    )
                )
            ).scalars().all()
            for ci in comp_invs:
                sid = str(ci.store_id)
                avail_v = 0.0 if ci.is_out_of_stock else max(0.0, float(ci.available_stock or 0.0))
                comp_avail_by_store.setdefault(sid, {})[str(ci.sku).strip()] = avail_v

        # Batch-load existing Kit StoreInventory
        target_kit_pids = [kp.id for kp, _, _ in target_kits]
        kit_inv_by_store_pid: Dict[Tuple[str, str], StoreInventory] = {}
        existing_kit_invs = (
            await db.execute(
                select(StoreInventory).where(
                    StoreInventory.store_id.in_(resolved_store_ids),
                    StoreInventory.product_id.in_(target_kit_pids),
                )
            )
        ).scalars().all()
        for ki in existing_kit_invs:
            kit_inv_by_store_pid[(str(ki.store_id), str(ki.product_id))] = ki

        inventories_updated = 0
        availability_changed_skus: List[str] = []
        quantity_changed_skus: List[str] = []
        marketplace_eligible_changed_skus: List[str] = []
        marketplace_changed_stock_items_by_store: Dict[str, List[Dict[str, Any]]] = {}

        seen_avail: Set[str] = set()
        seen_qty: Set[str] = set()
        seen_mp: Set[str] = set()

        for kp, km, comps in target_kits:
            kit_sku = str(kp.sku).strip()
            expired = is_kit_expired(km, now=now_utc)
            effective_active = bool(kp.is_active) and bool(km.get("is_active", True)) and not expired
            mp_blocked = is_marketplace_blocked_kit(kp, now=now_utc)
            kit_branch = str(km.get("branch_code") or "").strip() or None

            for sid in resolved_store_ids:
                sc = store_code_by_id.get(sid)
                if kit_branch and sc and sc != kit_branch:
                    new_stock = 0.0
                else:
                    new_stock = compute_kit_component_stock(
                        comps,
                        comp_avail_by_store.get(sid, {}),
                        is_active=effective_active,
                        is_expired=expired,
                    )
                new_oos = new_stock <= 0.0
                existing_inv = kit_inv_by_store_pid.get((sid, str(kp.id)))

                if existing_inv is None:
                    new_inv = StoreInventory(
                        store_id=sid,
                        product_id=kp.id,
                        sku=kit_sku,
                        total_stock=new_stock,
                        reserved_stock=0.0,
                        available_stock=new_stock,
                        safety_stock=0.0,
                        is_out_of_stock=new_oos,
                        last_synced_at=now_utc,
                    )
                    db.add(new_inv)
                    kit_inv_by_store_pid[(sid, str(kp.id))] = new_inv
                    inventories_updated += 1
                    if new_stock > 0:
                        if kit_sku not in seen_qty:
                            seen_qty.add(kit_sku)
                            quantity_changed_skus.append(kit_sku)
                        if kit_sku not in seen_avail:
                            seen_avail.add(kit_sku)
                            availability_changed_skus.append(kit_sku)
                        if not mp_blocked and kit_sku not in seen_mp:
                            seen_mp.add(kit_sku)
                            marketplace_eligible_changed_skus.append(kit_sku)
                            marketplace_changed_stock_items_by_store.setdefault(sid, []).append(
                                {
                                    "sku": kit_sku,
                                    "available_stock": new_stock,
                                    "is_out_of_stock": False,
                                }
                            )
                else:
                    prev_avail = float(existing_inv.available_stock or 0.0)
                    prev_total = float(existing_inv.total_stock or 0.0)
                    prev_oos = bool(existing_inv.is_out_of_stock)
                    if (
                        abs(new_stock - prev_avail) >= 0.001
                        or abs(new_stock - prev_total) >= 0.001
                        or new_oos != prev_oos
                        or float(existing_inv.reserved_stock or 0.0) != 0.0
                    ):
                        existing_inv.total_stock = new_stock
                        existing_inv.reserved_stock = 0.0
                        existing_inv.safety_stock = 0.0
                        existing_inv.available_stock = new_stock
                        existing_inv.is_out_of_stock = new_oos
                        existing_inv.last_synced_at = now_utc
                        inventories_updated += 1

                        if kit_sku not in seen_qty:
                            seen_qty.add(kit_sku)
                            quantity_changed_skus.append(kit_sku)
                        if (new_oos != prev_oos or abs(new_stock - prev_avail) >= 1.0) and kit_sku not in seen_avail:
                            seen_avail.add(kit_sku)
                            availability_changed_skus.append(kit_sku)
                        if not mp_blocked:
                            if kit_sku not in seen_mp:
                                seen_mp.add(kit_sku)
                                marketplace_eligible_changed_skus.append(kit_sku)
                            if new_oos != prev_oos or abs(new_stock - prev_avail) >= 1.0:
                                marketplace_changed_stock_items_by_store.setdefault(sid, []).append(
                                    {
                                        "sku": kit_sku,
                                        "available_stock": new_stock,
                                        "is_out_of_stock": new_oos,
                                    }
                                )

        return {
            "kits_evaluated": len(target_kits),
            "inventories_updated": inventories_updated,
            "availability_changed_skus": availability_changed_skus,
            "quantity_changed_skus": quantity_changed_skus,
            "marketplace_eligible_changed_skus": marketplace_eligible_changed_skus,
            "marketplace_changed_stock_items_by_store": marketplace_changed_stock_items_by_store,
        }

    async def sync_kits_from_poppies(
        self,
        db: AsyncSession,
        *,
        client: Any,
        category: str = "POPPIES",
        since: Optional[str] = None,
        include_inactive: bool = False,
        limit: int = 100,
        max_pages: int = 50,
        auto_propagate: bool = True,
    ) -> Dict[str, Any]:
        """
        Paginated pull sync from `GET /api/v1/ump/kits`.
        Defaults to `category="POPPIES"` (`281`–`284` Poppies V2 kits).
        Fails closed on Poppies 5xx/timeout without wiping existing Kit records.
        """
        norm_cat = str(category or "POPPIES").strip().upper()
        if norm_cat not in VALID_PULL_KIT_CATEGORIES:
            norm_cat = "POPPIES"

        page_limit = max(1, min(500, int(limit or 100)))
        offset = 0
        total_reported: Optional[int] = None
        synced_count = 0
        created_count = 0
        so_blocked_count = 0
        marketplace_eligible_skus: List[str] = []
        deactivated_marketplace_skus: List[str] = []
        seen_mp_skus: Set[str] = set()
        seen_deact_skus: Set[str] = set()

        for _ in range(max_pages):
            resp = await client.get_kits(
                category=norm_cat,
                since=since,
                include_inactive=include_inactive,
                limit=page_limit,
                offset=offset,
            )
            items = resp.get("items") or resp.get("kits") or []
            if not isinstance(items, list):
                items = []
            if total_reported is None and resp.get("total") is not None:
                try:
                    total_reported = int(resp["total"])
                except (TypeError, ValueError):
                    total_reported = None

            if not items:
                break

            for raw_kit in items:
                if not isinstance(raw_kit, dict):
                    continue
                res = await self.upsert_kit_from_snapshot(
                    db=db,
                    raw_kit=raw_kit,
                    recalculate_stock=True,
                )
                if res.get("skipped_out_of_order"):
                    continue
                synced_count += 1
                if res.get("created"):
                    created_count += 1
                kid = str(res["kit_id"])
                if res.get("marketplace_blocked"):
                    so_blocked_count += 1
                    if res.get("marketplace_deactivated") and kid not in seen_deact_skus:
                        seen_deact_skus.add(kid)
                        deactivated_marketplace_skus.append(kid)
                else:
                    if kid not in seen_mp_skus:
                        seen_mp_skus.add(kid)
                        marketplace_eligible_skus.append(kid)

            offset += len(items)
            if len(items) < page_limit:
                break
            if total_reported is not None and offset >= total_reported:
                break

        await db.commit()

        skus_to_propagate = list(dict.fromkeys(marketplace_eligible_skus + deactivated_marketplace_skus))
        external_sync: List[Dict[str, Any]] = []
        if auto_propagate and skus_to_propagate:
            from app.services.poppies_channel_push import propagate_skus_to_external_channel

            for ext_ch in PROPAGATED_EXTERNAL_CHANNELS:
                try:
                    external_sync.extend(
                        await propagate_skus_to_external_channel(
                            db=db,
                            raw_channel_code=ext_ch,
                            skus=skus_to_propagate,
                        )
                    )
                except Exception as ext_ex:
                    logger.warning(f"Kit sync propagation to {ext_ch} failed: {ext_ex}")
            try:
                from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

                haravan_inventory_sync_service.schedule_debounced_skus(skus_to_propagate)
            except Exception:
                pass

        return {
            "success": True,
            "category": norm_cat,
            "total_remote": total_reported if total_reported is not None else synced_count,
            "synced_count": synced_count,
            "created_count": created_count,
            "so_marketplace_blocked_count": so_blocked_count,
            "marketplace_eligible_skus": marketplace_eligible_skus,
            "deactivated_marketplace_skus": deactivated_marketplace_skus,
            "external_channel_sync": external_sync,
        }

    async def list_local_kits(
        self,
        db: AsyncSession,
        *,
        category: Optional[str] = None,
        include_inactive: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """List synced `281`–`284` Poppies Kit/SO products stored in UMP."""
        stmt = select(Product).where(self._kit_prefix_filter()).order_by(Product.sku.asc())
        if not include_inactive:
            stmt = stmt.where(Product.is_active == True)
        rows = list((await db.execute(stmt)).scalars().all())

        norm_filter = normalize_kit_category(category) if (category and str(category).strip().upper() not in ("ALL", "POPPIES")) else None
        now_utc = datetime.now(timezone.utc)
        filtered: List[Dict[str, Any]] = []
        for p in rows:
            km = get_kit_metadata(p) or {}
            cat = normalize_kit_category(km.get("kit_category"), p.sku) or "UNKNOWN"
            if norm_filter and cat != norm_filter:
                continue
            filtered.append(
                {
                    "id": str(p.id),
                    "kit_id": str(p.sku),
                    "kit_category": cat,
                    "name": str(p.name or ""),
                    "unit": str(p.unit or ""),
                    "sale_price": float(p.base_price or 0.0),
                    "is_active": bool(p.is_active),
                    "is_expired": is_kit_expired(km, now=now_utc),
                    "publish_on_marketplaces_default": bool(
                        km.get("publish_on_marketplaces_default", cat != "SO")
                    ),
                    "marketplace_blocked": is_marketplace_blocked_kit(p, now=now_utc),
                    "from_date": km.get("from_date"),
                    "to_date": km.get("to_date"),
                    "components": list(km.get("components") or []),
                    "synced_at": km.get("synced_at"),
                }
            )

        total = len(filtered)
        safe_offset = max(0, int(offset or 0))
        safe_limit = max(1, min(500, int(limit or 100)))
        return {
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
            "items": filtered[safe_offset : safe_offset + safe_limit],
        }


poppies_kit_service = PoppiesKitService()
