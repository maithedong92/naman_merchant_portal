import hashlib
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import desc, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.core.exceptions import AppException, ConflictError, NotFoundError, ValidationError
from app.models.channel import Channel
from app.models.haravan_inventory import HaravanVariantMapping
from app.models.inventory import InventoryStockLog, StoreInventory
from app.models.operational_error import ErrorSeverity
from app.models.order import OrderItem, OrderStatusHistory, UnifiedOrder, UnifiedOrderStatus
from app.models.product import ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.schemas.order import OrderEditRequest, OrderFilterParams, OrderStatusUpdateSchema
from app.services.channel_registry import channel_registry
from app.services.error_service import error_service
from app.services.inventory_service import InventoryService
from app.services.poppies_channel_push import normalize_conversion_rate
from app.services.poppies_channels import (
    get_channel_family_codes,
    resolve_channel_from_db_result,
)
from app.services.poppies_kit_service import poppies_kit_service

logger = logging.getLogger("naman_portal.order_service")

VN_TZ = timezone(timedelta(hours=7))


def _split_csv_tokens(raw: Optional[str]) -> List[str]:
    """Split a comma-separated query string into trimmed non-empty tokens."""
    if not raw:
        return []
    return [tok.strip() for tok in str(raw).split(",") if tok and tok.strip()]


def _expand_channel_codes(raw: Optional[str]) -> List[str]:
    """Expand comma-separated channel codes into deduplicated family codes."""
    seen: set = set()
    expanded: List[str] = []
    for token in _split_csv_tokens(raw):
        family = get_channel_family_codes(token) or [token.upper()]
        for code in family:
            if code not in seen:
                seen.add(code)
                expanded.append(code)
    return expanded


def _is_placeholder_item_name(name: Optional[str]) -> bool:
    """Return True when an inbound item name is missing or a synthetic channel placeholder."""
    clean = str(name or "").strip().lower()
    return (
        not clean
        or clean in ("unknown item", "món shopeefood")
        or clean.startswith("grabmart product ")
    )


async def _resolve_display_item_name(
    raw_name: Any,
    product_obj: Optional[Product],
    channel_id: Optional[str],
    db: AsyncSession,
) -> str:
    """Replace placeholder inbound names with ChannelProductMapping.custom_name_vi or Product.name."""
    resolved = str(raw_name or "").strip()
    if product_obj is None or not _is_placeholder_item_name(resolved):
        return resolved or "Unknown Item"

    prod_id = getattr(product_obj, "id", None)
    if isinstance(db, AsyncSession) and channel_id and prod_id:
        try:
            cn_res = await db.execute(
                select(ChannelProductMapping.custom_name_vi)
                .where(
                    ChannelProductMapping.channel_id == channel_id,
                    ChannelProductMapping.product_id == prod_id,
                )
                .limit(1)
            )
            raw_cn = cn_res.scalar_one_or_none()
            if isinstance(raw_cn, str) and raw_cn.strip():
                return raw_cn.strip()
        except Exception:
            pass

    prod_name = getattr(product_obj, "name", None)
    if isinstance(prod_name, str) and prod_name.strip():
        return prod_name.strip()
    return resolved or "Unknown Item"


def _parse_safe_bigint_id(raw_val: Any) -> Optional[int]:
    """Parse an ASCII integer string up to 18 digits into a PG-safe positive BIGINT."""
    clean = str(raw_val or "").strip()
    if not clean or len(clean) > 18 or not clean.isdigit() or not clean.isascii():
        return None
    val = int(clean)
    return val if val > 0 else None


async def _batch_resolve_products_by_haravan_ids(
    raw_ids: List[str],
    db: AsyncSession,
) -> Dict[str, Product]:
    """Resolve numeric Haravan `product_id`/`variant_id` strings to active/mapped ERP `Product`s."""
    if not raw_ids or not isinstance(db, AsyncSession):
        return {}

    num_by_raw: Dict[str, int] = {}
    for raw in raw_ids:
        raw_s = str(raw or "").strip()
        num_id = _parse_safe_bigint_id(raw_s)
        if num_id is not None:
            num_by_raw[raw_s] = num_id

    if not num_by_raw:
        return {}

    unique_nums = sorted(set(num_by_raw.values()))
    target_num_set = set(unique_nums)
    try:
        hvm_rows = (
            await db.execute(
                select(HaravanVariantMapping)
                .where(
                    or_(
                        HaravanVariantMapping.haravan_product_id.in_(unique_nums),
                        HaravanVariantMapping.haravan_variant_id.in_(unique_nums),
                    )
                )
                .order_by(
                    HaravanVariantMapping.is_published.desc(),
                    HaravanVariantMapping.sync_eligible.desc(),
                    HaravanVariantMapping.id.asc(),
                )
            )
        ).scalars().all()
        if not hvm_rows:
            return {}

        best_ref_by_num: Dict[int, Tuple[Optional[str], Optional[str]]] = {}
        for hvm in hvm_rows:
            pid_val = str(hvm.product_id).strip() if getattr(hvm, "product_id", None) else None
            sku_val = str(hvm.sku).strip() if getattr(hvm, "sku", None) else None
            if not pid_val and not sku_val:
                continue
            for num_col in (
                getattr(hvm, "haravan_product_id", None),
                getattr(hvm, "haravan_variant_id", None),
            ):
                if num_col is not None and int(num_col) in target_num_set and int(num_col) not in best_ref_by_num:
                    best_ref_by_num[int(num_col)] = (pid_val, sku_val)

        if not best_ref_by_num:
            return {}

        pids = sorted({pid for pid, _ in best_ref_by_num.values() if pid})
        skus = sorted({sku for _, sku in best_ref_by_num.values() if sku})
        conds = []
        if pids:
            conds.append(Product.id.in_(pids))
        if skus:
            conds.append(Product.sku.in_(skus))
        if not conds:
            return {}

        p_rows = (await db.execute(select(Product).where(or_(*conds)))).scalars().all()
        prod_by_id: Dict[str, Product] = {}
        prod_by_sku: Dict[str, Product] = {}
        for prod in p_rows:
            if getattr(prod, "id", None):
                prod_by_id[str(prod.id)] = prod
            if getattr(prod, "sku", None):
                prod_by_sku[str(prod.sku).strip()] = prod

        resolved: Dict[str, Product] = {}
        for raw_s, num_id in num_by_raw.items():
            ref = best_ref_by_num.get(num_id)
            if not ref:
                continue
            pid_val, sku_val = ref
            matched_prod = (prod_by_id.get(pid_val) if pid_val else None) or (
                prod_by_sku.get(sku_val) if sku_val else None
            )
            if matched_prod is not None:
                resolved[raw_s] = matched_prod
        return resolved
    except Exception:
        return {}


async def _resolve_product_by_haravan_id(
    raw_id: Any,
    db: AsyncSession,
) -> Optional[Product]:
    """Resolve a single raw Haravan `product_id`/`variant_id` string to its ERP `Product`."""
    clean = str(raw_id or "").strip()
    if not clean or not isinstance(db, AsyncSession):
        return None
    matched = await _batch_resolve_products_by_haravan_ids([clean], db)
    return matched.get(clean)

# State machine allowed transitions (including partner webhook catch-up transitions)
VALID_STATUS_TRANSITIONS: Dict[UnifiedOrderStatus, List[UnifiedOrderStatus]] = {
    UnifiedOrderStatus.PENDING: [
        UnifiedOrderStatus.ACCEPTED,
        UnifiedOrderStatus.PREPARING,
        UnifiedOrderStatus.READY,
        UnifiedOrderStatus.PICKED_UP,
        UnifiedOrderStatus.DELIVERED,
        UnifiedOrderStatus.CANCELLED,
    ],
    UnifiedOrderStatus.ACCEPTED: [
        UnifiedOrderStatus.PREPARING,
        UnifiedOrderStatus.READY,
        UnifiedOrderStatus.PICKED_UP,
        UnifiedOrderStatus.DELIVERED,
        UnifiedOrderStatus.CANCELLED,
    ],
    UnifiedOrderStatus.PREPARING: [
        UnifiedOrderStatus.READY,
        UnifiedOrderStatus.PICKED_UP,
        UnifiedOrderStatus.DELIVERED,
        UnifiedOrderStatus.CANCELLED,
    ],
    UnifiedOrderStatus.READY: [
        UnifiedOrderStatus.PICKED_UP,
        UnifiedOrderStatus.DELIVERED,
        UnifiedOrderStatus.CANCELLED,
    ],
    UnifiedOrderStatus.PICKED_UP: [
        UnifiedOrderStatus.DELIVERED,
        UnifiedOrderStatus.CANCELLED,
    ],
    UnifiedOrderStatus.DELIVERED: [],
    UnifiedOrderStatus.CANCELLED: [],
}


class OrderService:
    """Core Service managing omnichannel Unified Orders and State Transitions."""

    @staticmethod
    async def _lock_inventories_sorted(
        store_id: str,
        sorted_skus: List[str],
        db: AsyncSession,
    ) -> Dict[str, StoreInventory]:
        """Lock StoreInventory rows for a store in lexicographical SKU order to prevent deadlocks."""
        if not sorted_skus:
            return {}
        inv_res = await db.execute(
            select(StoreInventory)
            .where(
                StoreInventory.store_id == store_id,
                StoreInventory.sku.in_(sorted_skus),
            )
            .order_by(StoreInventory.sku.asc())
            .with_for_update()
        )
        return {inv.sku: inv for inv in inv_res.scalars().all()}

    @staticmethod
    async def _load_product_lookup_for_items(
        items: List[Any],
        db: AsyncSession,
        channel_id: Optional[str] = None,
    ) -> Tuple[Dict[str, str], Dict[str, float], Dict[str, str]]:
        """Map `product_id -> Product.sku`, `Product.sku -> conversion_rate`, and `raw_sku -> Product.sku`."""
        if not items or not isinstance(db, AsyncSession):
            return {}, {}, {}
        sku_set: set[str] = set()
        pid_set: set[str] = set()
        for it in items:
            s = str(it.get("sku") if isinstance(it, dict) else getattr(it, "sku", "") or "").strip()
            pid = it.get("product_id") if isinstance(it, dict) else getattr(it, "product_id", None)
            if s and s != "UNKNOWN":
                sku_set.add(s)
            if pid:
                pid_set.add(str(pid))
        if not sku_set and not pid_set:
            return {}, {}, {}
        try:
            conds = []
            if sku_set:
                conds.append(Product.sku.in_(list(sku_set)))
            if pid_set:
                conds.append(Product.id.in_(list(pid_set)))
            rows = (
                await db.execute(
                    select(Product.id, Product.sku, Product.conversion_rate).where(or_(*conds))
                )
            ).all()
            pid_to_sku: Dict[str, str] = {}
            conv_by_sku: Dict[str, float] = {}
            raw_to_sku: Dict[str, str] = {}
            found_direct_skus: set[str] = set()
            for pid, psku, crate in rows:
                if psku:
                    sku_str = str(psku).strip()
                    found_direct_skus.add(sku_str)
                    conv_by_sku[sku_str] = normalize_conversion_rate(crate)
                    if pid:
                        pid_to_sku[str(pid)] = sku_str

            missing_skus = [s for s in sorted(sku_set) if s not in found_direct_skus]
            if missing_skus and channel_id:
                cpm_rows = (
                    await db.execute(
                        select(ChannelProductMapping.channel_item_id, Product)
                        .join(Product, ChannelProductMapping.product_id == Product.id)
                        .where(
                            ChannelProductMapping.channel_id == channel_id,
                            ChannelProductMapping.channel_item_id.in_(missing_skus),
                        )
                    )
                ).all()
                for cid, prod_obj in cpm_rows:
                    cid_clean = str(cid or "").strip()
                    if (
                        cid_clean
                        and isinstance(prod_obj, Product)
                        and getattr(prod_obj, "sku", None)
                        and cid_clean not in raw_to_sku
                    ):
                        canon_sku = str(prod_obj.sku).strip()
                        raw_to_sku[cid_clean] = canon_sku
                        conv_by_sku[canon_sku] = normalize_conversion_rate(
                            getattr(prod_obj, "conversion_rate", 1.0)
                        )
                        if getattr(prod_obj, "id", None):
                            pid_to_sku.setdefault(str(prod_obj.id), canon_sku)

            still_missing = [s for s in missing_skus if s not in raw_to_sku]
            if still_missing:
                hvm_map = await _batch_resolve_products_by_haravan_ids(still_missing, db)
                for raw_s, prod_obj in hvm_map.items():
                    if getattr(prod_obj, "sku", None):
                        canon_sku = str(prod_obj.sku).strip()
                        raw_to_sku[raw_s] = canon_sku
                        conv_by_sku[canon_sku] = normalize_conversion_rate(
                            getattr(prod_obj, "conversion_rate", 1.0)
                        )
                        if getattr(prod_obj, "id", None):
                            pid_to_sku.setdefault(str(prod_obj.id), canon_sku)

            return pid_to_sku, conv_by_sku, raw_to_sku
        except Exception:
            return {}, {}, {}

    @staticmethod
    async def _aggregate_order_qty_map(
        items: List[Any],
        db: AsyncSession,
        default_qty: int = 1,
        channel_id: Optional[str] = None,
    ) -> Dict[str, float]:
        """Aggregate effective virtual-stock quantities (`qty * conversion_rate`) keyed by canonical ERP SKU."""
        if not items:
            return {}
        pid_to_sku, conv_by_sku, raw_to_sku = await OrderService._load_product_lookup_for_items(
            items, db, channel_id=channel_id
        )
        qty_map: Dict[str, float] = {}
        for it in items:
            raw_sku = str(it.get("sku") if isinstance(it, dict) else getattr(it, "sku", "") or "").strip()
            pid = it.get("product_id") if isinstance(it, dict) else getattr(it, "product_id", None)
            q_field = it.get("quantity") if isinstance(it, dict) else getattr(it, "quantity", None)
            raw_q = default_qty if q_field is None else int(q_field)
            reserve_sku = (
                pid_to_sku.get(str(pid)) if pid else None
            ) or raw_to_sku.get(raw_sku, raw_sku)
            if reserve_sku and reserve_sku != "UNKNOWN" and raw_q > 0:
                eff_q = float(raw_q) * conv_by_sku.get(reserve_sku, 1.0)
                qty_map[reserve_sku] = round(qty_map.get(reserve_sku, 0.0) + eff_q, 4)
        expanded_qty_map, _ = await poppies_kit_service.expand_order_qty_map_with_db(db, qty_map)
        return expanded_qty_map

    @staticmethod
    def _extract_snapshotted_reserved_qty_map(order: UnifiedOrder) -> Optional[Dict[str, float]]:
        """Read snapshotted `{sku: reserved_qty}` from `order.raw_payload['_ump_reserved_qty_map']`."""
        raw = getattr(order, "raw_payload", None)
        if not isinstance(raw, dict):
            return None
        snap = raw.get("_ump_reserved_qty_map")
        if not isinstance(snap, dict):
            return None
        parsed: Dict[str, float] = {}
        for k, v in snap.items():
            sku_k = str(k or "").strip()
            if not sku_k or isinstance(v, bool):
                continue
            try:
                val = round(float(v), 4)
            except (TypeError, ValueError):
                continue
            if math.isfinite(val) and val > 0.0:
                parsed[sku_k] = val
        return parsed or None

    @staticmethod
    def _store_reserved_qty_snapshot(order: UnifiedOrder, qty_map: Dict[str, float]) -> None:
        """Persist reserved virtual stock quantities on `order.raw_payload` for exact release later."""
        clean_map: Dict[str, float] = {}
        for k, v in (qty_map or {}).items():
            sku_k = str(k or "").strip()
            if not sku_k or isinstance(v, bool):
                continue
            try:
                val = round(float(v), 4)
            except (TypeError, ValueError):
                continue
            if math.isfinite(val) and val > 0.0:
                clean_map[sku_k] = val

        prev_raw = dict(order.raw_payload) if isinstance(getattr(order, "raw_payload", None), dict) else {}
        if clean_map:
            prev_raw["_ump_reserved_qty_map"] = clean_map
        else:
            prev_raw.pop("_ump_reserved_qty_map", None)
        order.raw_payload = prev_raw
        try:
            flag_modified(order, "raw_payload")
        except Exception:
            pass

    @staticmethod
    async def create_or_get_inbound_order(
        channel_code: str,
        partner_store_id: str,
        channel_order_id: str,
        order_data: Dict[str, Any],
        items_data: List[Dict[str, Any]],
        db: AsyncSession
    ) -> Tuple[UnifiedOrder, bool]:
        """
        Create a new Unified Order from incoming webhook or return existing (Idempotency).
        Returns: (order, created)
        """
        # 1. Resolve Channel (Canonical + Legacy Alias aware)
        channel_stmt = select(Channel).where(
            Channel.code.in_(get_channel_family_codes(channel_code))
        )
        channel_res = await db.execute(channel_stmt)
        channel = await resolve_channel_from_db_result(channel_res, channel_code)
        if not channel:
            raise NotFoundError("Channel", channel_code)

        # 2. Check Idempotency: Does order already exist?
        existing_stmt = select(UnifiedOrder).where(
            UnifiedOrder.channel_id == channel.id,
            UnifiedOrder.channel_order_id == str(channel_order_id)
        ).options(selectinload(UnifiedOrder.items), selectinload(UnifiedOrder.status_history))
        existing_res = await db.execute(existing_stmt)
        existing_order = existing_res.scalar_one_or_none()
        if existing_order:
            logger.info(f"Order {channel_order_id} already exists in channel {channel_code} (Idempotent response)")
            return existing_order, False

        # 3. Resolve Store by partner_store_id (or raw_payload.merchantID)
        raw_payload_dict = order_data.get("raw_payload") if isinstance(order_data, dict) else None
        candidate_partner_ids = [str(partner_store_id)]
        if isinstance(raw_payload_dict, dict):
            for k in ("merchantID", "partnerMerchantID"):
                v = str(raw_payload_dict.get(k) or "").strip()
                if v and v not in candidate_partner_ids:
                    candidate_partner_ids.append(v)

        mapping_stmt = select(StoreChannelMapping).where(
            StoreChannelMapping.channel_id == channel.id,
            StoreChannelMapping.partner_store_id.in_(candidate_partner_ids)
        ).options(selectinload(StoreChannelMapping.store))
        mapping_res = await db.execute(mapping_stmt)
        mapping = mapping_res.scalars().first()
        
        if not mapping:
            # Check by Store code (e.g. 10001, 10004, 10005, 10006)
            store_stmt = select(Store).where(Store.code.in_(candidate_partner_ids))
            store_res = await db.execute(store_stmt)
            store = store_res.scalars().first()
            matched_exact_store = store is not None

            if not store:
                msg = (
                    f"Không thể định tuyến đơn hàng {channel_order_id} ({channel_code}): "
                    f"partner_store_id '{partner_store_id}' không khớp StoreChannelMapping hay Store.code nào."
                )
                logger.critical(msg)
                try:
                    await error_service.log_error(
                        db=db,
                        error_code="UNMAPPED_STORE_ORDER",
                        message=msg,
                        severity=ErrorSeverity.CRITICAL,
                        module=str(channel_code).upper(),
                        request_payload={
                            "channel_code": channel_code,
                            "channel_order_id": str(channel_order_id),
                            "partner_store_id": str(partner_store_id),
                            "candidate_partner_ids": candidate_partner_ids,
                        },
                    )
                except Exception as log_ex:
                    logger.error(f"Failed to record OperationalErrorLog for unmapped store order: {log_ex}")
                raise ValidationError(
                    msg,
                    details={
                        "channel_code": channel_code,
                        "channel_order_id": str(channel_order_id),
                        "partner_store_id": str(partner_store_id),
                    },
                )

            store_id = store.id
            # Create mapping for future orders ONLY if store matched explicitly by code (never bind unknown partner_store_id to fallback store)
            if matched_exact_store:
                try:
                    existing_scm_res = await db.execute(
                        select(StoreChannelMapping).where(
                            StoreChannelMapping.store_id == store_id,
                            StoreChannelMapping.channel_id == channel.id,
                        )
                    )
                    if existing_scm_res.scalars().first() is None:
                        preferred_id = (
                            str(raw_payload_dict.get("merchantID")).strip()
                            if (isinstance(raw_payload_dict, dict) and raw_payload_dict.get("merchantID"))
                            else str(partner_store_id)
                        )
                        new_map = StoreChannelMapping(
                            store_id=store_id,
                            channel_id=channel.id,
                            partner_store_id=preferred_id,
                            is_active=True
                        )
                        if isinstance(db, AsyncSession):
                            async with db.begin_nested():
                                db.add(new_map)
                                await db.flush()
                        else:
                            db.add(new_map)
                            await db.flush()
                except Exception:
                    pass
        else:
            store_id = mapping.store_id

        # 4. Generate Internal Order Code: NAM-<CHANNEL_PREFIX>-YYYYMMDD-<SUFFIX>
        prefix_map = {
            "SHOPEEFOOD": "SF",
            "SHOPEEMART": "SM",
            "GRABMART": "GM",
            "GRAB": "GM",
        }
        ch_prefix = prefix_map.get(channel_code.upper(), channel_code[:3].upper())
        today_str = datetime.now(VN_TZ).strftime("%Y%m%d")
        raw_oid = str(channel_order_id)
        if len(raw_oid) > 6:
            oid_hash = hashlib.sha256(raw_oid.encode("utf-8")).hexdigest()[:4].upper()
            order_suffix = f"{raw_oid[-6:]}-{oid_hash}"
        else:
            order_suffix = raw_oid
        order_code = f"NAM-{ch_prefix}-{today_str}-{order_suffix}"

        # 5. Construct Unified Order & Reserve Virtual Stock atomically
        depleted_stock_items: List[Dict[str, Any]] = []
        reserved_skus_for_haravan: List[str] = []
        stock_warnings: List[Dict[str, Any]] = []
        try:
            order = UnifiedOrder(
                order_code=order_code,
                channel_id=channel.id,
                store_id=store_id,
                channel_order_id=str(channel_order_id),
                display_order_id=order_data.get("display_order_id") or channel_order_id[-4:],
                status=order_data.get("initial_status", UnifiedOrderStatus.PENDING),
                stock_reservation_status="NONE",
                subtotal_amount=order_data.get("subtotal_amount", 0.0),
                discount_amount=order_data.get("discount_amount", 0.0),
                delivery_fee=order_data.get("delivery_fee", 0.0),
                total_amount=order_data.get("total_amount", 0.0),
                customer_name=order_data.get("customer_name"),
                customer_phone=order_data.get("customer_phone"),
                delivery_address=order_data.get("delivery_address"),
                driver_name=order_data.get("driver_name"),
                driver_phone=order_data.get("driver_phone"),
                driver_license_plate=order_data.get("driver_license_plate"),
                order_time=order_data.get("order_time", datetime.now(timezone.utc)),
                estimated_ready_time=order_data.get("estimated_ready_time"),
                raw_payload=order_data.get("raw_payload")
            )
            db.add(order)
            await db.flush()

            # 6. Add Items & Aggregate SKUs for Virtual Stock Reservation
            sku_qty_map: Dict[str, float] = {}
            matched_erp_skus: set[str] = set()
            for item in items_data:
                sku_val = str(item.get("sku") or "UNKNOWN").strip()
                qty_val = int(item.get("quantity", 1))
                prod_id_val = item.get("product_id")
                reserve_sku = sku_val
                conv_rate = 1.0
                resolved_item_name = str(item.get("item_name") or "").strip() or "Unknown Item"

                if sku_val and sku_val != "UNKNOWN":
                    p_obj = None
                    if prod_id_val:
                        p_res = await db.execute(select(Product).where(Product.id == prod_id_val))
                        p_obj = p_res.scalar_one_or_none()
                    else:
                        p_res = await db.execute(select(Product).where(Product.sku == sku_val))
                        p_obj = p_res.scalar_one_or_none()
                        if p_obj is None and isinstance(db, AsyncSession):
                            b_res = await db.execute(select(Product).where(Product.barcode == sku_val).limit(1))
                            p_obj = b_res.scalars().first()
                        if p_obj is None and isinstance(db, AsyncSession) and getattr(channel, "id", None):
                            m_res = await db.execute(
                                select(Product)
                                .join(ChannelProductMapping, ChannelProductMapping.product_id == Product.id)
                                .where(
                                    ChannelProductMapping.channel_id == channel.id,
                                    ChannelProductMapping.channel_item_id == sku_val,
                                )
                                .limit(1)
                            )
                            p_obj = m_res.scalars().first()
                        if p_obj is None and isinstance(db, AsyncSession):
                            p_obj = await _resolve_product_by_haravan_id(sku_val, db)
                        if p_obj is None and isinstance(db, AsyncSession):
                            clean_item_name = str(item.get("item_name") or "").strip()
                            if clean_item_name:
                                name_matches = (
                                    await db.execute(
                                        select(Product)
                                        .where(
                                            Product.is_active == True,
                                            func.lower(Product.name) == clean_item_name.lower(),
                                        )
                                        .limit(2)
                                    )
                                ).scalars().all()
                                if len(name_matches) == 1:
                                    p_obj = name_matches[0]
                    if p_obj is not None:
                        if not prod_id_val:
                            prod_id_val = p_obj.id
                        if isinstance(p_obj, Product) and isinstance(getattr(p_obj, "sku", None), str) and p_obj.sku:
                            reserve_sku = p_obj.sku
                        matched_erp_skus.add(reserve_sku)
                        conv_rate = normalize_conversion_rate(getattr(p_obj, "conversion_rate", 1.0))
                        resolved_item_name = await _resolve_display_item_name(
                            item.get("item_name"), p_obj, getattr(channel, "id", None), db
                        )

                order_item = OrderItem(
                    order_id=order.id,
                    product_id=prod_id_val,
                    sku=reserve_sku,
                    item_name=resolved_item_name,
                    quantity=qty_val,
                    unit_price=float(item.get("unit_price", 0.0)),
                    total_price=float(item.get("total_price", 0.0)),
                    notes=item.get("notes"),
                    modifiers=item.get("modifiers")
                )
                db.add(order_item)

                if reserve_sku and reserve_sku != "UNKNOWN" and qty_val > 0:
                    sku_qty_map[reserve_sku] = round(
                        sku_qty_map.get(reserve_sku, 0.0) + (float(qty_val) * conv_rate),
                        4,
                    )

            # Reserve virtual inventory only for active pre-handover orders (idempotent via stock_reservation_status)
            if (
                order.status
                not in (
                    UnifiedOrderStatus.PICKED_UP,
                    UnifiedOrderStatus.DELIVERED,
                    UnifiedOrderStatus.CANCELLED,
                )
                and (order.stock_reservation_status or "NONE") == "NONE"
            ):
                # Expand any component-backed Poppies Kit/SO (`281`-`284`) SKUs into their component SKUs
                sku_qty_map, expanded_kit_components = await poppies_kit_service.expand_order_qty_map_with_db(
                    db, sku_qty_map
                )
                if expanded_kit_components:
                    matched_erp_skus.update(expanded_kit_components)
                actually_reserved_map: Dict[str, float] = {}
                if sku_qty_map:
                    sorted_skus = sorted(sku_qty_map.keys())
                    inv_by_sku = await OrderService._lock_inventories_sorted(store_id, sorted_skus, db)
                    settings = get_settings()

                    for sku_val in sorted_skus:
                        qty_needed = float(sku_qty_map[sku_val])
                        inv_obj = inv_by_sku.get(sku_val)

                        if inv_obj is None:
                            msg = (
                                f"Không tìm thấy tồn kho cửa hàng cho SKU '{sku_val}' "
                                f"khi giữ tồn đơn {order.order_code} (store_id={store_id})."
                            )
                            if settings.VIRTUAL_STOCK_STRICT_MODE:
                                await db.rollback()
                                raise ValidationError(
                                    msg,
                                    details={
                                        "sku": sku_val,
                                        "store_id": store_id,
                                        "required_qty": qty_needed,
                                        "order_code": order.order_code,
                                    },
                                )
                            if sku_val in matched_erp_skus:
                                stock_warnings.append({
                                    "error_code": "MISSING_STORE_INVENTORY",
                                    "message": msg,
                                    "payload": {
                                        "sku": sku_val,
                                        "store_id": store_id,
                                        "required_qty": qty_needed,
                                        "order_code": order.order_code,
                                        "channel_code": channel_code,
                                        "channel_order_id": str(channel_order_id),
                                    },
                                })
                            else:
                                logger.info(
                                    f"Bỏ qua giữ tồn ảo cho mã món kênh chưa ánh xạ ERP SKU '{sku_val}' "
                                    f"(đơn {order.order_code})."
                                )
                            continue

                        avail_before = float(inv_obj.available_stock or 0.0)
                        if avail_before < qty_needed:
                            msg = (
                                f"Tồn kho khả dụng không đủ cho SKU '{sku_val}' "
                                f"khi giữ tồn đơn {order.order_code}: cần {qty_needed}, còn {avail_before}."
                            )
                            if settings.VIRTUAL_STOCK_STRICT_MODE:
                                await db.rollback()
                                raise ValidationError(
                                    msg,
                                    details={
                                        "sku": sku_val,
                                        "store_id": store_id,
                                        "required_qty": qty_needed,
                                        "available_stock": avail_before,
                                        "order_code": order.order_code,
                                    },
                                )
                            stock_warnings.append({
                                "error_code": "INSUFFICIENT_VIRTUAL_STOCK",
                                "message": msg,
                                "payload": {
                                    "sku": sku_val,
                                    "store_id": store_id,
                                    "required_qty": qty_needed,
                                    "available_stock": avail_before,
                                    "order_code": order.order_code,
                                    "channel_code": channel_code,
                                    "channel_order_id": str(channel_order_id),
                                },
                            })

                        inv_obj.reserved_stock = round(float(inv_obj.reserved_stock or 0.0) + qty_needed, 4)
                        actually_reserved_map[sku_val] = round(float(qty_needed), 4)
                        inv_obj.available_stock = InventoryService.compute_available_stock(
                            float(inv_obj.total_stock or 0.0),
                            float(inv_obj.reserved_stock),
                            float(inv_obj.safety_stock or 0.0),
                        )
                        inv_obj.is_out_of_stock = inv_obj.available_stock <= 0.0
                        if inv_obj.is_out_of_stock:
                            depleted_stock_items.append({
                                "sku": sku_val,
                                "available_stock": 0,
                                "is_out_of_stock": True
                            })
                        db.add(
                            InventoryStockLog(
                                store_id=store_id,
                                sku=sku_val,
                                change_type="ORDER_RESERVE",
                                quantity_before=avail_before,
                                quantity_delta=-qty_needed,
                                quantity_after=float(inv_obj.available_stock),
                                reference_id=order.order_code,
                                note=f"Giữ tồn ảo đơn {channel_code} #{channel_order_id}",
                            )
                        )

                if actually_reserved_map:
                    OrderService._store_reserved_qty_snapshot(order, actually_reserved_map)
                    reserved_skus_for_haravan = list(actually_reserved_map.keys())
                    try:
                        kit_recalc = await poppies_kit_service.recalculate_kits_stock(
                            db,
                            store_ids=[store_id],
                            changed_component_skus=list(actually_reserved_map.keys()),
                        )
                        for mp_k in kit_recalc.get("marketplace_eligible_changed_skus") or []:
                            if mp_k not in reserved_skus_for_haravan:
                                reserved_skus_for_haravan.append(mp_k)
                        for k_item in (kit_recalc.get("marketplace_changed_stock_items_by_store") or {}).get(str(store_id), []):
                            if k_item.get("is_out_of_stock"):
                                depleted_stock_items.append(k_item)
                    except Exception as kit_res_ex:
                        logger.warning(f"Bỏ qua tính lại tồn Kit sau giữ tồn đơn {order.order_code}: {kit_res_ex}")
                order.stock_reservation_status = "RESERVED"

            # 7. Add Initial History Log
            history = OrderStatusHistory(
                order_id=order.id,
                from_status=None,
                to_status=order.status,
                note=f"Đơn hàng được tạo từ Webhook {channel_code}",
                changed_by="WEBHOOK"
            )
            db.add(history)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            dup_res = await db.execute(existing_stmt)
            dup_order = dup_res.scalar_one_or_none()
            if dup_order:
                logger.info(
                    f"Concurrent duplicate order {channel_order_id} in channel {channel_code} caught by IntegrityError (Idempotent response)"
                )
                return dup_order, False
            raise

        # Log non-strict virtual stock warnings after commit so error_service's commit/rollback never interferes with the order txn
        for warn in stock_warnings:
            try:
                await error_service.log_error(
                    db=db,
                    error_code=warn["error_code"],
                    message=warn["message"],
                    severity=ErrorSeverity.WARNING,
                    module="INVENTORY",
                    request_payload=warn["payload"],
                )
            except Exception as log_ex:
                logger.warning(f"Failed to record OperationalErrorLog ({warn['error_code']}): {log_ex}")

        # Trigger debounced Haravan inventory sync when virtual stock reservation changes
        if reserved_skus_for_haravan:
            try:
                from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

                haravan_inventory_sync_service.schedule_debounced_skus(reserved_skus_for_haravan)
            except Exception:
                pass

        # Propagate out-of-stock signal across channels to prevent overselling
        if depleted_stock_items:
            try:
                mappings_res = await db.execute(
                    select(StoreChannelMapping)
                    .options(selectinload(StoreChannelMapping.channel))
                    .where(StoreChannelMapping.store_id == store_id, StoreChannelMapping.is_active == True)
                )
                for m in mappings_res.scalars().all():
                    if m.channel and m.partner_store_id:
                        ch_adapter = channel_registry.get(m.channel.code)
                        if ch_adapter:
                            await ch_adapter.sync_inventory(
                                store_id=store_id,
                                partner_store_id=m.partner_store_id,
                                stock_items=depleted_stock_items,
                                db=db
                            )
            except Exception as sync_ex:
                logger.warning(f"Could not propagate out-of-stock signal after order {order.order_code}: {sync_ex}")

        # Refresh order with relations
        return await OrderService.get_order_by_id(order.id, db), True

    @staticmethod
    async def get_order_by_id(order_id: str, db: AsyncSession) -> UnifiedOrder:
        """Fetch single order by internal UUID with full items and status history."""
        stmt = (
            select(UnifiedOrder)
            .where(UnifiedOrder.id == order_id)
            .options(
                selectinload(UnifiedOrder.items),
                selectinload(UnifiedOrder.status_history),
                selectinload(UnifiedOrder.store),
                selectinload(UnifiedOrder.channel),
            )
            .execution_options(populate_existing=True)
        )
        res = await db.execute(stmt)
        order = res.scalar_one_or_none()
        if not order:
            raise NotFoundError("Order", order_id)
        return order

    @staticmethod
    async def list_orders(
        params: OrderFilterParams,
        db: AsyncSession
    ) -> Tuple[List[UnifiedOrder], int]:
        """Fetch paginated list of unified orders with filters."""
        query = select(UnifiedOrder).options(
            selectinload(UnifiedOrder.items),
            selectinload(UnifiedOrder.status_history),
            selectinload(UnifiedOrder.channel),
            selectinload(UnifiedOrder.store),
        )

        if params.store_ids is not None:
            query = query.where(UnifiedOrder.store_id.in_(params.store_ids))
        elif params.store_id:
            query = query.where(UnifiedOrder.store_id == params.store_id)
        if params.store_code:
            store_codes = _split_csv_tokens(params.store_code)
            if len(store_codes) == 1:
                query = query.join(UnifiedOrder.store).where(Store.code == store_codes[0])
            elif len(store_codes) > 1:
                query = query.join(UnifiedOrder.store).where(Store.code.in_(store_codes))
        if params.channel_id:
            query = query.where(UnifiedOrder.channel_id == params.channel_id)
        if params.channel_code:
            family_codes = _expand_channel_codes(params.channel_code)
            if family_codes:
                query = query.join(UnifiedOrder.channel).where(Channel.code.in_(family_codes))
        if params.status:
            status_tokens = _split_csv_tokens(params.status)
            if len(status_tokens) == 1 and (
                status_tokens[0].upper() in ("INCOMPLETE", "CHUA_HOAN_THANH")
                or status_tokens[0] == "Chưa hoàn thành"
            ):
                query = query.where(
                    UnifiedOrder.status.not_in([UnifiedOrderStatus.DELIVERED, UnifiedOrderStatus.CANCELLED])
                )
            elif status_tokens:
                valid_statuses = []
                for token in status_tokens:
                    try:
                        valid_statuses.append(UnifiedOrderStatus(token.upper()))
                    except ValueError:
                        pass
                if len(valid_statuses) == 1:
                    query = query.where(UnifiedOrder.status == valid_statuses[0])
                elif len(valid_statuses) > 1:
                    query = query.where(UnifiedOrder.status.in_(valid_statuses))
        if params.from_date:
            query = query.where(UnifiedOrder.created_at >= params.from_date)
        if params.to_date:
            query = query.where(UnifiedOrder.created_at <= params.to_date)
        if params.search:
            search_pattern = f"%{params.search}%"
            query = query.where(
                (UnifiedOrder.order_code.ilike(search_pattern)) |
                (UnifiedOrder.channel_order_id.ilike(search_pattern)) |
                (UnifiedOrder.display_order_id.ilike(search_pattern)) |
                (UnifiedOrder.customer_name.ilike(search_pattern)) |
                (UnifiedOrder.customer_phone.ilike(search_pattern))
            )

        # Count total
        count_stmt = select(func.count()).select_from(query.subquery())
        total_count = (await db.execute(count_stmt)).scalar() or 0

        # Pagination & sorting
        offset = (params.page - 1) * params.page_size
        query = query.order_by(desc(UnifiedOrder.created_at)).offset(offset).limit(params.page_size)

        res = await db.execute(query)
        items = list(res.scalars().all())
        return items, total_count

    @staticmethod
    async def get_order_summary(
        store_id: Optional[str],
        db: AsyncSession,
        channel_code: Optional[str] = None,
        store_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Calculate order metric counters for dashboard KPI tiles (Vietnam UTC+7 day boundary)."""
        now_vn = datetime.now(VN_TZ)
        start_of_day = now_vn.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)

        family_codes: List[str] = _expand_channel_codes(channel_code)

        def _apply_scope(stmt):
            if store_ids is not None:
                stmt = stmt.where(UnifiedOrder.store_id.in_(store_ids))
            elif store_id:
                stmt = stmt.where(UnifiedOrder.store_id == store_id)
            if family_codes:
                stmt = stmt.join(UnifiedOrder.channel).where(Channel.code.in_(family_codes))
            return stmt

        # Total
        total_orders = (await db.execute(_apply_scope(select(func.count(UnifiedOrder.id))))).scalar() or 0

        # Pending
        pending_count = (
            await db.execute(_apply_scope(select(func.count(UnifiedOrder.id)).where(UnifiedOrder.status == UnifiedOrderStatus.PENDING)))
        ).scalar() or 0

        # Preparing (ACCEPTED or PREPARING)
        preparing_count = (
            await db.execute(
                _apply_scope(
                    select(func.count(UnifiedOrder.id)).where(
                        UnifiedOrder.status.in_([UnifiedOrderStatus.ACCEPTED, UnifiedOrderStatus.PREPARING])
                    )
                )
            )
        ).scalar() or 0

        # Ready
        ready_count = (
            await db.execute(_apply_scope(select(func.count(UnifiedOrder.id)).where(UnifiedOrder.status == UnifiedOrderStatus.READY)))
        ).scalar() or 0

        # Delivering (PICKED_UP)
        delivering_count = (
            await db.execute(_apply_scope(select(func.count(UnifiedOrder.id)).where(UnifiedOrder.status == UnifiedOrderStatus.PICKED_UP)))
        ).scalar() or 0

        # Delivered today
        delivered_today_count = (
            await db.execute(
                _apply_scope(
                    select(func.count(UnifiedOrder.id)).where(
                        UnifiedOrder.status == UnifiedOrderStatus.DELIVERED,
                        func.coalesce(UnifiedOrder.completed_at, UnifiedOrder.created_at) >= start_of_day,
                    )
                )
            )
        ).scalar() or 0

        # Cancelled today
        cancelled_today_count = (
            await db.execute(
                _apply_scope(
                    select(func.count(UnifiedOrder.id)).where(
                        UnifiedOrder.status == UnifiedOrderStatus.CANCELLED,
                        UnifiedOrder.created_at >= start_of_day,
                    )
                )
            )
        ).scalar() or 0

        # Revenue today (exclude CANCELLED and unaccepted PENDING orders)
        revenue_today = float(
            (
                await db.execute(
                    _apply_scope(
                        select(func.coalesce(func.sum(UnifiedOrder.total_amount), 0.0)).where(
                            UnifiedOrder.status.not_in([UnifiedOrderStatus.CANCELLED, UnifiedOrderStatus.PENDING]),
                            UnifiedOrder.created_at >= start_of_day,
                        )
                    )
                )
            ).scalar()
            or 0.0
        )

        return {
            "total_orders": total_orders,
            "pending_count": pending_count,
            "preparing_count": preparing_count,
            "ready_count": ready_count,
            "delivering_count": delivering_count,
            "delivered_today_count": delivered_today_count,
            "cancelled_today_count": cancelled_today_count,
            "revenue_today": revenue_today,
        }

    @staticmethod
    def is_valid_transition(
        current_status: UnifiedOrderStatus, target_status: UnifiedOrderStatus
    ) -> bool:
        """Return True if transitioning from current_status to target_status is allowed."""
        return target_status in VALID_STATUS_TRANSITIONS.get(current_status, [])

    @staticmethod
    async def update_order_status(
        order_id: str,
        update_data: Optional[OrderStatusUpdateSchema] = None,
        db: Optional[AsyncSession] = None,
        payload: Optional[OrderStatusUpdateSchema] = None,
        sync_to_channel: bool = True,
        completed_at_override: Optional[datetime] = None,
        **kwargs
    ) -> UnifiedOrder:
        """
        Transition order status following the Unified State Machine rules.
        Also calls channel adapter to notify external partner (ShopeeFood / GrabMart) if sync_to_channel is True.
        Supports both 'update_data' and 'payload' keyword arguments for seamless adapter compatibility.
        """
        data = update_data or payload
        if not data:
            raise ValidationError("Dữ liệu cập nhật trạng thái (update_data/payload) không được để trống.")
        if db is None:
            raise ValidationError("Session cơ sở dữ liệu (db) không được để trống.")

        order_stmt = (
            select(UnifiedOrder)
            .where(UnifiedOrder.id == order_id)
            .options(
                selectinload(UnifiedOrder.items),
                selectinload(UnifiedOrder.status_history),
                selectinload(UnifiedOrder.store),
                selectinload(UnifiedOrder.channel),
            )
            .with_for_update()
        )
        order = (await db.execute(order_stmt)).scalar_one_or_none()
        if not order:
            raise NotFoundError("Order", order_id)

        current_status = order.status
        target_status = data.new_status

        # Validate transition
        allowed = VALID_STATUS_TRANSITIONS.get(current_status, [])
        if target_status not in allowed:
            raise ValidationError(
                f"Không thể chuyển trạng thái đơn hàng từ '{current_status.value}' sang '{target_status.value}'. "
                f"Các trạng thái hợp lệ tiếp theo: {[s.value for s in allowed]}"
            )

        if target_status == UnifiedOrderStatus.CANCELLED:
            changed_by_str = str(data.changed_by or "").strip()
            is_webhook_update = changed_by_str == "CHANNEL_WEBHOOK" or changed_by_str.endswith("_WEBHOOK")
            if not is_webhook_update:
                cancel_detail = str(data.cancellation_reason or data.note or "").strip()
                if len(cancel_detail) < 5:
                    raise ValidationError("Vui lòng nhập nội dung chi tiết lý do hủy đơn (tối thiểu 5 ký tự).")

        # Update order entity
        order.status = target_status
        now_utc = datetime.now(timezone.utc)
        if data.estimated_ready_time:
            order.estimated_ready_time = data.estimated_ready_time
        if target_status == UnifiedOrderStatus.READY:
            if order.completed_at is None:
                order.completed_at = now_utc
        elif target_status == UnifiedOrderStatus.PICKED_UP:
            order.picked_up_at = now_utc
        elif target_status == UnifiedOrderStatus.DELIVERED:
            effective_completed_at = completed_at_override or now_utc
            if effective_completed_at.tzinfo is None:
                effective_completed_at = effective_completed_at.replace(tzinfo=timezone.utc)
            if order.picked_up_at is None:
                order.picked_up_at = effective_completed_at
            order.completed_at = effective_completed_at

        restocked_items: List[Dict[str, Any]] = []
        reservation_changed_skus: List[str] = []

        snap_qty_map = OrderService._extract_snapshotted_reserved_qty_map(order)
        sku_qty_map = (
            snap_qty_map
            if snap_qty_map is not None
            else await OrderService._aggregate_order_qty_map(
                list(order.items or []),
                db,
                default_qty=1,
                channel_id=getattr(order, "channel_id", None),
            )
        )
        sorted_skus = sorted(sku_qty_map.keys())

        # Release virtual reservation on PICKED_UP / DELIVERED (NEVER touch total_stock; Poppies CTTK is sole physical source)
        if target_status in (UnifiedOrderStatus.PICKED_UP, UnifiedOrderStatus.DELIVERED) and current_status != UnifiedOrderStatus.CANCELLED:
            if order.stock_reservation_status == "RESERVED":
                if sorted_skus:
                    inv_by_sku = await OrderService._lock_inventories_sorted(order.store_id, sorted_skus, db)
                    for sku_val in sorted_skus:
                        inv_obj = inv_by_sku.get(sku_val)
                        if inv_obj:
                            qty_val = float(sku_qty_map[sku_val])
                            reserved_before = float(inv_obj.reserved_stock or 0.0)
                            inv_obj.reserved_stock = max(0.0, round(reserved_before - qty_val, 4))
                            inv_obj.available_stock = InventoryService.compute_available_stock(
                                float(inv_obj.total_stock or 0.0),
                                float(inv_obj.reserved_stock),
                                float(inv_obj.safety_stock or 0.0),
                            )
                            inv_obj.is_out_of_stock = inv_obj.available_stock <= 0.0
                            db.add(
                                InventoryStockLog(
                                    store_id=order.store_id,
                                    sku=sku_val,
                                    change_type="ORDER_COMPLETE",
                                    quantity_before=reserved_before,
                                    quantity_delta=-qty_val,
                                    quantity_after=float(inv_obj.reserved_stock),
                                    reference_id=order.order_code,
                                    note=f"Giải phóng giữ tồn ảo hoàn tất đơn {order.order_code}",
                                )
                            )
                            reservation_changed_skus.append(sku_val)
                order.stock_reservation_status = "CONSUMED"
        elif target_status == UnifiedOrderStatus.CANCELLED and current_status != UnifiedOrderStatus.CANCELLED:
            order.cancellation_reason = data.cancellation_reason or data.note
            order.cancelled_by = data.changed_by
            # Only auto-release virtual reservation if order was NOT already picked up and is still RESERVED
            if current_status != UnifiedOrderStatus.PICKED_UP and order.stock_reservation_status == "RESERVED":
                if sorted_skus:
                    inv_by_sku = await OrderService._lock_inventories_sorted(order.store_id, sorted_skus, db)
                    for sku_val in sorted_skus:
                        inv_obj = inv_by_sku.get(sku_val)
                        if inv_obj:
                            qty_val = float(sku_qty_map[sku_val])
                            qty_before = float(inv_obj.available_stock or 0.0)
                            was_oos = bool(inv_obj.is_out_of_stock)
                            inv_obj.reserved_stock = max(0.0, round(float(inv_obj.reserved_stock or 0.0) - qty_val, 4))
                            inv_obj.available_stock = InventoryService.compute_available_stock(
                                float(inv_obj.total_stock or 0.0),
                                float(inv_obj.reserved_stock),
                                float(inv_obj.safety_stock or 0.0),
                            )
                            inv_obj.is_out_of_stock = inv_obj.available_stock <= 0.0
                            db.add(
                                InventoryStockLog(
                                    store_id=order.store_id,
                                    sku=sku_val,
                                    change_type="ORDER_CANCEL",
                                    quantity_before=qty_before,
                                    quantity_delta=qty_val,
                                    quantity_after=float(inv_obj.available_stock),
                                    reference_id=order.order_code,
                                    note=f"Hoàn tồn ảo do hủy đơn {order.order_code}",
                                )
                            )
                            reservation_changed_skus.append(sku_val)
                            if was_oos and not inv_obj.is_out_of_stock:
                                restocked_items.append({
                                    "sku": sku_val,
                                    "available_stock": max(0.0, float(inv_obj.available_stock or 0.0)),
                                    "is_out_of_stock": False,
                                })
                order.stock_reservation_status = "RELEASED"

        if reservation_changed_skus:
            try:
                kit_recalc = await poppies_kit_service.recalculate_kits_stock(
                    db,
                    store_ids=[order.store_id],
                    changed_component_skus=list(reservation_changed_skus),
                )
                for mp_k in kit_recalc.get("marketplace_eligible_changed_skus") or []:
                    if mp_k not in reservation_changed_skus:
                        reservation_changed_skus.append(mp_k)
                if target_status == UnifiedOrderStatus.CANCELLED:
                    for k_item in (kit_recalc.get("marketplace_changed_stock_items_by_store") or {}).get(str(order.store_id), []):
                        if not k_item.get("is_out_of_stock"):
                            restocked_items.append(k_item)
            except Exception as kit_rel_ex:
                logger.warning(f"Bỏ qua tính lại tồn Kit sau cập nhật trạng thái đơn {order.order_code}: {kit_rel_ex}")

        # Add history log
        history = OrderStatusHistory(
            order_id=order.id,
            from_status=current_status,
            to_status=target_status,
            note=data.note,
            changed_by=data.changed_by
        )
        db.add(history)
        await db.commit()

        if reservation_changed_skus:
            try:
                from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

                haravan_inventory_sync_service.schedule_debounced_skus(reservation_changed_skus)
            except Exception:
                pass

        # Propagate restocked items back to external channels if any SKU flipped from OOS to available
        if restocked_items:
            try:
                mappings_res = await db.execute(
                    select(StoreChannelMapping)
                    .options(selectinload(StoreChannelMapping.channel))
                    .where(StoreChannelMapping.store_id == order.store_id, StoreChannelMapping.is_active == True)
                )
                for m in mappings_res.scalars().all():
                    if m.channel and m.partner_store_id:
                        ch_adapter = channel_registry.get(m.channel.code)
                        if ch_adapter:
                            await ch_adapter.sync_inventory(
                                store_id=order.store_id,
                                partner_store_id=m.partner_store_id,
                                stock_items=restocked_items,
                                db=db,
                            )
            except Exception as sync_ex:
                logger.warning(f"Could not propagate restocked items after cancelling order {order.order_code}: {sync_ex}")

        # Notify external channel adapter if enabled and requested
        if sync_to_channel:
            channel_stmt = select(Channel).where(Channel.id == order.channel_id)
            channel_res = await db.execute(channel_stmt)
            channel = channel_res.scalars().first()

            if channel:
                adapter = channel_registry.get(channel.code)
                if adapter:
                    try:
                        # Look up partner_store_id
                        mapping_stmt = select(StoreChannelMapping).where(
                            StoreChannelMapping.channel_id == channel.id,
                            StoreChannelMapping.store_id == order.store_id
                        )
                        mapping_res = await db.execute(mapping_stmt)
                        mapping = mapping_res.scalars().first()
                        partner_store_id = mapping.partner_store_id if mapping else ""

                        await adapter.update_order_status(
                            channel_order_id=order.channel_order_id,
                            partner_store_id=partner_store_id,
                            new_status=target_status,
                            db=db,
                            reason=data.cancellation_reason
                        )
                    except Exception as ex:
                        logger.error(f"Lỗi khi gửi cập nhật trạng thái lên sàn {channel.code}: {str(ex)}")

        return await OrderService.get_order_by_id(order.id, db)

    @staticmethod
    async def reconcile_edited_inbound_order(
        order_id: str,
        order_data: Dict[str, Any],
        items_data: List[Dict[str, Any]],
        db: AsyncSession,
        changed_by: str = "CHANNEL_WEBHOOK",
        note: str = "Cập nhật danh sách món và tổng tiền từ sàn",
    ) -> UnifiedOrder:
        """
        Idempotently reconcile an edited order's line items, financials, and virtual stock
        reservation delta (`new_qty - old_qty`) under row locks.
        """
        stmt = (
            select(UnifiedOrder)
            .where(UnifiedOrder.id == order_id)
            .options(
                selectinload(UnifiedOrder.items),
                selectinload(UnifiedOrder.status_history),
                selectinload(UnifiedOrder.store),
                selectinload(UnifiedOrder.channel),
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        order = (await db.execute(stmt)).scalar_one_or_none()
        if not order:
            raise NotFoundError("Order", order_id)

        if order.status == UnifiedOrderStatus.CANCELLED:
            logger.info(f"Bỏ qua đồng bộ sửa món cho đơn đã hủy {order.order_code}.")
            return order

        snap_old_map = OrderService._extract_snapshotted_reserved_qty_map(order)
        order_ch_id = getattr(order, "channel_id", None)
        old_sku_qty = (
            snap_old_map
            if snap_old_map is not None
            else await OrderService._aggregate_order_qty_map(
                list(order.items or []), db, default_qty=0, channel_id=order_ch_id
            )
        )
        new_sku_qty = await OrderService._aggregate_order_qty_map(
            list(items_data or []), db, default_qty=0, channel_id=order_ch_id
        )

        stock_sync_items: List[Dict[str, Any]] = []
        edited_reserved_skus: List[str] = []
        all_skus = sorted(set(old_sku_qty) | set(new_sku_qty))
        updated_reserved_map: Optional[Dict[str, float]] = (
            dict(old_sku_qty) if order.stock_reservation_status == "RESERVED" else None
        )

        if order.stock_reservation_status == "RESERVED" and all_skus:
            delta_skus = [s for s in all_skus if round(new_sku_qty.get(s, 0.0) - old_sku_qty.get(s, 0.0), 4) != 0.0]
            if delta_skus:
                inv_by_sku = await OrderService._lock_inventories_sorted(order.store_id, sorted(delta_skus), db)
                settings = get_settings()
                for sku_val in sorted(delta_skus):
                    delta = round(float(new_sku_qty.get(sku_val, 0.0) - old_sku_qty.get(sku_val, 0.0)), 4)
                    inv_obj = inv_by_sku.get(sku_val)
                    if inv_obj is None:
                        continue
                    avail_before = float(inv_obj.available_stock or 0.0)
                    was_oos = bool(inv_obj.is_out_of_stock)
                    if delta > 0 and settings.VIRTUAL_STOCK_STRICT_MODE and avail_before < delta:
                        raise ValidationError(
                            f"Tồn kho khả dụng không đủ để tăng/thêm SKU '{sku_val}' cho đơn {order.order_code}: "
                            f"cần thêm {delta}, còn {avail_before}."
                        )
                    reserved_before = float(inv_obj.reserved_stock or 0.0)
                    inv_obj.reserved_stock = max(0.0, round(reserved_before + delta, 4))
                    inv_obj.available_stock = InventoryService.compute_available_stock(
                        float(inv_obj.total_stock or 0.0),
                        float(inv_obj.reserved_stock),
                        float(inv_obj.safety_stock or 0.0),
                    )
                    inv_obj.is_out_of_stock = inv_obj.available_stock <= 0.0
                    if updated_reserved_map is not None:
                        target_sku_qty = round(float(new_sku_qty.get(sku_val, 0.0)), 4)
                        if target_sku_qty > 0.0:
                            updated_reserved_map[sku_val] = target_sku_qty
                        else:
                            updated_reserved_map.pop(sku_val, None)
                    db.add(
                        InventoryStockLog(
                            store_id=order.store_id,
                            sku=sku_val,
                            change_type="ORDER_EDIT",
                            quantity_before=avail_before,
                            quantity_delta=-delta,
                            quantity_after=float(inv_obj.available_stock),
                            reference_id=order.order_code,
                            note=f"Điều chỉnh giữ tồn ảo do sửa đơn {order.order_code} (delta={delta:+g})",
                        )
                    )
                    edited_reserved_skus.append(sku_val)
                    if (not was_oos and inv_obj.is_out_of_stock) or (was_oos and not inv_obj.is_out_of_stock):
                        stock_sync_items.append(
                            {
                                "sku": sku_val,
                                "available_stock": max(0.0, float(inv_obj.available_stock or 0.0)),
                                "is_out_of_stock": inv_obj.is_out_of_stock,
                            }
                        )

        if edited_reserved_skus:
            try:
                kit_recalc = await poppies_kit_service.recalculate_kits_stock(
                    db,
                    store_ids=[order.store_id],
                    changed_component_skus=list(edited_reserved_skus),
                )
                for mp_k in kit_recalc.get("marketplace_eligible_changed_skus") or []:
                    if mp_k not in edited_reserved_skus:
                        edited_reserved_skus.append(mp_k)
                for k_item in (kit_recalc.get("marketplace_changed_stock_items_by_store") or {}).get(str(order.store_id), []):
                    stock_sync_items.append(k_item)
            except Exception as kit_ed_ex:
                logger.warning(f"Bỏ qua tính lại tồn Kit sau sửa đơn {order.order_code}: {kit_ed_ex}")

        # Replace OrderItems safely when items_data is supplied
        if items_data:
            order.items.clear()
            await db.flush()

            sku_list = list({str(it.get("sku") or "").strip() for it in items_data if it.get("sku") and it.get("sku") != "UNKNOWN"})
            prod_by_sku: Dict[str, Product] = {}
            prod_by_channel_item_id: Dict[str, Product] = {}
            prod_by_barcode: Dict[str, Product] = {}
            prod_by_haravan_id: Dict[str, Product] = {}
            if sku_list:
                p_rows = (await db.execute(select(Product).where(Product.sku.in_(sku_list)))).scalars().all()
                prod_by_sku = {p.sku: p for p in p_rows if isinstance(p, Product) and getattr(p, "sku", None)}
                missing_skus = [s for s in sku_list if s not in prod_by_sku]
                if missing_skus and isinstance(db, AsyncSession) and getattr(order, "channel_id", None):
                    try:
                        m_rows = (
                            await db.execute(
                                select(ChannelProductMapping.channel_item_id, Product)
                                .join(Product, ChannelProductMapping.product_id == Product.id)
                                .where(
                                    ChannelProductMapping.channel_id == order.channel_id,
                                    ChannelProductMapping.channel_item_id.in_(missing_skus),
                                )
                            )
                        ).all()
                        for cid, prod_obj in m_rows:
                            cid_clean = str(cid or "").strip()
                            if cid_clean and isinstance(prod_obj, Product) and cid_clean not in prod_by_channel_item_id:
                                prod_by_channel_item_id[cid_clean] = prod_obj
                    except Exception:
                        pass
                still_missing = [s for s in missing_skus if s not in prod_by_channel_item_id]
                if still_missing and isinstance(db, AsyncSession):
                    try:
                        b_rows = (
                            await db.execute(
                                select(Product).where(Product.barcode.in_(still_missing))
                            )
                        ).scalars().all()
                        for b_prod in b_rows:
                            bc = str(getattr(b_prod, "barcode", "") or "").strip()
                            if bc and bc not in prod_by_barcode:
                                prod_by_barcode[bc] = b_prod
                    except Exception:
                        pass
                    unresolved_numeric = [s for s in still_missing if s not in prod_by_barcode]
                    if unresolved_numeric:
                        prod_by_haravan_id = await _batch_resolve_products_by_haravan_ids(
                            unresolved_numeric, db
                        )

            for item in items_data:
                sku_val = str(item.get("sku") or "UNKNOWN").strip()
                qty_val = max(1, int(item.get("quantity", 1)))
                unit_p = float(item.get("unit_price", 0.0))
                total_p = float(item.get("total_price", unit_p * qty_val))
                p_obj = (
                    prod_by_sku.get(sku_val)
                    or prod_by_channel_item_id.get(sku_val)
                    or prod_by_barcode.get(sku_val)
                    or prod_by_haravan_id.get(sku_val)
                )
                canonical_sku = (
                    str(p_obj.sku).strip()
                    if isinstance(p_obj, Product) and getattr(p_obj, "sku", None)
                    else sku_val
                )
                resolved_name = await _resolve_display_item_name(
                    item.get("item_name"), p_obj, getattr(order, "channel_id", None), db
                )
                order.items.append(
                    OrderItem(
                        order_id=order.id,
                        product_id=item.get("product_id") or (p_obj.id if p_obj is not None else None),
                        sku=canonical_sku,
                        item_name=resolved_name,
                        quantity=qty_val,
                        unit_price=unit_p,
                        total_price=total_p,
                        notes=item.get("notes"),
                        modifiers=item.get("modifiers"),
                    )
                )

        for fld in ("subtotal_amount", "discount_amount", "delivery_fee", "total_amount"):
            if fld in order_data and order_data[fld] is not None:
                setattr(order, fld, float(order_data[fld]))

        if isinstance(order_data.get("raw_payload"), dict):
            merged_raw = dict(order_data["raw_payload"])
            prev_raw = order.raw_payload if isinstance(order.raw_payload, dict) else {}
            if prev_raw.get("_ump_edited") and not merged_raw.get("_ump_edited"):
                merged_raw["_ump_edited"] = True
            if "_ump_reserved_qty_map" in prev_raw and "_ump_reserved_qty_map" not in merged_raw:
                merged_raw["_ump_reserved_qty_map"] = prev_raw["_ump_reserved_qty_map"]
            order.raw_payload = merged_raw
            try:
                flag_modified(order, "raw_payload")
            except Exception:
                pass
        if updated_reserved_map is not None:
            OrderService._store_reserved_qty_snapshot(order, updated_reserved_map)

        db.add(
            OrderStatusHistory(
                order_id=order.id,
                from_status=order.status,
                to_status=order.status,
                note=note,
                changed_by=changed_by,
            )
        )
        await db.commit()

        if edited_reserved_skus:
            try:
                from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

                haravan_inventory_sync_service.schedule_debounced_skus(edited_reserved_skus)
            except Exception:
                pass

        if stock_sync_items:
            try:
                mappings_res = await db.execute(
                    select(StoreChannelMapping)
                    .options(selectinload(StoreChannelMapping.channel))
                    .where(StoreChannelMapping.store_id == order.store_id, StoreChannelMapping.is_active == True)
                )
                for m in mappings_res.scalars().all():
                    if m.channel and m.partner_store_id:
                        ch_adapter = channel_registry.get(m.channel.code)
                        if ch_adapter:
                            await ch_adapter.sync_inventory(
                                store_id=order.store_id,
                                partner_store_id=m.partner_store_id,
                                stock_items=stock_sync_items,
                                db=db,
                            )
            except Exception as sync_ex:
                logger.warning(f"Could not propagate inventory delta after editing order {order.order_code}: {sync_ex}")

        return await OrderService.get_order_by_id(order.id, db)

    @staticmethod
    async def edit_order(
        order_id: str,
        payload: OrderEditRequest,
        changed_by: str,
        db: AsyncSession,
    ) -> UnifiedOrder:
        """
        Validate, push outbound edit request to supported channel (e.g., GrabMart),
        and update local UnifiedOrder items & virtual stock delta.
        """
        if not payload.customer_confirmed:
            raise ValidationError("Bắt buộc phải xác nhận đã trao đổi và được khách hàng đồng ý trước khi sửa đơn.")

        order = await OrderService.get_order_by_id(order_id, db)
        editable_statuses = (
            UnifiedOrderStatus.PENDING,
            UnifiedOrderStatus.ACCEPTED,
            UnifiedOrderStatus.PREPARING,
        )
        if order.status not in editable_statuses:
            raise ValidationError(
                f"Chỉ được phép chỉnh sửa đơn ở trạng thái PENDING / ACCEPTED / PREPARING (hiện tại: {order.status.value})."
            )

        active_items = [it for it in payload.items if it.status != "DELETED" and it.quantity > 0]
        if not active_items:
            raise ValidationError("Đơn hàng sau chỉnh sửa phải còn ít nhất 1 món có số lượng >= 1.")

        channel = (
            await db.execute(select(Channel).where(Channel.id == order.channel_id))
        ).scalars().first()
        if not channel:
            raise NotFoundError("Channel", order.channel_id)

        adapter = channel_registry.get(channel.code)
        if not adapter:
            raise ValidationError(f"Không tìm thấy Channel Adapter cho kênh {channel.code}.")

        mapping = (
            await db.execute(
                select(StoreChannelMapping).where(
                    StoreChannelMapping.channel_id == channel.id,
                    StoreChannelMapping.store_id == order.store_id,
                )
            )
        ).scalars().first()
        partner_store_id = mapping.partner_store_id if mapping else ""

        raw_payload = dict(order.raw_payload) if isinstance(order.raw_payload, dict) else {}
        raw_items_list = list(raw_payload.get("items") or []) if isinstance(raw_payload.get("items"), list) else []
        raw_by_sku = {
            str(it.get("id") or "").strip(): it
            for it in raw_items_list
            if isinstance(it, dict) and str(it.get("id") or "").strip()
        }
        existing_by_sku = {
            str(it.sku or "").strip(): it
            for it in (order.items or [])
            if str(it.sku or "").strip()
        }

        channel_items_payload: List[Dict[str, Any]] = []
        added_payloads: List[Dict[str, Any]] = []
        for it in payload.items:
            sku_str = it.sku.strip()
            raw_meta = raw_by_sku.get(sku_str, {})
            sold_by_weight = bool(raw_meta.get("soldByWeight", False))
            if it.status != "ADDED" and (it.adjusted_price_in_min is not None or it.adjusted_weight is not None):
                if not sold_by_weight:
                    raise ValidationError(f"Món '{sku_str}' không phải hàng cân ký (soldByWeight=true), không thể sửa giá/trọng lượng trực tiếp.")

            entry = {
                "sku": sku_str,
                "grab_item_id": it.grab_item_id or raw_meta.get("grabItemID") or sku_str,
                "status": it.status,
                "quantity": 0 if it.status == "DELETED" else max(1, int(it.quantity)),
                "adjusted_price_in_min": it.adjusted_price_in_min,
                "adjusted_weight": it.adjusted_weight,
                "sold_by_weight": sold_by_weight,
                "is_external_item_id": (it.status == "ADDED") or not bool(raw_meta.get("grabItemID") or it.grab_item_id),
            }
            if it.status == "ADDED":
                added_payloads.append(entry)
            else:
                channel_items_payload.append(entry)

        # GrabMart spec requires ADDED replacement items at the end of the array
        ordered_channel_items = [*channel_items_payload, *added_payloads]

        try:
            await adapter.edit_order(
                channel_order_id=order.channel_order_id,
                partner_store_id=partner_store_id,
                items=ordered_channel_items,
                db=db,
                only_recalculate=payload.only_recalculate,
            )
        except NotImplementedError as nie:
            raise ValidationError(str(nie))

        if payload.only_recalculate:
            return order

        # Build updated local OrderItems & estimated totals (authoritative recalculation will also arrive via webhook)
        added_skus = [it.sku.strip() for it in active_items if it.sku.strip() not in existing_by_sku]
        prod_map: Dict[str, Product] = {}
        if added_skus:
            p_rows = (await db.execute(select(Product).where(Product.sku.in_(added_skus)))).scalars().all()
            prod_map = {p.sku: p for p in p_rows}

        currency_obj = raw_payload.get("currency") if isinstance(raw_payload.get("currency"), dict) else {}
        try:
            exp_val = max(0, int(currency_obj.get("exponent") or 0))
        except (TypeError, ValueError):
            exp_val = 0
        divisor = float(10 ** exp_val) if exp_val > 0 else 1.0

        updated_items_data: List[Dict[str, Any]] = []
        new_subtotal = 0.0
        for it in active_items:
            sku_str = it.sku.strip()
            existing_itm = existing_by_sku.get(sku_str)
            prod_obj = prod_map.get(sku_str)
            if existing_itm is not None:
                unit_p = (
                    (float(it.adjusted_price_in_min) / divisor)
                    if it.adjusted_price_in_min is not None
                    else float(it.unit_price if it.unit_price is not None else existing_itm.unit_price)
                )
                itm_name = it.item_name or existing_itm.item_name
                mods = existing_itm.modifiers
                notes = existing_itm.notes
                pid = existing_itm.product_id
            else:
                unit_p = float(
                    it.unit_price
                    if it.unit_price is not None
                    else (prod_obj.base_price if prod_obj and prod_obj.base_price is not None else 0.0)
                )
                itm_name = it.item_name or (prod_obj.name if prod_obj else f"SKU {sku_str}")
                mods = None
                notes = "Món thay thế theo xác nhận khách"
                pid = prod_obj.id if prod_obj else None

            qty = max(1, int(it.quantity))
            line_total = round(unit_p * qty, 2)
            new_subtotal += line_total
            updated_items_data.append(
                {
                    "product_id": pid,
                    "sku": sku_str,
                    "item_name": itm_name,
                    "quantity": qty,
                    "unit_price": unit_p,
                    "total_price": line_total,
                    "notes": notes,
                    "modifiers": mods,
                }
            )

        discount_amt = float(order.discount_amount or 0.0)
        delivery_fee = float(order.delivery_fee or 0.0)
        new_total = max(0.0, round(new_subtotal - discount_amt + delivery_fee, 2))

        raw_payload["_ump_edited"] = True
        raw_payload["_ump_edit_meta"] = {
            "edited_by": changed_by,
            "reason": payload.edit_reason,
            "edited_at": datetime.now(timezone.utc).isoformat(),
        }
        updated_raw_items = []
        for it in active_items:
            sku_str = it.sku.strip()
            prev_raw_item = dict(raw_by_sku.get(sku_str) or {})
            if prev_raw_item:
                prev_raw_item["quantity"] = int(it.quantity)
                if it.adjusted_price_in_min is not None:
                    prev_raw_item["price"] = int(it.adjusted_price_in_min)
                if it.adjusted_weight is not None:
                    prev_raw_item["weight"] = float(it.adjusted_weight)
                updated_raw_items.append(prev_raw_item)
            else:
                matched_new = next((x for x in updated_items_data if x["sku"] == sku_str), {})
                updated_raw_items.append(
                    {
                        "id": sku_str,
                        "name": matched_new.get("item_name") or sku_str,
                        "quantity": int(it.quantity),
                        "price": int(round(float(matched_new.get("unit_price", 0.0)) * divisor)),
                    }
                )
        raw_payload["items"] = updated_raw_items

        order_data = {
            "subtotal_amount": round(new_subtotal, 2),
            "discount_amount": discount_amt,
            "delivery_fee": delivery_fee,
            "total_amount": new_total,
            "raw_payload": raw_payload,
        }

        return await OrderService.reconcile_edited_inbound_order(
            order_id=order.id,
            order_data=order_data,
            items_data=updated_items_data,
            db=db,
            changed_by=changed_by,
            note=f"Sửa đơn ({payload.edit_reason})",
        )
