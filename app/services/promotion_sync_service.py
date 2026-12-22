"""
Promotion Synchronization Engine (Poppies ERP -> GrabMart Campaign API & ShopeeMart Discount API).

Implements strict safety guardrails:
1. Default runtime mode is DRY_RUN (`auto_sync_enabled = False`) unless explicitly toggled live.
2. Enforces Rule A1: only public active `DISCOUNT_PERCENT` and `TIERED_QTY` (`min_qty <= 1`) promos.
3. Enforces Rule A2: NEVER modifies, overwrites, or deletes Grab-funded or manual merchant campaigns.
4. Enforces Rule A3: skips `TIERED_QTY` promotions where any item has `conversion_rate != 1.0`.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Set, Tuple
import zlib
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.channel import Channel
from app.models.product import Product
from app.models.promotion import (
    ChannelPromotionMapping,
    PoppiesPromotion,
    PromotionSyncSetting,
)
from app.models.store import Store, StoreChannelMapping
from app.modules.grabmart.service import grabmart_client
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.modules.shopeemart.service import ShopeeMartAPIError, shopeemart_client
from app.services.poppies_channel_push import (
    MIN_SAFE_CHANNEL_PRICE_VND,
    load_channel_governance_for_products,
)
from app.services.poppies_client import poppies_client

logger = logging.getLogger("naman_portal.promotion_sync")

PROMOTION_SYNC_ADVISORY_LOCK_KEY = 20261203
SUPPORTED_DISCOUNT_TYPES = frozenset({"DISCOUNT_PERCENT", "TIERED_QTY"})
MAX_SAFE_DISCOUNT_RATIO = Decimal("0.85")
GRAB_PROMO_CHANNEL_TOKENS = frozenset({"GRAB", "GRABMART", "GRAB_MART"})
SHOPEE_PROMO_CHANNEL_TOKENS = frozenset({"SHOPEEMART", "SHOPEE", "SHOPEE_MART", "MP_SHOPEE_MART"})
SHOPEE_MALL_PROMO_CHANNEL_TOKENS = frozenset({"SHOPEE", "SHOPEE_MALL"})
LIVE_SHOPEE_BATCH_LIMIT = 50


def ensure_utc_datetime(value: Any) -> Optional[datetime]:
    """Normalize ISO strings or naive/aware datetimes to timezone-aware UTC datetime."""
    if value is None:
        return None
    dt: Optional[datetime] = None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            return None
    else:
        return None

    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    try:
        return dt.astimezone(timezone.utc)
    except OverflowError:
        return datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)


def _to_decimal(val: Any) -> Optional[Decimal]:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _round_vnd(val: Decimal) -> int:
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def resolve_applicable_target_channels(channel_codes: Optional[List[str]]) -> Set[str]:
    """Map Poppies `channel_codes` to UMP promo targets (`GRAB`, `SHOPEEMART`, `SHOPEE`)."""
    if not channel_codes:
        return set()
    upper_tokens = {str(c or "").strip().upper() for c in channel_codes if str(c or "").strip()}
    if "ALL" in upper_tokens:
        return {"GRAB", "SHOPEEMART", "SHOPEE"}
    targets: Set[str] = set()
    if upper_tokens & GRAB_PROMO_CHANNEL_TOKENS:
        targets.add("GRAB")
    if upper_tokens & SHOPEE_PROMO_CHANNEL_TOKENS:
        targets.add("SHOPEEMART")
    if upper_tokens & SHOPEE_MALL_PROMO_CHANNEL_TOKENS:
        targets.add("SHOPEE")
    return targets


def _extract_tiered_qty_first_tier(promo: Dict[str, Any], sku: str) -> Optional[Dict[str, Any]]:
    rewards = promo.get("rewards") if isinstance(promo.get("rewards"), dict) else {}
    sku_rewards = rewards.get("sku_rewards") if isinstance(rewards.get("sku_rewards"), dict) else {}
    if sku and isinstance(sku_rewards.get(sku), dict):
        tiers = sku_rewards[sku].get("tiers")
        if isinstance(tiers, list) and tiers and isinstance(tiers[0], dict):
            return tiers[0]
    tiers = rewards.get("tiers")
    if isinstance(tiers, list) and tiers and isinstance(tiers[0], dict):
        return tiers[0]
    return None


def resolve_item_channel_prices(
    promo: Dict[str, Any],
    item: Dict[str, Any],
) -> Tuple[Optional[int], Optional[int], Optional[str]]:
    """
    Resolve `(channel_normal_vnd, channel_promo_vnd, error_reason)` for a Poppies promotion item.
    Handles Poppies' `TIERED_QTY` `tier_type="PRICE"` rows where `channel_promo_price` is null.
    """
    sku = str(item.get("sku") or "").strip()
    if not sku:
        return None, None, "Thiếu mã SKU trong danh sách sản phẩm CTKM"

    cr_dec = _to_decimal(item.get("conversion_rate"))
    if cr_dec is None or cr_dec <= 0:
        cr_dec = Decimal("1.0")

    ch_norm_dec = _to_decimal(item.get("channel_normal_price"))
    if ch_norm_dec is None or ch_norm_dec <= 0:
        erp_norm = _to_decimal(item.get("normal_price"))
        if erp_norm is not None and erp_norm > 0:
            ch_norm_dec = erp_norm * cr_dec

    if ch_norm_dec is None or ch_norm_dec <= 0:
        return None, None, f"SKU {sku}: Thiếu giá bán gốc hợp lệ (channel_normal_price <= 0)"

    normal_vnd = _round_vnd(ch_norm_dec)
    discount_type = str(
        item.get("discount_type") or promo.get("discount_type") or ""
    ).strip().upper()

    ch_promo_dec = _to_decimal(item.get("channel_promo_price"))
    if ch_promo_dec is not None and ch_promo_dec <= 0:
        ch_promo_dec = None

    if ch_promo_dec is None:
        erp_promo = _to_decimal(item.get("promo_price"))
        if erp_promo is not None and erp_promo > 0:
            ch_promo_dec = erp_promo * cr_dec

    if ch_promo_dec is None and discount_type == "DISCOUNT_PERCENT":
        pct_dec = _to_decimal(item.get("discount_value"))
        if pct_dec is None:
            pct_dec = _to_decimal(promo.get("discount_value"))
        if pct_dec is not None and Decimal("0") < pct_dec < Decimal("100"):
            ch_promo_dec = ch_norm_dec * (Decimal("100") - pct_dec) / Decimal("100")

    if ch_promo_dec is None and discount_type == "TIERED_QTY":
        rewards = promo.get("rewards") if isinstance(promo.get("rewards"), dict) else {}
        first_tier = _extract_tiered_qty_first_tier(promo, sku)
        if first_tier is not None:
            t_type = str(first_tier.get("tier_type") or rewards.get("tier_type") or "").strip().upper()
            fixed_dec = _to_decimal(first_tier.get("fixed_price"))
            if fixed_dec is None and t_type == "PRICE":
                fixed_dec = _to_decimal(first_tier.get("value"))
            if fixed_dec is not None and fixed_dec > 0:
                ch_promo_dec = fixed_dec * cr_dec
            elif t_type == "PERCENT" or first_tier.get("discount_percent") is not None:
                pct_val = first_tier.get("discount_percent")
                if pct_val is None:
                    pct_val = first_tier.get("value")
                pct_dec = _to_decimal(pct_val)
                if pct_dec is not None and Decimal("0") < pct_dec < Decimal("100"):
                    ch_promo_dec = ch_norm_dec * (Decimal("100") - pct_dec) / Decimal("100")
            elif t_type in ("AMOUNT", "FIXED_AMOUNT"):
                amt_dec = _to_decimal(first_tier.get("value"))
                if amt_dec is not None and amt_dec > 0:
                    ch_promo_dec = ch_norm_dec - (amt_dec * cr_dec)
        if ch_promo_dec is None:
            fixed_root = _to_decimal(rewards.get("fixed_price"))
            if fixed_root is not None and fixed_root > 0:
                ch_promo_dec = fixed_root * cr_dec

    if ch_promo_dec is None:
        return normal_vnd, None, f"SKU {sku}: Không xác định được giá khuyến mãi trên kênh"

    promo_vnd = _round_vnd(ch_promo_dec)
    if promo_vnd < int(MIN_SAFE_CHANNEL_PRICE_VND):
        return (
            normal_vnd,
            None,
            f"SKU {sku}: Giá KM ({promo_vnd:,}đ) thấp hơn ngưỡng an toàn {int(MIN_SAFE_CHANNEL_PRICE_VND):,}đ",
        )
    discount_amount = normal_vnd - promo_vnd
    if discount_amount < 100:
        return (
            normal_vnd,
            None,
            f"SKU {sku}: Mức giảm không hợp lệ (gốc {normal_vnd:,}đ, KM {promo_vnd:,}đ)",
        )
    ratio = Decimal(discount_amount) / Decimal(normal_vnd)
    if ratio > MAX_SAFE_DISCOUNT_RATIO:
        return (
            normal_vnd,
            None,
            f"SKU {sku}: Mức giảm ({float(ratio) * 100:.1f}%) vượt trần bảo vệ 85%",
        )
    return normal_vnd, promo_vnd, None


def evaluate_promotion_eligibility(
    promo: Dict[str, Any],
    now_utc: Optional[datetime] = None,
) -> Tuple[bool, Optional[str], List[Dict[str, Any]]]:
    """
    Validate a raw Poppies promotion dict against Rules A1 & A3 and resolve channel item prices.
    Returns `(is_eligible, ineligible_reason, resolved_items)`.
    """
    ref_now = ensure_utc_datetime(now_utc) or datetime.now(timezone.utc)
    status = str(promo.get("status") or "").strip().lower()
    if status != "active":
        return False, f"Trạng thái CTKM '{status or 'unknown'}' chưa thực thi (chỉ sync active)", []

    if not bool(promo.get("is_consumer_promo", True)):
        return False, "CTKM nội bộ (is_consumer_promo=false), không đẩy công khai lên sàn", []

    conditions = promo.get("conditions") if isinstance(promo.get("conditions"), dict) else {}
    customer_scope = str(
        conditions.get("customer_scope") or promo.get("customer_scope") or "ALL"
    ).strip().upper()
    if customer_scope != "ALL":
        return False, f"CTKM giới hạn đối tượng khách hàng ({customer_scope}), không đẩy công khai", []

    discount_type = str(promo.get("discount_type") or "").strip().upper()
    if discount_type not in SUPPORTED_DISCOUNT_TYPES:
        return (
            False,
            f"Chưa hỗ trợ loại CTKM '{discount_type}' trên sàn (chỉ hỗ trợ DISCOUNT_PERCENT và TIERED_QTY)",
            [],
        )

    target_channels = resolve_applicable_target_channels(promo.get("channel_codes") or [])
    if not target_channels:
        return False, "CTKM không áp dụng cho kênh GrabMart hoặc ShopeeMart", []

    end_dt = ensure_utc_datetime(promo.get("end_at"))
    if end_dt is None or end_dt <= ref_now + timedelta(hours=2):
        return False, "CTKM đã hết hạn hoặc còn dưới 2 giờ hiệu lực", []

    items = promo.get("items") or promo.get("items_json") or []
    if not isinstance(items, list) or not items:
        return False, "CTKM không có danh sách sản phẩm áp dụng (items rỗng)", []

    if discount_type == "DISCOUNT_PERCENT":
        min_qty = float(conditions.get("min_qty") or 0.0)
        if min_qty > 1.0:
            return False, f"Bỏ qua DISCOUNT_PERCENT có min_qty={min_qty:g} > 1", []

    if discount_type == "TIERED_QTY":
        min_qty = float(conditions.get("min_qty") or 1.0)
        if min_qty > 1.0:
            return False, f"Bỏ qua TIERED_QTY có điều kiện mua tối thiểu min_qty={min_qty:g} > 1", []
        # Rule A3: skip any TIERED_QTY that includes a weighed SKU (conversion_rate != 1)
        for it in items:
            if not isinstance(it, dict):
                continue
            cr_val = float(it.get("conversion_rate") if it.get("conversion_rate") is not None else 1.0)
            if abs(cr_val - 1.0) > 1e-6:
                return (
                    False,
                    f"Bỏ qua TIERED_QTY có conversion_rate={cr_val:g} != 1 (SKU cân ký theo quy tắc A3)",
                    [],
                )
            tier0 = _extract_tiered_qty_first_tier(promo, str(it.get("sku") or "").strip())
            if tier0 is not None and float(tier0.get("min_qty") or 1.0) > 1.0:
                return False, "Bỏ qua TIERED_QTY có bậc số lượng > 1", []

    resolved_items: List[Dict[str, Any]] = []
    item_errors: List[str] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        norm_vnd, promo_vnd, err = resolve_item_channel_prices(promo, it)
        if err or norm_vnd is None or promo_vnd is None:
            if err:
                item_errors.append(err)
            continue
        cr_val = float(it.get("conversion_rate") if it.get("conversion_rate") is not None else 1.0)
        resolved_items.append(
            {
                "sku": str(it.get("sku")).strip(),
                "product_name": str(it.get("product_name") or ""),
                "conversion_rate": cr_val,
                "channel_normal_price_vnd": norm_vnd,
                "channel_promo_price_vnd": promo_vnd,
                "discount_amount_vnd": norm_vnd - promo_vnd,
            }
        )

    if not resolved_items:
        reason = item_errors[0] if item_errors else "Không có SKU nào vượt qua kiểm tra giá an toàn"
        return False, reason[:250], []

    return True, None, resolved_items


def compute_promotion_payload_hash(
    promo: Dict[str, Any],
    resolved_items: List[Dict[str, Any]],
) -> str:
    """Compute a stable SHA-256 fingerprint to detect material CTKM changes cleanly."""
    canonical = {
        "code": str(promo.get("code") or promo.get("promotion_code") or "").strip(),
        "status": str(promo.get("status") or "").strip().lower(),
        "name": str(promo.get("name") or "").strip(),
        "discount_type": str(promo.get("discount_type") or "").strip().upper(),
        "discount_value": promo.get("discount_value"),
        "discount_cap": promo.get("discount_cap"),
        "min_basket_amount": promo.get("min_basket_amount"),
        "quota_total": promo.get("quota_total"),
        "quota_per_user": promo.get("quota_per_user"),
        "channel_codes": sorted(str(c).upper() for c in (promo.get("channel_codes") or [])),
        "branch_codes": sorted(str(b) for b in (promo.get("branch_codes") or [])),
        "start_at": str(promo.get("start_at") or ""),
        "end_at": str(promo.get("end_at") or ""),
        "working_hours": promo.get("working_hours"),
        "items": [
            {
                "sku": item["sku"],
                "normal": item["channel_normal_price_vnd"],
                "promo": item["channel_promo_price_vnd"],
            }
            for item in sorted(resolved_items, key=lambda x: x["sku"])
        ],
    }
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def clamp_grab_window(
    start_at: Optional[datetime],
    end_at: Optional[datetime],
    *,
    now_utc: Optional[datetime] = None,
    buffer_minutes: int = 10,
    max_days: int = 59,
) -> Tuple[Optional[datetime], Optional[datetime], Optional[str]]:
    """Clamp `(start_at, end_at)` into GrabMart constraints (start > now + buffer, 2h <= dur <= max_days)."""
    ref_now = ensure_utc_datetime(now_utc) or datetime.now(timezone.utc)
    raw_end = ensure_utc_datetime(end_at)
    if raw_end is None:
        return None, None, "Thiếu thời gian kết thúc CTKM (end_at)"

    min_start = (ref_now + timedelta(minutes=max(2, int(buffer_minutes)))).replace(microsecond=0)
    raw_start = ensure_utc_datetime(start_at)
    eff_start = raw_start.replace(microsecond=0) if (raw_start and raw_start > min_start) else min_start

    max_end = eff_start + timedelta(days=max(1, min(60, int(max_days))))
    eff_end = raw_end.replace(microsecond=0) if raw_end < max_end else max_end

    if (eff_end - eff_start) < timedelta(hours=2):
        return None, None, "Khoảng thời gian áp dụng còn lại dưới 2 giờ tối thiểu của GrabMart"
    return eff_start, eff_end, None


def clamp_shopee_window(
    start_at: Optional[datetime],
    end_at: Optional[datetime],
    *,
    now_utc: Optional[datetime] = None,
    buffer_minutes: int = 65,
    max_days: int = 179,
) -> Tuple[Optional[int], Optional[int], Optional[str]]:
    """Clamp `(start_at, end_at)` into Shopee constraints (start > now + 1h, 1h <= dur < 180d)."""
    ref_now = ensure_utc_datetime(now_utc) or datetime.now(timezone.utc)
    raw_end = ensure_utc_datetime(end_at)
    if raw_end is None:
        return None, None, "Thiếu thời gian kết thúc CTKM (end_at)"

    min_start = ref_now + timedelta(minutes=max(61, int(buffer_minutes)))
    raw_start = ensure_utc_datetime(start_at)
    eff_start_dt = raw_start if (raw_start and raw_start > min_start) else min_start

    max_end_dt = eff_start_dt + timedelta(days=max(1, min(179, int(max_days))))
    eff_end_dt = raw_end if raw_end < max_end_dt else max_end_dt

    eff_start_ts = int(eff_start_dt.timestamp())
    eff_end_ts = int(eff_end_dt.timestamp())
    if (eff_end_ts - eff_start_ts) < 3600:
        return None, None, "Khoảng thời gian áp dụng còn lại dưới 1 giờ tối thiểu của ShopeeMart"
    return eff_start_ts, eff_end_ts, None


def _format_grab_iso(dt: datetime) -> str:
    return ensure_utc_datetime(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_shopee_failure_items(resp: Dict[str, Any]) -> List[Dict[str, Any]]:
    body = resp.get("response") if isinstance(resp.get("response"), dict) else {}
    raw_fails = body.get("failure_list") or body.get("fail_list") or []
    return [item for item in raw_fails if isinstance(item, dict)]


def _poppies_callback_status(local_status: str) -> str:
    mapping = {
        "SYNCED": "SYNCED",
        "PARTIAL": "PARTIAL",
        "PAUSED": "PAUSED",
        "ENDED": "ENDED",
    }
    return mapping.get(local_status, "FAILED")


def _build_grab_working_hour(working_hours: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(working_hours, dict) or not working_hours:
        return None
    day_keys = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
    out: Dict[str, Any] = {}
    for dk in day_keys:
        val = working_hours.get(dk)
        if isinstance(val, dict) and isinstance(val.get("periods"), list):
            out[dk] = val
    return out or None


class PromotionSyncService:
    """Coordinator for Poppies promotion ingestion, dry-run simulation, and channel execution."""

    @staticmethod
    async def _acquire_promo_xact_lock(db: AsyncSession, promotion_code: str) -> None:
        """Serialize same-promotion DB & channel mutations across Uvicorn workers on PostgreSQL."""
        try:
            is_pg = bool(db.bind and db.bind.dialect.name == "postgresql")
        except Exception:
            is_pg = False
        if not is_pg:
            return
        code_key = zlib.crc32(str(promotion_code or "").encode("utf-8")) & 0x7FFFFFFF
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:k1, :k2)"),
            {"k1": PROMOTION_SYNC_ADVISORY_LOCK_KEY, "k2": code_key},
        )

    async def get_or_create_settings(self, db: AsyncSession) -> PromotionSyncSetting:
        """Return singleton runtime promotion sync settings, seeding defaults from app config."""
        row = (
            await db.execute(
                select(PromotionSyncSetting).where(PromotionSyncSetting.id == "default")
            )
        ).scalar_one_or_none()
        if row is not None:
            return row

        cfg = get_settings()
        row = PromotionSyncSetting(
            id="default",
            auto_sync_enabled=bool(getattr(cfg, "PROMOTION_AUTO_SYNC_ENABLED", False)),
            grab_enabled=True,
            shopeemart_enabled=True,
            shopee_mall_enabled=False,
            callback_enabled=bool(getattr(cfg, "PROMOTION_CALLBACK_ENABLED", True)),
        )
        db.add(row)
        try:
            await db.commit()
            await db.refresh(row)
            return row
        except IntegrityError:
            await db.rollback()
            return (
                await db.execute(
                    select(PromotionSyncSetting).where(PromotionSyncSetting.id == "default")
                )
            ).scalar_one()

    async def update_settings(
        self,
        db: AsyncSession,
        *,
        auto_sync_enabled: Optional[bool] = None,
        grab_enabled: Optional[bool] = None,
        shopeemart_enabled: Optional[bool] = None,
        shopee_mall_enabled: Optional[bool] = None,
        callback_enabled: Optional[bool] = None,
        updated_by: Optional[str] = None,
    ) -> PromotionSyncSetting:
        """Update runtime promotion sync flags atomically."""
        row = await self.get_or_create_settings(db)
        if auto_sync_enabled is not None:
            row.auto_sync_enabled = bool(auto_sync_enabled)
        if grab_enabled is not None:
            row.grab_enabled = bool(grab_enabled)
        if shopeemart_enabled is not None:
            row.shopeemart_enabled = bool(shopeemart_enabled)
        if shopee_mall_enabled is not None:
            row.shopee_mall_enabled = bool(shopee_mall_enabled)
        if callback_enabled is not None:
            row.callback_enabled = bool(callback_enabled)
        if updated_by:
            row.updated_by = str(updated_by)[:100]
        await db.commit()
        await db.refresh(row)
        return row

    def _upsert_promotion_fields(
        self,
        target: PoppiesPromotion,
        raw: Dict[str, Any],
        now_utc: datetime,
    ) -> None:
        conditions = raw.get("conditions") if isinstance(raw.get("conditions"), dict) else {}
        rewards = raw.get("rewards") if isinstance(raw.get("rewards"), dict) else {}
        eligible, reason, resolved_items = evaluate_promotion_eligibility(raw, now_utc=now_utc)
        p_hash = compute_promotion_payload_hash(raw, resolved_items)

        target.poppies_promotion_id = str(raw.get("promotion_id") or raw.get("code") or target.promotion_code)
        target.name = str(raw.get("name") or target.promotion_code)[:500]
        target.description = raw.get("description")
        target.status = str(raw.get("status") or "active").strip().lower()
        target.promo_scope = raw.get("promo_scope")
        target.promo_mechanism = raw.get("promo_mechanism")
        target.discount_type = str(raw.get("discount_type") or "UNKNOWN").strip().upper()
        target.discount_value = float(raw["discount_value"]) if raw.get("discount_value") is not None else None
        target.discount_cap = float(raw["discount_cap"]) if raw.get("discount_cap") is not None else None
        target.min_basket_amount = float(raw["min_basket_amount"]) if raw.get("min_basket_amount") is not None else None
        target.quota_total = int(raw["quota_total"]) if raw.get("quota_total") is not None else None
        target.quota_per_user = int(raw["quota_per_user"]) if raw.get("quota_per_user") is not None else None
        target.is_consumer_promo = bool(raw.get("is_consumer_promo", True))
        target.channel_scope = str(raw.get("channel_scope") or "ALL").strip().upper()
        target.customer_scope = str(
            conditions.get("customer_scope") or raw.get("customer_scope") or "ALL"
        ).strip().upper()
        target.channel_codes = list(raw.get("channel_codes") or [])
        target.branch_codes = list(raw.get("branch_codes") or [])
        target.start_at = ensure_utc_datetime(raw.get("start_at"))
        target.end_at = ensure_utc_datetime(raw.get("end_at"))
        target.working_hours = raw.get("working_hours") if isinstance(raw.get("working_hours"), dict) else None
        target.price_unit_basis = str(raw.get("price_unit_basis") or "ERP_BASE_UNIT")
        target.items_json = list(raw.get("items") or [])
        target.conditions_json = conditions
        target.rewards_json = rewards
        target.poppies_updated_at = ensure_utc_datetime(raw.get("updated_at"))
        target.payload_hash = p_hash
        target.is_eligible = eligible
        target.ineligible_reason = reason
        target.last_pulled_at = now_utc

    def _promo_to_eval_dict(self, promo: PoppiesPromotion) -> Dict[str, Any]:
        return {
            "promotion_id": promo.poppies_promotion_id or promo.promotion_code,
            "code": promo.promotion_code,
            "name": promo.name,
            "description": promo.description,
            "status": promo.status,
            "promo_scope": promo.promo_scope,
            "promo_mechanism": promo.promo_mechanism,
            "discount_type": promo.discount_type,
            "discount_value": promo.discount_value,
            "discount_cap": promo.discount_cap,
            "min_basket_amount": promo.min_basket_amount,
            "quota_total": promo.quota_total,
            "quota_per_user": promo.quota_per_user,
            "is_consumer_promo": promo.is_consumer_promo,
            "channel_scope": promo.channel_scope,
            "customer_scope": promo.customer_scope,
            "channel_codes": promo.channel_codes or [],
            "branch_codes": promo.branch_codes or [],
            "start_at": promo.start_at.isoformat() if promo.start_at else None,
            "end_at": promo.end_at.isoformat() if promo.end_at else None,
            "working_hours": promo.working_hours,
            "price_unit_basis": promo.price_unit_basis,
            "items": promo.items_json or [],
            "conditions": promo.conditions_json or {},
            "rewards": promo.rewards_json or {},
        }

    async def pull_promotions_from_poppies(
        self,
        db: AsyncSession,
        *,
        channel_code: Optional[str] = None,
        status: str = "active",
        updated_since: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Pull and deduplicate Poppies promotions into PostgreSQL and re-evaluate eligibility."""
        now_utc = datetime.now(timezone.utc)
        deduped_by_code: Dict[str, Dict[str, Any]] = {}
        raw_total = 0
        offset = 0
        limit = 100
        watermark: Optional[str] = None

        for _ in range(200):
            resp = await poppies_client.get_promotions(
                channel_code=channel_code,
                status=status,
                updated_since=updated_since,
                limit=limit,
                offset=offset,
            )
            batch = resp.get("promotions") or resp.get("items") or []
            if not isinstance(batch, list):
                batch = []
            watermark = resp.get("watermark") or resp.get("server_time") or watermark
            total = int(resp.get("total") or 0)
            raw_total += len(batch)
            for row in batch:
                if not isinstance(row, dict):
                    continue
                code = str(row.get("code") or row.get("promotion_code") or "").strip()
                if code:
                    deduped_by_code[code] = row
            offset += limit
            if total > 0:
                if offset >= total:
                    break
            elif not batch or len(batch) < limit:
                break

        existing_rows = (
            await db.execute(select(PoppiesPromotion))
        ).scalars().all()
        existing_by_code = {p.promotion_code: p for p in existing_rows}

        created_count = 0
        updated_count = 0
        eligible_count = 0

        for code, raw in deduped_by_code.items():
            promo = existing_by_code.get(code)
            if promo is None:
                promo = PoppiesPromotion(
                    promotion_code=code,
                    name=str(raw.get("name") or code)[:500],
                    status=str(raw.get("status") or "active").lower(),
                    discount_type=str(raw.get("discount_type") or "UNKNOWN").upper(),
                )
                self._upsert_promotion_fields(promo, raw, now_utc)
                try:
                    async with db.begin_nested():
                        db.add(promo)
                        await db.flush()
                    existing_by_code[code] = promo
                    created_count += 1
                except IntegrityError:
                    existing = (
                        await db.execute(
                            select(PoppiesPromotion).where(PoppiesPromotion.promotion_code == code)
                        )
                    ).scalar_one()
                    self._upsert_promotion_fields(existing, raw, now_utc)
                    promo = existing
                    existing_by_code[code] = promo
                    updated_count += 1
            else:
                self._upsert_promotion_fields(promo, raw, now_utc)
                updated_count += 1
            if promo.is_eligible:
                eligible_count += 1

        # Reconcile previously-active local promotions absent from full `status="active"` snapshot.
        vanished_deactivated: List[str] = []
        if status == "active" and not updated_since and not channel_code:
            for code, promo in existing_by_code.items():
                if code in deduped_by_code:
                    continue
                if promo.status not in ("active", "pending_execution"):
                    continue
                try:
                    detail_resp = await poppies_client.get_promotion_detail(code)
                    detail_obj = (
                        detail_resp.get("promotion")
                        if isinstance(detail_resp, dict) and isinstance(detail_resp.get("promotion"), dict)
                        else detail_resp
                    )
                    if isinstance(detail_obj, dict) and detail_obj.get("status"):
                        self._upsert_promotion_fields(promo, detail_obj, now_utc)
                    else:
                        promo.status = "ended"
                        promo.is_eligible = False
                        promo.ineligible_reason = "CTKM không còn hiệu lực trên Poppies ERP"
                except Exception as ex:
                    logger.warning(f"Could not inspect vanished promo {code}: {ex}")
                    continue
                if promo.status not in ("active",):
                    vanished_deactivated.append(code)

        settings_row = await self.get_or_create_settings(db)
        if watermark:
            settings_row.last_pull_watermark = str(watermark)[:64]
        settings_row.last_pull_at = now_utc
        await db.commit()

        return {
            "success": True,
            "fetched_raw": raw_total,
            "unique_count": len(deduped_by_code),
            "duplicates_removed": max(0, raw_total - len(deduped_by_code)),
            "created_count": created_count,
            "updated_count": updated_count,
            "eligible_count": eligible_count,
            "vanished_deactivated": vanished_deactivated,
            "watermark": settings_row.last_pull_watermark,
        }

    async def _load_store_targets(
        self,
        db: AsyncSession,
        *,
        channel_code: str,
        branch_codes: List[str],
        store_filter: Optional[List[str]],
    ) -> List[Tuple[str, str]]:
        """Return ordered `[(store_code, partner_store_id)]` matching active store mappings."""
        stmt = (
            select(Store.code, StoreChannelMapping.partner_store_id)
            .join(Store, Store.id == StoreChannelMapping.store_id)
            .join(Channel, Channel.id == StoreChannelMapping.channel_id)
            .where(
                Channel.code == channel_code,
                Store.is_active == True,
                StoreChannelMapping.is_active == True,
            )
            .order_by(Store.code)
        )
        rows = (await db.execute(stmt)).all()
        allowed_branches = {str(b).strip() for b in branch_codes if str(b).strip()}
        requested_stores = {str(s).strip() for s in store_filter if str(s).strip()} if store_filter else None

        targets: List[Tuple[str, str]] = []
        for scode, pid in rows:
            s_code = str(scode or "").strip()
            p_id = str(pid or "").strip()
            if not s_code or not p_id:
                continue
            if allowed_branches and "ALL" not in allowed_branches and s_code not in allowed_branches:
                continue
            if requested_stores is not None and s_code not in requested_stores:
                continue
            targets.append((s_code, p_id))
        return targets

    async def _get_grab_live_campaigns(
        self,
        merchant_id: str,
        live_cache: Dict[Tuple[str, str], Any],
    ) -> List[Dict[str, Any]]:
        key = ("GRAB", merchant_id)
        if key not in live_cache:
            resp = await grabmart_client.list_campaigns(merchant_id)
            combined: List[Dict[str, Any]] = []
            for bucket in ("ongoing", "upcoming"):
                entries = resp.get(bucket) or []
                if isinstance(entries, list):
                    for item in entries:
                        if isinstance(item, dict):
                            combined.append(item)
            live_cache[key] = combined
        return live_cache[key]

    async def _get_shopee_live_discounts(
        self,
        shop_id: str,
        live_cache: Dict[Tuple[str, str], Any],
    ) -> List[Dict[str, Any]]:
        key = ("SHOPEEMART", shop_id)
        if key in live_cache:
            return live_cache[key]

        discount_summaries: List[Dict[str, Any]] = []
        page_no = 1
        while page_no <= 20:
            res = await shopeemart_client.get_discount_list(
                shop_id=shop_id, discount_status="all", page_no=page_no, page_size=100
            )
            body = res.get("response") if isinstance(res.get("response"), dict) else {}
            dlist = body.get("discount_list") or []
            for d in dlist:
                if not isinstance(d, dict):
                    continue
                d_status = str(d.get("status") or "").strip().lower()
                if d_status in ("ongoing", "upcoming"):
                    discount_summaries.append(d)
            if not body.get("more") or not dlist:
                break
            page_no += 1

        detailed: List[Dict[str, Any]] = []
        for summary in discount_summaries:
            did = summary.get("discount_id")
            if not did:
                continue
            item_ids: Set[int] = set()
            d_page = 1
            while d_page <= 20:
                det = await shopeemart_client.get_discount(
                    shop_id=shop_id, discount_id=int(did), page_no=d_page, page_size=100
                )
                d_body = det.get("response") if isinstance(det.get("response"), dict) else {}
                for it in d_body.get("item_list") or []:
                    if isinstance(it, dict) and it.get("item_id"):
                        item_ids.add(int(it["item_id"]))
                if not d_body.get("more"):
                    break
                d_page += 1
            detailed.append(
                {
                    "discount_id": int(did),
                    "discount_name": str(summary.get("discount_name") or ""),
                    "start_time": int(summary.get("start_time") or 0),
                    "end_time": int(summary.get("end_time") or 0),
                    "status": str(summary.get("status") or ""),
                    "item_ids": item_ids,
                }
            )

        live_cache[key] = detailed
        return detailed

    @staticmethod
    def _detect_grab_conflicts(
        live_campaigns: List[Dict[str, Any]],
        *,
        target_skus: List[str],
        eff_start: datetime,
        eff_end: datetime,
        own_campaign_id: Optional[str],
    ) -> Tuple[Set[str], List[Dict[str, Any]]]:
        """Detect overlapping non-UMP GrabMart campaigns (createdBy Grab or Merchant) per SKU."""
        target_set = set(target_skus)
        conflicted_skus: Set[str] = set()
        conflicts: List[Dict[str, Any]] = []
        own_id = str(own_campaign_id or "").strip()

        for camp in live_campaigns:
            cid = str(camp.get("id") or "").strip()
            if own_id and cid == own_id:
                continue
            conds = camp.get("conditions") if isinstance(camp.get("conditions"), dict) else {}
            c_start = ensure_utc_datetime(conds.get("startTime"))
            c_end = ensure_utc_datetime(conds.get("endTime"))
            if c_start and c_end and not (c_start < eff_end and c_end > eff_start):
                continue

            disc = camp.get("discount") if isinstance(camp.get("discount"), dict) else {}
            scope = disc.get("scope") if isinstance(disc.get("scope"), dict) else {}
            if str(scope.get("type") or "").lower() != "items":
                continue
            oids = {str(x).strip() for x in (scope.get("objectIDs") or []) if str(x).strip()}
            matched = sorted(target_set & oids)
            if not matched:
                continue
            conflicted_skus.update(matched)
            conflicts.append(
                {
                    "skus": matched,
                    "existing_campaign_id": cid,
                    "existing_campaign_name": str(camp.get("name") or ""),
                    "created_by": str(camp.get("createdBy") or "Grab/Merchant"),
                    "start_time": conds.get("startTime"),
                    "end_time": conds.get("endTime"),
                }
            )
        return conflicted_skus, conflicts

    @staticmethod
    def _detect_shopee_conflicts(
        live_discounts: List[Dict[str, Any]],
        *,
        target_item_ids: Dict[int, str],
        eff_start_ts: int,
        eff_end_ts: int,
        own_discount_id: Optional[str],
    ) -> Tuple[Set[int], List[Dict[str, Any]]]:
        """Detect overlapping non-UMP Shopee discounts per outlet `item_id`."""
        target_id_set = set(target_item_ids.keys())
        conflicted_ids: Set[int] = set()
        conflicts: List[Dict[str, Any]] = []
        own_id = str(own_discount_id or "").strip()

        for disc in live_discounts:
            did = str(disc.get("discount_id") or "").strip()
            if own_id and did == own_id:
                continue
            d_start = int(disc.get("start_time") or 0)
            d_end = int(disc.get("end_time") or 0)
            if d_start and d_end and not (d_start < eff_end_ts and d_end > eff_start_ts):
                continue
            matched_ids = sorted(target_id_set & set(disc.get("item_ids") or set()))
            if not matched_ids:
                continue
            conflicted_ids.update(matched_ids)
            conflicts.append(
                {
                    "skus": [target_item_ids[iid] for iid in matched_ids],
                    "item_ids": matched_ids,
                    "existing_discount_id": did,
                    "existing_discount_name": disc.get("discount_name") or "",
                    "status": disc.get("status") or "",
                    "start_time": d_start,
                    "end_time": d_end,
                }
            )
        return conflicted_ids, conflicts

    @staticmethod
    def _needs_rollover(
        mapping: Optional[ChannelPromotionMapping],
        promo: PoppiesPromotion,
        now_utc: datetime,
        threshold_hours: int,
    ) -> bool:
        if mapping is None or not mapping.external_campaign_id:
            return False
        eff_end = ensure_utc_datetime(mapping.effective_end_at)
        full_end = ensure_utc_datetime(promo.end_at)
        if eff_end is None or full_end is None:
            return False
        if full_end <= eff_end + timedelta(hours=2):
            return False
        return (eff_end - now_utc).total_seconds() <= max(1, int(threshold_hours)) * 3600

    async def _send_poppies_callback(
        self,
        *,
        settings_row: PromotionSyncSetting,
        mapping: ChannelPromotionMapping,
        promo_code: str,
        error_message: Optional[str] = None,
    ) -> None:
        if not settings_row.callback_enabled:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        cb_status = _poppies_callback_status(mapping.sync_status)
        cb_res = await poppies_client.report_promotion_sync_status(
            promo_code,
            channel_code=mapping.channel_code,
            branch_code=mapping.store_code,
            sync_status=cb_status,
            channel_campaign_id=mapping.external_campaign_id,
            error_message=error_message,
            synced_at=now_iso,
        )
        mapping.callback_status = cb_status if cb_res.get("success") else "CALLBACK_ERROR"
        mapping.callback_sent_at = datetime.now(timezone.utc)

    async def _upsert_channel_mapping(
        self,
        db: AsyncSession,
        *,
        promo: PoppiesPromotion,
        channel_code: str,
        store_code: str,
        partner_store_id: str,
    ) -> ChannelPromotionMapping:
        stmt = select(ChannelPromotionMapping).where(
            ChannelPromotionMapping.promotion_id == promo.id,
            ChannelPromotionMapping.channel_code == channel_code,
            ChannelPromotionMapping.store_code == store_code,
        )
        mapping = (await db.execute(stmt)).scalar_one_or_none()
        if mapping is None:
            new_mapping = ChannelPromotionMapping(
                promotion_id=promo.id,
                promotion_code=promo.promotion_code,
                channel_code=channel_code,
                store_code=store_code,
                partner_store_id=partner_store_id,
                sync_status="PENDING",
            )
            try:
                async with db.begin_nested():
                    db.add(new_mapping)
                    await db.flush()
                return new_mapping
            except IntegrityError:
                mapping = (await db.execute(stmt)).scalar_one()
                mapping.partner_store_id = partner_store_id
                return mapping
        mapping.partner_store_id = partner_store_id
        return mapping

    async def _sync_grab_store(
        self,
        db: AsyncSession,
        *,
        promo: PoppiesPromotion,
        settings_row: PromotionSyncSetting,
        resolved_items: List[Dict[str, Any]],
        store_code: str,
        merchant_id: str,
        dry_run: bool,
        force: bool,
        rollover_only: bool,
        now_utc: datetime,
        live_cache: Dict[Tuple[str, str], Any],
        prod_by_sku: Optional[Dict[str, Product]] = None,
        is_ch_active: Optional[bool] = None,
        map_by_pid: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cfg = get_settings()
        mapping = await self._upsert_channel_mapping(
            db,
            promo=promo,
            channel_code="GRAB",
            store_code=store_code,
            partner_store_id=merchant_id,
        )

        # Rollover-only mode skips mappings that don't need window extension yet.
        rollover_due = self._needs_rollover(
            mapping, promo, now_utc, int(getattr(cfg, "PROMOTION_ROLLOVER_THRESHOLD_HOURS", 72))
        )
        if rollover_only and not rollover_due:
            return {"channel": "GRAB", "store": store_code, "status": mapping.sync_status, "skipped": True}

        # Filter SKUs that exist & are enabled on GRAB in UMP DB without scanning 170k+ rows when unmapped.
        if prod_by_sku is None:
            skus_wanted = [item["sku"] for item in resolved_items]
            prod_rows = (
                (await db.execute(select(Product).where(Product.sku.in_(skus_wanted)))).scalars().all()
                if skus_wanted
                else []
            )
            prod_by_sku = {str(p.sku): p for p in prod_rows}
        if is_ch_active is None or map_by_pid is None:
            prod_ids = [str(p.id) for p in prod_by_sku.values()]
            if prod_ids:
                is_ch_active, _, map_by_pid = await load_channel_governance_for_products(
                    db=db, raw_channel_code="GRAB", product_ids=prod_ids
                )
            else:
                is_ch_active, map_by_pid = False, {}

        enabled_items: List[Dict[str, Any]] = []
        skipped_unmapped: List[str] = []
        for item in resolved_items:
            prod = prod_by_sku.get(item["sku"])
            if prod is None or not prod.is_active:
                skipped_unmapped.append(item["sku"])
                continue
            ch_map = map_by_pid.get(str(prod.id))
            is_disabled = (not is_ch_active) or (ch_map is not None and not ch_map.is_enabled)
            if is_disabled:
                skipped_unmapped.append(item["sku"])
                continue
            enabled_items.append(item)

        if not enabled_items:
            mapping.sync_status = "SKIPPED_UNMAPPED"
            mapping.is_dry_run = dry_run
            mapping.applied_skus_json = []
            mapping.conflict_details_json = []
            mapping.last_error = f"Không có SKU nào đang bật bán trên GrabMart ({', '.join(skipped_unmapped)})"
            mapping.last_synced_at = now_utc
            if not dry_run and promo.channel_scope == "CUSTOM":
                await self._send_poppies_callback(
                    settings_row=settings_row,
                    mapping=mapping,
                    promo_code=promo.promotion_code,
                    error_message=mapping.last_error,
                )
            return {"channel": "GRAB", "store": store_code, "status": mapping.sync_status}

        eff_start, eff_end, win_err = clamp_grab_window(
            promo.start_at,
            promo.end_at,
            now_utc=now_utc,
            buffer_minutes=int(getattr(cfg, "PROMOTION_GRAB_START_BUFFER_MINUTES", 10)),
            max_days=int(getattr(cfg, "PROMOTION_GRAB_MAX_DAYS", 59)),
        )
        if win_err or eff_start is None or eff_end is None:
            mapping.sync_status = "FAILED"
            mapping.is_dry_run = dry_run
            mapping.last_error = win_err or "Thời gian áp dụng không hợp lệ"
            mapping.last_synced_at = now_utc
            return {"channel": "GRAB", "store": store_code, "status": "FAILED", "error": mapping.last_error}

        live_campaigns = await self._get_grab_live_campaigns(merchant_id, live_cache)
        conflicted_skus, conflict_details = self._detect_grab_conflicts(
            live_campaigns,
            target_skus=[item["sku"] for item in enabled_items],
            eff_start=eff_start,
            eff_end=eff_end,
            own_campaign_id=mapping.external_campaign_id,
        )
        clean_items = [item for item in enabled_items if item["sku"] not in conflicted_skus]
        mapping.conflict_details_json = conflict_details

        if not clean_items:
            conflict_summary = "; ".join(
                f"{c.get('created_by')}: {c.get('existing_campaign_name')} ({c.get('existing_campaign_id')})"
                for c in conflict_details[:3]
            )
            mapping.sync_status = "SKIPPED_CONFLICT"
            mapping.is_dry_run = dry_run
            mapping.applied_skus_json = []
            mapping.dry_run_payload_json = None
            mapping.last_error = f"SKIPPED_CONFLICT: Trùng CTKM đang chạy trên GrabMart ({conflict_summary})"
            mapping.last_synced_at = now_utc
            if not dry_run:
                await self._send_poppies_callback(
                    settings_row=settings_row,
                    mapping=mapping,
                    promo_code=promo.promotion_code,
                    error_message=mapping.last_error,
                )
            return {
                "channel": "GRAB",
                "store": store_code,
                "status": "SKIPPED_CONFLICT",
                "conflicts": conflict_details,
            }

        # Build GrabMart campaign payload: prefer net VND discount (exact rounded VND, matches live campaigns).
        net_amounts = {item["discount_amount_vnd"] for item in clean_items}
        if len(net_amounts) == 1:
            disc_block: Dict[str, Any] = {
                "type": "net",
                "value": next(iter(net_amounts)),
                "cap": 0,
                "scope": {"type": "items", "objectIDs": [item["sku"] for item in clean_items]},
            }
        elif promo.discount_type == "DISCOUNT_PERCENT" and promo.discount_value is not None:
            disc_block = {
                "type": "percentage",
                "value": round(float(promo.discount_value), 2),
                "cap": int(round(promo.discount_cap or 0)),
                "scope": {"type": "items", "objectIDs": [item["sku"] for item in clean_items]},
            }
        else:
            # Split cleanly is future enhancement; use first SKU's net discount if single or fallback percentage.
            disc_block = {
                "type": "net",
                "value": clean_items[0]["discount_amount_vnd"],
                "cap": 0,
                "scope": {"type": "items", "objectIDs": [clean_items[0]["sku"]]},
            }

        camp_name = f"[UMP:{promo.promotion_code}] {promo.name}"[:256]
        conditions_block: Dict[str, Any] = {
            "startTime": _format_grab_iso(eff_start),
            "endTime": _format_grab_iso(eff_end),
            "eaterType": "all",
            "minBasketAmount": int(round(promo.min_basket_amount or 0)),
            "bundleQuantity": 0,
        }
        working_hour = _build_grab_working_hour(promo.working_hours)
        if working_hour:
            conditions_block["workingHour"] = working_hour

        grab_payload: Dict[str, Any] = {
            "merchantID": merchant_id,
            "name": camp_name,
            "quotas": {
                "totalCount": int(promo.quota_total or 0),
                "totalCountPerUser": int(promo.quota_per_user or 0),
            },
            "conditions": conditions_block,
            "discount": disc_block,
        }

        mapping.dry_run_payload_json = grab_payload
        if dry_run:
            if not mapping.external_campaign_id:
                mapping.applied_skus_json = [item["sku"] for item in clean_items]
                mapping.external_campaign_name = camp_name
                mapping.effective_start_at = eff_start
                mapping.effective_end_at = eff_end
                mapping.sync_status = "DRY_RUN"
                mapping.is_dry_run = True
                mapping.last_error = (
                    f"Dry-run OK ({len(clean_items)} SKU; {len(conflicted_skus)} SKU bỏ qua do trùng)"
                    if conflicted_skus
                    else None
                )
                mapping.last_synced_at = now_utc
            return {
                "channel": "GRAB",
                "store": store_code,
                "status": "DRY_RUN",
                "applied_skus": [item["sku"] for item in clean_items],
                "conflicts": conflict_details,
            }

        mapping.applied_skus_json = [item["sku"] for item in clean_items]
        mapping.external_campaign_name = camp_name
        # Live execution: short-circuit unchanged active UMP-owned campaign unless forced or rollover due.
        already_live = (
            not force
            and not rollover_due
            and mapping.external_campaign_id
            and mapping.sync_status in ("SYNCED", "PARTIAL")
            and mapping.payload_hash == promo.payload_hash
        )
        if already_live:
            return {
                "channel": "GRAB",
                "store": store_code,
                "status": mapping.sync_status,
                "unchanged": True,
                "campaign_id": mapping.external_campaign_id,
            }

        try:
            new_camp_id: Optional[str] = None
            if mapping.external_campaign_id:
                existing_eff_start = ensure_utc_datetime(mapping.effective_start_at)
                # Grab allows PUT update ONLY for upcoming campaigns with startTime > now + 1 hour.
                can_put_update = bool(
                    existing_eff_start
                    and existing_eff_start > now_utc + timedelta(hours=1)
                    and not rollover_due
                )
                updated_in_place = False
                if can_put_update:
                    try:
                        await grabmart_client.update_campaign(mapping.external_campaign_id, grab_payload)
                        new_camp_id = mapping.external_campaign_id
                        updated_in_place = True
                    except Exception as upd_ex:
                        logger.info(
                            f"GrabMart update_campaign {mapping.external_campaign_id} fell back to recreate ({upd_ex})"
                        )
                if not updated_in_place:
                    try:
                        await grabmart_client.delete_campaign(
                            mapping.external_campaign_id, merchant_id=merchant_id
                        )
                    except Exception as del_ex:
                        if "404" not in str(del_ex):
                            logger.warning(
                                f"GrabMart delete old UMP campaign {mapping.external_campaign_id} warning: {del_ex}"
                            )
                    mapping.external_campaign_id = None
                    created = await grabmart_client.create_campaign(grab_payload)
                    new_camp_id = str(created.get("id") or "")
            else:
                created = await grabmart_client.create_campaign(grab_payload)
                new_camp_id = str(created.get("id") or "")

            mapping.effective_start_at = eff_start
            mapping.effective_end_at = eff_end
            mapping.external_campaign_id = new_camp_id or None
            mapping.payload_hash = promo.payload_hash
            mapping.is_dry_run = False
            mapping.sync_status = "PARTIAL" if (conflicted_skus or skipped_unmapped) else "SYNCED"
            mapping.last_error = (
                f"Đã bỏ qua {len(conflicted_skus)} SKU trùng và {len(skipped_unmapped)} SKU chưa bật trên Grab"
                if (conflicted_skus or skipped_unmapped)
                else None
            )
            mapping.last_synced_at = now_utc
            live_cache.pop(("GRAB", merchant_id), None)
            await self._send_poppies_callback(
                settings_row=settings_row,
                mapping=mapping,
                promo_code=promo.promotion_code,
                error_message=mapping.last_error,
            )
            return {
                "channel": "GRAB",
                "store": store_code,
                "status": mapping.sync_status,
                "campaign_id": mapping.external_campaign_id,
                "applied_skus": mapping.applied_skus_json,
            }
        except Exception as ex:
            mapping.sync_status = "FAILED"
            mapping.is_dry_run = False
            mapping.last_error = str(ex)[:1000]
            mapping.last_synced_at = now_utc
            await self._send_poppies_callback(
                settings_row=settings_row,
                mapping=mapping,
                promo_code=promo.promotion_code,
                error_message=mapping.last_error,
            )
            return {"channel": "GRAB", "store": store_code, "status": "FAILED", "error": mapping.last_error}

    async def _sync_shopeemart_store(
        self,
        db: AsyncSession,
        *,
        promo: PoppiesPromotion,
        settings_row: PromotionSyncSetting,
        resolved_items: List[Dict[str, Any]],
        store_code: str,
        shop_id: str,
        dry_run: bool,
        force: bool,
        rollover_only: bool,
        now_utc: datetime,
        live_cache: Dict[Tuple[str, str], Any],
        prod_by_sku: Optional[Dict[str, Product]] = None,
        is_ch_active: Optional[bool] = None,
        map_by_pid: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cfg = get_settings()
        mapping = await self._upsert_channel_mapping(
            db,
            promo=promo,
            channel_code="SHOPEEMART",
            store_code=store_code,
            partner_store_id=shop_id,
        )

        rollover_due = self._needs_rollover(
            mapping, promo, now_utc, int(getattr(cfg, "PROMOTION_ROLLOVER_THRESHOLD_HOURS", 72))
        )
        if rollover_only and not rollover_due:
            return {"channel": "SHOPEEMART", "store": store_code, "status": mapping.sync_status, "skipped": True}

        if prod_by_sku is None:
            skus_wanted = [item["sku"] for item in resolved_items]
            prod_rows = (
                (await db.execute(select(Product).where(Product.sku.in_(skus_wanted)))).scalars().all()
                if skus_wanted
                else []
            )
            prod_by_sku = {str(p.sku): p for p in prod_rows}
        if is_ch_active is None or map_by_pid is None:
            prod_ids = [str(p.id) for p in prod_by_sku.values()]
            if prod_ids:
                is_ch_active, _, map_by_pid = await load_channel_governance_for_products(
                    db=db, raw_channel_code="SHOPEEMART", product_ids=prod_ids
                )
            else:
                is_ch_active, map_by_pid = False, {}

        mapped_candidates: List[Dict[str, Any]] = []
        skipped_unmapped: List[str] = []
        for item in resolved_items:
            prod = prod_by_sku.get(item["sku"])
            if prod is None or not prod.is_active:
                skipped_unmapped.append(item["sku"])
                continue
            ch_map = map_by_pid.get(str(prod.id))
            if (not is_ch_active) or (ch_map is not None and not ch_map.is_enabled):
                skipped_unmapped.append(item["sku"])
                continue
            item_id = ShopeeMartChannelAdapter._resolve_shop_item_id(prod.metadata_json, shop_id)
            if not item_id:
                skipped_unmapped.append(item["sku"])
                continue
            model_ids = ShopeeMartChannelAdapter._resolve_shop_model_ids(
                prod.metadata_json, shop_id, sku=item["sku"]
            )
            mapped_candidates.append(
                {
                    **item,
                    "item_id": int(item_id),
                    "model_ids": model_ids,
                }
            )

        if not mapped_candidates:
            mapping.sync_status = "SKIPPED_UNMAPPED"
            mapping.is_dry_run = dry_run
            mapping.applied_skus_json = []
            mapping.conflict_details_json = []
            mapping.last_error = f"SKU chưa liên kết ShopeeMart outlet {shop_id} ({', '.join(skipped_unmapped)})"
            mapping.last_synced_at = now_utc
            if not dry_run and promo.channel_scope == "CUSTOM":
                await self._send_poppies_callback(
                    settings_row=settings_row,
                    mapping=mapping,
                    promo_code=promo.promotion_code,
                    error_message=mapping.last_error,
                )
            return {"channel": "SHOPEEMART", "store": store_code, "status": "SKIPPED_UNMAPPED"}

        eff_start_ts, eff_end_ts, win_err = clamp_shopee_window(
            promo.start_at,
            promo.end_at,
            now_utc=now_utc,
            buffer_minutes=int(getattr(cfg, "PROMOTION_SHOPEE_START_BUFFER_MINUTES", 65)),
            max_days=int(getattr(cfg, "PROMOTION_SHOPEE_MAX_DAYS", 179)),
        )
        if win_err or eff_start_ts is None or eff_end_ts is None:
            mapping.sync_status = "FAILED"
            mapping.is_dry_run = dry_run
            mapping.last_error = win_err or "Thời gian áp dụng không hợp lệ"
            mapping.last_synced_at = now_utc
            return {"channel": "SHOPEEMART", "store": store_code, "status": "FAILED", "error": mapping.last_error}

        await shopeemart_client.hydrate_from_db(db)
        live_discounts = await self._get_shopee_live_discounts(shop_id, live_cache)
        target_id_to_sku = {int(c["item_id"]): c["sku"] for c in mapped_candidates}
        conflicted_item_ids, conflict_details = self._detect_shopee_conflicts(
            live_discounts,
            target_item_ids=target_id_to_sku,
            eff_start_ts=eff_start_ts,
            eff_end_ts=eff_end_ts,
            own_discount_id=mapping.external_campaign_id,
        )
        clean_candidates = [c for c in mapped_candidates if int(c["item_id"]) not in conflicted_item_ids]
        mapping.conflict_details_json = conflict_details

        if not clean_candidates:
            conflict_summary = "; ".join(
                f"{c.get('existing_discount_name')} (#{c.get('existing_discount_id')})"
                for c in conflict_details[:3]
            )
            mapping.sync_status = "SKIPPED_CONFLICT"
            mapping.is_dry_run = dry_run
            mapping.applied_skus_json = []
            mapping.dry_run_payload_json = None
            mapping.last_error = f"SKIPPED_CONFLICT: Trùng CTKM đang chạy trên ShopeeMart ({conflict_summary})"
            mapping.last_synced_at = now_utc
            if not dry_run:
                await self._send_poppies_callback(
                    settings_row=settings_row,
                    mapping=mapping,
                    promo_code=promo.promotion_code,
                    error_message=mapping.last_error,
                )
            return {
                "channel": "SHOPEEMART",
                "store": store_code,
                "status": "SKIPPED_CONFLICT",
                "conflicts": conflict_details,
            }

        purchase_limit = int(promo.quota_per_user or 0)
        shopee_item_list: List[Dict[str, Any]] = []
        for c in clean_candidates:
            if c["model_ids"]:
                shopee_item_list.append(
                    {
                        "item_id": int(c["item_id"]),
                        "purchase_limit": purchase_limit,
                        "model_list": [
                            {
                                "model_id": int(mid),
                                "model_promotion_price": float(c["channel_promo_price_vnd"]),
                            }
                            for mid in c["model_ids"]
                        ],
                    }
                )
            else:
                shopee_item_list.append(
                    {
                        "item_id": int(c["item_id"]),
                        "purchase_limit": purchase_limit,
                        "item_promotion_price": float(c["channel_promo_price_vnd"]),
                    }
                )

        disc_name = f"[UMP:{promo.promotion_code}] {promo.name}"[:100]
        eff_start_dt = datetime.fromtimestamp(eff_start_ts, tz=timezone.utc)
        eff_end_dt = datetime.fromtimestamp(eff_end_ts, tz=timezone.utc)
        dry_payload = {
            "shop_id": shop_id,
            "add_discount": {
                "discount_name": disc_name,
                "start_time": eff_start_ts,
                "end_time": eff_end_ts,
            },
            "item_list": shopee_item_list,
        }

        mapping.dry_run_payload_json = dry_payload
        if dry_run:
            if not mapping.external_campaign_id:
                mapping.applied_skus_json = [c["sku"] for c in clean_candidates]
                mapping.external_campaign_name = disc_name
                mapping.effective_start_at = eff_start_dt
                mapping.effective_end_at = eff_end_dt
                mapping.sync_status = "DRY_RUN"
                mapping.is_dry_run = True
                mapping.last_error = (
                    f"Dry-run OK ({len(clean_candidates)} SKU; {len(conflicted_item_ids)} SKU bỏ qua do trùng)"
                    if conflicted_item_ids
                    else None
                )
                mapping.last_synced_at = now_utc
            return {
                "channel": "SHOPEEMART",
                "store": store_code,
                "status": "DRY_RUN",
                "applied_skus": [c["sku"] for c in clean_candidates],
                "conflicts": conflict_details,
            }

        mapping.applied_skus_json = [c["sku"] for c in clean_candidates]
        mapping.external_campaign_name = disc_name
        already_live = (
            not force
            and not rollover_due
            and mapping.external_campaign_id
            and mapping.sync_status in ("SYNCED", "PARTIAL")
            and mapping.payload_hash == promo.payload_hash
        )
        if already_live:
            return {
                "channel": "SHOPEEMART",
                "store": store_code,
                "status": mapping.sync_status,
                "unchanged": True,
                "discount_id": mapping.external_campaign_id,
            }

        try:
            # Reuse existing discount ID only if NOT rolling over; update items or recreate cleanly.
            discount_id: Optional[int] = None
            recreated_fresh = False
            if mapping.external_campaign_id and not rollover_due:
                existing_did = int(mapping.external_campaign_id)
                try:
                    upd_failures: List[Dict[str, Any]] = []
                    for idx in range(0, len(shopee_item_list), LIVE_SHOPEE_BATCH_LIMIT):
                        upd_res = await shopeemart_client.update_discount_item(
                            shop_id=shop_id,
                            discount_id=existing_did,
                            item_list=shopee_item_list[idx : idx + LIVE_SHOPEE_BATCH_LIMIT],
                        )
                        upd_failures.extend(_extract_shopee_failure_items(upd_res))
                    if upd_failures and len(upd_failures) >= len(shopee_item_list):
                        raise RuntimeError(
                            upd_failures[0].get("fail_message")
                            or upd_failures[0].get("fail_error")
                            or "update_discount_item thất bại"
                        )
                    discount_id = existing_did
                    mapping.last_error = (
                        f"Shopee từ chối {len(upd_failures)}/{len(shopee_item_list)} món: "
                        f"{upd_failures[0].get('fail_message') or upd_failures[0].get('fail_error')}"[:1000]
                        if upd_failures
                        else None
                    )
                except Exception as upd_ex:
                    logger.info(
                        f"Shopee update_discount_item #{existing_did} fell back to recreate ({upd_ex})"
                    )
                    await self._safe_stop_shopee_discount(shop_id, existing_did)
                    mapping.external_campaign_id = None

            if discount_id is None:
                if mapping.external_campaign_id and rollover_due:
                    await self._safe_stop_shopee_discount(shop_id, int(mapping.external_campaign_id))
                    mapping.external_campaign_id = None
                add_res = await shopeemart_client.add_discount(
                    shop_id=shop_id,
                    discount_name=disc_name,
                    start_time=eff_start_ts,
                    end_time=eff_end_ts,
                )
                did_raw = (add_res.get("response") or {}).get("discount_id")
                if not did_raw:
                    raise RuntimeError("Shopee add_discount không trả về discount_id")
                discount_id = int(did_raw)
                recreated_fresh = True
                mapping.effective_start_at = eff_start_dt
                mapping.effective_end_at = eff_end_dt

                failures: List[Dict[str, Any]] = []
                for idx in range(0, len(shopee_item_list), LIVE_SHOPEE_BATCH_LIMIT):
                    chunk = shopee_item_list[idx : idx + LIVE_SHOPEE_BATCH_LIMIT]
                    try:
                        item_res = await shopeemart_client.add_discount_item(
                            shop_id=shop_id,
                            discount_id=discount_id,
                            item_list=chunk,
                        )
                        failures.extend(_extract_shopee_failure_items(item_res))
                    except Exception as item_ex:
                        if recreated_fresh:
                            await self._safe_stop_shopee_discount(shop_id, discount_id)
                        raise item_ex

                if len(failures) >= len(shopee_item_list):
                    await self._safe_stop_shopee_discount(shop_id, discount_id)
                    first_err = failures[0].get("fail_message") or failures[0].get("fail_error") or "add_discount_item thất bại"
                    raise RuntimeError(f"Shopee từ chối tất cả món: {first_err}")
                if failures:
                    partial_err = f"Shopee từ chối {len(failures)}/{len(shopee_item_list)} món: {failures[0].get('fail_message') or failures[0].get('fail_error')}"
                    mapping.last_error = partial_err[:1000]
                else:
                    mapping.last_error = None

            mapping.external_campaign_id = str(discount_id)
            mapping.payload_hash = promo.payload_hash
            mapping.is_dry_run = False
            has_partial = bool(conflicted_item_ids or skipped_unmapped or mapping.last_error)
            mapping.sync_status = "PARTIAL" if has_partial else "SYNCED"
            if not mapping.last_error and (conflicted_item_ids or skipped_unmapped):
                mapping.last_error = (
                    f"Đã bỏ qua {len(conflicted_item_ids)} SKU trùng và {len(skipped_unmapped)} SKU chưa map outlet"
                )
            mapping.last_synced_at = now_utc
            live_cache.pop(("SHOPEEMART", shop_id), None)
            await self._send_poppies_callback(
                settings_row=settings_row,
                mapping=mapping,
                promo_code=promo.promotion_code,
                error_message=mapping.last_error,
            )
            return {
                "channel": "SHOPEEMART",
                "store": store_code,
                "status": mapping.sync_status,
                "discount_id": mapping.external_campaign_id,
                "applied_skus": mapping.applied_skus_json,
            }
        except Exception as ex:
            mapping.sync_status = "FAILED"
            mapping.is_dry_run = False
            mapping.last_error = str(ex)[:1000]
            mapping.last_synced_at = now_utc
            await self._send_poppies_callback(
                settings_row=settings_row,
                mapping=mapping,
                promo_code=promo.promotion_code,
                error_message=mapping.last_error,
            )
            return {"channel": "SHOPEEMART", "store": store_code, "status": "FAILED", "error": mapping.last_error}

    async def _sync_shopee_mall_shop(
        self,
        db: AsyncSession,
        *,
        promo: PoppiesPromotion,
        settings_row: PromotionSyncSetting,
        resolved_items: List[Dict[str, Any]],
        dry_run: bool,
        force: bool,
        now_utc: datetime,
    ) -> Dict[str, Any]:
        """Push a Poppies promotion to Shopee Mall (`SHOPEE`) using dedicated `shopee_mall_client` & `ShopeeItemMapping`."""
        from app.models.shopee_mapping import ShopeeItemMapping, ShopeeSyncSetting
        from app.modules.shopee.client import shopee_mall_client

        await shopee_mall_client.hydrate_from_db(db)
        s_cfg = (
            await db.execute(select(ShopeeSyncSetting).where(ShopeeSyncSetting.id == "default"))
        ).scalar_one_or_none()
        shop_id = shopee_mall_client.get_active_shop_id(s_cfg.shop_id if s_cfg else None)
        store_code = str((s_cfg.default_order_store_code if s_cfg else None) or "10008")
        if not shop_id:
            return {"channel": "SHOPEE", "store": store_code, "status": "SKIPPED_UNCONNECTED", "skipped": True}

        mapping = (
            await db.execute(
                select(ChannelPromotionMapping).where(
                    ChannelPromotionMapping.promotion_id == promo.id,
                    ChannelPromotionMapping.channel_code == "SHOPEE",
                    ChannelPromotionMapping.store_code == store_code,
                )
            )
        ).scalar_one_or_none()
        if mapping is None:
            mapping = ChannelPromotionMapping(
                promotion_id=promo.id,
                promotion_code=promo.promotion_code,
                channel_code="SHOPEE",
                store_code=store_code,
                partner_store_id=shop_id,
                sync_status="PENDING",
            )
            db.add(mapping)

        start_ts, end_ts, win_err = clamp_shopee_window(promo.start_at, promo.end_at, now_utc=now_utc)
        if win_err or start_ts is None or end_ts is None:
            mapping.sync_status = "SKIPPED_INVALID_WINDOW"
            mapping.last_error = win_err
            mapping.last_synced_at = now_utc
            return {"channel": "SHOPEE", "store": store_code, "status": mapping.sync_status, "error": win_err}

        skus = [str(it["sku"]).strip() for it in resolved_items if it.get("sku")]
        item_rows = (
            await db.execute(
                select(ShopeeItemMapping).where(
                    ShopeeItemMapping.shop_id == shop_id,
                    ShopeeItemMapping.matched_sku.in_(skus),
                    ShopeeItemMapping.item_status == "NORMAL",
                )
            )
        ).scalars().all()
        rows_by_sku: Dict[str, List[ShopeeItemMapping]] = {}
        for r in item_rows:
            if r.matched_sku:
                rows_by_sku.setdefault(str(r.matched_sku), []).append(r)

        # Detect live ongoing/upcoming discounts to avoid overlapping SKU conflicts
        conflict_items: Set[Tuple[int, int]] = set()
        if shopee_mall_client.has_valid_token(shop_id):
            for status_tag in ("ongoing", "upcoming"):
                try:
                    dlist_resp = await shopee_mall_client.get_discount_list(
                        discount_status=status_tag, page_no=1, page_size=50, shop_id=shop_id
                    )
                    for d in (dlist_resp.get("response") or {}).get("discount_list") or []:
                        did = d.get("discount_id")
                        if not did or str(did) == str(mapping.external_campaign_id or ""):
                            continue
                        det = await shopee_mall_client.get_discount(int(did), shop_id=shop_id)
                        for it in (det.get("response") or {}).get("item_list") or []:
                            iid = int(it.get("item_id") or 0)
                            mlist = it.get("model_list") or []
                            if mlist:
                                for mm in mlist:
                                    conflict_items.add((iid, int(mm.get("model_id") or 0)))
                            else:
                                conflict_items.add((iid, 0))
                except Exception as ex:
                    logger.debug("Shopee Mall conflict check skipped (%s): %s", status_tag, ex)

        item_payload_by_id: Dict[int, Dict[str, Any]] = {}
        applied_skus: List[str] = []
        conflicts: List[Dict[str, Any]] = []

        for item in resolved_items:
            sku = str(item["sku"]).strip()
            promo_price = int(item["channel_promo_price_vnd"])
            mapped_variants = rows_by_sku.get(sku) or []
            if not mapped_variants:
                continue
            for mv in mapped_variants:
                key = (int(mv.item_id), int(mv.model_id))
                if key in conflict_items or bool(mv.has_ongoing_promotion):
                    conflicts.append({"sku": sku, "item_id": key[0], "model_id": key[1], "reason": "ACTIVE_PROMO_CONFLICT"})
                    continue
                entry = item_payload_by_id.setdefault(int(mv.item_id), {"item_id": int(mv.item_id), "purchase_limit": 0})
                if int(mv.model_id) > 0:
                    entry.setdefault("model_list", []).append({
                        "model_id": int(mv.model_id),
                        "model_promotion_price": float(promo_price),
                    })
                else:
                    entry["item_promotion_price"] = float(promo_price)
                if sku not in applied_skus:
                    applied_skus.append(sku)

        item_list = list(item_payload_by_id.values())
        mapping.conflict_details_json = conflicts
        mapping.effective_start_at = datetime.fromtimestamp(start_ts, tz=timezone.utc)
        mapping.effective_end_at = datetime.fromtimestamp(end_ts, tz=timezone.utc)

        if not item_list:
            mapping.sync_status = "SKIPPED_CONFLICT" if conflicts else "SKIPPED_UNMAPPED"
            mapping.applied_skus_json = []
            mapping.last_synced_at = now_utc
            return {"channel": "SHOPEE", "store": store_code, "status": mapping.sync_status, "conflicts": len(conflicts)}

        campaign_name = f"UMP_{promo.promotion_code}_{promo.name}"[:100]
        if dry_run:
            mapping.sync_status = "DRY_RUN"
            mapping.is_dry_run = True
            mapping.external_campaign_name = campaign_name
            mapping.applied_skus_json = applied_skus
            mapping.dry_run_payload_json = {
                "shop_id": shop_id,
                "discount_name": campaign_name,
                "start_time": start_ts,
                "end_time": end_ts,
                "item_list": item_list,
            }
            mapping.last_error = None
            mapping.last_synced_at = now_utc
            return {"channel": "SHOPEE", "store": store_code, "status": "DRY_RUN", "applied_skus": applied_skus}

        try:
            add_resp = await shopee_mall_client.add_discount(
                discount_name=campaign_name,
                start_time=start_ts,
                end_time=end_ts,
                shop_id=shop_id,
            )
            discount_id = (add_resp.get("response") or {}).get("discount_id")
            if not discount_id:
                raise RuntimeError(f"Shopee Mall add_discount không trả về discount_id: {add_resp}")

            failed_items: List[Dict[str, Any]] = []
            for idx in range(0, len(item_list), LIVE_SHOPEE_BATCH_LIMIT):
                batch = item_list[idx : idx + LIVE_SHOPEE_BATCH_LIMIT]
                item_resp = await shopee_mall_client.add_discount_item(
                    discount_id=int(discount_id),
                    item_list=batch,
                    shop_id=shop_id,
                )
                failed_items.extend(_extract_shopee_failure_items(item_resp))

            mapping.external_campaign_id = str(discount_id)
            mapping.external_campaign_name = campaign_name
            mapping.is_dry_run = False
            mapping.applied_skus_json = applied_skus
            mapping.sync_status = "PARTIAL" if (failed_items or conflicts) else "SYNCED"
            mapping.last_error = str(failed_items[:5])[:500] if failed_items else None
            mapping.last_synced_at = now_utc
            return {
                "channel": "SHOPEE",
                "store": store_code,
                "status": mapping.sync_status,
                "discount_id": str(discount_id),
                "applied_skus": applied_skus,
            }
        except Exception as ex:
            mapping.sync_status = "FAILED"
            mapping.is_dry_run = False
            mapping.last_error = str(ex)[:1000]
            mapping.last_synced_at = now_utc
            return {"channel": "SHOPEE", "store": store_code, "status": "FAILED", "error": mapping.last_error}

    async def _safe_stop_shopee_discount(self, shop_id: str, discount_id: int) -> None:
        """Stop an ongoing Shopee discount via end_discount, falling back to delete_discount for upcoming."""
        try:
            await shopeemart_client.end_discount(shop_id=shop_id, discount_id=discount_id)
            return
        except Exception as end_ex:
            logger.info(f"Shopee end_discount #{discount_id} fell back to delete_discount ({end_ex})")
        try:
            await shopeemart_client.delete_discount(shop_id=shop_id, discount_id=discount_id)
        except Exception as del_ex:
            if "not found" not in str(del_ex).lower() and "not exist" not in str(del_ex).lower():
                logger.warning(f"Shopee delete_discount #{discount_id} warning: {del_ex}")

    async def sync_promotion(
        self,
        db: AsyncSession,
        promotion_code: str,
        *,
        dry_run: Optional[bool] = None,
        channel_codes: Optional[List[str]] = None,
        store_codes: Optional[List[str]] = None,
        force: bool = False,
        rollover_only: bool = False,
        _live_cache: Optional[Dict[Tuple[str, str], Any]] = None,
    ) -> Dict[str, Any]:
        """Synchronize 1 promotion (or generate Dry-Run preview) across GrabMart and ShopeeMart."""
        code = str(promotion_code or "").strip()
        await self._acquire_promo_xact_lock(db, code)
        promo = (
            await db.execute(
                select(PoppiesPromotion)
                .where(PoppiesPromotion.promotion_code == code)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if promo is None:
            return {"success": False, "promotion_code": code, "error": "Không tìm thấy CTKM trong hệ thống"}

        settings_row = await self.get_or_create_settings(db)
        effective_dry_run = (not settings_row.auto_sync_enabled) if dry_run is None else bool(dry_run)
        now_utc = datetime.now(timezone.utc)
        live_cache = _live_cache if _live_cache is not None else {}

        eval_dict = self._promo_to_eval_dict(promo)
        eligible, reason, resolved_items = evaluate_promotion_eligibility(eval_dict, now_utc=now_utc)
        promo.is_eligible = eligible
        promo.ineligible_reason = reason

        if not eligible:
            await db.commit()
            return {
                "success": True,
                "promotion_code": code,
                "eligible": False,
                "dry_run": effective_dry_run,
                "reason": reason,
                "results": [],
            }

        applicable_channels = resolve_applicable_target_channels(promo.channel_codes or [])
        if channel_codes:
            req_channels = {str(c).strip().upper() for c in channel_codes if str(c).strip()}
            applicable_channels &= req_channels

        skus_wanted = [item["sku"] for item in resolved_items]
        prod_rows = (
            (await db.execute(select(Product).where(Product.sku.in_(skus_wanted)))).scalars().all()
            if skus_wanted
            else []
        )
        prod_by_sku: Dict[str, Product] = {str(p.sku): p for p in prod_rows}
        prod_ids = [str(p.id) for p in prod_rows]

        results: List[Dict[str, Any]] = []
        if "GRAB" in applicable_channels and settings_row.grab_enabled:
            grab_targets = await self._load_store_targets(
                db,
                channel_code="GRAB",
                branch_codes=list(promo.branch_codes or []),
                store_filter=store_codes,
            )
            if grab_targets:
                if prod_ids:
                    grab_ch_active, _, grab_map_by_pid = await load_channel_governance_for_products(
                        db=db, raw_channel_code="GRAB", product_ids=prod_ids
                    )
                else:
                    grab_ch_active, grab_map_by_pid = False, {}
                for scode, merchant_id in grab_targets:
                    res = await self._sync_grab_store(
                        db,
                        promo=promo,
                        settings_row=settings_row,
                        resolved_items=resolved_items,
                        store_code=scode,
                        merchant_id=merchant_id,
                        dry_run=effective_dry_run,
                        force=force,
                        rollover_only=rollover_only,
                        now_utc=now_utc,
                        live_cache=live_cache,
                        prod_by_sku=prod_by_sku,
                        is_ch_active=grab_ch_active,
                        map_by_pid=grab_map_by_pid,
                    )
                    results.append(res)

        if "SHOPEEMART" in applicable_channels and settings_row.shopeemart_enabled:
            shopee_targets = await self._load_store_targets(
                db,
                channel_code="SHOPEEMART",
                branch_codes=list(promo.branch_codes or []),
                store_filter=store_codes,
            )
            if shopee_targets:
                if prod_ids:
                    shopee_ch_active, _, shopee_map_by_pid = await load_channel_governance_for_products(
                        db=db, raw_channel_code="SHOPEEMART", product_ids=prod_ids
                    )
                else:
                    shopee_ch_active, shopee_map_by_pid = False, {}
                for scode, shop_id in shopee_targets:
                    res = await self._sync_shopeemart_store(
                        db,
                        promo=promo,
                        settings_row=settings_row,
                        resolved_items=resolved_items,
                        store_code=scode,
                        shop_id=shop_id,
                        dry_run=effective_dry_run,
                        force=force,
                        rollover_only=rollover_only,
                        now_utc=now_utc,
                        live_cache=live_cache,
                        prod_by_sku=prod_by_sku,
                        is_ch_active=shopee_ch_active,
                        map_by_pid=shopee_map_by_pid,
                    )
                    results.append(res)

        if "SHOPEE" in applicable_channels and bool(getattr(settings_row, "shopee_mall_enabled", False)):
            res_mall = await self._sync_shopee_mall_shop(
                db,
                promo=promo,
                settings_row=settings_row,
                resolved_items=resolved_items,
                dry_run=effective_dry_run,
                force=force,
                now_utc=now_utc,
            )
            results.append(res_mall)

        if not effective_dry_run and promo.sync_paused_manually and force:
            promo.sync_paused_manually = False

        if not effective_dry_run and results:
            failed_by_ch: Dict[str, List[Dict[str, Any]]] = {}
            ok_by_ch: Dict[str, int] = {}
            for r in results:
                if not isinstance(r, dict) or r.get("skipped"):
                    continue
                ch_c = str(r.get("channel") or r.get("channel_code") or "SYSTEM").strip().upper()
                st_r = str(r.get("status") or "").strip().upper()
                if st_r == "FAILED":
                    failed_by_ch.setdefault(ch_c, []).append(r)
                elif st_r in ("SYNCED", "ACTIVE", "SUCCESS", "UPDATED"):
                    ok_by_ch[ch_c] = ok_by_ch.get(ch_c, 0) + 1
            if failed_by_ch:
                try:
                    from app.services.sync_monitor_service import sync_monitor_service

                    for ch_c, fail_list in failed_by_ch.items():
                        first_err = str(fail_list[0].get("error") or fail_list[0].get("reason") or "Promotion sync failed")
                        ok_cnt = ok_by_ch.get(ch_c, 0)
                        await sync_monitor_service.record_sync_event(
                            db,
                            channel_code=ch_c,
                            store_code=str(fail_list[0].get("store_code") or "") or None,
                            sync_type="PROMOTION",
                            status="PARTIAL" if ok_cnt > 0 else "FAILED",
                            sku_count=len(fail_list) + ok_cnt,
                            success_count=ok_cnt,
                            failed_count=len(fail_list),
                            trigger_source="PROMOTION_SYNC",
                            summary_message=f"Đồng bộ CTKM {code} trên {ch_c}: {len(fail_list)} chi nhánh lỗi ({first_err[:180]})",
                            root_cause_detail=first_err,
                            items_sample=fail_list[:20],
                        )
                except Exception as mon_ex:
                    logger.warning(f"sync_monitor hook failed for PROMOTION {code}: {mon_ex}")

        await db.commit()
        return {
            "success": True,
            "promotion_code": code,
            "eligible": True,
            "dry_run": effective_dry_run,
            "results": results,
        }

    async def stop_promotion_on_channels(
        self,
        db: AsyncSession,
        promotion_code: str,
        *,
        target_status: str = "ENDED",
        channel_code: Optional[str] = None,
        store_code: Optional[str] = None,
        pause_manually: bool = False,
    ) -> Dict[str, Any]:
        """Stop/delete UMP-owned external campaigns for 1 promotion while preserving non-UMP campaigns."""
        code = str(promotion_code or "").strip()
        await self._acquire_promo_xact_lock(db, code)
        promo = (
            await db.execute(
                select(PoppiesPromotion)
                .where(PoppiesPromotion.promotion_code == code)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if promo is None:
            return {"success": False, "promotion_code": code, "stopped_count": 0, "error": "Không tìm thấy CTKM"}

        settings_row = await self.get_or_create_settings(db)
        stmt = select(ChannelPromotionMapping).where(ChannelPromotionMapping.promotion_id == promo.id)
        if channel_code:
            stmt = stmt.where(ChannelPromotionMapping.channel_code == str(channel_code).strip().upper())
        if store_code:
            stmt = stmt.where(ChannelPromotionMapping.store_code == str(store_code).strip())

        mappings = (await db.execute(stmt)).scalars().all()
        now_utc = datetime.now(timezone.utc)
        stopped_count = 0
        errors: List[str] = []

        if pause_manually:
            promo.sync_paused_manually = True

        for mapping in mappings:
            ext_id = str(mapping.external_campaign_id or "").strip()
            if not ext_id:
                if mapping.sync_status == "DRY_RUN":
                    mapping.sync_status = target_status
                    mapping.last_synced_at = now_utc
                continue

            try:
                if mapping.channel_code == "GRAB":
                    try:
                        await grabmart_client.delete_campaign(
                            ext_id, merchant_id=mapping.partner_store_id
                        )
                    except Exception as g_ex:
                        if "404" not in str(g_ex):
                            raise
                elif mapping.channel_code == "SHOPEE":
                    from app.modules.shopee.client import shopee_mall_client

                    await shopee_mall_client.hydrate_from_db(db)
                    await shopee_mall_client.end_discount(
                        discount_id=int(ext_id),
                        shop_id=mapping.partner_store_id,
                    )
                elif mapping.channel_code == "SHOPEEMART":
                    await shopeemart_client.hydrate_from_db(db)
                    eff_start = ensure_utc_datetime(mapping.effective_start_at)
                    if eff_start and eff_start > now_utc:
                        try:
                            await shopeemart_client.delete_discount(
                                shop_id=mapping.partner_store_id, discount_id=int(ext_id)
                            )
                        except Exception:
                            await self._safe_stop_shopee_discount(mapping.partner_store_id, int(ext_id))
                    else:
                        await self._safe_stop_shopee_discount(mapping.partner_store_id, int(ext_id))

                mapping.external_campaign_id = None
                mapping.sync_status = target_status
                mapping.last_error = None
                mapping.last_synced_at = now_utc
                stopped_count += 1
                await self._send_poppies_callback(
                    settings_row=settings_row,
                    mapping=mapping,
                    promo_code=code,
                    error_message=None,
                )
            except Exception as ex:
                err_msg = f"Không thể dừng CTKM {ext_id} trên {mapping.channel_code}/{mapping.store_code}: {ex}"
                errors.append(err_msg)
                mapping.last_error = err_msg[:1000]

        await db.commit()
        return {
            "success": len(errors) == 0,
            "promotion_code": code,
            "stopped_count": stopped_count,
            "target_status": target_status,
            "errors": errors,
        }

    async def handle_promotion_webhook(
        self,
        db: AsyncSession,
        *,
        event_type: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Process real-time Poppies Outbox `PROMOTION_*` lifecycle webhooks."""
        code = str(
            payload.get("promotion_code") or payload.get("code") or payload.get("promotionCode") or ""
        ).strip()
        if not code:
            return {"success": False, "error": "Webhook thiếu promotion_code"}

        ev_upper = str(event_type or "").strip().upper()
        now_utc = datetime.now(timezone.utc)
        raw_promo: Optional[Dict[str, Any]] = None

        try:
            detail = await poppies_client.get_promotion_detail(code)
            raw_promo = (
                detail.get("promotion")
                if isinstance(detail, dict) and isinstance(detail.get("promotion"), dict)
                else detail
            )
        except Exception as pull_ex:
            logger.warning(f"Pull /api/v1/ump/promotions/{code} failed in webhook ({pull_ex})")

        promo = (
            await db.execute(select(PoppiesPromotion).where(PoppiesPromotion.promotion_code == code))
        ).scalar_one_or_none()

        if isinstance(raw_promo, dict) and raw_promo.get("code"):
            if promo is None:
                promo = PoppiesPromotion(
                    promotion_code=code,
                    name=str(raw_promo.get("name") or code)[:500],
                    status=str(raw_promo.get("status") or "active").lower(),
                    discount_type=str(raw_promo.get("discount_type") or "UNKNOWN").upper(),
                )
                db.add(promo)
            self._upsert_promotion_fields(promo, raw_promo, now_utc)
            await db.commit()
        elif promo is not None:
            promo_status = str(payload.get("promo_status") or "").strip().lower()
            if ev_upper == "PROMOTION_DEACTIVATED":
                promo.status = promo_status or "paused"
                promo.is_eligible = False
            elif ev_upper == "PROMOTION_ENDED":
                promo.status = promo_status or "ended"
                promo.is_eligible = False
            await db.commit()

        if ev_upper == "PROMOTION_DEACTIVATED":
            stop_res = await self.stop_promotion_on_channels(db, code, target_status="PAUSED")
            return {"success": True, "event_type": ev_upper, "action": "stopped_paused", **stop_res}

        if ev_upper == "PROMOTION_ENDED":
            stop_res = await self.stop_promotion_on_channels(db, code, target_status="ENDED")
            return {"success": True, "event_type": ev_upper, "action": "stopped_ended", **stop_res}

        if promo is None:
            return {
                "success": True,
                "event_type": ev_upper,
                "promotion_code": code,
                "skipped": True,
                "reason": "Không tìm thấy chi tiết CTKM trên Poppies để xử lý",
            }

        if promo.sync_paused_manually and ev_upper in ("PROMOTION_ACTIVATED", "PROMOTION_UPDATED", "PROMOTION_CREATED"):
            return {
                "success": True,
                "event_type": ev_upper,
                "promotion_code": code,
                "skipped": True,
                "reason": "CTKM đang bị tạm dừng thủ công trên UMP",
            }

        sync_res = await self.sync_promotion(db, code, dry_run=None)
        return {"event_type": ev_upper, "action": "synced", **sync_res}

    async def sync_all_eligible(
        self,
        db: AsyncSession,
        *,
        dry_run: Optional[bool] = None,
        channel_code: Optional[str] = None,
        rollover_only: bool = False,
    ) -> Dict[str, Any]:
        """Batch-sync eligible Poppies promotions while sharing live campaign caches across stores."""
        settings_row = await self.get_or_create_settings(db)
        effective_dry_run = (not settings_row.auto_sync_enabled) if dry_run is None else bool(dry_run)
        live_cache: Dict[Tuple[str, str], Any] = {}

        # First stop any active UMP mappings whose Poppies status is no longer active.
        non_active_stmt = (
            select(PoppiesPromotion.promotion_code, PoppiesPromotion.status)
            .join(ChannelPromotionMapping, ChannelPromotionMapping.promotion_id == PoppiesPromotion.id)
            .where(
                PoppiesPromotion.status != "active",
                ChannelPromotionMapping.external_campaign_id.is_not(None),
            )
            .distinct()
        )
        stopped_stale = 0
        for pcode, pstatus in (await db.execute(non_active_stmt)).all():
            t_status = "PAUSED" if pstatus in ("paused", "inactive") else "ENDED"
            stop_res = await self.stop_promotion_on_channels(db, pcode, target_status=t_status)
            stopped_stale += int(stop_res.get("stopped_count") or 0)

        promo_codes = (
            await db.execute(
                select(PoppiesPromotion.promotion_code)
                .where(
                    PoppiesPromotion.is_eligible == True,
                    PoppiesPromotion.status == "active",
                    PoppiesPromotion.sync_paused_manually == False,
                )
                .order_by(PoppiesPromotion.promotion_code)
            )
        ).scalars().all()
        promo_codes = [str(c) for c in promo_codes]

        ch_filter = [str(channel_code).strip().upper()] if channel_code else None
        processed = 0
        counts_by_status: Dict[str, int] = {}
        for promo_code in promo_codes:
            res = await self.sync_promotion(
                db,
                promo_code,
                dry_run=effective_dry_run,
                channel_codes=ch_filter,
                rollover_only=rollover_only,
                _live_cache=live_cache,
            )
            processed += 1
            for item_res in res.get("results") or []:
                if item_res.get("skipped"):
                    continue
                st = str(item_res.get("status") or "UNKNOWN")
                counts_by_status[st] = counts_by_status.get(st, 0) + 1
            db.expunge_all()

        return {
            "success": True,
            "dry_run": effective_dry_run,
            "eligible_promotions": len(promo_codes),
            "processed_promotions": processed,
            "stopped_stale_campaigns": stopped_stale,
            "mapping_results": counts_by_status,
        }

    async def get_summary(self, db: AsyncSession) -> Dict[str, Any]:
        """Compute KPI counts and runtime sync mode for the Promotions UI & API."""
        settings_row = await self.get_or_create_settings(db)
        total_promotions = int((await db.execute(select(func.count(PoppiesPromotion.id)))).scalar() or 0)
        eligible_promotions = int(
            (await db.execute(select(func.count(PoppiesPromotion.id)).where(PoppiesPromotion.is_eligible == True))).scalar()
            or 0
        )

        status_rows = (
            await db.execute(
                select(
                    ChannelPromotionMapping.channel_code,
                    ChannelPromotionMapping.sync_status,
                    func.count(ChannelPromotionMapping.id),
                ).group_by(
                    ChannelPromotionMapping.channel_code,
                    ChannelPromotionMapping.sync_status,
                )
            )
        ).all()

        mapping_counts: Dict[str, int] = {}
        channel_counts: Dict[str, Dict[str, int]] = {"GRAB": {}, "SHOPEEMART": {}, "SHOPEE": {}}
        for ch_code, st, cnt in status_rows:
            mapping_counts[st] = mapping_counts.get(st, 0) + int(cnt)
            channel_counts.setdefault(ch_code, {})[st] = int(cnt)

        type_rows = (
            await db.execute(
                select(PoppiesPromotion.discount_type, func.count(PoppiesPromotion.id)).group_by(
                    PoppiesPromotion.discount_type
                )
            )
        ).all()

        return {
            "settings": {
                "auto_sync_enabled": settings_row.auto_sync_enabled,
                "grab_enabled": settings_row.grab_enabled,
                "shopeemart_enabled": settings_row.shopeemart_enabled,
                "shopee_mall_enabled": bool(getattr(settings_row, "shopee_mall_enabled", False)),
                "callback_enabled": settings_row.callback_enabled,
                "last_pull_watermark": settings_row.last_pull_watermark,
                "last_pull_at": settings_row.last_pull_at,
                "updated_by": settings_row.updated_by,
            },
            "total_promotions": total_promotions,
            "eligible_promotions": eligible_promotions,
            "ineligible_promotions": max(0, total_promotions - eligible_promotions),
            "mapping_counts": mapping_counts,
            "channel_counts": channel_counts,
            "discount_type_counts": {str(t): int(c) for t, c in type_rows},
        }


promotion_sync_service = PromotionSyncService()
