"""
Haravan Inventory Sync Service (Arito Direct SQL Server / UMP -> Haravan Website).

Computes sellable website inventory per SKU across configured physical branches:
- Source on-hand stock: Arito ERP `dbo.cttk` (read-only direct SQL Server, FAIL-CLOSED)
  or fallback UMP PostgreSQL `store_inventories.total_stock`.
- Deducts UMP `reserved_stock` and `safety_stock` per branch via `InventoryService.compute_available_stock`.
- Converts base-unit stock to sellable packs via `compute_channel_sellable_stock(avail, conversion_rate)`.
- Enforces Poppies ERP `WEB` channel publish governance and `Product.is_active`.
- Fans out 1 SKU -> N published Haravan variants (bilingual VI + EN support).
- Defaults to Dry-Run (`auto_sync_enabled=False`) with explicit Canary override (`dry_run=False`).
- Isolates HTTP 422 batch failures via binary-split recursion and quarantines only offending variants.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import logging
import math
import os
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import String, case, cast, desc, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.core.exceptions import ValidationError
from app.models.channel import Channel
from app.models.haravan_inventory import (
    HaravanInventorySyncSetting,
    HaravanVariantMapping,
)
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity
from app.models.product import ChannelProductMapping, Product
from app.models.store import Store
from app.models.sync_log import SyncLog
from app.modules.haravan.client import HaravanAPIError, HaravanClient
from app.services.arito_sql_client import AritoSQLClient, AritoSQLError
from app.services.error_service import error_service
from app.services.inventory_service import InventoryService
from app.services.poppies_channel_push import (
    compute_channel_sellable_stock,
    normalize_conversion_rate,
)
from app.services.poppies_channels import get_channel_family_codes
from app.services.poppies_kit_service import (
    compute_kit_component_stock,
    get_kit_metadata,
    is_kit_expired,
    is_marketplace_blocked_kit,
    is_so_kit_sku,
)

logger = logging.getLogger("naman_portal.haravan.inventory_sync")

DEFAULT_SOURCE_STORE_CODES: List[str] = ["10001", "10004", "10005", "10006", "10008"]
VALID_STOCK_SOURCES: Tuple[str, ...] = ("ARITO_DIRECT", "UMP_POSTGRES")
HARAVAN_INVENTORY_SYNC_TYPE = "HARAVAN_INVENTORY_SYNC"
HARAVAN_INVENTORY_ADVISORY_LOCK_KEY = 20261207
ARITO_SQL_DIRECT_FILTER_SKU_THRESHOLD = 50


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _serialize_dt(dt: Optional[datetime]) -> Optional[str]:
    utc_dt = _as_utc(dt)
    return utc_dt.isoformat() if utc_dt is not None else None


def _parse_haravan_dt(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        cleaned = raw.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        return _as_utc(dt)
    except Exception:
        return None


def _clean_str_list(values: Optional[Iterable[Any]]) -> List[str]:
    if values is None:
        return []
    seen: Set[str] = set()
    cleaned: List[str] = []
    for raw in values:
        val = str(raw or "").strip()
        if val and val != "UNKNOWN" and val not in seen:
            seen.add(val)
            cleaned.append(val)
    return cleaned


def _extract_haravan_qty(
    row: Optional[Dict[str, Any]],
    fallback: Optional[int] = None,
) -> Optional[int]:
    """Extract numeric available/onhand quantity from a Haravan inventory_location row."""
    if isinstance(row, dict):
        for key in ("qty_available", "qty_onhand", "available"):
            val = row.get(key)
            if val is not None and not isinstance(val, bool):
                try:
                    num = float(val)
                    if math.isfinite(num):
                        return int(round(num))
                except (TypeError, ValueError):
                    continue
    return fallback


def _serialize_setting(setting: HaravanInventorySyncSetting) -> Dict[str, Any]:
    raw_codes = setting.source_store_codes if isinstance(setting.source_store_codes, list) else []
    codes = _clean_str_list(raw_codes) or list(DEFAULT_SOURCE_STORE_CODES)
    return {
        "id": str(setting.id),
        "auto_sync_enabled": bool(setting.auto_sync_enabled),
        "stock_source": str(setting.stock_source or "ARITO_DIRECT"),
        "location_id": int(setting.location_id),
        "location_name": str(setting.location_name or ""),
        "source_store_codes": codes,
        "batch_size": int(setting.batch_size),
        "interval_seconds": int(setting.interval_seconds),
        "full_reconcile_hours": int(setting.full_reconcile_hours),
        "last_catalog_sync_at": _serialize_dt(setting.last_catalog_sync_at),
        "last_stock_sync_at": _serialize_dt(setting.last_stock_sync_at),
        "last_full_reconcile_at": _serialize_dt(setting.last_full_reconcile_at),
        "last_error": setting.last_error,
        "updated_by": setting.updated_by,
        "created_at": _serialize_dt(getattr(setting, "created_at", None)),
        "updated_at": _serialize_dt(getattr(setting, "updated_at", None)),
    }


def _serialize_sync_log(log: SyncLog) -> Dict[str, Any]:
    return {
        "id": str(log.id),
        "channel_code": str(log.channel_code),
        "store_id": log.store_id,
        "sync_type": str(log.sync_type),
        "status": str(log.status),
        "total_items": int(log.total_items or 0),
        "success_items": int(log.success_items or 0),
        "failed_items": int(log.failed_items or 0),
        "request_payload": log.request_payload,
        "response_payload": log.response_payload,
        "error_message": log.error_message,
        "duration_ms": int(log.duration_ms or 0),
        "created_at": _serialize_dt(getattr(log, "created_at", None)),
        "updated_at": _serialize_dt(getattr(log, "updated_at", None)),
    }


def _serialize_mapping(m: HaravanVariantMapping) -> Dict[str, Any]:
    return {
        "id": str(m.id),
        "haravan_variant_id": int(m.haravan_variant_id),
        "haravan_product_id": int(m.haravan_product_id),
        "sku": str(m.sku or ""),
        "product_id": str(m.product_id) if m.product_id else None,
        "product_title": m.product_title,
        "variant_title": m.variant_title,
        "inventory_management": m.inventory_management,
        "inventory_policy": m.inventory_policy,
        "published_scope": m.published_scope,
        "is_published": bool(m.is_published),
        "sync_eligible": bool(m.sync_eligible),
        "ineligible_reason": m.ineligible_reason,
        "last_haravan_qty": m.last_haravan_qty,
        "last_pushed_qty": m.last_pushed_qty,
        "last_pushed_at": _serialize_dt(m.last_pushed_at),
        "last_sync_status": m.last_sync_status,
        "last_sync_error": m.last_sync_error,
        "haravan_updated_at": _serialize_dt(m.haravan_updated_at),
        "created_at": _serialize_dt(getattr(m, "created_at", None)),
        "updated_at": _serialize_dt(getattr(m, "updated_at", None)),
    }


class HaravanInventorySyncService:
    """Core service for Arito/UMP -> Haravan Website inventory calculation, preview & sync."""

    def __init__(
        self,
        client: Optional[HaravanClient] = None,
        arito_client: Optional[AritoSQLClient] = None,
    ) -> None:
        self.client: HaravanClient = client or HaravanClient()
        self.arito_client: AritoSQLClient = arito_client or AritoSQLClient()
        self._pending_debounced_skus: Set[str] = set()
        self._debounce_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------
    # Settings & Status
    # ------------------------------------------------------------------
    @staticmethod
    async def _release_idle_tx(db: AsyncSession) -> None:
        """
        Close any open read-only implicit transaction before slow Haravan/Arito I/O
        so PostgreSQL never drops the session via idle_in_transaction_session_timeout.
        """
        try:
            if db.in_transaction():
                await db.commit()
        except Exception:
            with suppress(Exception):
                await db.rollback()

    async def get_or_create_settings(
        self, db: AsyncSession
    ) -> HaravanInventorySyncSetting:
        """Ensure singleton setting row `id='default'` exists, handling race conditions safely."""
        stmt = select(HaravanInventorySyncSetting).where(
            HaravanInventorySyncSetting.id == "default"
        )
        setting = (await db.execute(stmt)).scalar_one_or_none()
        if setting is not None:
            return setting

        cfg = get_settings()
        setting = HaravanInventorySyncSetting(
            id="default",
            auto_sync_enabled=False,
            stock_source="ARITO_DIRECT",
            location_id=int(getattr(cfg, "HARAVAN_INVENTORY_LOCATION_ID", 476571)),
            location_name=str(
                getattr(cfg, "HARAVAN_INVENTORY_LOCATION_NAME", "Nam An Market")
            ).strip()[:120]
            or "Nam An Market",
            source_store_codes=list(DEFAULT_SOURCE_STORE_CODES),
            batch_size=max(
                1, min(200, int(getattr(cfg, "HARAVAN_INVENTORY_BATCH_SIZE", 100)))
            ),
            interval_seconds=max(
                300,
                min(
                    86400,
                    int(
                        getattr(
                            cfg, "HARAVAN_INVENTORY_SYNC_INTERVAL_SECONDS", 1800
                        )
                    ),
                ),
            ),
            full_reconcile_hours=max(
                1,
                min(
                    168,
                    int(getattr(cfg, "HARAVAN_INVENTORY_FULL_RECONCILE_HOURS", 24)),
                ),
            ),
        )
        db.add(setting)
        try:
            await db.commit()
            await db.refresh(setting)
            return setting
        except IntegrityError:
            await db.rollback()
            existing = (await db.execute(stmt)).scalar_one()
            return existing

    async def update_settings(
        self,
        db: AsyncSession,
        *,
        auto_sync_enabled: Optional[bool] = None,
        stock_source: Optional[str] = None,
        location_id: Optional[int] = None,
        location_name: Optional[str] = None,
        source_store_codes: Optional[List[str]] = None,
        batch_size: Optional[int] = None,
        interval_seconds: Optional[int] = None,
        full_reconcile_hours: Optional[int] = None,
        updated_by: Optional[str] = None,
    ) -> HaravanInventorySyncSetting:
        """Validate and persist Haravan inventory sync runtime settings."""
        setting = await self.get_or_create_settings(db)

        if auto_sync_enabled is not None:
            setting.auto_sync_enabled = bool(auto_sync_enabled)

        if stock_source is not None:
            norm_source = str(stock_source).strip().upper()
            if norm_source not in VALID_STOCK_SOURCES:
                raise ValidationError(
                    f"Nguồn tồn kho không hợp lệ '{stock_source}'. Chỉ chấp nhận: {', '.join(VALID_STOCK_SOURCES)}."
                )
            setting.stock_source = norm_source

        if location_id is not None:
            try:
                loc_id_int = int(location_id)
            except (TypeError, ValueError) as exc:
                raise ValidationError("location_id phải là số nguyên dương.") from exc
            if loc_id_int < 1:
                raise ValidationError("location_id phải lớn hơn hoặc bằng 1.")
            setting.location_id = loc_id_int

        if location_name is not None:
            clean_name = str(location_name).strip()[:120]
            if not clean_name:
                raise ValidationError("location_name không được để trống.")
            setting.location_name = clean_name

        if source_store_codes is not None:
            clean_codes = _clean_str_list(source_store_codes)
            if not clean_codes:
                raise ValidationError("source_store_codes phải có ít nhất 1 mã chi nhánh.")
            setting.source_store_codes = clean_codes

        if batch_size is not None:
            setting.batch_size = max(1, min(200, int(batch_size)))

        if interval_seconds is not None:
            setting.interval_seconds = max(300, min(86400, int(interval_seconds)))

        if full_reconcile_hours is not None:
            setting.full_reconcile_hours = max(1, min(168, int(full_reconcile_hours)))

        if updated_by is not None:
            setting.updated_by = str(updated_by).strip()[:100] or None

        await db.commit()
        await db.refresh(setting)
        return setting

    async def get_status(
        self, db: AsyncSession, include_arito_check: bool = True
    ) -> Dict[str, Any]:
        """Return full operational status: setting, worker, Arito SQL probe, mapping stats & latest SyncLog."""
        setting = await self.get_or_create_settings(db)

        from app.modules.haravan.inventory_worker import haravan_inventory_sync_worker

        worker_status = dict(haravan_inventory_sync_worker.get_status())

        if include_arito_check:
            arito_status = await self.arito_client.check_connection()
        else:
            cfg = self.arito_client._resolve_config()
            arito_status = {
                "connected": None,
                "enabled": bool(cfg["enabled"]),
                "configured": bool(self.arito_client.is_configured()),
                "host": cfg["host"],
                "port": cfg["port"],
                "database": cfg["database"],
                "cttk_rows": 0,
                "message": "Bỏ qua kiểm tra trực tiếp Arito SQL (include_arito_check=False).",
            }

        agg_stmt = select(
            func.count(HaravanVariantMapping.id),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (HaravanVariantMapping.is_published == True)
                            & (HaravanVariantMapping.sync_eligible == True),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case((HaravanVariantMapping.sync_eligible == False, 1), else_=0)
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case((HaravanVariantMapping.is_published == True, 1), else_=0)
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            HaravanVariantMapping.last_sync_status.in_(
                                ["ERROR", "SKIPPED"]
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
        )
        agg_row = (await db.execute(agg_stmt)).one()

        unique_skus = int(
            (
                await db.execute(
                    select(func.count(func.distinct(HaravanVariantMapping.sku))).where(
                        HaravanVariantMapping.sku != "",
                        HaravanVariantMapping.is_published == True,
                    )
                )
            ).scalar()
            or 0
        )

        bilingual_subq = (
            select(HaravanVariantMapping.sku)
            .where(
                HaravanVariantMapping.sku != "",
                HaravanVariantMapping.is_published == True,
            )
            .group_by(HaravanVariantMapping.sku)
            .having(func.count(HaravanVariantMapping.id) >= 2)
            .subquery()
        )
        bilingual_skus = int(
            (await db.execute(select(func.count()).select_from(bilingual_subq))).scalar()
            or 0
        )

        latest_log = (
            await db.execute(
                select(SyncLog)
                .where(SyncLog.sync_type == HARAVAN_INVENTORY_SYNC_TYPE)
                .order_by(desc(SyncLog.created_at))
                .limit(1)
            )
        ).scalars().first()

        # In multi-worker Uvicorn, non-lock-holding workers keep in-memory last_sync_time=None;
        # fall back to persisted DB timestamps so /status stays consistent across workers.
        if worker_status.get("last_sync_time") is None:
            db_last_ts = (
                setting.last_stock_sync_at
                or setting.last_catalog_sync_at
                or (latest_log.created_at if latest_log is not None else None)
            )
            if db_last_ts is not None:
                worker_status["last_sync_time"] = _serialize_dt(db_last_ts)

        return {
            "setting": _serialize_setting(setting),
            "worker": worker_status,
            "arito_sql": arito_status,
            "mappings": {
                "total_variants": int(agg_row[0] or 0),
                "eligible_variants": int(agg_row[1] or 0),
                "ineligible_variants": int(agg_row[2] or 0),
                "published_variants": int(agg_row[3] or 0),
                "unique_skus": unique_skus,
                "bilingual_skus": bilingual_skus,
                "error_variants": int(agg_row[4] or 0),
            },
            "latest_sync_log": _serialize_sync_log(latest_log) if latest_log else None,
        }

    # ------------------------------------------------------------------
    # Catalog Sync (Haravan Products -> HaravanVariantMapping)
    # ------------------------------------------------------------------
    async def sync_catalog_mappings(
        self, db: AsyncSession, *, full_sync: bool = False
    ) -> Dict[str, Any]:
        """Pull published Haravan products & variants and upsert `HaravanVariantMapping` rows."""
        t0 = time.perf_counter()
        setting = await self.get_or_create_settings(db)

        updated_at_min: Optional[str] = None
        if not full_sync and setting.last_catalog_sync_at is not None:
            cursor_dt = _as_utc(setting.last_catalog_sync_at)
            if cursor_dt is not None:
                updated_at_min = (cursor_dt - timedelta(minutes=10)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )

        # Release PG transaction before slow multi-page Haravan API pagination
        await self._release_idle_tx(db)

        products = await self.client.fetch_products_catalog(
            published_status="published",
            updated_at_min=updated_at_min,
        )

        # Refresh setting after releasing the pre-HTTP transaction
        setting = await self.get_or_create_settings(db)

        parsed_variants: List[Dict[str, Any]] = []
        seen_variant_ids: Set[int] = set()
        skus_needed: Set[str] = set()

        for prod in products or []:
            if not isinstance(prod, dict):
                continue
            try:
                hv_pid = int(prod.get("id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if hv_pid <= 0:
                continue

            prod_title = str(prod.get("title") or "").strip()[:500] or None
            pub_scope = str(prod.get("published_scope") or "").strip()[:50] or None
            prod_updated = _parse_haravan_dt(prod.get("updated_at"))
            variants = prod.get("variants") or []
            if not isinstance(variants, list):
                continue

            for var in variants:
                if not isinstance(var, dict):
                    continue
                try:
                    hv_vid = int(var.get("id"))  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if hv_vid <= 0 or hv_vid in seen_variant_ids:
                    continue
                seen_variant_ids.add(hv_vid)

                sku = str(var.get("sku") or "").strip()[:100]
                if sku:
                    skus_needed.add(sku)
                inv_mgmt = str(var.get("inventory_management") or "").strip()[:50] or None
                inv_policy = str(var.get("inventory_policy") or "").strip()[:50] or None
                var_title = str(var.get("title") or "").strip()[:255] or None
                hv_updated = _parse_haravan_dt(var.get("updated_at")) or prod_updated

                parsed_variants.append(
                    {
                        "haravan_variant_id": hv_vid,
                        "haravan_product_id": hv_pid,
                        "sku": sku,
                        "product_title": prod_title,
                        "variant_title": var_title,
                        "inventory_management": inv_mgmt,
                        "inventory_policy": inv_policy,
                        "published_scope": pub_scope,
                        "haravan_updated_at": hv_updated,
                    }
                )

        # Bulk match internal UMP Products by SKU
        sku_to_product_id: Dict[str, str] = {}
        sku_list = sorted(skus_needed)
        for idx in range(0, len(sku_list), 1000):
            chunk = sku_list[idx : idx + 1000]
            rows = (
                await db.execute(
                    select(Product.sku, Product.id).where(Product.sku.in_(chunk))
                )
            ).all()
            for p_sku, p_id in rows:
                if p_sku:
                    sku_to_product_id[str(p_sku).strip()] = str(p_id)

        # Bulk load existing HaravanVariantMapping rows
        existing_by_vid: Dict[int, HaravanVariantMapping] = {}
        vid_list = sorted(seen_variant_ids)
        for idx in range(0, len(vid_list), 1000):
            chunk = vid_list[idx : idx + 1000]
            rows = (
                await db.execute(
                    select(HaravanVariantMapping).where(
                        HaravanVariantMapping.haravan_variant_id.in_(chunk)
                    )
                )
            ).scalars().all()
            for row in rows:
                existing_by_vid[int(row.haravan_variant_id)] = row

        variants_upserted = 0
        variants_eligible = 0
        variants_ineligible = 0

        for item in parsed_variants:
            hv_vid = item["haravan_variant_id"]
            sku = item["sku"]
            inv_mgmt = item["inventory_management"]
            internal_pid = sku_to_product_id.get(sku) if sku else None
            existing = existing_by_vid.get(hv_vid)

            prior_reason = (existing.ineligible_reason or "") if existing else ""
            if not sku:
                sync_eligible = False
                ineligible_reason: Optional[str] = "missing_sku"
            elif is_so_kit_sku(sku):
                sync_eligible = False
                ineligible_reason = "so_clearance_kit_blocked"
            elif internal_pid is None:
                sync_eligible = False
                ineligible_reason = "sku_not_in_ump"
            elif (inv_mgmt or "").strip().lower() != "haravan":
                sync_eligible = False
                ineligible_reason = f"inventory_management:{inv_mgmt or 'none'}"
            elif prior_reason.startswith("haravan_422:"):
                sync_eligible = False
                ineligible_reason = prior_reason
            else:
                sync_eligible = True
                ineligible_reason = None

            if existing is None:
                mapping = HaravanVariantMapping(
                    haravan_variant_id=hv_vid,
                    haravan_product_id=item["haravan_product_id"],
                    sku=sku,
                    product_id=internal_pid,
                    product_title=item["product_title"],
                    variant_title=item["variant_title"],
                    inventory_management=inv_mgmt,
                    inventory_policy=item["inventory_policy"],
                    published_scope=item["published_scope"],
                    is_published=True,
                    sync_eligible=sync_eligible,
                    ineligible_reason=ineligible_reason,
                    haravan_updated_at=item["haravan_updated_at"],
                )
                db.add(mapping)
                existing_by_vid[hv_vid] = mapping
            else:
                existing.haravan_product_id = item["haravan_product_id"]
                existing.sku = sku
                existing.product_id = internal_pid
                existing.product_title = item["product_title"]
                existing.variant_title = item["variant_title"]
                existing.inventory_management = inv_mgmt
                existing.inventory_policy = item["inventory_policy"]
                existing.published_scope = item["published_scope"]
                existing.is_published = True
                existing.sync_eligible = sync_eligible
                existing.ineligible_reason = ineligible_reason
                existing.haravan_updated_at = item["haravan_updated_at"]

            variants_upserted += 1
            if sync_eligible:
                variants_eligible += 1
            else:
                variants_ineligible += 1

        unpublished_marked = 0
        if full_sync:
            all_published = (
                await db.execute(
                    select(HaravanVariantMapping).where(
                        HaravanVariantMapping.is_published == True
                    )
                )
            ).scalars().all()
            for row in all_published:
                if int(row.haravan_variant_id) not in seen_variant_ids:
                    row.is_published = False
                    row.sync_eligible = False
                    row.ineligible_reason = "unpublished_or_removed_on_haravan"
                    unpublished_marked += 1

        setting.last_catalog_sync_at = datetime.now(timezone.utc)
        await db.flush()

        bilingual_subq = (
            select(HaravanVariantMapping.sku)
            .where(
                HaravanVariantMapping.sku != "",
                HaravanVariantMapping.is_published == True,
            )
            .group_by(HaravanVariantMapping.sku)
            .having(func.count(HaravanVariantMapping.id) >= 2)
            .subquery()
        )
        bilingual_skus = int(
            (await db.execute(select(func.count()).select_from(bilingual_subq))).scalar()
            or 0
        )

        await db.commit()
        duration = round(time.perf_counter() - t0, 3)

        return {
            "success": True,
            "full_sync": bool(full_sync),
            "products_scanned": len(products or []),
            "variants_upserted": variants_upserted,
            "variants_eligible": variants_eligible,
            "variants_ineligible": variants_ineligible,
            "bilingual_skus": bilingual_skus,
            "unpublished_marked": unpublished_marked,
            "duration_seconds": duration,
        }

    # ------------------------------------------------------------------
    # Shared Stock Formula Evaluation
    # ------------------------------------------------------------------
    async def _evaluate_targets(
        self,
        db: AsyncSession,
        setting: HaravanInventorySyncSetting,
        *,
        skus: Optional[Sequence[str]] = None,
        limit_skus: Optional[int] = None,
        fetch_live_haravan: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[HaravanVariantMapping], Dict[int, Optional[int]]]:
        """
        Evaluate target Haravan quantities for eligible published variants.
        Propagates `AritoSQLError` (FAIL-CLOSED) when `stock_source == 'ARITO_DIRECT'`.
        """
        cleaned_skus = _clean_str_list(skus) if skus is not None else None
        if cleaned_skus is not None and not cleaned_skus:
            return [], [], {}

        target_skus_filter: Optional[List[str]] = cleaned_skus
        if target_skus_filter is None and limit_skus is not None:
            sku_rows = (
                await db.execute(
                    select(HaravanVariantMapping.sku)
                    .where(
                        HaravanVariantMapping.is_published == True,
                        HaravanVariantMapping.sync_eligible == True,
                        HaravanVariantMapping.sku != "",
                    )
                    .distinct()
                    .order_by(HaravanVariantMapping.sku.asc())
                    .limit(max(1, int(limit_skus)))
                )
            ).all()
            target_skus_filter = [str(r[0]).strip() for r in sku_rows if r[0]]
            if not target_skus_filter:
                return [], [], {}

        mappings: List[HaravanVariantMapping] = []
        if target_skus_filter is not None:
            for idx in range(0, len(target_skus_filter), 1000):
                chunk = target_skus_filter[idx : idx + 1000]
                rows = (
                    await db.execute(
                        select(HaravanVariantMapping)
                        .where(
                            HaravanVariantMapping.is_published == True,
                            HaravanVariantMapping.sync_eligible == True,
                            HaravanVariantMapping.sku.in_(chunk),
                        )
                        .order_by(
                            HaravanVariantMapping.sku.asc(),
                            HaravanVariantMapping.haravan_variant_id.asc(),
                        )
                    )
                ).scalars().all()
                mappings.extend(rows)
        else:
            mappings = list(
                (
                    await db.execute(
                        select(HaravanVariantMapping)
                        .where(
                            HaravanVariantMapping.is_published == True,
                            HaravanVariantMapping.sync_eligible == True,
                            HaravanVariantMapping.sku != "",
                        )
                        .order_by(
                            HaravanVariantMapping.sku.asc(),
                            HaravanVariantMapping.haravan_variant_id.asc(),
                        )
                    )
                )
                .scalars()
                .all()
            )

        if not mappings:
            return [], [], {}

        mappings_by_sku: Dict[str, List[HaravanVariantMapping]] = {}
        for m in mappings:
            sku_key = str(m.sku or "").strip()
            if sku_key:
                mappings_by_sku.setdefault(sku_key, []).append(m)

        ordered_skus = sorted(mappings_by_sku.keys())
        source_store_codes = (
            _clean_str_list(setting.source_store_codes)
            if isinstance(setting.source_store_codes, list)
            else []
        ) or list(DEFAULT_SOURCE_STORE_CODES)

        # 1. Load Products by SKU
        products_by_sku: Dict[str, Product] = {}
        for idx in range(0, len(ordered_skus), 1000):
            chunk = ordered_skus[idx : idx + 1000]
            p_rows = (
                await db.execute(select(Product).where(Product.sku.in_(chunk)))
            ).scalars().all()
            for p in p_rows:
                products_by_sku[str(p.sku).strip()] = p

        # 2. Load Poppies WEB channel publish governance
        web_family_codes = get_channel_family_codes("WEB") or ["WEB"]
        web_channel_ids = [
            str(cid)
            for cid in (
                await db.execute(
                    select(Channel.id).where(Channel.code.in_(web_family_codes))
                )
            )
            .scalars()
            .all()
        ]
        web_disabled_pids: Set[str] = set()
        product_ids = [str(p.id) for p in products_by_sku.values()]
        if web_channel_ids and product_ids:
            for idx in range(0, len(product_ids), 1000):
                pid_chunk = product_ids[idx : idx + 1000]
                cpm_rows = (
                    await db.execute(
                        select(
                            ChannelProductMapping.product_id,
                            ChannelProductMapping.is_enabled,
                        ).where(
                            ChannelProductMapping.product_id.in_(pid_chunk),
                            ChannelProductMapping.channel_id.in_(web_channel_ids),
                        )
                    )
                ).all()
                for pid_val, is_en in cpm_rows:
                    if is_en is False:
                        web_disabled_pids.add(str(pid_val))

        # 3. Load UMP StoreInventory (total, reserved, safety) for configured source branches
        #    Include component SKUs of any component-backed Poppies Kits (`282`-`284`)
        kit_components_by_sku: Dict[str, List[Dict[str, Any]]] = {}
        extra_component_skus: Set[str] = set()
        for k_sku, k_prod in products_by_sku.items():
            km = get_kit_metadata(k_prod)
            comps = km.get("components") if isinstance(km, dict) else None
            if isinstance(comps, list) and comps:
                kit_components_by_sku[k_sku] = comps
                for comp in comps:
                    c_sku = str(comp.get("sku") or "").strip() if isinstance(comp, dict) else ""
                    if c_sku:
                        extra_component_skus.add(c_sku)

        all_inv_query_skus = sorted(set(ordered_skus) | extra_component_skus)
        ump_inv_map: Dict[Tuple[str, str], Tuple[float, float, float]] = {}
        for idx in range(0, len(all_inv_query_skus), 1000):
            sku_chunk = all_inv_query_skus[idx : idx + 1000]
            inv_rows = (
                await db.execute(
                    select(
                        StoreInventory.sku,
                        Store.code,
                        StoreInventory.total_stock,
                        StoreInventory.reserved_stock,
                        StoreInventory.safety_stock,
                    )
                    .join(Store, Store.id == StoreInventory.store_id)
                    .where(
                        Store.code.in_(source_store_codes),
                        StoreInventory.sku.in_(sku_chunk),
                    )
                )
            ).all()
            for inv_sku, st_code, tot_s, res_s, saf_s in inv_rows:
                ump_inv_map[(str(inv_sku).strip(), str(st_code).strip())] = (
                    max(0.0, float(tot_s or 0.0)),
                    max(0.0, float(res_s or 0.0)),
                    max(0.0, float(saf_s or 0.0)),
                )

        # Capture plain scalar values and close DB transaction before slow Arito SQL / Haravan API I/O
        stock_source = str(setting.stock_source or "ARITO_DIRECT").strip().upper()
        location_id = int(setting.location_id)
        vids = [int(m.haravan_variant_id) for m in mappings] if fetch_live_haravan else []
        cached_haravan_qty_by_vid: Dict[int, Optional[int]] = {
            int(m.haravan_variant_id): m.last_haravan_qty for m in mappings
        }
        await self._release_idle_tx(db)

        # 4. Load physical stock from Arito Direct (FAIL-CLOSED) or UMP PostgreSQL
        if stock_source == "ARITO_DIRECT":
            arito_query_skus = (
                all_inv_query_skus
                if len(all_inv_query_skus) <= ARITO_SQL_DIRECT_FILTER_SKU_THRESHOLD
                else None
            )
            source_stock_map = await self.arito_client.fetch_stock_by_branches(
                source_store_codes,
                skus=arito_query_skus,
            )
        else:
            source_stock_map = {k: v[0] for k, v in ump_inv_map.items()}

        # 5. Optionally pull live Haravan quantities
        live_qty_by_vid: Dict[int, Optional[int]] = {}
        if fetch_live_haravan:
            live_rows = await self.client.fetch_inventory_locations(location_id, vids)
            for vid in vids:
                live_qty_by_vid[vid] = _extract_haravan_qty(
                    live_rows.get(vid), fallback=cached_haravan_qty_by_vid.get(vid)
                )

        # 6. Evaluate target quantities per SKU & fan out to variants
        evaluated_items: List[Dict[str, Any]] = []
        for sku in ordered_skus:
            prod = products_by_sku.get(sku)
            rate = (
                normalize_conversion_rate(getattr(prod, "conversion_rate", 1.0))
                if prod is not None
                else 1.0
            )
            is_active = bool(prod.is_active) if prod is not None else False
            kit_blocked = is_marketplace_blocked_kit(prod if prod is not None else sku, "WEB")
            web_published = (
                (str(prod.id) not in web_disabled_pids) and (not kit_blocked)
                if prod is not None
                else False
            )

            kit_comps = kit_components_by_sku.get(sku)
            kit_meta = get_kit_metadata(prod) if prod is not None else None
            kit_expired = is_kit_expired(kit_meta) if kit_meta is not None else False
            kit_branch = str(kit_meta.get("branch_code") or "").strip() if isinstance(kit_meta, dict) else ""

            branches_detail: Dict[str, Dict[str, Any]] = {}
            sum_packs = 0
            for bcode in source_store_codes:
                if kit_comps:
                    if kit_branch and bcode != kit_branch:
                        avail_b = 0.0
                    else:
                        comp_avail_b: Dict[str, float] = {}
                        for comp in kit_comps:
                            c_sku = str(comp.get("sku") or "").strip()
                            if not c_sku:
                                continue
                            c_tot = max(0.0, float(source_stock_map.get((c_sku, bcode), 0.0)))
                            _, c_res, c_saf = ump_inv_map.get((c_sku, bcode), (0.0, 0.0, 0.0))
                            comp_avail_b[c_sku] = InventoryService.compute_available_stock(c_tot, c_res, c_saf)
                        avail_b = compute_kit_component_stock(
                            kit_comps,
                            comp_avail_b,
                            is_active=is_active,
                            is_expired=kit_expired,
                        )
                    arito_total = avail_b
                    reserved = 0.0
                    safety = 0.0
                    packs_b = int(avail_b)
                else:
                    arito_total = max(0.0, float(source_stock_map.get((sku, bcode), 0.0)))
                    _, reserved, safety = ump_inv_map.get((sku, bcode), (0.0, 0.0, 0.0))
                    avail_b = InventoryService.compute_available_stock(
                        arito_total, reserved, safety
                    )
                    packs_b = compute_channel_sellable_stock(avail_b, rate)
                sum_packs += packs_b
                branches_detail[bcode] = {
                    "arito_total": round(arito_total, 4),
                    "reserved": round(reserved, 4),
                    "safety": round(safety, 4),
                    "available": round(avail_b, 4),
                    "packs": int(packs_b),
                }

            if prod is None or not is_active:
                target_qty = 0
                eval_reason = "product_inactive_or_missing"
            elif kit_blocked:
                target_qty = 0
                eval_reason = "so_clearance_kit_blocked"
            elif not web_published:
                target_qty = 0
                eval_reason = "web_channel_disabled"
            else:
                target_qty = int(sum_packs)
                eval_reason = "ok"

            sku_variants = mappings_by_sku[sku]
            variant_entries: List[Dict[str, Any]] = []
            for m in sku_variants:
                vid = int(m.haravan_variant_id)
                cur_hv_qty = (
                    live_qty_by_vid.get(vid)
                    if fetch_live_haravan
                    else m.last_haravan_qty
                )
                baseline = (
                    cur_hv_qty if cur_hv_qty is not None else m.last_pushed_qty
                )
                delta = (
                    int(target_qty) - int(baseline) if baseline is not None else None
                )
                variant_entries.append(
                    {
                        "haravan_variant_id": vid,
                        "haravan_product_id": int(m.haravan_product_id),
                        "product_title": m.product_title,
                        "variant_title": m.variant_title,
                        "current_haravan_qty": cur_hv_qty,
                        "last_pushed_qty": m.last_pushed_qty,
                        "delta": delta,
                        "sync_eligible": bool(m.sync_eligible),
                    }
                )

            evaluated_items.append(
                {
                    "sku": sku,
                    "product_name": (
                        str(prod.name) if prod is not None else sku
                    ),
                    "conversion_rate": rate,
                    "web_published": web_published,
                    "is_active": is_active,
                    "target_qty": int(target_qty),
                    "reason": eval_reason,
                    "branches": branches_detail,
                    "variants": variant_entries,
                    "_mappings": sku_variants,
                }
            )

        return evaluated_items, mappings, live_qty_by_vid

    # ------------------------------------------------------------------
    # Preview (Read-Only Dry-Run Inspection)
    # ------------------------------------------------------------------
    async def preview_inventory(
        self,
        db: AsyncSession,
        *,
        skus: Optional[List[str]] = None,
        limit: int = 50,
        only_changed: bool = False,
        fetch_live_haravan: bool = True,
    ) -> Dict[str, Any]:
        """Compute sellable target quantities without mutating Haravan inventory."""
        setting = await self.get_or_create_settings(db)
        clamped_limit = max(1, min(500, int(limit or 50)))

        try:
            evaluated_items, _, _ = await self._evaluate_targets(
                db,
                setting,
                skus=skus,
                limit_skus=None if skus else clamped_limit,
                fetch_live_haravan=fetch_live_haravan,
            )
        except (AritoSQLError, HaravanAPIError) as exc:
            logger.error("Haravan inventory preview failed (fail-closed): %s", exc)
            return {
                "success": False,
                "stock_source": str(setting.stock_source),
                "location_id": int(setting.location_id),
                "total_evaluated": 0,
                "changed_count": 0,
                "items": [],
                "error": str(exc),
            }

        changed_count = 0
        output_items: List[Dict[str, Any]] = []
        for item in evaluated_items:
            has_change = any(
                (v["delta"] is None or v["delta"] != 0) for v in item["variants"]
            )
            if has_change:
                changed_count += 1
            if only_changed and not has_change:
                continue
            clean_item = {k: v for k, v in item.items() if not k.startswith("_")}
            output_items.append(clean_item)

        return {
            "success": True,
            "stock_source": str(setting.stock_source),
            "location_id": int(setting.location_id),
            "total_evaluated": len(evaluated_items),
            "changed_count": changed_count,
            "items": output_items,
        }

    # ------------------------------------------------------------------
    # Sync Execution (Dry-Run Default + Canary + Live Binary-Split)
    # ------------------------------------------------------------------
    async def _push_batch_with_split(
        self,
        *,
        location_id: int,
        batch_entries: List[Tuple[HaravanVariantMapping, int]],
        note: str,
        stats: Dict[str, Any],
        now_utc: datetime,
    ) -> None:
        """
        Push a batch of variants to Haravan.
        - 401/403: immediately halts remaining pushes (`auth_stopped=True`).
        - 422: recursively binary-splits the batch to isolate and quarantine only offending variant(s).
        """
        if not batch_entries or stats["auth_stopped"]:
            return

        line_items = [
            {
                "product_id": int(m.haravan_product_id),
                "product_variant_id": int(m.haravan_variant_id),
                "quantity": max(0, int(qty)),
            }
            for m, qty in batch_entries
        ]

        try:
            stats["batches_sent"] += 1
            await self.client.set_inventory_quantities(
                location_id=location_id,
                line_items=line_items,
                note=note,
            )
            for m, qty in batch_entries:
                m.last_pushed_qty = int(qty)
                m.last_haravan_qty = int(qty)
                m.last_pushed_at = now_utc
                m.last_sync_status = "SUCCESS"
                m.last_sync_error = None
                stats["pushed_variants"] += 1
            return
        except HaravanAPIError as exc:
            if exc.status_code in (401, 403):
                stats["auth_stopped"] = True
                stats["auth_status_code"] = exc.status_code
                stats["auth_error"] = str(exc)
                for m, _ in batch_entries:
                    m.last_sync_status = "ERROR"
                    m.last_sync_error = str(exc)[:500]
                    stats["failed_variants"] += 1
                return

            if exc.status_code == 422:
                raw_err = str(
                    exc.response_body or exc.message or str(exc)
                ).strip()
                lower_err = raw_err.lower()
                if (
                    "kho điều chỉnh không hợp lệ" in lower_err
                    or "dữ liệu không hợp lệ" in lower_err
                ):
                    err_msg = raw_err[:500]
                    for m, _ in batch_entries:
                        m.last_sync_status = "ERROR"
                        m.last_sync_error = err_msg
                        stats["failed_variants"] += 1
                    if not stats.get("last_batch_error"):
                        stats["last_batch_error"] = err_msg
                    return

                if len(batch_entries) == 1:
                    bad_m, _ = batch_entries[0]
                    bad_m.sync_eligible = False
                    bad_m.ineligible_reason = f"haravan_422: {raw_err[:180]}"
                    bad_m.last_sync_status = "SKIPPED"
                    bad_m.last_sync_error = raw_err[:500]
                    stats["skipped_ineligible"] += 1
                    logger.warning(
                        "Quarantined Haravan variant %s (SKU %s) after HTTP 422: %s",
                        bad_m.haravan_variant_id,
                        bad_m.sku,
                        raw_err[:200],
                    )
                    return

                mid = len(batch_entries) // 2
                await self._push_batch_with_split(
                    location_id=location_id,
                    batch_entries=batch_entries[:mid],
                    note=note,
                    stats=stats,
                    now_utc=now_utc,
                )
                if not stats["auth_stopped"]:
                    await self._push_batch_with_split(
                        location_id=location_id,
                        batch_entries=batch_entries[mid:],
                        note=note,
                        stats=stats,
                        now_utc=now_utc,
                    )
                return

            err_msg = str(exc)[:500]
            for m, _ in batch_entries:
                m.last_sync_status = "ERROR"
                m.last_sync_error = err_msg
                stats["failed_variants"] += 1
            if not stats.get("last_batch_error"):
                stats["last_batch_error"] = err_msg
            return

    async def sync_inventory(
        self,
        db: AsyncSession,
        *,
        skus: Optional[List[str]] = None,
        dry_run: Optional[bool] = None,
        force_all: bool = False,
        fetch_live_haravan: bool = False,
        triggered_by: str = "SYSTEM",
        reason: str = "manual",
    ) -> Dict[str, Any]:
        """
        Execute Arito/UMP -> Haravan inventory sync.
        - Defaults to Dry-Run when `setting.auto_sync_enabled` is False and `dry_run is None`.
        - Explicit `dry_run=False` enables Canary pushes for targeted SKUs.
        - FAIL-CLOSED: Any Arito SQL error aborts immediately without calling Haravan write API.
        """
        t0 = time.perf_counter()
        setting = await self.get_or_create_settings(db)
        effective_dry_run = (
            (not bool(setting.auto_sync_enabled))
            if dry_run is None
            else bool(dry_run)
        )
        stock_source = str(setting.stock_source or "ARITO_DIRECT").strip().upper()
        location_id = int(setting.location_id)
        batch_size = max(1, min(200, int(setting.batch_size or 100)))
        source_store_codes_snapshot = list(setting.source_store_codes or DEFAULT_SOURCE_STORE_CODES)

        async def _execute_sync() -> Dict[str, Any]:
            nonlocal setting
            try:
                evaluated_items, all_mappings, live_qty_by_vid = (
                    await self._evaluate_targets(
                        db,
                        setting,
                        skus=skus,
                        limit_skus=None,
                        fetch_live_haravan=fetch_live_haravan,
                    )
                )
            except AritoSQLError as exc:
                err_msg = str(exc)
                logger.error(
                    "FAIL-CLOSED: Arito SQL query failed during Haravan inventory sync: %s",
                    err_msg,
                )
                duration_ms = int(round((time.perf_counter() - t0) * 1000))
                setting = await self.get_or_create_settings(db)
                setting.last_error = err_msg[:2000]
                db.add(
                    SyncLog(
                        channel_code="HARAVAN",
                        sync_type=HARAVAN_INVENTORY_SYNC_TYPE,
                        status="FAILED",
                        total_items=0,
                        success_items=0,
                        failed_items=0,
                        request_payload={
                            "direction": "OUTBOUND",
                            "dry_run": effective_dry_run,
                            "stock_source": stock_source,
                            "location_id": location_id,
                            "triggered_by": triggered_by,
                            "reason": reason,
                            "skus_count": len(skus) if skus else None,
                        },
                        response_payload={"fail_closed": True, "error": err_msg[:500]},
                        error_message=err_msg[:2000],
                        duration_ms=duration_ms,
                    )
                )
                await db.commit()

                try:
                    await error_service.log_error(
                        db=db,
                        error_code="HARAVAN_ARITO_SQL_ERROR",
                        message=f"Đồng bộ tồn kho Haravan (Arito Direct) bị dừng an toàn (Fail-Closed): {err_msg}",
                        severity=ErrorSeverity.ERROR,
                        module="HARAVAN",
                        endpoint="arito:dbo.cttk",
                        http_method="SQL",
                        request_payload={
                            "triggered_by": triggered_by,
                            "reason": reason,
                            "dry_run": effective_dry_run,
                            "source_store_codes": source_store_codes_snapshot,
                        },
                    )
                except Exception as log_ex:
                    logger.warning("Could not log HARAVAN_ARITO_SQL_ERROR: %s", log_ex)

                return {
                    "success": False,
                    "dry_run": effective_dry_run,
                    "stock_source": stock_source,
                    "location_id": location_id,
                    "total_skus": 0,
                    "total_variants_evaluated": 0,
                    "changed_variants": 0,
                    "pushed_variants": 0,
                    "skipped_ineligible": 0,
                    "failed_variants": 0,
                    "auth_stopped": False,
                    "batches_sent": 0,
                    "items_sample": [],
                    "error": err_msg,
                }
            except HaravanAPIError as exc:
                err_msg = str(exc)
                duration_ms = int(round((time.perf_counter() - t0) * 1000))
                is_auth = exc.status_code in (401, 403)
                setting = await self.get_or_create_settings(db)
                setting.last_error = err_msg[:2000]
                db.add(
                    SyncLog(
                        channel_code="HARAVAN",
                        sync_type=HARAVAN_INVENTORY_SYNC_TYPE,
                        status="FAILED",
                        total_items=0,
                        success_items=0,
                        failed_items=0,
                        request_payload={
                            "direction": "OUTBOUND",
                            "dry_run": effective_dry_run,
                            "stock_source": stock_source,
                            "location_id": location_id,
                            "triggered_by": triggered_by,
                            "reason": reason,
                        },
                        response_payload={"auth_stopped": is_auth, "error": err_msg[:500]},
                        error_message=err_msg[:2000],
                        duration_ms=duration_ms,
                    )
                )
                await db.commit()
                if is_auth:
                    try:
                        await error_service.log_error(
                            db=db,
                            error_code="HARAVAN_INVENTORY_AUTH_ERROR",
                            message=f"Lỗi xác thực Haravan API ({exc.status_code}) khi đọc tồn kho: {err_msg}",
                            severity=ErrorSeverity.CRITICAL,
                            module="HARAVAN",
                            endpoint="haravan:/inventory_locations.json",
                            http_method="GET",
                            http_status_code=exc.status_code,
                        )
                    except Exception:
                        pass
                return {
                    "success": False,
                    "dry_run": effective_dry_run,
                    "stock_source": stock_source,
                    "location_id": location_id,
                    "total_skus": 0,
                    "total_variants_evaluated": 0,
                    "changed_variants": 0,
                    "pushed_variants": 0,
                    "skipped_ineligible": 0,
                    "failed_variants": 0,
                    "auth_stopped": is_auth,
                    "batches_sent": 0,
                    "items_sample": [],
                    "error": err_msg,
                }

            # Determine variants that need to be pushed
            pending_entries: List[Tuple[HaravanVariantMapping, int]] = []
            items_sample: List[Dict[str, Any]] = []
            now_utc = datetime.now(timezone.utc)

            for item in evaluated_items:
                target_qty = int(item["target_qty"])
                sku_mappings: List[HaravanVariantMapping] = item["_mappings"]
                sku_has_change = False

                for m in sku_mappings:
                    vid = int(m.haravan_variant_id)
                    if fetch_live_haravan and live_qty_by_vid.get(vid) is not None:
                        m.last_haravan_qty = live_qty_by_vid[vid]
                        baseline = live_qty_by_vid[vid]
                    else:
                        baseline = (
                            m.last_pushed_qty
                            if m.last_pushed_qty is not None
                            else m.last_haravan_qty
                        )

                    if force_all or baseline is None or int(baseline) != target_qty:
                        pending_entries.append((m, target_qty))
                        sku_has_change = True

                if (sku_has_change or len(items_sample) < 20) and len(items_sample) < 25:
                    items_sample.append(
                        {
                            "sku": item["sku"],
                            "product_name": item["product_name"],
                            "target_qty": target_qty,
                            "reason": item["reason"],
                            "variants_count": len(sku_mappings),
                            "changed": sku_has_change,
                        }
                    )

            total_skus = len(evaluated_items)
            total_variants_evaluated = len(all_mappings)
            changed_variants = len(pending_entries)

            stats: Dict[str, Any] = {
                "pushed_variants": 0,
                "skipped_ineligible": 0,
                "failed_variants": 0,
                "auth_stopped": False,
                "auth_status_code": None,
                "auth_error": None,
                "last_batch_error": None,
                "batches_sent": 0,
            }

            if not effective_dry_run and pending_entries:
                note = f"UMP {stock_source} ({reason}) by {triggered_by}"[:180]
                for idx in range(0, len(pending_entries), batch_size):
                    if stats["auth_stopped"]:
                        break
                    chunk = pending_entries[idx : idx + batch_size]
                    await self._release_idle_tx(db)
                    await self._push_batch_with_split(
                        location_id=location_id,
                        batch_entries=chunk,
                        note=note,
                        stats=stats,
                        now_utc=now_utc,
                    )
                    await db.commit()

            duration_ms = int(round((time.perf_counter() - t0) * 1000))
            setting = await self.get_or_create_settings(db)

            if effective_dry_run:
                sync_status = "DRY_RUN"
                is_success = True
                err_summary: Optional[str] = None
            elif stats["auth_stopped"]:
                sync_status = "FAILED"
                is_success = False
                err_summary = stats["auth_error"] or "Haravan API authentication failed (401/403)."
                setting.last_error = err_summary[:2000]
            elif stats["failed_variants"] > 0 and stats["pushed_variants"] == 0:
                sync_status = "FAILED"
                is_success = False
                err_summary = stats["last_batch_error"] or "Tất cả biến thể đẩy lên Haravan đều thất bại."
                setting.last_error = err_summary[:2000]
            elif stats["failed_variants"] > 0:
                sync_status = "PARTIAL"
                is_success = True
                err_summary = stats["last_batch_error"]
                setting.last_error = (err_summary or "")[:2000] or None
                setting.last_stock_sync_at = now_utc
            else:
                sync_status = "SUCCESS"
                is_success = True
                err_summary = None
                if reason != "debounced_hook" or changed_variants > 0:
                    setting.last_stock_sync_at = now_utc
                setting.last_error = None
                if reason == "scheduled_full":
                    setting.last_full_reconcile_at = now_utc

            skip_empty_debounce_log = (
                reason == "debounced_hook"
                and not effective_dry_run
                and is_success
                and changed_variants == 0
                and stats["pushed_variants"] == 0
                and stats["failed_variants"] == 0
                and stats["skipped_ineligible"] == 0
            )
            if not skip_empty_debounce_log:
                db.add(
                    SyncLog(
                        channel_code="HARAVAN",
                        sync_type=HARAVAN_INVENTORY_SYNC_TYPE,
                        status=sync_status,
                        total_items=changed_variants,
                        success_items=stats["pushed_variants"],
                        failed_items=stats["failed_variants"],
                        request_payload={
                            "direction": "OUTBOUND",
                            "dry_run": effective_dry_run,
                            "force_all": bool(force_all),
                            "fetch_live_haravan": bool(fetch_live_haravan),
                            "stock_source": stock_source,
                            "location_id": location_id,
                            "triggered_by": triggered_by,
                            "reason": reason,
                            "skus_filter_count": len(skus) if skus else None,
                        },
                        response_payload={
                            "total_skus": total_skus,
                            "total_variants_evaluated": total_variants_evaluated,
                            "changed_variants": changed_variants,
                            "pushed_variants": stats["pushed_variants"],
                            "skipped_ineligible": stats["skipped_ineligible"],
                            "failed_variants": stats["failed_variants"],
                            "auth_stopped": stats["auth_stopped"],
                            "batches_sent": stats["batches_sent"],
                            "items_sample": items_sample[:10],
                        },
                        error_message=err_summary[:2000] if err_summary else None,
                        duration_ms=duration_ms,
                    )
                )
            await db.commit()

            if is_success and not effective_dry_run:
                try:
                    if stock_source == "ARITO_DIRECT":
                        await error_service.auto_resolve_by_code(
                            db=db,
                            module="HARAVAN",
                            error_code="HARAVAN_ARITO_SQL_ERROR",
                            resolution_notes=(
                                "Đồng bộ tồn kho Haravan (Arito Direct) đã kết nối và chạy thành công trở lại."
                            ),
                        )
                    await error_service.auto_resolve_by_code(
                        db=db,
                        module="HARAVAN",
                        error_code="HARAVAN_STOCK_PLATFORM_RATE_LIMIT",
                        resolution_notes=(
                            "Đồng bộ tồn kho Haravan đã chạy thành công sau đợt giới hạn tần suất (HTTP 429)."
                        ),
                    )
                    await db.commit()
                except Exception as resolve_ex:
                    logger.warning("Could not auto-resolve Haravan stock errors: %s", resolve_ex)

            if stats["auth_stopped"]:
                try:
                    await error_service.log_error(
                        db=db,
                        error_code="HARAVAN_INVENTORY_AUTH_ERROR",
                        message=(
                            f"Dừng đồng bộ tồn kho Haravan do lỗi xác thực HTTP "
                            f"{stats['auth_status_code']}: {stats['auth_error']}"
                        ),
                        severity=ErrorSeverity.CRITICAL,
                        module="HARAVAN",
                        endpoint="haravan:/inventories/adjustorset.json",
                        http_method="POST",
                        http_status_code=stats["auth_status_code"],
                        request_payload={
                            "location_id": location_id,
                            "triggered_by": triggered_by,
                            "reason": reason,
                        },
                    )
                except Exception as log_ex:
                    logger.warning("Could not log HARAVAN_INVENTORY_AUTH_ERROR: %s", log_ex)

            result: Dict[str, Any] = {
                "success": is_success,
                "dry_run": effective_dry_run,
                "stock_source": stock_source,
                "location_id": location_id,
                "total_skus": total_skus,
                "total_variants_evaluated": total_variants_evaluated,
                "changed_variants": changed_variants,
                "pushed_variants": stats["pushed_variants"],
                "skipped_ineligible": stats["skipped_ineligible"],
                "failed_variants": stats["failed_variants"],
                "auth_stopped": stats["auth_stopped"],
                "batches_sent": stats["batches_sent"],
                "items_sample": items_sample,
            }
            if err_summary:
                result["error"] = err_summary
            return result

        # Session-level AUTOCOMMIT PG advisory lock for full syncs & debounced hooks
        # (prevents debounced Poppies/order hooks from pushing concurrently with scheduled_delta/full).
        is_postgres = False
        if skus is None or reason == "debounced_hook":
            try:
                is_postgres = bool(
                    db.bind is not None and db.bind.dialect.name == "postgresql"
                )
            except Exception:
                is_postgres = False

        async def _run_and_record() -> Dict[str, Any]:
            res = await _execute_sync()
            try:
                pushed = int(res.get("pushed_variants") or 0)
                failed = int(res.get("failed_variants") or 0)
                if not res.get("dry_run") and (pushed > 0 or failed > 0 or not res.get("success", True)):
                    from app.services.sync_monitor_service import sync_monitor_service

                    st = "FAILED" if (not res.get("success", True) or (failed > 0 and pushed == 0)) else ("PARTIAL" if failed > 0 else "SUCCESS")
                    await sync_monitor_service.record_sync_event(
                        db=None,
                        channel_code="HARAVAN",
                        store_code=str(res.get("location_id") or "ALL"),
                        sync_type="STOCK",
                        status=st,
                        sku_count=int(res.get("changed_variants") or pushed + failed),
                        success_count=pushed,
                        failed_count=failed,
                        trigger_source=str(reason or "HARAVAN_SYNC").upper(),
                        summary_message=f"Đồng bộ tồn Haravan ({res.get('stock_source', 'ARITO')}): thành công {pushed}, lỗi {failed}.",
                        root_cause_detail=(str(res.get("error") or "") or None),
                        items_sample=(res.get("items_sample") or [])[:30],
                        endpoint="/com/inventories/adjust.json",
                    )
            except Exception:
                pass
            return res

        if not is_postgres:
            return await _run_and_record()

        lock_key = HARAVAN_INVENTORY_ADVISORY_LOCK_KEY + 1
        async with db.bind.connect() as raw_conn:
            lock_conn = await raw_conn.execution_options(isolation_level="AUTOCOMMIT")
            acquired = bool(
                (
                    await lock_conn.execute(
                        text("SELECT pg_try_advisory_lock(:key)"),
                        {"key": lock_key},
                    )
                ).scalar()
            )
            if not acquired:
                return {
                    "success": True,
                    "dry_run": effective_dry_run,
                    "stock_source": stock_source,
                    "location_id": location_id,
                    "total_skus": 0,
                    "total_variants_evaluated": 0,
                    "changed_variants": 0,
                    "pushed_variants": 0,
                    "skipped_ineligible": 0,
                    "failed_variants": 0,
                    "auth_stopped": False,
                    "batches_sent": 0,
                    "items_sample": [],
                    "skipped": True,
                    "reason": "another_sync_running",
                }
            try:
                return await _run_and_record()
            finally:
                with suppress(Exception):
                    await lock_conn.execute(
                        text("SELECT pg_advisory_unlock(:key)"),
                        {"key": lock_key},
                    )

    # ------------------------------------------------------------------
    # Mappings Browser
    # ------------------------------------------------------------------
    async def list_mappings(
        self,
        db: AsyncSession,
        *,
        search: Optional[str] = None,
        eligible_only: Optional[bool] = None,
        status: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        """Paginated search & filter over `haravan_variant_mappings`."""
        clamped_page = max(1, int(page or 1))
        clamped_size = max(1, min(200, int(page_size or 50)))

        query = select(HaravanVariantMapping)

        if eligible_only is not None:
            query = query.where(
                HaravanVariantMapping.sync_eligible == bool(eligible_only)
            )

        if status:
            norm_st = str(status).strip().upper()
            if norm_st in ("NEVER", "PENDING", "NONE"):
                query = query.where(HaravanVariantMapping.last_sync_status.is_(None))
            else:
                query = query.where(HaravanVariantMapping.last_sync_status == norm_st)

        if search:
            kw_raw = str(search).strip()
            if kw_raw:
                kw = f"%{kw_raw}%"
                search_conds = [
                    HaravanVariantMapping.sku.ilike(kw),
                    HaravanVariantMapping.product_title.ilike(kw),
                    HaravanVariantMapping.variant_title.ilike(kw),
                    cast(HaravanVariantMapping.haravan_variant_id, String).ilike(kw),
                    cast(HaravanVariantMapping.haravan_product_id, String).ilike(kw),
                ]
                if kw_raw.isdigit() and kw_raw.isascii() and len(kw_raw) <= 18:
                    num_val = int(kw_raw)
                    search_conds.append(
                        HaravanVariantMapping.haravan_variant_id == num_val
                    )
                    search_conds.append(
                        HaravanVariantMapping.haravan_product_id == num_val
                    )
                query = query.where(or_(*search_conds))

        total = int(
            (
                await db.execute(select(func.count()).select_from(query.subquery()))
            ).scalar()
            or 0
        )
        total_pages = max(1, (total + clamped_size - 1) // clamped_size) if total else 0

        offset = (clamped_page - 1) * clamped_size
        rows = (
            await db.execute(
                query.order_by(
                    HaravanVariantMapping.sku.asc(),
                    HaravanVariantMapping.haravan_variant_id.asc(),
                )
                .offset(offset)
                .limit(clamped_size)
            )
        ).scalars().all()

        return {
            "items": [_serialize_mapping(r) for r in rows],
            "total": total,
            "page": clamped_page,
            "page_size": clamped_size,
            "total_pages": total_pages,
        }

    # ------------------------------------------------------------------
    # Debounced Real-Time Event Hooks
    # ------------------------------------------------------------------
    def schedule_debounced_skus(self, skus: Iterable[str]) -> None:
        """
        Coalesce changed SKUs and trigger a debounced Haravan inventory sync.
        Strictly no-op in test environment or when `HARAVAN_INVENTORY_SYNC_ENABLED=False`.
        """
        settings = get_settings()
        if (
            str(settings.ENVIRONMENT).lower() == "test"
            or os.environ.get("ENVIRONMENT", "").lower() == "test"
            or os.environ.get("PYTEST_CURRENT_TEST")
            or not bool(getattr(settings, "HARAVAN_INVENTORY_SYNC_ENABLED", True))
        ):
            return

        cleaned = _clean_str_list(skus)
        if not cleaned:
            return

        self._pending_debounced_skus.update(cleaned)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        if self._debounce_task is None or self._debounce_task.done():
            self._debounce_task = loop.create_task(self._run_debounced_flush())

    async def _run_debounced_flush(self) -> None:
        """Sleep debounce window, then sync accumulated SKUs if `auto_sync_enabled` is ON."""
        busy_retries = 0
        try:
            while self._pending_debounced_skus:
                delay = max(
                    0.5,
                    float(
                        getattr(
                            get_settings(), "HARAVAN_INVENTORY_DEBOUNCE_SECONDS", 15.0
                        )
                    ),
                )
                await asyncio.sleep(delay)
                batch_skus = sorted(self._pending_debounced_skus)
                self._pending_debounced_skus.clear()
                if not batch_skus:
                    break

                try:
                    async with AsyncSessionLocal() as db:
                        setting = await self.get_or_create_settings(db)
                        if not setting.auto_sync_enabled:
                            logger.debug(
                                "Skip debounced Haravan inventory push for %d SKUs (auto_sync_enabled=False).",
                                len(batch_skus),
                            )
                            busy_retries = 0
                            continue

                        sync_res = await self.sync_inventory(
                            db,
                            skus=batch_skus,
                            dry_run=False,
                            force_all=False,
                            fetch_live_haravan=False,
                            triggered_by="DEBOUNCE_HOOK",
                            reason="debounced_hook",
                        )
                        if (
                            sync_res.get("skipped")
                            and sync_res.get("reason") == "another_sync_running"
                            and busy_retries < 3
                        ):
                            busy_retries += 1
                            self._pending_debounced_skus.update(batch_skus)
                            logger.debug(
                                "Deferred debounced Haravan sync for %d SKUs (lock busy, retry %d/3).",
                                len(batch_skus),
                                busy_retries,
                            )
                            continue
                        busy_retries = 0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    busy_retries = 0
                    logger.warning(
                        "Debounced Haravan inventory sync failed for %d SKUs: %s",
                        len(batch_skus),
                        exc,
                    )
        except asyncio.CancelledError:
            return

    async def cancel_pending_debounced_syncs(self) -> None:
        """Cancel any pending debounced flush task cleanly on app shutdown."""
        self._pending_debounced_skus.clear()
        task = self._debounce_task
        self._debounce_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(task, timeout=5.0)


haravan_inventory_sync_service = HaravanInventorySyncService()
