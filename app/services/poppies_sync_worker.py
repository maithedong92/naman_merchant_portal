"""
Background Worker for Periodic Poppies ERP Pricing, Channel Governance & CTTK Stock Synchronization.
Ensures NAM-UMP prices and availability stay automatically aligned with Poppies ERP and propagate
to GrabMart, ShopeeFood, and ShopeeMart even when Outbox Webhooks are delayed or unavailable.
"""

import asyncio
from datetime import datetime, timezone
import gc
import logging
from typing import Any, Dict, Optional
from sqlalchemy import select, text

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, pg_advisory_lock
from app.models.channel import Channel
from app.models.store import Store
from app.services.channel_service import is_delivery_app_store
from app.services.poppies_channel_push import (
    propagate_channel_menu_to_external_channel,
    propagate_skus_to_external_channel,
)
from app.services.poppies_channels import get_canonical_channel_meta
from app.services.poppies_service import poppies_service

logger = logging.getLogger("naman_portal.poppies.worker")

ADVISORY_LOCK_KEY = 20261107
FULL_RECONCILE_EVERY_N_CYCLES = 144
FULL_RECONCILE_MAX_AGE_SECONDS = 86400
MASTER_DATA_SYNC_INTERVAL_SECONDS = 21600  # Pull active Poppies master SKUs (01+03) every 6 hours


class PoppiesSyncWorker:
    """Periodic background worker pulling Poppies ERP price-books & CTTK stock."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self._is_running: bool = False
        self._background_task: Optional[asyncio.Task] = None
        self._channels_reconciled: bool = False
        self._cycle_count: int = 0
        self.last_sync_time: Optional[datetime] = None
        self.last_summary: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None
        self.consecutive_failures: int = 0
        self._recovery_checked: bool = False
        self._last_user_sync_mono: float = 0.0

    async def sync_once(self, force_full: bool = False) -> Dict[str, Any]:
        """Run one coordinated sync cycle under PostgreSQL advisory lock across Uvicorn workers."""
        async with AsyncSessionLocal() as db:
            # Ensure only 1 Uvicorn worker executes the periodic sync at a time
            async with pg_advisory_lock(ADVISORY_LOCK_KEY, db, fallback_for_mock=True) as acquired:
                if not acquired:
                    return {"success": True, "skipped": True, "reason": "another_worker_running"}

                try:
                    self._cycle_count += 1
                    is_full_cycle = force_full or (
                        self._cycle_count % FULL_RECONCILE_EVERY_N_CYCLES == 0
                    )

                    if not self._channels_reconciled:
                        await poppies_service.reconcile_channels_from_poppies(
                            db=db, sync_store_outlets=True
                        )
                        self._channels_reconciled = True

                    target_channels = (
                        "STORE",
                        "GRAB",
                        "SHOPEEFOOD",
                        "SHOPEEMART",
                        "WEB",
                        "SHOPEE",
                        "LAZADA",
                        "TIKTOK",
                    )
                    ch_rows = (
                        await db.execute(
                            select(Channel).where(Channel.code.in_(target_channels))
                        )
                    ).scalars().all()

                    if not force_full:
                        store_ch = next((c for c in ch_rows if c.code == "STORE"), None)
                        last_at_raw = (store_ch.config or {}).get("last_snapshot_at") if store_ch else None
                        if isinstance(last_at_raw, str) and last_at_raw:
                            try:
                                last_dt = datetime.fromisoformat(last_at_raw.replace("Z", "+00:00"))
                                if last_dt.tzinfo is None:
                                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                                interval_sec = max(60, int(getattr(self.settings, "POPPIES_SYNC_INTERVAL_SECONDS", 300)))
                                cooldown_sec = min(240, max(30, interval_sec - 45))
                                age_sec = (datetime.now(timezone.utc) - last_dt).total_seconds()
                                if 0 <= age_sec < cooldown_sec:
                                    return {
                                        "success": True,
                                        "skipped": True,
                                        "reason": "recently_synced_by_peer_worker",
                                        "age_seconds": round(age_sec, 1),
                                    }
                            except Exception:
                                pass

                    last_ver_by_code: Dict[str, Optional[str]] = {
                        c.code: (c.config or {}).get("last_snapshot_version")
                        for c in ch_rows
                    }
                    # Snapshot configs as plain dicts before loop commits/rollbacks expire ORM rows.
                    config_by_code: Dict[str, Dict[str, Any]] = {
                        c.code: dict(c.config or {}) for c in ch_rows
                    }

                    raw_branch_codes = list(
                        (
                            await db.execute(
                                select(Store.code).where(Store.is_active == True).order_by(Store.code)
                            )
                        ).scalars().all()
                    )
                    branch_codes = [c for c in raw_branch_codes if is_delivery_app_store(c)]
                    if not branch_codes:
                        logger.warning("Poppies sync skipped: no active branches found.")
                        return {"success": True, "skipped": True, "reason": "no_active_branches"}

                    # Periodic Poppies Master Data pull so newly created SKUs (01/03) appear before pricing snapshots
                    master_data_summary: Optional[Dict[str, Any]] = None
                    store_cfg_snap = config_by_code.get("STORE") or {}
                    last_md_raw = store_cfg_snap.get("last_master_data_sync_at")
                    md_due = is_full_cycle or (not isinstance(last_md_raw, str) or not last_md_raw.strip())
                    if not md_due:
                        try:
                            md_dt = datetime.fromisoformat(last_md_raw.replace("Z", "+00:00"))
                            if md_dt.tzinfo is None:
                                md_dt = md_dt.replace(tzinfo=timezone.utc)
                            md_due = (
                                (datetime.now(timezone.utc) - md_dt).total_seconds()
                                >= MASTER_DATA_SYNC_INTERVAL_SECONDS
                            )
                        except Exception:
                            md_due = True
                    if md_due:
                        try:
                            md_status_filter = "ALL" if is_full_cycle else "01,03"
                            master_data_summary = await poppies_service.sync_master_data_from_poppies(
                                db=db,
                                branch_code=branch_codes[0],
                                status_filter=md_status_filter,
                                limit=1000,
                                fetch_all=True,
                                max_pages=60,
                                auto_propagate=False,
                            )
                            store_row = (
                                await db.execute(select(Channel).where(Channel.code == "STORE").limit(1))
                            ).scalar_one_or_none()
                            if store_row is not None:
                                from sqlalchemy.orm.attributes import flag_modified

                                new_cfg = dict(store_row.config or {})
                                new_cfg["last_master_data_sync_at"] = datetime.now(timezone.utc).isoformat()
                                store_row.config = new_cfg
                                flag_modified(store_row, "config")
                                await db.commit()
                                # If new products were created, trigger full snapshot on channels this cycle
                                if int((master_data_summary or {}).get("products_created", 0) or 0) > 0:
                                    is_full_cycle = True
                        except Exception as md_ex:
                            logger.warning(f"Poppies periodic Master Data pull skipped: {md_ex}")
                            try:
                                await db.rollback()
                            except Exception:
                                pass

                    synced_channels = {}
                    overdue_full_used = False
                    for ch_code in target_channels:
                        channel_full = False
                        if (
                            not is_full_cycle
                            and not overdue_full_used
                            and last_ver_by_code.get(ch_code)
                        ):
                            ch_obj_cfg = config_by_code.get(ch_code) or {}
                            last_full_raw = ch_obj_cfg.get("last_full_snapshot_at")
                            is_overdue = (
                                not isinstance(last_full_raw, str)
                                or not last_full_raw.strip()
                            )
                            if not is_overdue:
                                try:
                                    full_dt = datetime.fromisoformat(
                                        last_full_raw.replace("Z", "+00:00")
                                    )
                                    if full_dt.tzinfo is None:
                                        full_dt = full_dt.replace(tzinfo=timezone.utc)
                                    is_overdue = (
                                        (datetime.now(timezone.utc) - full_dt).total_seconds()
                                        >= FULL_RECONCILE_MAX_AGE_SECONDS
                                    )
                                except Exception:
                                    is_overdue = True
                            if is_overdue:
                                channel_full = True
                                overdue_full_used = True

                        try:
                            since_ver = (
                                None
                                if (is_full_cycle or channel_full)
                                else last_ver_by_code.get(ch_code)
                            )
                            ch_meta = get_canonical_channel_meta(ch_code) or {}
                            ch_cfg = config_by_code.get(ch_code)
                            ch_has_partner_pricing = bool(
                                ch_cfg.get(
                                    "has_partner_pricing",
                                    ch_meta.get("has_partner_pricing", False),
                                )
                                if ch_cfg is not None
                                else ch_meta.get("has_partner_pricing", False)
                            )
                            # Only prefer lightweight `/price-book` for STORE-inherited channels;
                            # partner-priced channels must pull full `/snapshots` to preserve channel overrides.
                            use_price_book = (since_ver is None) and (not ch_has_partner_pricing)
                            total_prices_updated = 0
                            total_blocked_skus = 0
                            for b_code in branch_codes:
                                res = await poppies_service.sync_channel_pricing_snapshot(
                                    db=db,
                                    branch_code=b_code,
                                    channel_code=ch_code,
                                    since_version=since_ver,
                                    fmt="map",
                                    auto_propagate=True,
                                    prefer_price_book=use_price_book,
                                )
                                total_prices_updated += res.get("prices_updated", 0)
                                total_blocked_skus += res.get("blocked_skus_count", 0)
                            synced_channels[ch_code] = {
                                "mode": (
                                    "delta"
                                    if since_ver
                                    else ("full_price_book" if use_price_book else "full_snapshot")
                                ),
                                "branches_synced": len(branch_codes),
                                "prices_updated": total_prices_updated,
                                "blocked_skus_count": total_blocked_skus,
                            }
                        except Exception as ch_ex:
                            logger.warning(f"Poppies background pricing sync skipped {ch_code}: {ch_ex}")
                            try:
                                await db.rollback()
                            except Exception:
                                pass
                            synced_channels[ch_code] = {"error": str(ch_ex)}
                        if since_ver is None:
                            gc.collect()
                        await asyncio.sleep(0.15)

                    await db.commit()
                    cttk_res = await poppies_service.sync_stock_cttk_realtime(
                        db=db, create_missing_inventories=True, batch_size=10000
                    )
                    kits_synced = 0
                    try:
                        kit_sync_res = await poppies_service.sync_kits_from_poppies(
                            db=db,
                            category="POPPIES",
                            include_inactive=False,
                            auto_propagate=True,
                        )
                        kits_synced = int((kit_sync_res or {}).get("synced_count", 0) or 0)
                    except Exception as kit_sync_ex:
                        logger.warning(f"Poppies Kit/SO (281-284) pull sync skipped: {kit_sync_ex}")
                        try:
                            await db.rollback()
                        except Exception:
                            pass
                    channel_names_updated = 0
                    try:
                        cname_res = await poppies_service.sync_channel_names_from_poppies(
                            db=db, only_custom=True, auto_propagate=True
                        )
                        channel_names_updated = int((cname_res or {}).get("updated_count", 0) or 0)
                    except Exception as cname_ex:
                        logger.warning(f"Poppies channel names delta/custom sync skipped: {cname_ex}")
                    flipped_skus = cttk_res.get("availability_changed_skus") or []
                    if flipped_skus:
                        for ext_ch in ("GRAB", "SHOPEEFOOD", "SHOPEEMART"):
                            if len(flipped_skus) > 100:
                                await propagate_channel_menu_to_external_channel(
                                    db=db, raw_channel_code=ext_ch
                                )
                            else:
                                await propagate_skus_to_external_channel(
                                    db=db, raw_channel_code=ext_ch, skus=flipped_skus
                                )

                    self.last_sync_time = datetime.now(timezone.utc)
                    self.last_error = None
                    if self.consecutive_failures > 0 or not getattr(self, "_recovery_checked", False):
                        from app.services.error_service import error_service

                        self.consecutive_failures = 0
                        self._recovery_checked = True
                        await error_service.report_worker_recovery(
                            module="POPPIES",
                            error_code="POPPIES_SYNC_FAILED",
                            resolution_notes="Poppies Sync Worker đã khôi phục đồng bộ bình thường.",
                        )
                    summary = {
                        "success": True,
                        "cycle": self._cycle_count,
                        "sync_mode": "full_reconcile" if is_full_cycle else "delta_fast",
                        "channels": synced_channels,
                        "stock_source": cttk_res.get("source", "ARITO_DIRECT"),
                        "stock_fail_closed": bool(cttk_res.get("fail_closed", False)),
                        "stock_error": cttk_res.get("error"),
                        "inventories_updated": cttk_res.get("inventories_updated", 0),
                        "kits_synced": kits_synced,
                        "channel_names_updated": channel_names_updated,
                        "availability_flipped_count": len(flipped_skus),
                        "timestamp": self.last_sync_time.isoformat(),
                    }
                    self.last_summary = summary
                    logger.info(f"✅ Poppies Sync Worker hoàn tất: {summary}")
                    return summary
                except Exception as ex:
                    import traceback
                    from app.services.error_service import error_service

                    self.last_error = str(ex)
                    self.consecutive_failures += 1
                    logger.error(f"Lỗi trong chu kỳ Poppies Sync Worker: {ex}")
                    await error_service.report_worker_failure(
                        module="POPPIES",
                        worker_name="poppies_sync_worker",
                        error_code="POPPIES_SYNC_FAILED",
                        error_message=f"Lỗi chu kỳ Poppies Sync Worker: {ex}",
                        consecutive_failures=self.consecutive_failures,
                        stack_trace=traceback.format_exc(),
                    )
                    return {"success": False, "error": str(ex)}
                finally:
                    try:
                        db.expunge_all()
                    except Exception:
                        pass
                    gc.collect()

    async def _background_loop(self) -> None:
        interval = max(60, int(getattr(self.settings, "POPPIES_SYNC_INTERVAL_SECONDS", 300)))
        logger.info(f"🚀 Poppies Sync Worker đã kích hoạt (chu kỳ {interval}s).")
        self._is_running = True

        # Initial short delay so container startup & TestClient fixtures stay non-blocking
        try:
            await asyncio.sleep(20)
        except asyncio.CancelledError:
            self._is_running = False
            return

        while self._is_running:
            try:
                await self.sync_once()
            except asyncio.CancelledError:
                break
            except Exception as ex:
                logger.error(f"Ngoại lệ trong Poppies Sync Worker: {ex}")

            # Periodic one-way Poppies -> UMP user & password hash sync (15m default, isolated lock)
            try:
                import time as _time
                from app.services.poppies_user_sync_service import poppies_user_sync_service

                self.settings = get_settings()
                user_sync_enabled = bool(getattr(self.settings, "POPPIES_USER_SYNC_ENABLED", True))
                user_sync_interval = max(
                    300,
                    int(getattr(self.settings, "POPPIES_USER_SYNC_INTERVAL_SECONDS", 900) or 900),
                )
                now_mono = _time.monotonic()
                if (
                    user_sync_enabled
                    and poppies_user_sync_service.client.is_user_sync_configured
                    and (self._last_user_sync_mono == 0.0 or (now_mono - self._last_user_sync_mono) >= user_sync_interval)
                ):
                    self._last_user_sync_mono = now_mono
                    async with AsyncSessionLocal() as user_db:
                        await poppies_user_sync_service.sync_users(
                            user_db,
                            full_sync=False,
                            dry_run=False,
                            triggered_by="POPPIES_WORKER",
                        )
            except asyncio.CancelledError:
                break
            except Exception as u_ex:
                logger.warning(f"Chu kỳ đồng bộ User từ Poppies gặp lỗi: {u_ex}")

            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break

        self._is_running = False
        logger.info("Poppies Sync Worker đã dừng an toàn.")

    def start_background_worker(self) -> None:
        if not getattr(self.settings, "POPPIES_SYNC_ENABLED", True):
            logger.info("Cấu hình POPPIES_SYNC_ENABLED=False. Bỏ qua Poppies Sync Worker.")
            return
        if self._background_task is None or self._background_task.done():
            self._background_task = asyncio.create_task(self._background_loop())

    def stop_background_worker(self) -> None:
        self._is_running = False
        if self._background_task and not self._background_task.done():
            self._background_task.cancel()

    async def stop_and_wait(self, timeout: float = 5.0) -> None:
        """Stop the background worker and await task completion up to timeout seconds."""
        self._is_running = False
        task = self._background_task
        if task is None or task.done():
            return
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass


poppies_sync_worker = PoppiesSyncWorker()
