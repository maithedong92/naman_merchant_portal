"""
Read-only Daily Full Anomaly Audit Service (scheduled 04:00 AM ICT & manual triggers).
Uses 3 short-lived DB sessions (lease -> snapshot -> persist) so external API scans
never hold an open PostgreSQL connection or trigger idle interface errors.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
import csv
from datetime import datetime, timedelta, timezone
import gc
import io
import logging
import re
import time
import unicodedata
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import delete, desc, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.models.channel import Channel
from app.models.daily_audit import DailyAuditReport
from app.models.haravan_inventory import (
    HaravanInventorySyncSetting,
    HaravanVariantMapping,
)
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity, ErrorStatus, OperationalErrorLog
from app.models.order import OrderItem, UnifiedOrder, UnifiedOrderStatus
from app.models.product import Category, ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.modules.grabmart.adapter import _resolve_grab_category
from app.modules.shopeefood.adapter import SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE
from app.modules.shopeefood.service import shopeefood_client
from app.modules.shopeemart.service import shopeemart_client
from app.services.channel_service import is_delivery_app_store
from app.services.error_service import error_service
from app.services.poppies_channel_push import (
    MIN_SAFE_CHANNEL_PRICE_VND,
    compute_channel_sale_price,
    compute_channel_sellable_stock,
    normalize_conversion_rate,
)
from app.services.poppies_channels import (
    get_canonical_channel_meta,
    get_channel_family_codes,
    normalize_channel_code,
)

logger = logging.getLogger("naman_portal.daily_audit")

DAILY_AUDIT_ADVISORY_LOCK_KEY = 20261202
RUNNING_LEASE_STALE_MINUTES = 15
MAX_SAMPLES_PER_CHECK = 50
MAX_INCIDENT_SAMPLES = 20
GRABMART_SUBCATEGORY_CAP = 1400
GRABMART_SUBCATEGORY_WARN = 1260
SHOPEEMART_LIMIT_WARN_RATIO = 0.95
SHOPEEMART_MAX_SCAN_ITEMS_PER_SHOP = 2000
SHOPEEMART_PAGE_SIZE = 100
SHOPEEMART_BASE_INFO_BATCH = 50
SHOPEEMART_API_SLEEP_SEC = 0.05
STALE_HOURS = 24
STUCK_GRAB_ORDER_HOURS = 4

_TERMINAL_ORDER_STATUSES = (
    UnifiedOrderStatus.DELIVERED,
    UnifiedOrderStatus.CANCELLED,
)
_MULTIPACK_RE = re.compile(
    r"(?i)\b\d+(?:[.,]\d+)?\s*(?:g|gr|gram|kg|ml|l)?\s*[x×*]\s*\d+(?:[.,]\d+)?\s*(?:g|gr|gram|kg|ml|l)?\b"
)
_WEIGHT_TOKEN_RE = re.compile(r"(?i)\b(\d+(?:[.,]\d+)?)\s*(kg|g|gr|gram)\b")

_CHANNEL_PREFIXES = ("STORE", "GRAB", "SHOPEEFOOD", "SHOPEEMART")


def get_audit_timezone(tz_name: str = "Asia/Ho_Chi_Minh"):
    """Resolve target audit timezone with a safe +07:00 fixed-offset fallback."""
    try:
        return ZoneInfo(tz_name or "Asia/Ho_Chi_Minh")
    except Exception:
        return timezone(timedelta(hours=7))


def current_audit_date_str(
    now_utc: Optional[datetime] = None, tz_name: Optional[str] = None
) -> str:
    """Return YYYY-MM-DD in configured local audit timezone."""
    dt = _as_utc(now_utc) or datetime.now(timezone.utc)
    eff_tz = get_audit_timezone(
        tz_name or getattr(get_settings(), "DAILY_AUDIT_TIMEZONE", "Asia/Ho_Chi_Minh")
    )
    return dt.astimezone(eff_tz).strftime("%Y-%m-%d")


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _norm_name(value: Any) -> str:
    cleaned = unicodedata.normalize("NFC", str(value or "")).strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def parse_expected_kg_from_name(name: str) -> Optional[float]:
    """
    Extract an unambiguous pack weight in KG from a product title.
    Skips multipack patterns (e.g. '7Gx10', '100Ml*10') and liquid volumes.
    """
    if not name or not isinstance(name, str):
        return None
    cleaned = _MULTIPACK_RE.sub(" ", name)
    matches = _WEIGHT_TOKEN_RE.findall(cleaned)
    if len(matches) != 1:
        return None
    raw_num, raw_unit = matches[0]
    try:
        val = float(raw_num.replace(",", "."))
    except ValueError:
        return None
    unit_low = raw_unit.lower()
    kg_val = val if unit_low == "kg" else (val / 1000.0)
    if 0.01 <= kg_val <= 20.0:
        return round(kg_val, 4)
    return None


def _make_finding(
    check_code: str,
    group: str,
    module: str,
    severity: str,
    title: str,
    summary: str,
    affected_count: int = 0,
    samples: Optional[List[Dict[str, Any]]] = None,
    recommendation: str = "",
) -> Dict[str, Any]:
    return {
        "check_code": check_code,
        "group": group,
        "module": module,
        "severity": severity,
        "title": title,
        "summary": summary,
        "affected_count": int(affected_count or 0),
        "samples": list(samples or [])[:MAX_SAMPLES_PER_CHECK],
        "recommendation": recommendation,
    }


def _resolve_effective_channel_price(
    product: Dict[str, Any],
    mapping: Optional[Dict[str, Any]],
    has_partner_pricing: bool,
) -> float:
    raw_price = (
        float(mapping["custom_price"])
        if (
            has_partner_pricing
            and mapping is not None
            and mapping.get("custom_price") is not None
            and float(mapping["custom_price"]) > 0
        )
        else float(product["base_price"] or 0.0)
    )
    return compute_channel_sale_price(raw_price, product["conversion_rate"])


def _extract_live_shopee_price(item: Dict[str, Any]) -> Optional[float]:
    pi = item.get("price_info") or []
    if isinstance(pi, list) and pi and isinstance(pi[0], dict):
        raw = pi[0].get("original_price")
        if raw is None:
            raw = pi[0].get("current_price")
        if raw is not None:
            try:
                return float(raw)
            except (TypeError, ValueError):
                return None
    return None


class DailyAnomalyAuditService:
    """Orchestrates full read-only system & multi-channel anomaly audits."""

    @staticmethod
    async def _try_xact_lock(db: AsyncSession) -> bool:
        try:
            if db.bind is not None and db.bind.dialect.name == "postgresql":
                res = await db.execute(
                    text("SELECT pg_try_advisory_xact_lock(:key)"),
                    {"key": DAILY_AUDIT_ADVISORY_LOCK_KEY},
                )
                return bool(res.scalar())
        except Exception as ex:
            logger.debug(f"Skip pg_try_advisory_xact_lock in daily audit: {ex}")
        return True

    @staticmethod
    async def _expire_stale_running(db: AsyncSession, now_utc: datetime) -> None:
        cutoff = now_utc - timedelta(minutes=RUNNING_LEASE_STALE_MINUTES)
        stale_rows = (
            await db.execute(
                select(DailyAuditReport).where(
                    DailyAuditReport.status == "RUNNING",
                    DailyAuditReport.started_at < cutoff,
                )
            )
        ).scalars().all()
        for row in stale_rows:
            row.status = "FAILED"
            row.overall_status = "ERROR"
            row.completed_at = now_utc
            row.error_message = (
                f"Đã đánh dấu FAILED do vượt quá giới hạn thực thi {RUNNING_LEASE_STALE_MINUTES} phút."
            )

    @staticmethod
    async def _get_active_running(
        db: AsyncSession, now_utc: datetime
    ) -> Optional[DailyAuditReport]:
        cutoff = now_utc - timedelta(minutes=RUNNING_LEASE_STALE_MINUTES)
        return (
            await db.execute(
                select(DailyAuditReport)
                .where(
                    DailyAuditReport.status == "RUNNING",
                    DailyAuditReport.started_at >= cutoff,
                )
                .order_by(desc(DailyAuditReport.started_at))
                .limit(1)
            )
        ).scalars().first()

    async def create_manual_run_record(
        self, db: AsyncSession, triggered_by: Optional[str] = None
    ) -> Tuple[Optional[DailyAuditReport], Optional[str]]:
        """Allocate a RUNNING audit report atomically or return the active running report_id."""
        now_utc = datetime.now(timezone.utc)
        locked = await self._try_xact_lock(db)
        if not locked:
            active = await self._get_active_running(db, now_utc)
            return None, (active.id if active else "locked")

        await self._expire_stale_running(db, now_utc)
        active = await self._get_active_running(db, now_utc)
        if active is not None:
            await db.commit()
            return None, active.id

        report = DailyAuditReport(
            audit_date=current_audit_date_str(now_utc),
            trigger_type="MANUAL",
            triggered_by=triggered_by or "admin",
            status="RUNNING",
            overall_status="HEALTHY",
            started_at=now_utc,
        )
        db.add(report)
        await db.commit()
        await db.refresh(report)
        return report, None

    async def _acquire_or_create_run(
        self,
        trigger_type: str,
        triggered_by: Optional[str],
        report_id: Optional[str],
    ) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
        """Return `(report_id, audit_date, skip_reason, running_id)` using a short DB session."""
        now_utc = datetime.now(timezone.utc)
        today_str = current_audit_date_str(now_utc)
        async with AsyncSessionLocal() as db:
            if report_id:
                row = (
                    await db.execute(
                        select(DailyAuditReport).where(DailyAuditReport.id == report_id)
                    )
                ).scalar_one_or_none()
                if row is None:
                    return None, None, "report_not_found", None
                return str(row.id), str(row.audit_date), None, None

            locked = await self._try_xact_lock(db)
            if not locked:
                active = await self._get_active_running(db, now_utc)
                return None, None, "already_running", (active.id if active else None)

            await self._expire_stale_running(db, now_utc)
            active = await self._get_active_running(db, now_utc)
            if active is not None:
                await db.commit()
                return None, None, "already_running", str(active.id)

            norm_trigger = str(trigger_type or "MANUAL").upper()
            if norm_trigger == "SCHEDULED":
                dup = (
                    await db.execute(
                        select(DailyAuditReport)
                        .where(
                            DailyAuditReport.audit_date == today_str,
                            DailyAuditReport.trigger_type == "SCHEDULED",
                            DailyAuditReport.status.in_(["RUNNING", "COMPLETED"]),
                        )
                        .limit(1)
                    )
                ).scalars().first()
                if dup is not None:
                    await db.commit()
                    return None, None, "already_ran_today", str(dup.id)

            new_report = DailyAuditReport(
                audit_date=today_str,
                trigger_type=norm_trigger,
                triggered_by=triggered_by or ("scheduler_0400" if norm_trigger == "SCHEDULED" else "system"),
                status="RUNNING",
                overall_status="HEALTHY",
                started_at=now_utc,
            )
            db.add(new_report)
            await db.commit()
            await db.refresh(new_report)
            return str(new_report.id), str(new_report.audit_date), None, None

    async def _load_db_snapshot(self, now_utc: datetime) -> Dict[str, Any]:
        """Load all needed DB records into detached plain dicts in one short-lived session."""
        async with AsyncSessionLocal() as db:
            # Hydrate ShopeeMart tokens safely if configured/possible
            settings = get_settings()
            is_test = str(settings.ENVIRONMENT).lower() == "test"
            if not is_test and getattr(settings, "SHOPEEMART_ENABLED", True):
                try:
                    await shopeemart_client.hydrate_from_db(db)
                except Exception as hyd_ex:
                    logger.debug(f"DailyAudit hydrate_from_db skipped: {hyd_ex}")

            cat_rows = (
                await db.execute(select(Category.id, Category.code, Category.name))
            ).all()
            cat_by_id = {
                str(cid): {"id": str(cid), "code": str(ccode or ""), "name": str(cname or "")}
                for cid, ccode, cname in cat_rows
            }

            prod_rows = (
                await db.execute(
                    select(
                        Product.id,
                        Product.sku,
                        Product.name,
                        Product.description,
                        Product.unit,
                        Product.base_price,
                        Product.conversion_rate,
                        Product.image_url,
                        Product.category_id,
                        Product.is_active,
                        Product.metadata_json,
                    )
                )
            ).all()
            products: List[Dict[str, Any]] = []
            prod_by_id: Dict[str, Dict[str, Any]] = {}
            prod_by_sku: Dict[str, Dict[str, Any]] = {}
            for (
                p_id,
                p_sku,
                p_name,
                p_desc,
                p_unit,
                p_base_price,
                p_conv_rate,
                p_img_url,
                p_cat_id,
                p_is_active,
                p_meta,
            ) in prod_rows:
                meta = p_meta if isinstance(p_meta, dict) else {}
                raw_by_shop = meta.get("shopee_items_by_shop")
                by_shop = (
                    {str(k): v for k, v in raw_by_shop.items()}
                    if isinstance(raw_by_shop, dict)
                    else {}
                )
                cat_info = cat_by_id.get(str(p_cat_id)) if p_cat_id else None
                item = {
                    "id": str(p_id),
                    "sku": str(p_sku or "").strip(),
                    "name": str(p_name or "").strip(),
                    "description": str(p_desc or ""),
                    "unit": str(p_unit or ""),
                    "base_price": float(p_base_price or 0.0),
                    "conversion_rate": float(
                        p_conv_rate if p_conv_rate is not None else 1.0
                    ),
                    "image_url": str(p_img_url or "").strip(),
                    "category_id": str(p_cat_id) if p_cat_id else None,
                    "category_code": cat_info["code"] if cat_info else "DEFAULT",
                    "is_active": bool(p_is_active),
                    "shopee_mart_item_id": meta.get("shopee_mart_item_id"),
                    "shopee_items_by_shop": by_shop,
                }
                products.append(item)
                prod_by_id[item["id"]] = item
                if item["sku"]:
                    prod_by_sku[item["sku"]] = item
            del prod_rows

            ch_rows = (await db.execute(select(Channel))).scalars().all()
            ch_by_id: Dict[str, Dict[str, Any]] = {}
            channels_by_canon: Dict[str, Dict[str, Any]] = {}
            family_codes_by_canon = {
                c: get_channel_family_codes(c) for c in _CHANNEL_PREFIXES
            }
            rows_by_code = {str(c.code or "").upper(): c for c in ch_rows if c.code}
            for c in ch_rows:
                ch_by_id[str(c.id)] = {
                    "id": str(c.id),
                    "code": str(c.code or "").upper(),
                    "is_active": bool(c.is_active),
                    "config": dict(c.config or {}) if isinstance(c.config, dict) else {},
                }

            for canon_code in _CHANNEL_PREFIXES:
                meta = get_canonical_channel_meta(canon_code) or {}
                fam = family_codes_by_canon[canon_code]
                canon_row = rows_by_code.get(canon_code)
                if canon_row is not None:
                    cfg = dict(canon_row.config or {})
                    is_act = bool(canon_row.is_active)
                    has_pp = bool(cfg.get("has_partner_pricing", meta.get("has_partner_pricing", False)))
                    last_snap = cfg.get("last_snapshot_at")
                else:
                    aliases = [rows_by_code[fc] for fc in fam[1:] if fc in rows_by_code]
                    is_act = any(bool(a.is_active) for a in aliases) if aliases else bool(meta.get("is_active", True))
                    cfg = dict(aliases[0].config or {}) if aliases else {}
                    has_pp = bool(cfg.get("has_partner_pricing", meta.get("has_partner_pricing", False)))
                    last_snap = cfg.get("last_snapshot_at")
                channels_by_canon[canon_code] = {
                    "present": (canon_row is not None) or any(fc in rows_by_code for fc in fam),
                    "is_active": is_act,
                    "has_partner_pricing": has_pp,
                    "last_snapshot_at": last_snap,
                }

            audit_cpm_channel_ids = [
                cid
                for cid, info in ch_by_id.items()
                if normalize_channel_code(info["code"]) in ("GRAB", "SHOPEEFOOD", "SHOPEEMART")
            ]
            all_cpm = (
                (
                    await db.execute(
                        select(
                            ChannelProductMapping.channel_id,
                            ChannelProductMapping.product_id,
                            ChannelProductMapping.channel_item_id,
                            ChannelProductMapping.custom_price,
                            ChannelProductMapping.custom_name_vi,
                            ChannelProductMapping.custom_name_en,
                            ChannelProductMapping.is_enabled,
                        ).where(ChannelProductMapping.channel_id.in_(audit_cpm_channel_ids))
                    )
                ).all()
                if audit_cpm_channel_ids
                else []
            )

            mappings_by_canon_pid: Dict[str, Dict[str, Dict[str, Any]]] = {
                "GRAB": {},
                "SHOPEEFOOD": {},
                "SHOPEEMART": {},
            }
            sf_legacy_mappings: List[Dict[str, Any]] = []
            for m_ch_id, m_pid, m_item_id, m_price, m_name_vi, m_name_en, m_enabled in all_cpm:
                ch_info = ch_by_id.get(str(m_ch_id))
                if not ch_info:
                    continue
                canon = normalize_channel_code(ch_info["code"])
                is_canonical_row = ch_info["code"] == canon
                pid = str(m_pid)
                entry = {
                    "channel_item_id": str(m_item_id).strip() if m_item_id else None,
                    "custom_price": float(m_price) if m_price is not None else None,
                    "custom_name_vi": str(m_name_vi).strip() if m_name_vi else None,
                    "custom_name_en": str(m_name_en).strip() if m_name_en else None,
                    "is_enabled": bool(m_enabled),
                }
                if canon in mappings_by_canon_pid:
                    if pid not in mappings_by_canon_pid[canon] or is_canonical_row:
                        mappings_by_canon_pid[canon][pid] = entry
                if canon == "SHOPEEFOOD" and m_item_id is not None and str(m_item_id).strip():
                    p_info = prod_by_id.get(pid)
                    sf_legacy_mappings.append({
                        "sku": p_info["sku"] if p_info else pid,
                        "product_id": pid,
                        "channel_item_id": str(m_item_id).strip(),
                    })
            del all_cpm

            store_rows = (await db.execute(select(Store).where(Store.is_active == True))).scalars().all()
            stores = {
                str(s.id): {"id": str(s.id), "code": str(s.code), "name": str(s.name)}
                for s in store_rows
                if is_delivery_app_store(s.code)
            }

            mart_shop_id = str(shopeemart_client.get_mart_shop_id() or "").strip()
            scm_rows = (
                await db.execute(
                    select(StoreChannelMapping).where(StoreChannelMapping.is_active == True)
                )
            ).scalars().all()
            sm_outlet_targets: Dict[str, Dict[str, str]] = {}
            sm_family = set(family_codes_by_canon["SHOPEEMART"])
            for scm in scm_rows:
                ch_info = ch_by_id.get(str(scm.channel_id))
                st_info = stores.get(str(scm.store_id))
                if not ch_info or not st_info or ch_info["code"] not in sm_family:
                    continue
                psid = str(scm.partner_store_id or "").strip()
                if psid.isdigit() and psid != mart_shop_id:
                    sm_outlet_targets[psid] = {
                        "store_id": st_info["id"],
                        "store_code": st_info["code"],
                        "store_name": st_info["name"],
                    }

            delivery_store_ids = list(stores.keys())
            inv_rows = (
                (
                    await db.execute(
                        select(
                            StoreInventory.store_id,
                            StoreInventory.product_id,
                            StoreInventory.sku,
                            StoreInventory.total_stock,
                            StoreInventory.reserved_stock,
                            StoreInventory.available_stock,
                            StoreInventory.is_out_of_stock,
                            StoreInventory.last_synced_at,
                        ).where(StoreInventory.store_id.in_(delivery_store_ids))
                    )
                ).all()
                if delivery_store_ids
                else []
            )
            inventories: List[Dict[str, Any]] = []
            for (
                inv_store_id,
                inv_prod_id,
                inv_sku,
                inv_total,
                inv_reserved,
                inv_avail,
                inv_oos,
                inv_synced,
            ) in inv_rows:
                st_info = stores.get(str(inv_store_id))
                if not st_info:
                    continue
                inventories.append({
                    "store_id": str(inv_store_id),
                    "store_code": st_info["code"],
                    "product_id": str(inv_prod_id),
                    "sku": str(inv_sku or "").strip(),
                    "total_stock": float(inv_total or 0.0),
                    "reserved_stock": float(inv_reserved or 0.0),
                    "available_stock": float(inv_avail or 0.0),
                    "is_out_of_stock": bool(inv_oos),
                    "last_synced_at": _as_utc(inv_synced),
                })
            del inv_rows
            db.expunge_all()
            gc.collect()

            open_orders = (
                await db.execute(
                    select(UnifiedOrder).where(~UnifiedOrder.status.in_(_TERMINAL_ORDER_STATUSES))
                )
            ).scalars().all()
            open_order_ids = [str(o.id) for o in open_orders]
            order_items_by_oid: Dict[str, List[Tuple[str, float]]] = defaultdict(list)
            if open_order_ids:
                oi_rows = (
                    await db.execute(
                        select(OrderItem).where(OrderItem.order_id.in_(open_order_ids))
                    )
                ).scalars().all()
                for oi in oi_rows:
                    p_obj = prod_by_id.get(str(oi.product_id)) if oi.product_id else None
                    sku_val = str((p_obj["sku"] if p_obj else None) or oi.sku or "").strip()
                    if sku_val:
                        order_items_by_oid[str(oi.order_id)].append(
                            (sku_val, float(oi.quantity or 0.0))
                        )

            from app.services.order_service import OrderService

            open_reserved_by_store_sku: Dict[Tuple[str, str], float] = defaultdict(float)
            stuck_grab_orders: List[Dict[str, Any]] = []
            grab_cutoff = now_utc - timedelta(hours=STUCK_GRAB_ORDER_HOURS)
            for o in open_orders:
                st_id = str(o.store_id)
                st_info = stores.get(st_id)
                if (
                    getattr(o, "stock_reservation_status", "NONE") == "RESERVED"
                    and o.status
                    not in (
                        UnifiedOrderStatus.PICKED_UP,
                        UnifiedOrderStatus.DELIVERED,
                        UnifiedOrderStatus.CANCELLED,
                    )
                ):
                    snap_qmap = OrderService._extract_snapshotted_reserved_qty_map(o)
                    if snap_qmap is not None:
                        for sku_val, qty in snap_qmap.items():
                            open_reserved_by_store_sku[(st_id, sku_val)] += float(qty)
                    else:
                        for sku_val, qty in order_items_by_oid.get(str(o.id), []):
                            p_info = prod_by_sku.get(sku_val)
                            crate = (
                                normalize_conversion_rate(p_info["conversion_rate"])
                                if p_info
                                else 1.0
                            )
                            open_reserved_by_store_sku[(st_id, sku_val)] += float(qty) * crate
                ch_info = ch_by_id.get(str(o.channel_id))
                o_time = _as_utc(o.order_time)
                if (
                    ch_info
                    and normalize_channel_code(ch_info["code"]) == "GRAB"
                    and o_time is not None
                    and o_time < grab_cutoff
                ):
                    age_h = round((now_utc - o_time).total_seconds() / 3600.0, 1)
                    stuck_grab_orders.append({
                        "sku": str(o.order_code),
                        "store_code": st_info["code"] if st_info else st_id,
                        "detail": (
                            f"Đơn Grab {o.order_code} trạng thái {o.status.value if hasattr(o.status, 'value') else o.status} "
                            f"tồn {age_h}h chưa kết thúc"
                        ),
                    })

            inc_cutoff = now_utc - timedelta(hours=STALE_HOURS)
            aging_rows = (
                await db.execute(
                    select(OperationalErrorLog).where(
                        OperationalErrorLog.resolution_status.in_(
                            [ErrorStatus.OPEN.value, ErrorStatus.INVESTIGATING.value]
                        ),
                        OperationalErrorLog.severity.in_(
                            [ErrorSeverity.CRITICAL.value, ErrorSeverity.ERROR.value]
                        ),
                        ~OperationalErrorLog.error_code.like("DAILY_AUDIT_%"),
                        OperationalErrorLog.last_occurred_at < inc_cutoff,
                    )
                )
            ).scalars().all()
            aging_incidents = [
                {
                    "id": str(inc.id),
                    "error_code": str(inc.error_code),
                    "severity": str(inc.severity),
                    "module": str(inc.module),
                    "last_occurred_at": _as_utc(inc.last_occurred_at),
                    "message": str(inc.message or "")[:160],
                }
                for inc in aging_rows
            ]

            token_cache_copy = {
                str(sid): dict(entry)
                for sid, entry in (getattr(shopeemart_client, "_token_cache", None) or {}).items()
                if isinstance(entry, dict)
            }

            haravan_inventory = await self._snapshot_haravan_inventory_health(db)
            shopee_mall = await self._snapshot_shopee_mall_health(db)

            return {
                "products": products,
                "prod_by_sku": prod_by_sku,
                "channels_by_canon": channels_by_canon,
                "mappings_by_canon_pid": mappings_by_canon_pid,
                "sf_legacy_mappings": sf_legacy_mappings,
                "stores": stores,
                "sm_outlet_targets": sm_outlet_targets,
                "inventories": inventories,
                "open_reserved_by_store_sku": dict(open_reserved_by_store_sku),
                "stuck_grab_orders": stuck_grab_orders,
                "aging_incidents": aging_incidents,
                "sm_token_cache": token_cache_copy,
                "sm_mart_shop_id": mart_shop_id,
                "sm_default_shop_id": str(getattr(shopeemart_client, "default_shop_id", "") or ""),
                "sm_is_configured": bool(shopeemart_client.is_configured),
                "haravan_inventory": haravan_inventory,
                "shopee_mall": shopee_mall,
            }

    @staticmethod
    async def _snapshot_shopee_mall_health(db: AsyncSession) -> Dict[str, Any]:
        """Read-only snapshot of Shopee Mall (`SHOPEE`) sync settings & item mappings."""
        empty_snap: Dict[str, Any] = {
            "has_setting": False,
            "shop_id": None,
            "connected": False,
            "total_mappings": 0,
            "unmatched_count": 0,
            "failed_count": 0,
            "last_error": None,
            "failed_samples": [],
        }
        try:
            from app.models.shopee_mapping import ShopeeItemMapping, ShopeeSyncSetting
            from app.modules.shopee.client import shopee_mall_client

            setting = (
                await db.execute(select(ShopeeSyncSetting).where(ShopeeSyncSetting.id == "default"))
            ).scalar_one_or_none()
            rows = (await db.execute(select(ShopeeItemMapping))).scalars().all()
            if setting is None and not rows:
                return empty_snap
            sid = shopee_mall_client.get_active_shop_id(setting.shop_id if setting else None)
            failed_rows = [r for r in rows if str(r.last_sync_status or "").upper() == "FAILED"]
            return {
                "has_setting": setting is not None,
                "shop_id": sid or None,
                "connected": bool(sid and shopee_mall_client.has_valid_token(sid)),
                "total_mappings": len(rows),
                "unmatched_count": sum(1 for r in rows if r.product_id is None),
                "failed_count": len(failed_rows),
                "last_error": setting.last_error if setting else None,
                "failed_samples": [
                    {
                        "item_id": int(r.item_id),
                        "model_id": int(r.model_id),
                        "sku": r.matched_sku or r.item_sku,
                        "error": r.last_sync_error,
                    }
                    for r in failed_rows[:MAX_SAMPLES_PER_CHECK]
                ],
            }
        except Exception:
            return empty_snap

    @staticmethod
    def _build_shopee_mall_finding(shopee_mall: Dict[str, Any]) -> Dict[str, Any]:
        failed = int(shopee_mall.get("failed_count") or 0)
        unmatched = int(shopee_mall.get("unmatched_count") or 0)
        total = int(shopee_mall.get("total_mappings") or 0)
        connected = bool(shopee_mall.get("connected"))
        last_err = shopee_mall.get("last_error")
        if not connected and shopee_mall.get("shop_id"):
            sev = "CRITICAL"
            summary = f"Shopee Mall (Shop {shopee_mall['shop_id']}) mất kết nối OAuth token."
        elif failed > 0 or last_err:
            sev = "WARNING"
            summary = f"Shopee Mall có {failed}/{total} variants lỗi đồng bộ, {unmatched} chưa khớp SKU."
        elif unmatched > 0:
            sev = "INFO"
            summary = f"Shopee Mall đã khớp {total - unmatched}/{total} variants ({unmatched} SKU chưa khớp)."
        else:
            sev = "OK"
            summary = f"Shopee Mall hoạt động ổn định ({total} variants đã khớp SKU)."
        return _make_finding(
            check_code="SHOPEE_MALL_SYNC_HEALTH",
            group="INTEGRATIONS",
            module="SHOPEE",
            severity=sev,
            title="Sức khỏe tích hợp Shopee Mall (SHOPEE)",
            summary=summary,
            affected_count=failed + unmatched,
            samples=list(shopee_mall.get("failed_samples") or []),
            recommendation="Kiểm tra OAuth Shopee Mall và bảng Mapping SKU trong Quản trị tích hợp.",
        )

    @staticmethod
    async def _snapshot_haravan_inventory_health(db: AsyncSession) -> Dict[str, Any]:
        """Read-only SQLite/PG-safe snapshot of Haravan inventory sync setting & variant mappings."""
        empty_snap: Dict[str, Any] = {
            "has_setting": False,
            "auto_sync_enabled": False,
            "stock_source": "ARITO_DIRECT",
            "last_stock_sync_at": None,
            "last_error": None,
            "total_mappings": 0,
            "eligible_mappings": 0,
            "error_count": 0,
            "skipped_count": 0,
            "error_samples": [],
        }
        try:
            setting = (
                await db.execute(
                    select(HaravanInventorySyncSetting).where(
                        HaravanInventorySyncSetting.id == "default"
                    )
                )
            ).scalar_one_or_none()
            total_mappings = int(
                (
                    await db.execute(select(func.count(HaravanVariantMapping.id)))
                ).scalar()
                or 0
            )
            eligible_mappings = int(
                (
                    await db.execute(
                        select(func.count(HaravanVariantMapping.id)).where(
                            HaravanVariantMapping.is_published == True,
                            HaravanVariantMapping.sync_eligible == True,
                        )
                    )
                ).scalar()
                or 0
            )
            error_count = int(
                (
                    await db.execute(
                        select(func.count(HaravanVariantMapping.id)).where(
                            HaravanVariantMapping.last_sync_status == "ERROR"
                        )
                    )
                ).scalar()
                or 0
            )
            skipped_count = int(
                (
                    await db.execute(
                        select(func.count(HaravanVariantMapping.id)).where(
                            HaravanVariantMapping.last_sync_status == "SKIPPED"
                        )
                    )
                ).scalar()
                or 0
            )

            error_samples: List[Dict[str, Any]] = []
            if error_count > 0 or skipped_count > 0:
                bad_rows = (
                    await db.execute(
                        select(HaravanVariantMapping)
                        .where(
                            HaravanVariantMapping.last_sync_status.in_(["ERROR", "SKIPPED"])
                        )
                        .order_by(HaravanVariantMapping.sku.asc())
                        .limit(MAX_SAMPLES_PER_CHECK)
                    )
                ).scalars().all()
                for row in bad_rows:
                    reason_detail = (
                        row.last_sync_error
                        or row.ineligible_reason
                        or row.last_sync_status
                        or "ERROR"
                    )
                    error_samples.append({
                        "sku": str(row.sku or row.haravan_variant_id),
                        "store_code": "HARAVAN",
                        "detail": (
                            f"[{row.last_sync_status}] variant={row.haravan_variant_id} "
                            f"({row.product_title or '--'}): {str(reason_detail)[:160]}"
                        ),
                    })

            return {
                "has_setting": setting is not None,
                "auto_sync_enabled": bool(setting.auto_sync_enabled) if setting else False,
                "stock_source": str(setting.stock_source) if setting else "ARITO_DIRECT",
                "last_stock_sync_at": _as_utc(setting.last_stock_sync_at) if setting else None,
                "last_error": str(setting.last_error) if (setting and setting.last_error) else None,
                "total_mappings": total_mappings,
                "eligible_mappings": eligible_mappings,
                "error_count": error_count,
                "skipped_count": skipped_count,
                "error_samples": error_samples,
            }
        except Exception as ex:
            logger.debug("Skip Haravan inventory snapshot in Daily Audit: %s", ex)
            return empty_snap

    @staticmethod
    def _build_haravan_inventory_finding(
        haravan_inv: Dict[str, Any], now_utc: datetime
    ) -> Dict[str, Any]:
        """Build the `HARAVAN_INVENTORY_SYNC_HEALTH` audit finding from snapshot data."""
        error_count = int(haravan_inv.get("error_count") or 0)
        skipped_count = int(haravan_inv.get("skipped_count") or 0)
        last_error = haravan_inv.get("last_error")
        auto_sync = bool(haravan_inv.get("auto_sync_enabled"))
        last_sync_at = _as_utc(haravan_inv.get("last_stock_sync_at"))
        total_mappings = int(haravan_inv.get("total_mappings") or 0)
        eligible_mappings = int(haravan_inv.get("eligible_mappings") or 0)

        samples = list(haravan_inv.get("error_samples") or [])
        stale_sync = bool(
            auto_sync
            and (last_sync_at is None or last_sync_at < (now_utc - timedelta(hours=STALE_HOURS)))
        )
        if last_error:
            samples.insert(
                0,
                {
                    "sku": "HARAVAN_SYNC",
                    "store_code": "HARAVAN",
                    "detail": f"Lỗi đồng bộ gần nhất: {str(last_error)[:180]}",
                },
            )
        if stale_sync:
            samples.append({
                "sku": "STALE_SYNC",
                "store_code": "HARAVAN",
                "detail": (
                    f"auto_sync_enabled=True nhưng last_stock_sync_at="
                    f"{last_sync_at.isoformat() if last_sync_at else 'chưa có'} (>24h)"
                ),
            })

        affected = error_count + skipped_count + (1 if last_error else 0) + (1 if stale_sync else 0)
        if (last_error and auto_sync) or error_count >= 10:
            severity = "CRITICAL"
        elif affected > 0:
            severity = "WARNING"
        else:
            severity = "OK"

        summary = (
            f"Phát hiện {error_count} biến thể ERROR, {skipped_count} biến thể SKIPPED"
            + (f", lỗi gần nhất: {str(last_error)[:100]}" if last_error else "")
            + (" (đồng bộ quá 24h)" if stale_sync else "")
            if affected > 0
            else (
                f"Đồng bộ tồn kho Haravan ổn định ({eligible_mappings}/{total_mappings} biến thể đủ ĐK, "
                f"chế độ {'LIVE' if auto_sync else 'DRY-RUN'})."
            )
        )
        return _make_finding(
            check_code="HARAVAN_INVENTORY_SYNC_HEALTH",
            group="INTEGRATIONS",
            module="HARAVAN",
            severity=severity,
            title="Sức khỏe đồng bộ tồn kho Haravan (Arito Direct)",
            summary=summary,
            affected_count=affected,
            samples=samples,
            recommendation=(
                "Kiểm tra kết nối Arito SQL Server, Haravan Token và danh sách biến thể "
                "lỗi/bị loại (HTTP 422) tại mục Đồng Bộ Tồn Kho Haravan."
            ),
        )

    async def check_haravan_inventory_sync_health(
        self, db: AsyncSession
    ) -> Dict[str, Any]:
        """Run a standalone read-only health check for Haravan inventory sync mappings."""
        snap = await self._snapshot_haravan_inventory_health(db)
        return self._build_haravan_inventory_finding(snap, datetime.now(timezone.utc))

    # ------------------------------------------------------------------
    # Group 1: PRICING (POPPIES SSOT)
    # ------------------------------------------------------------------
    def _run_pricing_checks(self, snap: Dict[str, Any]) -> List[Dict[str, Any]]:
        channels = snap["channels_by_canon"]
        maps_by_ch = snap["mappings_by_canon_pid"]

        invalid_samples: List[Dict[str, Any]] = []
        invalid_cnt = 0
        rate_range_samples: List[Dict[str, Any]] = []
        rate_range_crit = 0
        rate_range_warn = 0
        mismatch_samples: List[Dict[str, Any]] = []
        mismatch_cnt = 0
        custom_dev_samples: List[Dict[str, Any]] = []
        custom_dev_cnt = 0

        for p in snap["products"]:
            if not p["is_active"]:
                continue

            active_online_chans = [
                c for c in ("GRAB", "SHOPEEFOOD", "SHOPEEMART") if channels[c]["is_active"]
            ]
            prod_mappings = {c: maps_by_ch[c].get(p["id"]) for c in active_online_chans}
            any_online_mapping = any(m is not None for m in prod_mappings.values())
            any_online_enabled = any(
                m is not None and m["is_enabled"] for m in prod_mappings.values()
            )
            enabled_channels: List[str] = []
            if not any_online_mapping or any_online_enabled:
                for canon in active_online_chans:
                    m = prod_mappings[canon]
                    if m is None or m["is_enabled"]:
                        enabled_channels.append(canon)

            if not enabled_channels:
                continue

            # 1. Invalid / dangerously low price (< 1,000 VND or base_price <= 0)
            bad_ch_msgs: List[str] = []
            if p["base_price"] <= 0:
                bad_ch_msgs.append(f"base_price={p['base_price']:,.0f}đ")
            for canon in enabled_channels:
                m = maps_by_ch[canon].get(p["id"])
                eff_p = _resolve_effective_channel_price(
                    p, m, channels[canon]["has_partner_pricing"]
                )
                if eff_p < MIN_SAFE_CHANNEL_PRICE_VND:
                    bad_ch_msgs.append(f"{canon}={eff_p:,.0f}đ")
            if bad_ch_msgs:
                invalid_cnt += 1
                invalid_samples.append({
                    "sku": p["sku"],
                    "store_code": "ALL",
                    "detail": f"{p['name']} · Giá lỗi: {', '.join(bad_ch_msgs)} (rate={p['conversion_rate']})",
                })

            # 2. Conversion rate out of safe bounds
            cr = p["conversion_rate"]
            if cr <= 0 or cr < 0.05 or cr > 10.0:
                if cr <= 0:
                    rate_range_crit += 1
                else:
                    rate_range_warn += 1
                rate_range_samples.append({
                    "sku": p["sku"],
                    "store_code": "ALL",
                    "detail": f"{p['name']} · unit={p['unit']} · conversion_rate={cr}",
                })

            # 3. Conversion rate vs weight in product/channel name mismatch
            is_kg_unit = p["unit"].strip().upper() in ("KG", "KÝ", "KILOGRAM")
            if is_kg_unit or abs(cr - 1.0) > 1e-4:
                candidate_names = [p["name"]]
                for canon in enabled_channels:
                    m = maps_by_ch[canon].get(p["id"])
                    if m:
                        if m.get("custom_name_vi"):
                            candidate_names.append(m["custom_name_vi"])
                        if m.get("custom_name_en"):
                            candidate_names.append(m["custom_name_en"])
                for nm in candidate_names:
                    expected_kg = parse_expected_kg_from_name(nm)
                    if expected_kg is not None and cr > 0:
                        diff_ratio = abs(expected_kg - cr) / expected_kg
                        if diff_ratio > 0.15:
                            mismatch_cnt += 1
                            mismatch_samples.append({
                                "sku": p["sku"],
                                "store_code": "ALL",
                                "detail": (
                                    f"'{nm}' ghi ~{expected_kg:g}kg nhưng conversion_rate={cr} "
                                    f"(lệch {round(diff_ratio * 100)}%)"
                                ),
                            })
                            break

            # 4. Custom price > 50% deviation from base_price
            if p["base_price"] > 0:
                for canon in enabled_channels:
                    m = maps_by_ch[canon].get(p["id"])
                    if m and m.get("custom_price") and m["custom_price"] > 0:
                        cp = float(m["custom_price"])
                        dev = abs(cp - p["base_price"]) / p["base_price"]
                        if dev > 0.50:
                            custom_dev_cnt += 1
                            custom_dev_samples.append({
                                "sku": p["sku"],
                                "store_code": canon,
                                "detail": (
                                    f"{p['name']} · {canon} custom={cp:,.0f}đ vs "
                                    f"base={p['base_price']:,.0f}đ ({round(dev * 100, 1)}%)"
                                ),
                            })

        rate_total = rate_range_crit + rate_range_warn
        return [
            _make_finding(
                check_code="PRICING_INVALID_OR_LOW",
                group="PRICING",
                module="POPPIES",
                severity="CRITICAL" if invalid_cnt > 0 else "OK",
                title="Giá bán không hợp lệ hoặc dưới sàn 1.000đ",
                summary=(
                    f"Phát hiện {invalid_cnt} SKU đang bật bán có base_price <= 0 hoặc giá sau quy đổi < 1.000đ."
                    if invalid_cnt
                    else "100% SKU bật bán đều có giá hiệu lực >= 1.000đ."
                ),
                affected_count=invalid_cnt,
                samples=invalid_samples,
                recommendation="Kiểm tra lại giá bán và tỷ lệ quy đổi của các SKU trên Poppies ERP.",
            ),
            _make_finding(
                check_code="CONVERSION_RATE_OUT_OF_RANGE",
                group="PRICING",
                module="POPPIES",
                severity=(
                    "CRITICAL"
                    if rate_range_crit > 0
                    else ("WARNING" if rate_range_warn > 0 else "OK")
                ),
                title="Tỷ lệ quy đổi (conversion_rate) bất thường (<0.05 hoặc >10)",
                summary=(
                    f"Phát hiện {rate_total} SKU có conversion_rate nằm ngoài ngưỡng [0.05, 10.0]."
                    if rate_total
                    else "Tất cả conversion_rate đều nằm trong ngưỡng an toàn [0.05, 10.0]."
                ),
                affected_count=rate_total,
                samples=rate_range_samples,
                recommendation="Xác nhận lại conversion_rate trên Poppies để tránh nhân sai giá hoặc tồn.",
            ),
            _make_finding(
                check_code="CONVERSION_RATE_NAME_MISMATCH",
                group="PRICING",
                module="POPPIES",
                severity="WARNING" if mismatch_cnt > 0 else "OK",
                title="Tỷ lệ quy đổi lệch quy cách cân nặng trong tên SP",
                summary=(
                    f"Có {mismatch_cnt} SKU có cân nặng trong tên lệch >15% so với conversion_rate."
                    if mismatch_cnt
                    else "Không phát hiện conversion_rate lệch quy cách tên sản phẩm."
                ),
                affected_count=mismatch_cnt,
                samples=mismatch_samples,
                recommendation="Đối chiếu tên quy cách (VD: 500G = 0.5) và sửa lại conversion_rate trên Poppies.",
            ),
            _make_finding(
                check_code="CHANNEL_CUSTOM_PRICE_DEVIATION",
                group="PRICING",
                module="POPPIES",
                severity="WARNING" if custom_dev_cnt > 0 else "OK",
                title="Giá kênh (custom_price) lệch >50% so với giá gốc",
                summary=(
                    f"Có {custom_dev_cnt} cấu hình giá kênh lệch quá 50% so với base_price."
                    if custom_dev_cnt
                    else "Giá riêng theo kênh không có biến động >50% so với base_price."
                ),
                affected_count=custom_dev_cnt,
                samples=custom_dev_samples,
                recommendation="Kiểm tra bảng giá kênh trên Poppies xem có bị nhập nhầm đơn vị hoặc thừa/thiếu số 0.",
            ),
        ]

    # ------------------------------------------------------------------
    # Group 2A: CHANNELS - SHOPEEFOOD
    # ------------------------------------------------------------------
    async def _run_shopeefood_checks(
        self, snap: Dict[str, Any], include_live_channels: bool
    ) -> List[Dict[str, Any]]:
        settings = get_settings()
        sf_legacy = snap["sf_legacy_mappings"]
        prod_by_sku = snap["prod_by_sku"]
        sf_ch = snap["channels_by_canon"]["SHOPEEFOOD"]
        sf_maps = snap["mappings_by_canon_pid"]["SHOPEEFOOD"]

        has_sf_creds = bool(getattr(shopeefood_client, "app_id", "") or getattr(settings, "SHOPEEFOOD_APP_ID", ""))
        should_call_live = (
            include_live_channels
            and getattr(settings, "SHOPEEFOOD_ENABLED", True)
            and has_sf_creds
        )

        non_sku_samples: List[Dict[str, Any]] = []
        non_sku_cnt = 0
        dup_samples: List[Dict[str, Any]] = []
        dup_cnt = 0
        drift_samples: List[Dict[str, Any]] = []
        drift_cnt = 0
        drift_high_pct = False
        no_pic_samples: List[Dict[str, Any]] = []
        no_pic_cnt = 0
        api_errors: List[Dict[str, Any]] = []

        if should_call_live:
            for sc in SHOPEEFOOD_RESTAURANT_ID_BY_STORE_CODE:
                try:
                    resp = await shopeefood_client.get_dishes(partner_restaurant_id=sc)
                    if not isinstance(resp, dict) or resp.get("result") != "success":
                        api_errors.append({
                            "sku": "API",
                            "store_code": sc,
                            "detail": f"ShopeeFood get_dishes lỗi cho chi nhánh {sc}: {str(resp)[:140]}",
                        })
                        continue
                    dishes = (resp.get("reply") or {}).get("dishes") or []
                except Exception as ex:
                    api_errors.append({
                        "sku": "API",
                        "store_code": sc,
                        "detail": f"ShopeeFood get_dishes exception chi nhánh {sc}: {str(ex)[:140]}",
                    })
                    continue

                seen_pid: Dict[str, int] = defaultdict(int)
                seen_name: Dict[str, List[str]] = defaultdict(list)

                for d in dishes:
                    if not d.get("is_active"):
                        continue
                    pid = str(d.get("partner_dish_id") or "").strip()
                    dname = str(d.get("name") or "").strip()
                    dish_id = d.get("dish_id")

                    if pid:
                        seen_pid[pid] += 1
                    nname = _norm_name(dname)
                    if nname:
                        seen_name[nname].append(pid or str(dish_id))

                    pic = d.get("picture")
                    pic_url = pic.get("url") if isinstance(pic, dict) else (pic if isinstance(pic, str) else "")
                    if not str(pic_url or "").strip():
                        no_pic_cnt += 1
                        no_pic_samples.append({
                            "sku": pid or str(dish_id),
                            "store_code": sc,
                            "detail": f"{dname} (dish_id={dish_id}) thiếu ảnh trên ShopeeFood",
                        })

                    prod = prod_by_sku.get(pid)
                    if prod is None:
                        non_sku_cnt += 1
                        non_sku_samples.append({
                            "sku": pid or str(dish_id),
                            "store_code": sc,
                            "detail": f"{dname} (dish_id={dish_id}) dùng partner_dish_id chưa phải SKU Poppies",
                        })
                        continue

                    eff_p = int(
                        round(
                            _resolve_effective_channel_price(
                                prod,
                                sf_maps.get(prod["id"]),
                                sf_ch["has_partner_pricing"],
                            )
                        )
                    )
                    sf_p = int(round(float(d.get("price") or 0)))
                    if eff_p >= int(MIN_SAFE_CHANNEL_PRICE_VND) and sf_p != eff_p:
                        drift_cnt += 1
                        pct = (abs(eff_p - sf_p) / sf_p) if sf_p > 0 else 1.0
                        if pct >= 0.20:
                            drift_high_pct = True
                        drift_samples.append({
                            "sku": pid,
                            "store_code": sc,
                            "detail": f"{prod['name']} · ShopeeFood={sf_p:,}đ vs Poppies={eff_p:,}đ",
                        })

                for pid_val, c in seen_pid.items():
                    if c > 1:
                        dup_cnt += 1
                        dup_samples.append({
                            "sku": pid_val,
                            "store_code": sc,
                            "detail": f"Trùng {c} món đang bật cùng partner_dish_id={pid_val}",
                        })
                for nname, pids in seen_name.items():
                    if len(pids) > 1:
                        # Two distinct valid Poppies SKUs sharing a similar display title are NOT legacy duplicates
                        distinct_valid_skus = {p for p in pids if p in prod_by_sku}
                        if len(distinct_valid_skus) == len(pids):
                            continue
                        dup_cnt += 1
                        dup_samples.append({
                            "sku": pids[0],
                            "store_code": sc,
                            "detail": f"Trùng tên '{nname}' ({len(pids)} món đang bật: {', '.join(pids[:3])})",
                        })

        findings = [
            _make_finding(
                check_code="SHOPEEFOOD_LIVE_NON_SKU_DISHES",
                group="CHANNELS",
                module="SHOPEEFOOD",
                severity="CRITICAL" if (non_sku_cnt > 0 or api_errors) else "OK",
                title="Món ShopeeFood chưa gắn chuẩn mã SKU Poppies",
                summary=(
                    (f"Không gọi được API ShopeeFood ({len(api_errors)} CN); " if api_errors else "")
                    + (
                        f"Phát hiện {non_sku_cnt} món đang bật bán chưa dùng Poppies SKU làm partner_dish_id."
                        if non_sku_cnt
                        else (
                            "Đã bỏ qua quét live ShopeeFood (không kích hoạt/chưa cấu hình)."
                            if not should_call_live
                            else "Tất cả món đang bật trên ShopeeFood đều dùng Poppies SKU."
                        )
                    )
                ),
                affected_count=non_sku_cnt + len(api_errors),
                samples=(api_errors + non_sku_samples),
                recommendation="Chạy ánh xạ partner_dish_id sang Poppies SKU hoặc tắt món rác không thuộc Poppies.",
            ),
            _make_finding(
                check_code="SHOPEEFOOD_LIVE_DUPLICATES",
                group="CHANNELS",
                module="SHOPEEFOOD",
                severity="CRITICAL" if dup_cnt > 0 else "OK",
                title="Món trùng lặp đang bật trên ShopeeFood",
                summary=(
                    f"Phát hiện {dup_cnt} nhóm trùng mã/tên món đang bật trên ShopeeFood."
                    if dup_cnt
                    else "Không có món trùng lặp đang bật trên ShopeeFood."
                ),
                affected_count=dup_cnt,
                samples=dup_samples,
                recommendation="Xóa món bản sao Haravan cũ qua /s2s/dish/delete và giữ đúng 1 món theo SKU Poppies.",
            ),
            _make_finding(
                check_code="SHOPEEFOOD_LIVE_PRICE_DRIFT",
                group="CHANNELS",
                module="SHOPEEFOOD",
                severity=(
                    "CRITICAL"
                    if (drift_cnt >= 10 or (drift_cnt > 0 and drift_high_pct))
                    else ("WARNING" if drift_cnt > 0 else "OK")
                ),
                title="Lệch giá bán live ShopeeFood so với Poppies SSOT",
                summary=(
                    f"Có {drift_cnt} lượt món đang bật trên ShopeeFood bị lệch giá so với Poppies."
                    if drift_cnt
                    else "Giá live trên ShopeeFood khớp 100% với giá hiệu lực Poppies."
                ),
                affected_count=drift_cnt,
                samples=drift_samples,
                recommendation="Đẩy đồng bộ giá qua ShopeeFood S2S bulk_update_dishes cho các SKU bị lệch.",
            ),
            _make_finding(
                check_code="SHOPEEFOOD_LIVE_MISSING_PICTURES",
                group="CHANNELS",
                module="SHOPEEFOOD",
                severity=(
                    "CRITICAL"
                    if no_pic_cnt > 50
                    else ("WARNING" if no_pic_cnt > 0 else "OK")
                ),
                title="Món đang bật ShopeeFood bị thiếu hình ảnh",
                summary=(
                    f"Có {no_pic_cnt} lượt món đang bật trên ShopeeFood chưa có ảnh."
                    if no_pic_cnt
                    else "100% món đang bật trên ShopeeFood đều đã có hình ảnh."
                ),
                affected_count=no_pic_cnt,
                samples=no_pic_samples,
                recommendation="Kiểm tra tiến trình tải ảnh CDN ShopeeFood hoặc bổ sung image_url trên Poppies.",
            ),
            _make_finding(
                check_code="SHOPEEFOOD_LEGACY_DB_MAPPINGS",
                group="CHANNELS",
                module="SHOPEEFOOD",
                severity="WARNING" if sf_legacy else "OK",
                title="Tồn đọng channel_item_id legacy ShopeeFood trong DB",
                summary=(
                    f"Còn {len(sf_legacy)} dòng ChannelProductMapping SHOPEEFOOD chưa xóa channel_item_id cũ."
                    if sf_legacy
                    else "Đã sạch toàn bộ channel_item_id legacy của ShopeeFood trong DB."
                ),
                affected_count=len(sf_legacy),
                samples=[
                    {
                        "sku": row["sku"],
                        "store_code": "DB",
                        "detail": f"channel_item_id={row['channel_item_id']} chưa được dọn về NULL",
                    }
                    for row in sf_legacy[:MAX_SAMPLES_PER_CHECK]
                ],
                recommendation="Chạy remap_shopeefood_partner_ids_to_sku để dọn legacy channel_item_id.",
            ),
        ]
        return findings

    # ------------------------------------------------------------------
    # Group 2B: CHANNELS - SHOPEEMART
    # ------------------------------------------------------------------
    async def _run_shopeemart_checks(
        self, snap: Dict[str, Any], include_live_channels: bool
    ) -> List[Dict[str, Any]]:
        settings = get_settings()
        sm_ch = snap["channels_by_canon"]["SHOPEEMART"]
        sm_maps = snap["mappings_by_canon_pid"]["SHOPEEMART"]
        sm_outlet_targets = snap["sm_outlet_targets"]
        outlet_shop_ids = sorted(sm_outlet_targets.keys())
        mart_shop_id = snap["sm_mart_shop_id"]
        now_ts = time.time()

        # Check #11: DB unmapped SKUs & listing blockers (description < 100 or missing image)
        unmapped_samples: List[Dict[str, Any]] = []
        unmapped_cnt = 0
        if sm_ch["is_active"]:
            for p in snap["products"]:
                if not p["is_active"]:
                    continue
                m = sm_maps.get(p["id"])
                if m is not None and not m["is_enabled"]:
                    continue
                issues: List[str] = []
                if not p["shopee_mart_item_id"]:
                    issues.append("thiếu shopee_mart_item_id")
                missing_outlets = [
                    sm_outlet_targets[osid]["store_code"]
                    for osid in outlet_shop_ids
                    if not p["shopee_items_by_shop"].get(osid)
                ]
                if missing_outlets:
                    issues.append(f"chưa publish CN {','.join(missing_outlets)}")
                if not p["image_url"]:
                    issues.append("thiếu image_url")
                if len(p["description"].strip()) < 100:
                    issues.append(f"mô tả ngắn ({len(p['description'].strip())}/100 ký tự)")
                if issues:
                    unmapped_cnt += 1
                    unmapped_samples.append({
                        "sku": p["sku"],
                        "store_code": "ALL",
                        "detail": f"{p['name']} · {', '.join(issues)}",
                    })

        # Determine valid authorized ShopeeMart shops for live checks (#10 & #12)
        valid_shops: List[str] = []
        for sid, entry in snap["sm_token_cache"].items():
            if entry.get("unlinked"):
                continue
            tok = str(entry.get("access_token") or "").strip()
            exp_ts = float(entry.get("expires_at") or 0.0)
            if tok and not tok.startswith("mock_") and exp_ts > now_ts:
                valid_shops.append(str(sid))
        valid_shops = sorted(valid_shops)

        should_call_live = (
            include_live_channels
            and getattr(settings, "SHOPEEMART_ENABLED", True)
            and snap["sm_is_configured"]
            and len(valid_shops) > 0
        )

        limit_samples: List[Dict[str, Any]] = []
        limit_crit = 0
        limit_warn = 0
        drift_samples: List[Dict[str, Any]] = []
        drift_cnt = 0
        banned_cnt = 0
        api_err_cnt = 0

        normal_ids_by_shop: Dict[str, List[int]] = {}
        banned_ids_by_shop: Dict[str, List[int]] = {}

        if should_call_live:
            for sid in valid_shops:
                st_label = (
                    sm_outlet_targets[sid]["store_code"]
                    if sid in sm_outlet_targets
                    else ("MART" if sid == mart_shop_id else sid)
                )
                try:
                    lim_resp = await shopeemart_client.get_item_limit(shop_id=sid)
                    lim_body = (lim_resp.get("response") or {}) if isinstance(lim_resp, dict) else {}
                    ic_limit = lim_body.get("item_count_limit") or {}
                    max_limit = int(
                        ic_limit.get("max_limit") or lim_body.get("max_limit") or 0
                    )

                    normal_ids: List[int] = []
                    seen_normal: Set[int] = set()
                    normal_total = 0
                    offset = 0
                    max_pages = SHOPEEMART_MAX_SCAN_ITEMS_PER_SHOP // SHOPEEMART_PAGE_SIZE
                    for _ in range(max_pages):
                        list_resp = await shopeemart_client.get_item_list(
                            shop_id=sid,
                            item_status="NORMAL",
                            offset=offset,
                            page_size=SHOPEEMART_PAGE_SIZE,
                        )
                        lb = (list_resp.get("response") or {}) if isinstance(list_resp, dict) else {}
                        if offset == 0:
                            normal_total = int(lb.get("total_count") or 0)
                        items = lb.get("item") or []
                        for it in items:
                            if isinstance(it, dict) and it.get("item_id"):
                                iid = int(it["item_id"])
                                if iid not in seen_normal:
                                    seen_normal.add(iid)
                                    normal_ids.append(iid)
                        if not lb.get("has_next_page"):
                            break
                        next_off = lb.get("next_offset")
                        if next_off is None or int(next_off) <= offset:
                            break
                        offset = int(next_off)
                        await asyncio.sleep(SHOPEEMART_API_SLEEP_SEC)

                    normal_ids_by_shop[sid] = normal_ids
                    effective_normal_count = max(normal_total, len(normal_ids))

                    unlist_resp = await shopeemart_client.get_item_list(
                        shop_id=sid, item_status="UNLIST", offset=0, page_size=1
                    )
                    unlist_total = int(((unlist_resp.get("response") or {}) if isinstance(unlist_resp, dict) else {}).get("total_count") or 0)

                    banned_resp = await shopeemart_client.get_item_list(
                        shop_id=sid, item_status="BANNED", offset=0, page_size=SHOPEEMART_PAGE_SIZE
                    )
                    banned_body = (banned_resp.get("response") or {}) if isinstance(banned_resp, dict) else {}
                    banned_total = int(banned_body.get("total_count") or 0)
                    banned_ids_by_shop[sid] = [
                        int(it["item_id"])
                        for it in (banned_body.get("item") or [])
                        if isinstance(it, dict) and it.get("item_id")
                    ]

                    if max_limit > 0:
                        ratio = effective_normal_count / max_limit
                        if ratio >= 1.0:
                            limit_crit += 1
                            limit_samples.append({
                                "sku": f"SHOP_{sid}",
                                "store_code": st_label,
                                "detail": (
                                    f"CHẠM TRẦN listing: NORMAL={effective_normal_count}/{max_limit} "
                                    f"({round(ratio * 100, 1)}%) · UNLIST={unlist_total} · BANNED={banned_total}"
                                ),
                            })
                        elif ratio >= SHOPEEMART_LIMIT_WARN_RATIO:
                            limit_warn += 1
                            limit_samples.append({
                                "sku": f"SHOP_{sid}",
                                "store_code": st_label,
                                "detail": (
                                    f"GẦN CHẠM TRẦN listing: NORMAL={effective_normal_count}/{max_limit} "
                                    f"({round(ratio * 100, 1)}%) · UNLIST={unlist_total} · BANNED={banned_total}"
                                ),
                            })
                except Exception as ex:
                    api_err_cnt += 1
                    limit_samples.append({
                        "sku": f"SHOP_{sid}",
                        "store_code": st_label,
                        "detail": f"Lỗi quét ShopeeMart limit/list shop {sid}: {str(ex)[:140]}",
                    })

            # Check #12: Live price drift & banned enabled SKUs across outlet shops
            prod_by_sku = snap["prod_by_sku"]
            prod_by_shop_iid: Dict[str, Dict[int, Dict[str, Any]]] = defaultdict(dict)
            for p in snap["products"]:
                for osid, iid in p["shopee_items_by_shop"].items():
                    try:
                        prod_by_shop_iid[str(osid)][int(iid)] = p
                    except (TypeError, ValueError):
                        continue

            for sid in valid_shops:
                if mart_shop_id and sid == mart_shop_id and len(valid_shops) > 1:
                    continue
                st_label = sm_outlet_targets[sid]["store_code"] if sid in sm_outlet_targets else sid

                for biid in banned_ids_by_shop.get(sid, []):
                    p = prod_by_shop_iid.get(sid, {}).get(biid)
                    m = sm_maps.get(p["id"]) if p else None
                    if p and p["is_active"] and sm_ch["is_active"] and (m is None or m["is_enabled"]):
                        banned_cnt += 1
                        drift_samples.append({
                            "sku": p["sku"],
                            "store_code": st_label,
                            "detail": f"{p['name']} (item_id={biid}) đang bị BANNED trên ShopeeMart dù Poppies đang bật",
                        })

                item_ids = normal_ids_by_shop.get(sid, [])[:SHOPEEMART_MAX_SCAN_ITEMS_PER_SHOP]
                for i in range(0, len(item_ids), SHOPEEMART_BASE_INFO_BATCH):
                    chunk = item_ids[i : i + SHOPEEMART_BASE_INFO_BATCH]
                    try:
                        bresp = await shopeemart_client.get_item_base_info(
                            item_id_list=chunk, shop_id=sid
                        )
                        blist = ((bresp.get("response") or {}) if isinstance(bresp, dict) else {}).get("item_list") or []
                        for b_item in blist:
                            if not isinstance(b_item, dict):
                                continue
                            iid = b_item.get("item_id")
                            sku = str(b_item.get("item_sku") or "").strip()
                            p = prod_by_sku.get(sku) if sku else None
                            if p is None and iid is not None:
                                try:
                                    p = prod_by_shop_iid.get(sid, {}).get(int(iid))
                                except (TypeError, ValueError):
                                    p = None
                            if p is None or not p["is_active"]:
                                continue
                            m = sm_maps.get(p["id"])
                            if m is not None and not m["is_enabled"]:
                                continue
                            if bool(b_item.get("has_model")):
                                continue
                            live_p = _extract_live_shopee_price(b_item)
                            if live_p is None:
                                continue
                            eff_p = int(
                                round(
                                    _resolve_effective_channel_price(
                                        p, m, sm_ch["has_partner_pricing"]
                                    )
                                )
                            )
                            if eff_p >= int(MIN_SAFE_CHANNEL_PRICE_VND) and int(round(live_p)) != eff_p:
                                drift_cnt += 1
                                drift_samples.append({
                                    "sku": p["sku"],
                                    "store_code": st_label,
                                    "detail": (
                                        f"{p['name']} (item={iid}) · ShopeeMart={int(round(live_p)):,}đ vs Poppies={eff_p:,}đ"
                                    ),
                                })
                        if i + SHOPEEMART_BASE_INFO_BATCH < len(item_ids):
                            await asyncio.sleep(SHOPEEMART_API_SLEEP_SEC)
                    except Exception as ex:
                        api_err_cnt += 1
                        drift_samples.append({
                            "sku": f"SHOP_{sid}",
                            "store_code": st_label,
                            "detail": f"Lỗi get_item_base_info shop {sid}: {str(ex)[:140]}",
                        })
                        break

        limit_total = limit_crit + limit_warn
        drift_total = drift_cnt + banned_cnt
        return [
            _make_finding(
                check_code="SHOPEEMART_OUTLET_LISTING_LIMIT",
                group="CHANNELS",
                module="SHOPEEMART",
                severity=(
                    "CRITICAL"
                    if (limit_crit > 0 or api_err_cnt > 0)
                    else ("WARNING" if limit_warn > 0 else "OK")
                ),
                title="Giới hạn số lượng listing (MPSKU) gian hàng ShopeeMart",
                summary=(
                    f"Có {limit_total} shop chạm/gần chạm trần listing (>=95% max_limit)."
                    if limit_total
                    else (
                        "Chưa thể kiểm tra live ShopeeMart (thiếu token hoặc tắt quét live)."
                        if not should_call_live
                        else f"Đã kiểm tra {len(valid_shops)} shop ShopeeMart — còn dư hạn mức listing."
                    )
                ),
                affected_count=limit_total + api_err_cnt,
                samples=limit_samples,
                recommendation="Dọn các mặt hàng UNLIST/cũ không kinh doanh hoặc xin Shopee mở rộng hạn mức outlet.",
            ),
            _make_finding(
                check_code="SHOPEEMART_UNMAPPED_AND_BLOCKERS",
                group="CHANNELS",
                module="SHOPEEMART",
                severity="WARNING" if unmapped_cnt > 0 else "OK",
                title="SKU ShopeeMart chưa publish đủ chi nhánh hoặc thiếu mô tả/ảnh",
                summary=(
                    f"Phát hiện {unmapped_cnt} SKU bật bán ShopeeMart chưa publish đủ hoặc thiếu mô tả >=100 ký tự / ảnh."
                    if unmapped_cnt
                    else "Toàn bộ SKU bật bán ShopeeMart đều đủ mapping, ảnh và mô tả >=100 ký tự."
                ),
                affected_count=unmapped_cnt,
                samples=unmapped_samples,
                recommendation="Kiểm tra mô tả, ảnh trên Poppies và đồng bộ publish SKU lên các outlet còn trống hạn mức.",
            ),
            _make_finding(
                check_code="SHOPEEMART_LIVE_PRICE_AND_STATUS_DRIFT",
                group="CHANNELS",
                module="SHOPEEMART",
                severity=(
                    "CRITICAL"
                    if (drift_cnt >= 10 or banned_cnt > 0)
                    else ("WARNING" if (drift_cnt > 0 or api_err_cnt > 0) else "OK")
                ),
                title="Lệch giá bán live hoặc sản phẩm bị BANNED trên ShopeeMart",
                summary=(
                    f"Phát hiện {drift_cnt} SKU lệch giá live ShopeeMart và {banned_cnt} SKU bị BANNED."
                    if drift_total
                    else (
                        "Bỏ qua đối soát giá live ShopeeMart."
                        if not should_call_live
                        else "Giá và trạng thái NORMAL trên ShopeeMart khớp Poppies SSOT."
                    )
                ),
                affected_count=drift_total,
                samples=drift_samples,
                recommendation="Chạy đồng bộ giá ShopeeMart outlet cho các SKU lệch và xử lý vi phạm với SKU BANNED.",
            ),
        ]

    # ------------------------------------------------------------------
    # Group 2C: CHANNELS - GRABMART
    # ------------------------------------------------------------------
    def _run_grabmart_checks(self, snap: Dict[str, Any]) -> List[Dict[str, Any]]:
        grab_ch = snap["channels_by_canon"]["GRAB"]
        grab_maps = snap["mappings_by_canon_pid"]["GRAB"]
        inv_by_store_pid = {
            (inv["store_id"], inv["product_id"]): inv for inv in snap["inventories"]
        }

        cap_samples: List[Dict[str, Any]] = []
        dropped_enabled_cnt = 0
        warn_subcats_seen: Set[str] = set()

        blocker_samples: List[Dict[str, Any]] = []
        blocker_cnt = 0

        if grab_ch["is_active"]:
            active_products = [p for p in snap["products"] if p["is_active"]]

            # Catalog blockers per enabled GrabMart SKU (missing real photo / invalid price)
            for p in active_products:
                m = grab_maps.get(p["id"])
                is_enabled = m["is_enabled"] if m is not None else True
                if not is_enabled:
                    continue
                eff_p = _resolve_effective_channel_price(
                    p, m, grab_ch["has_partner_pricing"]
                )
                issues: List[str] = []
                if not p["image_url"]:
                    issues.append("thiếu ảnh thật (đang dùng ảnh placeholder)")
                if eff_p < MIN_SAFE_CHANNEL_PRICE_VND:
                    issues.append(f"giá < 1.000đ ({eff_p:,.0f}đ)")
                if issues:
                    blocker_cnt += 1
                    blocker_samples.append({
                        "sku": p["sku"],
                        "store_code": "GRAB",
                        "detail": f"{p['name']} · {', '.join(issues)}",
                    })

            # Simulate exact GrabMart per-store 1,400/subcategory cap
            for st_id, st_info in snap["stores"].items():
                def _sort_key(prod: Dict[str, Any]):
                    m = grab_maps.get(prod["id"])
                    is_en = m["is_enabled"] if m is not None else True
                    inv = inv_by_store_pid.get((st_id, prod["id"]))
                    sellable = (
                        compute_channel_sellable_stock(
                            inv["available_stock"], prod["conversion_rate"]
                        )
                        if (inv and not inv["is_out_of_stock"])
                        else 0
                    )
                    return (
                        0 if is_en else 1,
                        0 if prod["image_url"] else 1,
                        0 if sellable >= 1 else 1,
                        prod["sku"],
                    )

                subcat_counts: Dict[str, int] = defaultdict(int)
                enabled_subcat_counts: Dict[str, int] = defaultdict(int)
                for p in sorted(active_products, key=_sort_key):
                    m = grab_maps.get(p["id"])
                    is_en = m["is_enabled"] if m is not None else True
                    eff_p = int(
                        round(
                            _resolve_effective_channel_price(
                                p, m, grab_ch["has_partner_pricing"]
                            )
                        )
                    )
                    if eff_p < int(MIN_SAFE_CHANNEL_PRICE_VND):
                        continue
                    cat_map = _resolve_grab_category(p["category_code"], p.get("name"))
                    sub_id = cat_map["sub_id"]
                    cur = subcat_counts[sub_id]
                    if cur >= GRABMART_SUBCATEGORY_CAP:
                        if is_en:
                            dropped_enabled_cnt += 1
                            cap_samples.append({
                                "sku": p["sku"],
                                "store_code": st_info["code"],
                                "detail": (
                                    f"{p['name']} bị rớt khỏi nhóm '{cat_map['sub_name']}' "
                                    f"do vượt trần {GRABMART_SUBCATEGORY_CAP} món"
                                ),
                            })
                        continue
                    subcat_counts[sub_id] = cur + 1
                    if is_en:
                        enabled_cur = enabled_subcat_counts[sub_id] + 1
                        enabled_subcat_counts[sub_id] = enabled_cur
                        if enabled_cur >= GRABMART_SUBCATEGORY_WARN:
                            warn_subcats_seen.add(f"{st_info['code']}:{cat_map['sub_name']}")

                for sub_id, cnt in enabled_subcat_counts.items():
                    if cnt >= GRABMART_SUBCATEGORY_WARN and dropped_enabled_cnt == 0:
                        cap_samples.append({
                            "sku": sub_id,
                            "store_code": st_info["code"],
                            "detail": (
                                f"Nhóm Grab {sub_id} đạt {cnt}/{GRABMART_SUBCATEGORY_CAP} món bật bán "
                                f"({round(cnt * 100 / GRABMART_SUBCATEGORY_CAP, 1)}%)"
                            ),
                        })

        stuck_orders = snap["stuck_grab_orders"]
        combined_blockers = blocker_cnt + len(stuck_orders)
        cap_severity = (
            "CRITICAL"
            if dropped_enabled_cnt > 0
            else ("WARNING" if warn_subcats_seen else "OK")
        )
        blocker_severity = (
            "CRITICAL"
            if len(stuck_orders) >= 5
            else ("WARNING" if combined_blockers > 0 else "OK")
        )

        return [
            _make_finding(
                check_code="GRABMART_CATEGORY_CAP_OVERFLOW",
                group="CHANNELS",
                module="GRABMART",
                severity=cap_severity,
                title="Tràn giới hạn 1.400 món/nhóm danh mục trên GrabMart",
                summary=(
                    f"Có {dropped_enabled_cnt} lượt SKU đang bật GrabMart bị rớt khỏi menu do nhóm vượt 1.400 món."
                    if dropped_enabled_cnt > 0
                    else (
                        f"Có {len(warn_subcats_seen)} nhóm/CN đạt >=90% trần 1.400 món."
                        if warn_subcats_seen
                        else "Chưa có nhóm GrabMart nào chạm ngưỡng 90% trần 1.400 món."
                    )
                ),
                affected_count=dropped_enabled_cnt if dropped_enabled_cnt > 0 else len(warn_subcats_seen),
                samples=cap_samples,
                recommendation="Phân loại thêm category_code chuẩn hoặc tắt các SKU không bán trên GrabMart.",
            ),
            _make_finding(
                check_code="GRABMART_CATALOG_BLOCKERS_AND_ORDERS",
                group="CHANNELS",
                module="GRABMART",
                severity=blocker_severity,
                title="SKU thiếu ảnh / giá lỗi hoặc đơn GrabMart treo quá 4 giờ",
                summary=(
                    f"{blocker_cnt} SKU bật bán thiếu ảnh/lỗi giá; {len(stuck_orders)} đơn Grab treo >4h."
                    if combined_blockers > 0
                    else "Catalog GrabMart đủ ảnh/giá và không có đơn treo quá 4 giờ."
                ),
                affected_count=combined_blockers,
                samples=stuck_orders + blocker_samples,
                recommendation="Đối soát các đơn Grab treo >4h và bổ sung image_url cho SKU đang bật bán.",
            ),
        ]

    # ------------------------------------------------------------------
    # Group 3: INVENTORY
    # ------------------------------------------------------------------
    def _run_inventory_checks(
        self, snap: Dict[str, Any], now_utc: datetime
    ) -> List[Dict[str, Any]]:
        cutoff = now_utc - timedelta(hours=STALE_HOURS)
        invs_by_store: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for inv in snap["inventories"]:
            invs_by_store[inv["store_id"]].append(inv)

        stale_samples: List[Dict[str, Any]] = []
        stale_crit = 0
        stale_warn = 0
        for st_id, st_info in snap["stores"].items():
            s_invs = invs_by_store.get(st_id, [])
            if not s_invs:
                stale_crit += 1
                stale_samples.append({
                    "sku": "STORE",
                    "store_code": st_info["code"],
                    "detail": f"CN {st_info['code']} chưa có bản ghi StoreInventory nào",
                })
                continue
            ts_list = [i["last_synced_at"] for i in s_invs if i["last_synced_at"] is not None]
            latest = max(ts_list) if ts_list else None
            if latest is None or latest < cutoff:
                stale_crit += 1
                stale_samples.append({
                    "sku": "STORE",
                    "store_code": st_info["code"],
                    "detail": (
                        f"CN {st_info['code']} đồng bộ tồn gần nhất lúc "
                        f"{latest.isoformat() if latest else 'chưa bao giờ'} (>24h)"
                    ),
                })

        stuck_samples: List[Dict[str, Any]] = []
        stuck_cnt = 0
        neg_res_found = False
        open_reserved = snap["open_reserved_by_store_sku"]
        for inv in snap["inventories"]:
            res_qty = inv["reserved_stock"]
            expected = open_reserved.get((inv["store_id"], inv["sku"]), 0.0)
            if res_qty < -0.001:
                stuck_cnt += 1
                neg_res_found = True
                stuck_samples.append({
                    "sku": inv["sku"],
                    "store_code": inv["store_code"],
                    "detail": f"reserved_stock âm ({res_qty:g}), đơn mở đang giữ={expected:g}",
                })
            elif res_qty > expected + 0.001:
                stuck_cnt += 1
                stuck_samples.append({
                    "sku": inv["sku"],
                    "store_code": inv["store_code"],
                    "detail": (
                        f"reserved_stock={res_qty:g} nhưng tổng giữ của đơn chưa kết thúc={expected:g} "
                        f"(dư giữ ảo {res_qty - expected:g})"
                    ),
                })

        neg_samples: List[Dict[str, Any]] = []
        neg_cnt = 0
        for inv in snap["inventories"]:
            if inv["total_stock"] < 0 or inv["available_stock"] < 0:
                neg_cnt += 1
                neg_samples.append({
                    "sku": inv["sku"],
                    "store_code": inv["store_code"],
                    "detail": (
                        f"total_stock={inv['total_stock']:g}, available_stock={inv['available_stock']:g}"
                    ),
                })

        return [
            _make_finding(
                check_code="INVENTORY_STALE_SYNC",
                group="INVENTORY",
                module="INVENTORY",
                severity=(
                    "CRITICAL"
                    if stale_crit > 0
                    else ("WARNING" if stale_warn > 0 else "OK")
                ),
                title="Đồng bộ tồn kho chi nhánh bị cũ (>24h)",
                summary=(
                    f"Phát hiện {stale_crit + stale_warn} cảnh báo tồn kho cũ >24h tại các chi nhánh."
                    if (stale_crit + stale_warn)
                    else f"Tồn kho tại cả {len(snap['stores'])} chi nhánh đều mới trong vòng 24h."
                ),
                affected_count=stale_crit + stale_warn,
                samples=stale_samples,
                recommendation="Kiểm tra PoppiesSyncWorker và kết nối CTTK / Kho ERP.",
            ),
            _make_finding(
                check_code="INVENTORY_STUCK_RESERVATION",
                group="INVENTORY",
                module="INVENTORY",
                severity=(
                    "CRITICAL"
                    if (stuck_cnt >= 10 or neg_res_found)
                    else ("WARNING" if stuck_cnt > 0 else "OK")
                ),
                title="Tồn kho giữ chỗ (reserved_stock) bị kẹt ảo",
                summary=(
                    f"Có {stuck_cnt} cặp SKU/CN có reserved_stock lệch so với đơn hàng đang mở."
                    if stuck_cnt
                    else "reserved_stock khớp 100% với các đơn hàng đang mở."
                ),
                affected_count=stuck_cnt,
                samples=stuck_samples,
                recommendation="Đối soát lịch sử giữ/trả tồn để giải phóng reserved_stock kẹt ảo.",
            ),
            _make_finding(
                check_code="INVENTORY_NEGATIVE_STOCK",
                group="INVENTORY",
                module="INVENTORY",
                severity="WARNING" if neg_cnt > 0 else "OK",
                title="Tồn kho âm (total_stock hoặc available_stock < 0)",
                summary=(
                    f"Phát hiện {neg_cnt} bản ghi tồn kho đang có số âm."
                    if neg_cnt
                    else "Không có bản ghi tồn kho bị âm."
                ),
                affected_count=neg_cnt,
                samples=neg_samples,
                recommendation="Kiểm tra tồn CTTK thực tế và lịch sử trừ tồn đơn hàng.",
            ),
        ]

    # ------------------------------------------------------------------
    # Group 4: INTEGRATIONS
    # ------------------------------------------------------------------
    def _run_integration_checks(
        self, snap: Dict[str, Any], now_utc: datetime
    ) -> List[Dict[str, Any]]:
        now_ts = time.time()
        settings = get_settings()
        token_samples: List[Dict[str, Any]] = []
        tok_crit = 0
        tok_warn = 0

        if getattr(settings, "SHOPEEMART_ENABLED", True):
            tcache = snap["sm_token_cache"]
            expected_shops: Dict[str, str] = {}
            if snap["sm_mart_shop_id"]:
                expected_shops[snap["sm_mart_shop_id"]] = "MART"
            elif snap["sm_default_shop_id"]:
                expected_shops[snap["sm_default_shop_id"]] = "MART"
            for osid, oinfo in snap["sm_outlet_targets"].items():
                expected_shops[osid] = oinfo["store_code"]
            for sid in tcache:
                if sid not in expected_shops:
                    expected_shops[sid] = sid

            if snap["sm_is_configured"] and not expected_shops:
                tok_crit += 1
                token_samples.append({
                    "sku": "OAUTH",
                    "store_code": "SHOPEEMART",
                    "detail": "Chưa có shop ShopeeMart nào được cấu hình hoặc ủy quyền OAuth.",
                })
            else:
                for sid, label in sorted(expected_shops.items()):
                    entry = tcache.get(sid)
                    if not entry:
                        if snap["sm_is_configured"]:
                            tok_crit += 1
                            token_samples.append({
                                "sku": sid,
                                "store_code": label,
                                "detail": f"Shop {sid} ({label}) chưa có OAuth token trong cache/DB.",
                            })
                        continue
                    if entry.get("unlinked"):
                        tok_crit += 1
                        token_samples.append({
                            "sku": sid,
                            "store_code": label,
                            "detail": f"Shop {sid} ({label}) đang ở trạng thái unlinked (mất kết nối).",
                        })
                        continue
                    exp_ts = float(entry.get("expires_at") or 0.0)
                    tok_str = str(entry.get("access_token") or "").strip()
                    rt_str = str(entry.get("refresh_token") or "").strip()
                    if not tok_str or exp_ts <= now_ts:
                        tok_crit += 1
                        token_samples.append({
                            "sku": sid,
                            "store_code": label,
                            "detail": f"Access token shop {sid} ({label}) đã hết hạn.",
                        })
                    elif (exp_ts - now_ts) < 1800 or not rt_str:
                        rem_sec = max(0.0, exp_ts - now_ts)
                        rem_label = (
                            f"~{int(round(rem_sec / 60.0))} phút"
                            if rem_sec < 3600
                            else f"~{round(rem_sec / 3600.0, 1)}h"
                        )
                        tok_warn += 1
                        token_samples.append({
                            "sku": sid,
                            "store_code": label,
                            "detail": (
                                f"Token shop {sid} ({label}) còn {rem_label}"
                                + (" (thiếu refresh_token)" if not rt_str else "")
                            ),
                        })

        poppies_samples: List[Dict[str, Any]] = []
        poppies_stale = 0
        cutoff = now_utc - timedelta(hours=STALE_HOURS)
        for canon in ("STORE", "GRAB", "SHOPEEFOOD", "SHOPEEMART"):
            ch_info = snap["channels_by_canon"][canon]
            if not ch_info["present"] or not ch_info["is_active"]:
                continue
            raw_at = ch_info.get("last_snapshot_at")
            dt: Optional[datetime] = None
            if isinstance(raw_at, str) and raw_at.strip():
                try:
                    dt = _as_utc(datetime.fromisoformat(raw_at.replace("Z", "+00:00")))
                except Exception:
                    dt = None
            if dt is None or dt < cutoff:
                poppies_stale += 1
                poppies_samples.append({
                    "sku": canon,
                    "store_code": "POPPIES",
                    "detail": (
                        f"Kênh {canon} có last_snapshot_at="
                        f"{dt.isoformat() if dt else 'chưa có'} (>24h)"
                    ),
                })

        aging = snap["aging_incidents"]
        aging_crit = sum(1 for x in aging if x["severity"] == ErrorSeverity.CRITICAL.value)
        aging_samples = [
            {
                "sku": x["error_code"],
                "store_code": x["module"],
                "detail": (
                    f"[{x['severity']}] xảy ra cuối lúc "
                    f"{x['last_occurred_at'].isoformat() if x['last_occurred_at'] else '--'}: {x['message']}"
                ),
            }
            for x in aging[:MAX_SAMPLES_PER_CHECK]
        ]

        integration_findings = [
            _make_finding(
                check_code="SHOPEEMART_TOKEN_HEALTH",
                group="INTEGRATIONS",
                module="SHOPEEMART",
                severity=(
                    "CRITICAL"
                    if tok_crit > 0
                    else ("WARNING" if tok_warn > 0 else "OK")
                ),
                title="Sức khỏe OAuth token các gian hàng ShopeeMart",
                summary=(
                    f"Phát hiện {tok_crit + tok_warn} cảnh báo OAuth token ShopeeMart."
                    if (tok_crit + tok_warn)
                    else "OAuth token các gian hàng ShopeeMart đang hoạt động bình thường."
                ),
                affected_count=tok_crit + tok_warn,
                samples=token_samples,
                recommendation="Cấp quyền OAuth lại tại Quản Trị Đa Kênh nếu shop bị unlinked hoặc hết hạn.",
            ),
            _make_finding(
                check_code="POPPIES_SNAPSHOT_STALE",
                group="INTEGRATIONS",
                module="POPPIES",
                severity="CRITICAL" if poppies_stale > 0 else "OK",
                title="Độ mới snapshot bảng giá từ Poppies SSOT (>24h)",
                summary=(
                    f"Có {poppies_stale} kênh hoạt động chưa nhận được snapshot giá Poppies >24h."
                    if poppies_stale
                    else "Snapshot giá Poppies cho các kênh chính đều cập nhật trong 24h."
                ),
                affected_count=poppies_stale,
                samples=poppies_samples,
                recommendation="Kiểm tra PoppiesSyncWorker và kết nối tới Poppies API gateway.",
            ),
            _make_finding(
                check_code="OPEN_INCIDENTS_AGING",
                group="INTEGRATIONS",
                module="SYSTEM",
                severity=(
                    "CRITICAL"
                    if (aging_crit > 0 or len(aging) >= 10)
                    else ("WARNING" if aging else "OK")
                ),
                title="Sự cố CRITICAL/ERROR mở tồn đọng quá 24 giờ",
                summary=(
                    f"Còn {len(aging)} sự cố CRITICAL/ERROR chưa xử lý tồn đọng >24h ({aging_crit} CRITICAL)."
                    if aging
                    else "Không có sự cố hệ thống CRITICAL/ERROR tồn đọng quá 24h."
                ),
                affected_count=len(aging),
                samples=aging_samples,
                recommendation="Rà soát và đóng hoặc xử lý triệt để các sự cố quá 24h trong Nhật Ký Sự Cố.",
            ),
        ]

        haravan_inv = snap.get("haravan_inventory") or {}
        if haravan_inv.get("has_setting") or int(haravan_inv.get("total_mappings") or 0) > 0:
            integration_findings.append(
                self._build_haravan_inventory_finding(haravan_inv, now_utc)
            )

        shopee_mall = snap.get("shopee_mall") or {}
        if shopee_mall.get("has_setting") or int(shopee_mall.get("total_mappings") or 0) > 0:
            integration_findings.append(self._build_shopee_mall_finding(shopee_mall))

        return integration_findings

    # ------------------------------------------------------------------
    # Phase 3: Persistence, Incident Logs Sync & Retention Prune
    # ------------------------------------------------------------------
    async def _persist_results(
        self,
        *,
        report_id: str,
        audit_date: str,
        trigger_type: str,
        started_at: datetime,
        findings: List[Dict[str, Any]],
        summary_json: Dict[str, Any],
    ) -> DailyAuditReport:
        completed_at = datetime.now(timezone.utc)
        duration_sec = round(max(0.0, (completed_at - started_at).total_seconds()), 2)

        total_checks = len(findings)
        critical_checks = sum(1 for f in findings if f["severity"] == "CRITICAL")
        warning_checks = sum(1 for f in findings if f["severity"] == "WARNING")
        passed_checks = sum(1 for f in findings if f["severity"] == "OK")
        total_anomalies = sum(
            int(f.get("affected_count") or 0)
            for f in findings
            if f["severity"] in ("CRITICAL", "WARNING")
        )
        overall_status = (
            "CRITICAL"
            if critical_checks > 0
            else ("WARNING" if warning_checks > 0 else "HEALTHY")
        )

        async with AsyncSessionLocal() as db:
            report = (
                await db.execute(
                    select(DailyAuditReport).where(DailyAuditReport.id == report_id)
                )
            ).scalar_one()
            report.status = "COMPLETED"
            report.overall_status = overall_status
            report.completed_at = completed_at
            report.duration_seconds = duration_sec
            report.total_checks = total_checks
            report.passed_checks = passed_checks
            report.warning_checks = warning_checks
            report.critical_checks = critical_checks
            report.total_anomalies = total_anomalies
            report.summary_json = summary_json
            report.findings_json = findings
            report.error_message = None
            await db.commit()
            await db.refresh(report)

            for f in findings:
                code = f"DAILY_AUDIT_{f['check_code']}"
                if f["severity"] in ("CRITICAL", "WARNING"):
                    sev = (
                        ErrorSeverity.CRITICAL
                        if f["severity"] == "CRITICAL"
                        else ErrorSeverity.WARNING
                    )
                    incident_msg = f"[Rà soát {audit_date}] {f['title']}: {f['summary']}"
                    incident_payload = {
                        "report_id": report_id,
                        "audit_date": audit_date,
                        "check_code": f["check_code"],
                        "group": f["group"],
                        "affected_count": f["affected_count"],
                        "recommendation": f["recommendation"],
                        "samples": (f.get("samples") or [])[:MAX_INCIDENT_SAMPLES],
                    }
                    existing_rows = (
                        await db.execute(
                            select(OperationalErrorLog)
                            .where(
                                OperationalErrorLog.module == f["module"].upper(),
                                OperationalErrorLog.error_code == code,
                                OperationalErrorLog.resolution_status.in_(
                                    [ErrorStatus.OPEN.value, ErrorStatus.INVESTIGATING.value]
                                ),
                            )
                            .order_by(desc(OperationalErrorLog.last_occurred_at))
                        )
                    ).scalars().all()
                    if existing_rows:
                        existing = existing_rows[0]
                        existing.severity = sev.value
                        existing.message = incident_msg
                        existing.http_method = trigger_type
                        existing.request_payload = incident_payload
                        existing.last_occurred_at = completed_at
                        existing.occurrence_count = int(existing.occurrence_count or 1) + 1
                        flag_modified(existing, "request_payload")
                        for dup in existing_rows[1:]:
                            dup.resolution_status = ErrorStatus.RESOLVED.value
                            dup.resolved_by = "AUTO_DEDUP"
                            dup.resolved_at = completed_at
                            dup.resolution_notes = (
                                f"Đã gộp vào sự cố rà soát mới nhất #{str(existing.id)[:8]}."
                            )
                        await db.commit()
                    else:
                        await error_service.log_error(
                            db=db,
                            error_code=code,
                            message=incident_msg,
                            severity=sev,
                            module=f["module"],
                            endpoint="worker:daily_audit_worker",
                            http_method=trigger_type,
                            request_payload=incident_payload,
                        )
                else:
                    await error_service.auto_resolve_by_code(
                        db=db,
                        module=f["module"],
                        error_code=code,
                        resolution_notes=(
                            f"Bản rà soát ngày {audit_date} (#{report_id[:8]}) xác nhận hết bất thường."
                        ),
                    )

            retention_days = max(
                7, int(getattr(get_settings(), "DAILY_AUDIT_RETENTION_DAYS", 90) or 90)
            )
            prune_cutoff = completed_at - timedelta(days=retention_days)
            await db.execute(
                delete(DailyAuditReport)
                .where(DailyAuditReport.started_at < prune_cutoff)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            return report

    async def _mark_failed(
        self, report_id: str, started_at: datetime, err_msg: str, stack: str
    ) -> None:
        now_utc = datetime.now(timezone.utc)
        try:
            async with AsyncSessionLocal() as db:
                row = (
                    await db.execute(
                        select(DailyAuditReport).where(DailyAuditReport.id == report_id)
                    )
                ).scalar_one_or_none()
                if row is not None:
                    row.status = "FAILED"
                    row.overall_status = "ERROR"
                    row.completed_at = now_utc
                    row.duration_seconds = round(
                        max(0.0, (now_utc - started_at).total_seconds()), 2
                    )
                    row.error_message = err_msg[:2000]
                    await db.commit()
        except Exception as persist_ex:
            logger.error(f"Could not mark DailyAuditReport {report_id} FAILED: {persist_ex}")

        await error_service.report_worker_failure(
            module="SYSTEM",
            worker_name="daily_audit_worker",
            error_code="DAILY_AUDIT_EXECUTION_FAILED",
            error_message=f"Lỗi chạy Daily Audit #{report_id[:8]}: {err_msg}",
            consecutive_failures=1,
            stack_trace=stack,
        )

    async def run_full_audit(
        self,
        *,
        trigger_type: str = "MANUAL",
        triggered_by: Optional[str] = None,
        report_id: Optional[str] = None,
        include_live_channels: bool = True,
    ) -> Dict[str, Any]:
        """Run the full 3-phase read-only anomaly audit safely with short DB sessions."""
        started_at = datetime.now(timezone.utc)
        active_id, audit_date, skip_reason, running_id = await self._acquire_or_create_run(
            trigger_type=trigger_type,
            triggered_by=triggered_by,
            report_id=report_id,
        )
        if skip_reason:
            return {
                "success": True,
                "skipped": True,
                "reason": skip_reason,
                "running_report_id": running_id,
            }

        assert active_id is not None and audit_date is not None
        try:
            now_utc = datetime.now(timezone.utc)
            snap = await self._load_db_snapshot(now_utc)

            findings: List[Dict[str, Any]] = []
            findings.extend(self._run_pricing_checks(snap))
            findings.extend(await self._run_shopeefood_checks(snap, include_live_channels))
            findings.extend(await self._run_shopeemart_checks(snap, include_live_channels))
            findings.extend(self._run_grabmart_checks(snap))
            findings.extend(self._run_inventory_checks(snap, now_utc))
            findings.extend(self._run_integration_checks(snap, now_utc))

            groups_summary: Dict[str, Dict[str, int]] = {}
            for grp in ("PRICING", "CHANNELS", "INVENTORY", "INTEGRATIONS"):
                grp_items = [f for f in findings if f["group"] == grp]
                groups_summary[grp] = {
                    "total_checks": len(grp_items),
                    "passed": sum(1 for f in grp_items if f["severity"] == "OK"),
                    "warning": sum(1 for f in grp_items if f["severity"] == "WARNING"),
                    "critical": sum(1 for f in grp_items if f["severity"] == "CRITICAL"),
                    "anomalies": sum(
                        int(f.get("affected_count") or 0)
                        for f in grp_items
                        if f["severity"] in ("WARNING", "CRITICAL")
                    ),
                }

            summary_json = {
                "groups": groups_summary,
                "catalog_stats": {
                    "total_products": len(snap["products"]),
                    "active_products": sum(1 for p in snap["products"] if p["is_active"]),
                    "delivery_stores": len(snap["stores"]),
                    "store_inventories": len(snap["inventories"]),
                    "live_channels_scanned": bool(include_live_channels),
                },
            }

            report = await self._persist_results(
                report_id=active_id,
                audit_date=audit_date,
                trigger_type=str(trigger_type or "MANUAL").upper(),
                started_at=started_at,
                findings=findings,
                summary_json=summary_json,
            )
            return {
                "success": True,
                "skipped": False,
                "report_id": str(report.id),
                "audit_date": report.audit_date,
                "status": report.status,
                "overall_status": report.overall_status,
                "duration_seconds": report.duration_seconds,
                "total_checks": report.total_checks,
                "passed_checks": report.passed_checks,
                "warning_checks": report.warning_checks,
                "critical_checks": report.critical_checks,
                "total_anomalies": report.total_anomalies,
            }
        except Exception as ex:
            import traceback

            logger.error(f"DailyAnomalyAuditService failed (report={active_id}): {ex}")
            await self._mark_failed(active_id, started_at, str(ex), traceback.format_exc())
            return {
                "success": False,
                "skipped": False,
                "report_id": active_id,
                "error": str(ex),
            }

    # ------------------------------------------------------------------
    # Query & Export helpers
    # ------------------------------------------------------------------
    async def list_reports(
        self, db: AsyncSession, page: int = 1, page_size: int = 20
    ) -> Tuple[List[DailyAuditReport], int]:
        total = int(
            (await db.execute(select(func.count(DailyAuditReport.id)))).scalar() or 0
        )
        offset = (max(1, page) - 1) * page_size
        rows = (
            await db.execute(
                select(DailyAuditReport)
                .order_by(desc(DailyAuditReport.started_at))
                .offset(offset)
                .limit(page_size)
            )
        ).scalars().all()
        return list(rows), total

    async def get_latest_report(self, db: AsyncSession) -> Optional[DailyAuditReport]:
        return (
            await db.execute(
                select(DailyAuditReport)
                .order_by(desc(DailyAuditReport.started_at))
                .limit(1)
            )
        ).scalars().first()

    async def get_report_by_id(
        self, db: AsyncSession, report_id: str
    ) -> Optional[DailyAuditReport]:
        return (
            await db.execute(
                select(DailyAuditReport).where(DailyAuditReport.id == report_id)
            )
        ).scalar_one_or_none()

    async def get_active_running_id(self, db: AsyncSession) -> Optional[str]:
        active = await self._get_active_running(db, datetime.now(timezone.utc))
        return str(active.id) if active is not None else None

    @staticmethod
    def export_report_to_csv(report: DailyAuditReport) -> str:
        """Export all findings and sample rows as UTF-8 BOM CSV for Excel."""
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow([
            "report_id",
            "audit_date",
            "group",
            "module",
            "check_code",
            "severity",
            "title",
            "affected_count",
            "summary",
            "sku",
            "store_code",
            "sample_detail",
            "recommendation",
        ])
        for f in report.findings_json or []:
            samples = f.get("samples") or []
            if not samples:
                writer.writerow([
                    report.id,
                    report.audit_date,
                    f.get("group", ""),
                    f.get("module", ""),
                    f.get("check_code", ""),
                    f.get("severity", ""),
                    f.get("title", ""),
                    f.get("affected_count", 0),
                    f.get("summary", ""),
                    "",
                    "",
                    "",
                    f.get("recommendation", ""),
                ])
            else:
                for s in samples:
                    writer.writerow([
                        report.id,
                        report.audit_date,
                        f.get("group", ""),
                        f.get("module", ""),
                        f.get("check_code", ""),
                        f.get("severity", ""),
                        f.get("title", ""),
                        f.get("affected_count", 0),
                        f.get("summary", ""),
                        s.get("sku", ""),
                        s.get("store_code", ""),
                        s.get("detail", ""),
                        f.get("recommendation", ""),
                    ])
        return buf.getvalue()


daily_audit_service = DailyAnomalyAuditService()
