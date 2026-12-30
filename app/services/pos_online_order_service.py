import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import AppException, ValidationError
from app.models.channel import Channel
from app.models.haravan_order import HaravanOrder
from app.models.order import OrderItem, UnifiedOrder, UnifiedOrderStatus
from app.models.product import ChannelProductMapping, Product
from app.models.store import Store
from app.schemas.pos_online_order import (
    NormalizedOnlineOrder,
    NormalizedOnlineOrderItem,
    PosOnlineOrderSearchResult,
)
from app.services.haravan_order_service import HaravanOrderService
from app.services.order_service import (
    _batch_resolve_products_by_haravan_ids,
    _parse_safe_bigint_id,
)
from app.services.poppies_channels import CANONICAL_CHANNEL_META_MAP, normalize_channel_code

logger = logging.getLogger("naman_portal.pos_online_orders")

HARAVAN_SOURCE_TO_CANONICAL: Dict[str, str] = {
    "shopee": "SHOPEE",
    "shopee_mall": "SHOPEE",
    "shopeemart": "SHOPEEMART",
    "shopee_mart": "SHOPEEMART",
    "shopeefood": "SHOPEEFOOD",
    "shopee_food": "SHOPEEFOOD",
    "now": "SHOPEEFOOD",
    "now_vn": "SHOPEEFOOD",
    "grab": "GRAB",
    "grabmart": "GRAB",
    "grab_mart": "GRAB",
    "lazada": "LAZADA",
    "lazada_mall": "LAZADA",
    "tiktok": "TIKTOK",
    "tiktokshop": "TIKTOK",
    "tiktok_shop": "TIKTOK",
    "tts": "TIKTOK",
    "web": "WEB",
    "omni_web": "WEB",
    "website": "WEB",
    "haravan": "WEB",
    "haravan_web": "WEB",
    "checkout_next": "WEB",
    "zalo": "ZALO",
    "zalo_oa": "ZALO",
    "zalo_mini_app": "ZALO",
    "zalo_app": "ZALO",
    "fb": "FACEBOOK",
    "facebook": "FACEBOOK",
    "fb_shop": "FACEBOOK",
    "messenger": "FACEBOOK",
    "instagram": "INSTAGRAM",
    "ig": "INSTAGRAM",
    "ig_shop": "INSTAGRAM",
    "googleshop": "GOOGLESHOP",
    "google_shop": "GOOGLESHOP",
    "gg_shop": "GOOGLESHOP",
    "google": "GOOGLESHOP",
    "harasocial": "HARASOCIAL",
    "hara_social": "HARASOCIAL",
    "harasocial_chat": "HARASOCIAL",
    "phone": "PHONE",
    "hotline": "PHONE",
    "tel": "PHONE",
    "staff": "PHONE",
    "haravan_draft_order": "PHONE",
    "pos": "STORE",
    "store": "STORE",
    "offline": "STORE",
}

_WEIGHT_UNITS = {"kg", "g", "gr", "gram", "grams"}
_VARIANT_WEIGHT_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(kg|g|gr|gram|grams)\s*$", re.IGNORECASE)
_COMBO_SKU_RE = re.compile(r"^28\d{4,}$")
_MASKED_ONLY_RE = re.compile(r"^[*xX\s._-]+$")

_HARAVAN_STATUS_MAP: Dict[str, str] = {
    "Đơn hàng mới": "PENDING",
    "Đã phân tuyến": "CONFIRMED",
    "Yêu cầu phân tuyến lại": "PENDING",
    "Đã đóng gói": "READY",
    "Đã gửi vận đơn": "SHIPPING",
    "Hoàn thành": "COMPLETED",
    "Đã hủy": "CANCELLED",
}

_UNIFIED_STATUS_MAP: Dict[str, str] = {
    UnifiedOrderStatus.PENDING.value: "PENDING",
    UnifiedOrderStatus.ACCEPTED.value: "CONFIRMED",
    UnifiedOrderStatus.PREPARING.value: "PREPARING",
    UnifiedOrderStatus.READY.value: "READY",
    UnifiedOrderStatus.PICKED_UP.value: "SHIPPING",
    UnifiedOrderStatus.DELIVERED.value: "COMPLETED",
    UnifiedOrderStatus.CANCELLED.value: "CANCELLED",
}


def _ensure_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _escape_like(keyword: str) -> str:
    return (
        keyword.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def normalize_branch_code(raw: Optional[str]) -> Optional[str]:
    """Normalize branch input ('CH10001' or '10001') to 5-digit store code."""
    cleaned = (raw or "").strip().upper()
    if not cleaned:
        return None
    normalized = re.sub(r"^CH(?=\d)", "", cleaned)
    return normalized or None


def resolve_canonical_channel(
    raw_source: Optional[str],
    payload_source_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Map raw Haravan/Unified source into Poppies Canonical channel metadata."""
    src_clean = (raw_source or "").strip().lower()
    payload_clean = (payload_source_name or "").strip().lower()

    if src_clean == "omni_web" and payload_clean in HARAVAN_SOURCE_TO_CANONICAL:
        canon = HARAVAN_SOURCE_TO_CANONICAL[payload_clean]
    elif src_clean in HARAVAN_SOURCE_TO_CANONICAL:
        canon = HARAVAN_SOURCE_TO_CANONICAL[src_clean]
    elif payload_clean in HARAVAN_SOURCE_TO_CANONICAL:
        canon = HARAVAN_SOURCE_TO_CANONICAL[payload_clean]
    else:
        canon = normalize_channel_code(src_clean or payload_clean or "WEB") or "WEB"

    meta = CANONICAL_CHANNEL_META_MAP.get(canon) or {}
    return {
        "channel_code": canon,
        "channel_name": meta.get("channel_name"),
        "arito_channel_code": meta.get("arito_channel_code"),
        "has_partner_pricing": bool(meta.get("has_partner_pricing", False)),
        "earn_enabled": bool(meta.get("earn_enabled", False)),
    }


def clean_barcode(raw: Any) -> Optional[str]:
    """Strip whitespace-only barcodes (common in synced POS records) to None."""
    val = str(raw or "").strip()
    return val or None


def sanitize_phone(raw: Any) -> Tuple[Optional[str], Optional[str], bool]:
    """
    Detect platform-masked phone numbers ('****', '***', fewer than 8 digits).
    Returns `(clean_phone, raw_phone_if_masked, is_phone_masked)`.
    """
    raw_str = str(raw or "").strip()
    if not raw_str:
        return None, None, False
    if "*" in raw_str or "x" in raw_str.lower():
        return None, raw_str, True
    digits = re.sub(r"\D", "", raw_str)
    if len(digits) < 8:
        return None, raw_str, True
    return raw_str, None, False


def sanitize_customer_name(raw: Any) -> Optional[str]:
    """Return None when customer name is blank or purely masked characters."""
    val = str(raw or "").strip()
    if not val or _MASKED_ONLY_RE.fullmatch(val):
        return None
    return val


def is_combo_sku(sku: Optional[str]) -> bool:
    """Return True if SKU follows Nam An combo/kit 28xxxx convention."""
    return bool(_COMBO_SKU_RE.fullmatch((sku or "").strip()))


def parse_variant_weight_kg(variant_title: Optional[str]) -> Optional[float]:
    """Parse exact single weight label (e.g. '50G' -> 0.05, '1Kg' -> 1.0) into KG."""
    raw = str(variant_title or "").strip()
    if not raw:
        return None
    match = _VARIANT_WEIGHT_RE.match(raw)
    if not match:
        return None
    try:
        val = float(match.group(1).replace(",", "."))
    except ValueError:
        return None
    if val <= 0:
        return None
    unit = match.group(2).lower()
    return round(val if unit == "kg" else val / 1000.0, 4)


def is_product_weight_item(
    product: Optional[Product],
    raw_grab_item: Optional[Dict[str, Any]] = None,
) -> bool:
    """Determine if a line item represents a weighted (KG) item in ERP/POS."""
    if isinstance(raw_grab_item, dict) and bool(raw_grab_item.get("soldByWeight", False)):
        return True
    if product is None:
        return False
    unit_lower = (product.unit or "").strip().lower()
    if unit_lower in _WEIGHT_UNITS:
        return True
    meta = product.metadata_json if isinstance(product.metadata_json, dict) else {}
    if bool(meta.get("is_weight_item")):
        return True
    try:
        cr = float(product.conversion_rate or 1.0)
    except (TypeError, ValueError):
        cr = 1.0
    return cr > 0 and abs(cr - 1.0) > 1e-6


def _extract_grab_weight_kg(raw_grab_item: Optional[Dict[str, Any]]) -> Optional[float]:
    if not isinstance(raw_grab_item, dict) or not raw_grab_item.get("soldByWeight"):
        return None
    weight = raw_grab_item.get("weight")
    if not isinstance(weight, dict):
        return None
    try:
        val = float(weight.get("value") or 0)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    unit = str(weight.get("unit") or "").strip().lower()
    if unit in ("kg", "kilogram", "kilograms"):
        return round(val, 4)
    return round(val / 1000.0, 4)


def _resolve_weight_conversion_rate(
    product: Optional[Product],
    variant_title: Optional[str] = None,
    raw_grab_item: Optional[Dict[str, Any]] = None,
) -> float:
    variant_kg = parse_variant_weight_kg(variant_title)
    if variant_kg is not None:
        return variant_kg
    grab_kg = _extract_grab_weight_kg(raw_grab_item)
    if grab_kg is not None:
        return grab_kg
    if product is not None:
        try:
            cr = float(product.conversion_rate or 1.0)
            if cr > 0:
                return round(cr, 4)
        except (TypeError, ValueError):
            pass
    return 1.0


def _combine_notes(customer_note: Optional[str], admin_note: Optional[str]) -> Optional[str]:
    cust = (customer_note or "").strip()
    admin = (admin_note or "").strip()
    if cust and admin:
        if cust == admin:
            return cust
        return f"{cust}\n[CS]: {admin}"
    return cust or admin or None


def _normalize_line_item(
    *,
    sku: str,
    raw_name: str,
    variant_title: Optional[str],
    ordered_quantity: int,
    pack_price: float,
    pack_original_price: float,
    line_discount: float,
    explicit_line_total: Optional[float],
    raw_barcode: Any,
    external_item_id: Optional[str],
    notes: Optional[str],
    properties: List[Dict[str, Any]],
    product: Optional[Product],
    raw_grab_item: Optional[Dict[str, Any]] = None,
) -> NormalizedOnlineOrderItem:
    clean_sku = (sku or "").strip() or "UNKNOWN"
    is_combo = is_combo_sku(clean_sku)
    is_weight = (not is_combo) and is_product_weight_item(product, raw_grab_item=raw_grab_item)

    if is_weight:
        conversion_rate = _resolve_weight_conversion_rate(
            product=product,
            variant_title=variant_title,
            raw_grab_item=raw_grab_item,
        )
        quantity = round(ordered_quantity * conversion_rate, 4)
        unit = "KG"
        price = round(pack_price / conversion_rate, 2) if conversion_rate > 0 else round(pack_price, 2)
        original_price = (
            round(pack_original_price / conversion_rate, 2)
            if conversion_rate > 0
            else round(pack_original_price, 2)
        )
    else:
        conversion_rate = 1.0
        quantity = float(ordered_quantity)
        prod_unit = (product.unit or "").strip() if product else ""
        unit = "Combo" if is_combo else (prod_unit or (variant_title or "").strip() or "Cái")
        price = round(pack_price, 2)
        original_price = round(pack_original_price, 2)

    computed_total = round(max(0.0, pack_price * ordered_quantity - line_discount), 2)
    line_total = round(explicit_line_total, 2) if explicit_line_total is not None else computed_total

    display_name = (raw_name or "").strip()
    if product and (
        not display_name or display_name.lower().startswith("grabmart product ")
    ):
        display_name = product.name
    if not display_name:
        display_name = clean_sku

    barcode = clean_barcode(raw_barcode) or (clean_barcode(product.barcode) if product else None)

    if is_combo:
        match_status = "COMBO_KIT"
    elif product is not None:
        match_status = "MATCHED"
    else:
        match_status = "UNMATCHED_EXTERNAL_ID"

    return NormalizedOnlineOrderItem(
        sku=clean_sku,
        barcode=barcode,
        name=display_name,
        title=display_name,
        variant_title=(variant_title or "").strip() or None,
        quantity=quantity,
        ordered_quantity=ordered_quantity,
        conversion_rate=conversion_rate,
        unit=unit,
        is_weight_item=is_weight,
        is_combo_kit=is_combo,
        price=price,
        original_price=original_price,
        pack_price=round(pack_price, 2),
        line_discount=round(line_discount, 2),
        line_total=line_total,
        external_item_id=external_item_id,
        notes=(notes or "").strip() or None,
        properties=properties,
        sku_match_status=match_status,
    )


def _extract_haravan_contact_and_address(
    row: HaravanOrder,
) -> Tuple[Optional[str], Optional[str], Optional[str], bool, Optional[str]]:
    payload = row.payload if isinstance(row.payload, dict) else {}
    ship = payload.get("shipping_address") if isinstance(payload.get("shipping_address"), dict) else {}
    cust = payload.get("customer") if isinstance(payload.get("customer"), dict) else {}
    bill = payload.get("billing_address") if isinstance(payload.get("billing_address"), dict) else {}

    fn = str(cust.get("first_name") or "").strip()
    ln = str(cust.get("last_name") or "").strip()
    full_cust = f"{fn} {ln}".strip()
    mirror_first = str(row.customer_name or "").split("|")[0].strip()

    customer_name: Optional[str] = None
    for cand in (ship.get("name"), full_cust, bill.get("name"), mirror_first):
        customer_name = sanitize_customer_name(cand)
        if customer_name:
            break

    customer_phone: Optional[str] = None
    raw_phone_if_masked: Optional[str] = None
    is_masked = False
    for cand in (ship.get("phone"), cust.get("phone"), bill.get("phone"), row.customer_phone):
        c_phone, masked_raw, masked = sanitize_phone(cand)
        if c_phone:
            customer_phone = c_phone
            raw_phone_if_masked = None
            is_masked = False
            break
        if masked and not is_masked:
            raw_phone_if_masked = masked_raw
            is_masked = True

    addr_src = ship if any(ship.get(k) for k in ("address1", "ward", "district", "province")) else bill
    addr_parts = [
        str(addr_src.get(k) or "").strip()
        for k in ("address1", "address2", "ward", "district", "province")
        if str(addr_src.get(k) or "").strip()
    ]
    delivery_address = ", ".join(addr_parts) or None
    return customer_name, customer_phone, raw_phone_if_masked, is_masked, delivery_address


def _serialize_haravan_order(
    row: HaravanOrder,
    matched_by: str,
    products_by_sku: Dict[str, Product],
) -> NormalizedOnlineOrder:
    payload = row.payload if isinstance(row.payload, dict) else {}
    internal = row.internal if isinstance(row.internal, dict) else {}

    raw_source = str(row.source or payload.get("source") or payload.get("source_name") or "web").strip()
    channel_meta = resolve_canonical_channel(raw_source, payload.get("source_name"))

    branch_code = normalize_branch_code(row.assigned_store or internal.get("assigned_store"))
    branch_name = HaravanOrderService.ASSIGNMENT_STORES.get(branch_code) if branch_code else None

    customer_name, customer_phone, raw_masked_phone, is_phone_masked, delivery_address = (
        _extract_haravan_contact_and_address(row)
    )

    customer_note = str(payload.get("note") or "").strip() or None
    admin_note = str(internal.get("admin_notes") or internal.get("assignment_note") or "").strip() or None
    note = _combine_notes(customer_note, admin_note)

    fulfillments = payload.get("fulfillments") if isinstance(payload.get("fulfillments"), list) else []
    first_f = fulfillments[0] if fulfillments and isinstance(fulfillments[0], dict) else {}
    tracking_code = (
        str(internal.get("actual_tracking_code") or "").strip()
        or str(internal.get("tracking_code") or "").strip()
        or str(first_f.get("tracking_number") or "").strip()
        or None
    )
    carrier = (
        str(internal.get("actual_carrier") or "").strip()
        or str(internal.get("shipping_carrier") or "").strip()
        or str(internal.get("carrier") or "").strip()
        or str(first_f.get("tracking_company") or "").strip()
        or None
    )

    items_out: List[NormalizedOnlineOrderItem] = []
    for li in payload.get("line_items") or []:
        if not isinstance(li, dict):
            continue
        sku = str(li.get("sku") or li.get("product_id") or li.get("id") or "UNKNOWN").strip()
        product = products_by_sku.get(sku)

        raw_qty = HaravanOrder.parse_money(li.get("quantity"))
        ordered_qty = max(1, int(round(raw_qty))) if raw_qty is not None and raw_qty > 0 else 1

        parsed_price = HaravanOrder.parse_money(li.get("price"))
        pack_price = parsed_price if parsed_price is not None else 0.0
        parsed_orig = HaravanOrder.parse_money(li.get("price_original"))
        pack_original = parsed_orig if parsed_orig is not None else pack_price
        line_discount = HaravanOrder.parse_money(li.get("total_discount")) or 0.0

        raw_props = li.get("properties")
        props = [p for p in raw_props if isinstance(p, dict)] if isinstance(raw_props, list) else []

        ext_item_id = (
            str(li.get("id") or "").strip()
            or (str(li.get("product_id") or "").strip() or None)
        )
        items_out.append(
            _normalize_line_item(
                sku=sku,
                raw_name=str(li.get("title") or li.get("name") or sku),
                variant_title=str(li.get("variant_title") or "").strip() or None,
                ordered_quantity=ordered_qty,
                pack_price=pack_price,
                pack_original_price=pack_original,
                line_discount=line_discount,
                explicit_line_total=None,
                raw_barcode=li.get("barcode"),
                external_item_id=ext_item_id,
                notes=str(li.get("note") or "").strip() or None,
                properties=props,
                product=product,
            )
        )

    parsed_subtotal = HaravanOrder.parse_money(payload.get("subtotal_price"))
    subtotal_price = (
        round(parsed_subtotal, 2)
        if parsed_subtotal is not None
        else round(sum(i.line_total for i in items_out), 2)
    )
    discount_amount = round(HaravanOrder.parse_money(payload.get("total_discounts")) or 0.0, 2)

    delivery_fee = 0.0
    for sl in payload.get("shipping_lines") or []:
        if isinstance(sl, dict):
            delivery_fee += HaravanOrder.parse_money(sl.get("price")) or 0.0
    delivery_fee = round(delivery_fee, 2)

    parsed_total = HaravanOrder.parse_money(row.total_price)
    if parsed_total is None:
        parsed_total = HaravanOrder.parse_money(payload.get("total_price"))
    total_price = round(parsed_total if parsed_total is not None else 0.0, 2)

    proc_status = str(row.order_processing_status or "").strip() or "Đơn hàng mới"
    is_cancelled = (
        str(row.cancelled_status or "").strip().lower() == "cancelled"
        or bool(payload.get("cancelled_at"))
        or proc_status == "Đã hủy"
    )
    cancel_reason = (
        str(internal.get("cancel_reason") or "").strip()
        or str(payload.get("cancel_reason") or "").strip()
        or None
    )
    normalized_status = "CANCELLED" if is_cancelled else _HARAVAN_STATUS_MAP.get(proc_status, "PENDING")

    order_num = str(row.order_number or payload.get("name") or row.id).strip()
    return NormalizedOnlineOrder(
        order_number=order_num,
        order_code=order_num,
        external_order_id=str(row.id),
        display_order_id=order_num,
        origin_table="haravan_orders",
        matched_by=matched_by,  # type: ignore[arg-type]
        source_name=raw_source,
        channel_code=channel_meta["channel_code"],
        channel_name=channel_meta["channel_name"],
        arito_channel_code=channel_meta["arito_channel_code"],
        has_partner_pricing=channel_meta["has_partner_pricing"],
        earn_enabled=channel_meta["earn_enabled"],
        branch_code=branch_code,
        branch_name=branch_name,
        customer_name=customer_name,
        customer_phone=customer_phone,
        raw_customer_phone=raw_masked_phone,
        is_phone_masked=is_phone_masked,
        delivery_address=delivery_address,
        note=note,
        customer_note=customer_note,
        admin_note=admin_note,
        tracking_code=tracking_code,
        carrier=carrier,
        subtotal_price=subtotal_price,
        discount_amount=discount_amount,
        delivery_fee=delivery_fee,
        total_price=total_price,
        financial_status=str(row.financial_status or payload.get("financial_status") or "pending").strip().lower(),
        fulfillment_status=str(row.fulfillment_status or payload.get("fulfillment_status") or "notfulfilled").strip().lower(),
        status=normalized_status,  # type: ignore[arg-type]
        processing_status=proc_status,
        is_cancelled=is_cancelled,
        cancel_reason=cancel_reason,
        created_at=row.haravan_created_at or row.synced_at,
        updated_at=row.haravan_updated_at or row.synced_at,
        items=items_out,
    )


def _match_grab_raw_item(raw_payload: Optional[Dict[str, Any]], sku: str, idx: int) -> Optional[Dict[str, Any]]:
    if not isinstance(raw_payload, dict) or not isinstance(raw_payload.get("items"), list):
        return None
    raw_items = [x for x in raw_payload["items"] if isinstance(x, dict)]
    if idx < len(raw_items) and str(raw_items[idx].get("id") or "").strip() == sku:
        return raw_items[idx]
    for itm in raw_items:
        if str(itm.get("id") or "").strip() == sku:
            return itm
    return None


def _serialize_unified_order(
    order: UnifiedOrder,
    matched_by: str,
    products_by_id: Dict[str, Product],
    products_by_sku: Dict[str, Product],
    cpm_product_by_channel_item: Dict[Tuple[str, str], Product],
) -> NormalizedOnlineOrder:
    raw = order.raw_payload if isinstance(order.raw_payload, dict) else {}
    ch_code_raw = order.channel.code if order.channel else "WEB"
    channel_meta = resolve_canonical_channel(ch_code_raw)

    branch_code = normalize_branch_code(order.store.code if order.store else None)
    branch_name = (
        (order.store.name if order.store else None)
        or (HaravanOrderService.ASSIGNMENT_STORES.get(branch_code) if branch_code else None)
    )

    receiver = raw.get("receiver") if isinstance(raw.get("receiver"), dict) else {}
    customer_name = sanitize_customer_name(order.customer_name) or sanitize_customer_name(receiver.get("name"))

    vc = order.virtual_contact or {}
    c_phone, masked_raw, is_masked = sanitize_phone(order.customer_phone)
    if not c_phone:
        for fallback_phone in (receiver.get("phone"), vc.get("phoneNumber")):
            alt_phone, alt_masked, alt_is_masked = sanitize_phone(fallback_phone)
            if alt_phone:
                c_phone, masked_raw, is_masked = alt_phone, None, False
                break
            if alt_is_masked and not is_masked:
                masked_raw, is_masked = alt_masked, True

    s2s_details = raw.get("s2s_order_details") if isinstance(raw.get("s2s_order_details"), dict) else {}
    customer_note = (
        str(raw.get("message_to_seller") or "").strip()
        or str(raw.get("note") or "").strip()
        or str(s2s_details.get("note") or "").strip()
        or None
    )

    packages = raw.get("package_list") if isinstance(raw.get("package_list"), list) else []
    first_pkg = packages[0] if packages and isinstance(packages[0], dict) else {}
    tracking_code = (
        str(raw.get("tracking_no") or "").strip()
        or str(first_pkg.get("package_number") or "").strip()
        or None
    )
    carrier = (
        str(raw.get("shipping_carrier") or "").strip()
        or str(first_pkg.get("shipping_carrier") or "").strip()
        or None
    )

    items_out: List[NormalizedOnlineOrderItem] = []
    for idx, oi in enumerate(order.items or []):
        product = (
            products_by_id.get(str(oi.product_id))
            if oi.product_id
            else None
        ) or products_by_sku.get(str(oi.sku).strip()) or cpm_product_by_channel_item.get(
            (str(order.channel_id), str(oi.sku).strip())
        )
        raw_grab = _match_grab_raw_item(raw, str(oi.sku).strip(), idx)
        ordered_qty = max(1, int(oi.quantity or 1))
        pack_price = float(oi.unit_price or 0.0)
        line_total_val = float(oi.total_price or 0.0)
        if line_total_val <= 0 and pack_price > 0:
            line_total_val = round(pack_price * ordered_qty, 2)

        props: List[Dict[str, Any]] = []
        if isinstance(oi.modifiers, list):
            props = [m for m in oi.modifiers if isinstance(m, dict)]
        elif isinstance(oi.modifiers, dict):
            props = [oi.modifiers]

        ext_item_id = (
            str(raw_grab.get("grabItemID") or "").strip()
            if isinstance(raw_grab, dict)
            else str(oi.sku).strip()
        )
        item_notes = oi.notes or (
            str(raw_grab.get("specifications") or "").strip() if isinstance(raw_grab, dict) else None
        )
        items_out.append(
            _normalize_line_item(
                sku=str(product.sku if product else oi.sku),
                raw_name=str(oi.item_name or ""),
                variant_title=None,
                ordered_quantity=ordered_qty,
                pack_price=pack_price,
                pack_original_price=pack_price,
                line_discount=0.0,
                explicit_line_total=line_total_val,
                raw_barcode=None,
                external_item_id=ext_item_id or None,
                notes=item_notes,
                properties=props,
                product=product,
                raw_grab_item=raw_grab,
            )
        )

    raw_status = order.status.value if hasattr(order.status, "value") else str(order.status)
    is_cancelled = raw_status == UnifiedOrderStatus.CANCELLED.value
    norm_status = _UNIFIED_STATUS_MAP.get(raw_status, "PENDING")

    payment_type = str(raw.get("paymentType") or "").strip().upper()
    if is_cancelled:
        financial_status = "cancelled"
        fulfillment_status = "cancelled"
    else:
        financial_status = "pending" if payment_type == "CASH" else "paid"
        if norm_status in ("COMPLETED", "SHIPPING"):
            fulfillment_status = "fulfilled"
        elif norm_status == "READY":
            fulfillment_status = "partial"
        else:
            fulfillment_status = "notfulfilled"

    display_id = str(order.display_order_id or "").strip() or None
    preferred_number = (
        display_id
        if (channel_meta["channel_code"] == "GRAB" and display_id)
        else str(order.channel_order_id or display_id or order.order_code)
    )

    return NormalizedOnlineOrder(
        order_number=preferred_number,
        order_code=str(order.order_code),
        external_order_id=str(order.channel_order_id),
        display_order_id=display_id,
        origin_table="unified_orders",
        matched_by=matched_by,  # type: ignore[arg-type]
        source_name=ch_code_raw,
        channel_code=channel_meta["channel_code"],
        channel_name=channel_meta["channel_name"],
        arito_channel_code=channel_meta["arito_channel_code"],
        has_partner_pricing=channel_meta["has_partner_pricing"],
        earn_enabled=channel_meta["earn_enabled"],
        branch_code=branch_code,
        branch_name=branch_name,
        customer_name=customer_name,
        customer_phone=c_phone,
        raw_customer_phone=masked_raw,
        is_phone_masked=is_masked,
        delivery_address=str(order.delivery_address or "").strip() or None,
        note=customer_note,
        customer_note=customer_note,
        admin_note=None,
        tracking_code=tracking_code,
        carrier=carrier,
        subtotal_price=round(float(order.subtotal_amount or 0.0), 2),
        discount_amount=round(float(order.discount_amount or 0.0), 2),
        delivery_fee=round(float(order.delivery_fee or 0.0), 2),
        total_price=round(float(order.total_amount or 0.0), 2),
        financial_status=financial_status,
        fulfillment_status=fulfillment_status,
        status=norm_status,  # type: ignore[arg-type]
        processing_status=raw_status,
        is_cancelled=is_cancelled,
        cancel_reason=str(order.cancellation_reason or "").strip() or None,
        created_at=order.order_time or order.created_at,
        updated_at=order.updated_at or order.completed_at or order.order_time,
        items=items_out,
    )


async def _batch_load_products(
    db: AsyncSession,
    haravan_rows: Sequence[HaravanOrder],
    unified_rows: Sequence[UnifiedOrder],
) -> Tuple[Dict[str, Product], Dict[str, Product], Dict[Tuple[str, str], Product]]:
    skus: set[str] = set()
    product_ids: set[str] = set()
    channel_item_pairs: List[Tuple[str, str]] = []

    for h in haravan_rows:
        payload = h.payload if isinstance(h.payload, dict) else {}
        for li in payload.get("line_items") or []:
            if isinstance(li, dict) and li.get("sku"):
                skus.add(str(li["sku"]).strip())

    for u in unified_rows:
        for oi in u.items or []:
            if oi.product_id:
                product_ids.add(str(oi.product_id))
            if oi.sku:
                sku_s = str(oi.sku).strip()
                skus.add(sku_s)
                if not oi.product_id:
                    channel_item_pairs.append((str(u.channel_id), sku_s))

    products_by_id: Dict[str, Product] = {}
    products_by_sku: Dict[str, Product] = {}
    if skus or product_ids:
        clauses = []
        if skus:
            clauses.append(Product.sku.in_(sorted(skus)))
        if product_ids:
            clauses.append(Product.id.in_(sorted(product_ids)))
        res = await db.execute(select(Product).where(or_(*clauses)))
        for prod in res.scalars().all():
            products_by_id[str(prod.id)] = prod
            products_by_sku[str(prod.sku).strip()] = prod

    cpm_map: Dict[Tuple[str, str], Product] = {}
    if channel_item_pairs:
        ch_ids = sorted({cid for cid, _ in channel_item_pairs})
        item_ids = sorted({iid for _, iid in channel_item_pairs if iid not in products_by_sku})
        if item_ids:
            res = await db.execute(
                select(ChannelProductMapping)
                .options(selectinload(ChannelProductMapping.product))
                .where(
                    ChannelProductMapping.channel_id.in_(ch_ids),
                    ChannelProductMapping.channel_item_id.in_(item_ids),
                )
            )
            for cpm in res.scalars().all():
                if cpm.product is not None and cpm.channel_item_id:
                    cpm_map[(str(cpm.channel_id), str(cpm.channel_item_id).strip())] = cpm.product

        unresolved_pairs = [
            (cid, iid)
            for cid, iid in channel_item_pairs
            if iid not in products_by_sku
            and (cid, iid) not in cpm_map
            and _parse_safe_bigint_id(iid) is not None
        ]
        if unresolved_pairs:
            hvm_matched = await _batch_resolve_products_by_haravan_ids(
                [iid for _, iid in unresolved_pairs], db
            )
            for cid, iid in unresolved_pairs:
                prod = hvm_matched.get(iid)
                if prod is not None:
                    cpm_map[(cid, iid)] = prod
                    products_by_id.setdefault(str(prod.id), prod)
                    if getattr(prod, "sku", None):
                        products_by_sku.setdefault(str(prod.sku).strip(), prod)

    return products_by_id, products_by_sku, cpm_map


class PosOnlineOrderService:
    """Lookup & normalization service for AI-POS F10 Online Order integration."""

    @staticmethod
    def _unified_query():
        return select(UnifiedOrder).options(
            selectinload(UnifiedOrder.channel),
            selectinload(UnifiedOrder.store),
            selectinload(UnifiedOrder.items),
        )

    @staticmethod
    async def _is_shopee_mall_direct_enabled(db: AsyncSession) -> bool:
        try:
            from app.models.shopee_mapping import ShopeeSyncSetting

            row = (
                await db.execute(
                    select(
                        ShopeeSyncSetting.order_sync_enabled,
                        ShopeeSyncSetting.dedupe_haravan_shopee_orders,
                    ).where(ShopeeSyncSetting.id == "default")
                )
            ).first()
            return bool(row and row[0] and row[1])
        except Exception:
            return False

    @classmethod
    async def lookup_online_order(
        cls,
        db: AsyncSession,
        raw_code: str,
        branch_code: Optional[str] = None,
    ) -> NormalizedOnlineOrder:
        cleaned = (raw_code or "").strip()
        if not cleaned or len(cleaned) > 128:
            raise ValidationError("Mã đơn hàng tra cứu không hợp lệ (trống hoặc vượt quá 128 ký tự).")

        stripped = cleaned.lstrip("#").strip()
        if not stripped:
            raise ValidationError("Mã đơn hàng tra cứu không hợp lệ.")

        upper_variants = sorted({cleaned.upper(), stripped.upper(), f"#{stripped.upper()}"})
        norm_branch = normalize_branch_code(branch_code)
        prefer_direct_shopee = await cls._is_shopee_mall_direct_enabled(db)

        # 0. When Shopee Mall direct sync is active, prioritize UnifiedOrder (SHOPEE) over Haravan mirror
        if prefer_direct_shopee:
            res = await db.execute(
                cls._unified_query()
                .where(
                    UnifiedOrder.channel.has(func.upper(Channel.code).in_(["SHOPEE", "SHOPEE_MALL"])),
                    or_(
                        func.upper(UnifiedOrder.order_code).in_(upper_variants),
                        func.upper(UnifiedOrder.channel_order_id).in_(upper_variants),
                    ),
                )
                .order_by(UnifiedOrder.created_at.desc())
                .limit(1)
            )
            direct_shopee_hit = res.scalar_one_or_none()
            if direct_shopee_hit is not None:
                matched_by = (
                    "order_code"
                    if str(direct_shopee_hit.order_code or "").upper() in upper_variants
                    else "channel_order_id"
                )
                by_id, by_sku, cpm_map = await _batch_load_products(db, [], [direct_shopee_hit])
                return _serialize_unified_order(direct_shopee_hit, matched_by, by_id, by_sku, cpm_map)

        # 1. Haravan exact order_number or id
        h_order_clauses = []
        if norm_branch:
            h_order_clauses.append(case((HaravanOrder.assigned_store == norm_branch, 0), else_=1))
        h_order_clauses.extend([HaravanOrder.haravan_created_at.desc().nullslast(), HaravanOrder.id.desc()])

        res = await db.execute(
            select(HaravanOrder)
            .where(
                HaravanOrder.order_processing_status != "Đơn nháp",
                or_(func.upper(HaravanOrder.order_number).in_(upper_variants), HaravanOrder.id == stripped),
            )
            .order_by(*h_order_clauses)
            .limit(1)
        )
        haravan_hit = res.scalar_one_or_none()
        if haravan_hit is not None:
            matched_by = (
                "order_number"
                if str(haravan_hit.order_number or "").upper() in upper_variants
                else "order_id"
            )
            _, by_sku, _ = await _batch_load_products(db, [haravan_hit], [])
            return _serialize_haravan_order(haravan_hit, matched_by=matched_by, products_by_sku=by_sku)

        # 2. UnifiedOrder exact order_code or channel_order_id
        res = await db.execute(
            cls._unified_query()
            .where(
                or_(
                    func.upper(UnifiedOrder.order_code).in_(upper_variants),
                    func.upper(UnifiedOrder.channel_order_id).in_(upper_variants),
                )
            )
            .order_by(UnifiedOrder.created_at.desc())
            .limit(1)
        )
        unified_hit = res.scalar_one_or_none()
        if unified_hit is not None:
            matched_by = (
                "order_code"
                if str(unified_hit.order_code or "").upper() in upper_variants
                else "channel_order_id"
            )
            by_id, by_sku, cpm_map = await _batch_load_products(db, [], [unified_hit])
            return _serialize_unified_order(unified_hit, matched_by, by_id, by_sku, cpm_map)

        # 3. UnifiedOrder display_order_id (with optional branch_code disambiguation)
        res = await db.execute(
            cls._unified_query()
            .where(func.upper(UnifiedOrder.display_order_id).in_(upper_variants))
            .order_by(UnifiedOrder.created_at.desc())
            .limit(10)
        )
        display_hits = list(res.scalars().all())
        if display_hits:
            chosen = display_hits[0]
            if norm_branch:
                for cand in display_hits:
                    if normalize_branch_code(cand.store.code if cand.store else None) == norm_branch:
                        chosen = cand
                        break
            by_id, by_sku, cpm_map = await _batch_load_products(db, [], [chosen])
            return _serialize_unified_order(chosen, "display_order_id", by_id, by_sku, cpm_map)

        # 4. Tracking code / fulfillment / Shopee package fallback
        if prefer_direct_shopee:
            res = await db.execute(
                cls._unified_query()
                .where(
                    UnifiedOrder.channel.has(func.upper(Channel.code).in_(["SHOPEE", "SHOPEE_MALL"])),
                    or_(
                        func.upper(UnifiedOrder.raw_payload["tracking_no"].as_string()).in_(upper_variants),
                        func.upper(
                            UnifiedOrder.raw_payload["package_list"][0]["package_number"].as_string()
                        ).in_(upper_variants),
                    ),
                )
                .order_by(UnifiedOrder.created_at.desc())
                .limit(1)
            )
            direct_track_hit = res.scalar_one_or_none()
            if direct_track_hit is not None:
                by_id, by_sku, cpm_map = await _batch_load_products(db, [], [direct_track_hit])
                return _serialize_unified_order(direct_track_hit, "tracking_code", by_id, by_sku, cpm_map)

        res = await db.execute(
            select(HaravanOrder)
            .where(
                HaravanOrder.order_processing_status != "Đơn nháp",
                or_(
                    func.upper(HaravanOrder.internal["tracking_code"].as_string()).in_(upper_variants),
                    func.upper(HaravanOrder.internal["actual_tracking_code"].as_string()).in_(upper_variants),
                    func.upper(
                        HaravanOrder.payload["fulfillments"][0]["tracking_number"].as_string()
                    ).in_(upper_variants),
                ),
            )
            .order_by(*h_order_clauses)
            .limit(1)
        )
        haravan_track_hit = res.scalar_one_or_none()
        if haravan_track_hit is not None:
            _, by_sku, _ = await _batch_load_products(db, [haravan_track_hit], [])
            return _serialize_haravan_order(
                haravan_track_hit, matched_by="tracking_code", products_by_sku=by_sku
            )

        res = await db.execute(
            cls._unified_query()
            .where(
                or_(
                    func.upper(UnifiedOrder.raw_payload["tracking_no"].as_string()).in_(upper_variants),
                    func.upper(
                        UnifiedOrder.raw_payload["package_list"][0]["package_number"].as_string()
                    ).in_(upper_variants),
                )
            )
            .order_by(UnifiedOrder.created_at.desc())
            .limit(1)
        )
        unified_track_hit = res.scalar_one_or_none()
        if unified_track_hit is not None:
            by_id, by_sku, cpm_map = await _batch_load_products(db, [], [unified_track_hit])
            return _serialize_unified_order(unified_track_hit, "tracking_code", by_id, by_sku, cpm_map)

        raise AppException(
            message=f"Không tìm thấy đơn hàng online với mã '{cleaned}'.",
            error_code="ORDER_NOT_FOUND",
            status_code=404,
            details={"order_code": cleaned},
        )

    @classmethod
    async def search_online_orders(
        cls,
        db: AsyncSession,
        q: Optional[str] = None,
        channel_code: Optional[str] = None,
        branch_code: Optional[str] = None,
        limit: int = 20,
    ) -> PosOnlineOrderSearchResult:
        clamped_limit = max(1, min(int(limit or 20), 50))
        norm_branch = normalize_branch_code(branch_code)
        norm_channel = normalize_channel_code(channel_code) if channel_code else None
        q_clean = (q or "").strip()

        h_clauses = [HaravanOrder.order_processing_status != "Đơn nháp"]
        u_clauses = []
        if norm_branch:
            h_clauses.append(HaravanOrder.assigned_store == norm_branch)
            u_clauses.append(UnifiedOrder.store.has(Store.code == norm_branch))

        if norm_channel:
            matching_sources = [
                src for src, canon in HARAVAN_SOURCE_TO_CANONICAL.items() if canon == norm_channel
            ]
            h_clauses.append(func.lower(HaravanOrder.source).in_(matching_sources or [norm_channel.lower()]))
            u_clauses.append(UnifiedOrder.channel.has(func.upper(Channel.code) == norm_channel))

        if q_clean:
            pattern = f"%{_escape_like(q_clean)}%"
            h_clauses.append(
                or_(
                    HaravanOrder.order_number.ilike(pattern, escape="\\"),
                    HaravanOrder.customer_phone.ilike(pattern, escape="\\"),
                    HaravanOrder.customer_name.ilike(pattern, escape="\\"),
                    HaravanOrder.id.ilike(pattern, escape="\\"),
                )
            )
            u_clauses.append(
                or_(
                    UnifiedOrder.order_code.ilike(pattern, escape="\\"),
                    UnifiedOrder.channel_order_id.ilike(pattern, escape="\\"),
                    UnifiedOrder.display_order_id.ilike(pattern, escape="\\"),
                    UnifiedOrder.customer_phone.ilike(pattern, escape="\\"),
                    UnifiedOrder.customer_name.ilike(pattern, escape="\\"),
                )
            )

        h_stmt = (
            select(HaravanOrder)
            .where(*h_clauses)
            .order_by(HaravanOrder.haravan_created_at.desc().nullslast(), HaravanOrder.id.desc())
            .limit(clamped_limit)
        )
        u_stmt = (
            cls._unified_query()
            .where(*u_clauses)
            .order_by(UnifiedOrder.created_at.desc())
            .limit(clamped_limit)
        )

        haravan_rows = list((await db.execute(h_stmt)).scalars().all())
        unified_rows = list((await db.execute(u_stmt)).scalars().all())

        by_id, by_sku, cpm_map = await _batch_load_products(db, haravan_rows, unified_rows)

        unified_order_keys = {
            str(u.channel_order_id or "").lstrip("#").strip().upper()
            for u in unified_rows
            if u.channel_order_id
        }

        merged: List[NormalizedOnlineOrder] = []
        for h in haravan_rows:
            h_src = str(h.source or "").strip().lower()
            h_num = str(h.order_number or h.id or "").lstrip("#").strip().upper()
            if h_src == "shopee" and h_num and h_num in unified_order_keys:
                continue
            merged.append(_serialize_haravan_order(h, matched_by="order_number", products_by_sku=by_sku))
        for u in unified_rows:
            merged.append(_serialize_unified_order(u, "channel_order_id", by_id, by_sku, cpm_map))

        merged.sort(key=lambda item: _ensure_utc(item.created_at), reverse=True)
        sliced = merged[:clamped_limit]
        return PosOnlineOrderSearchResult(total=len(sliced), items=sliced)
