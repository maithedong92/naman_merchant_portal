"""
Background Worker for ShopeeMart OAuth Token Keepalive & Periodic Order Polling.
Ensures Shopee Open Platform access/refresh tokens stay proactively refreshed across Uvicorn workers
and polls recent ShopeeMart orders as a fallback when webhooks are delayed or missed.
"""

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import logging
import os
import time
from typing import Any, Dict, List, Optional

from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, pg_advisory_lock
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.modules.shopeemart.service import shopeemart_client

logger = logging.getLogger("naman_portal.shopeemart.worker")

SHOPEEMART_SYNC_ADVISORY_LOCK_KEY = 20261124
TOKEN_REFRESH_LEAD_SECONDS = 2400  # 40 minutes prior to expiry (> 30m health warning threshold)


class ShopeeMartSyncWorker:
    """Periodic background worker for ShopeeMart OAuth token keepalive and order polling."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self._is_running: bool = False
        self._stop_event: Optional[asyncio.Event] = None
        self._background_task: Optional[asyncio.Task] = None
        self.last_sync_time: Optional[datetime] = None
        self.last_summary: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None
        self.consecutive_failures: int = 0
        self._recovery_checked: bool = False
        self._poll_cycle_count: int = 0

    async def sync_once(self, hours_back: int = 24) -> Dict[str, Any]:
        """Execute one ShopeeMart token-refresh + order-poll cycle under a PG advisory lock."""
        self.settings = get_settings()
        if not getattr(self.settings, "SHOPEEMART_ENABLED", True) or not getattr(
            self.settings, "SHOPEEMART_POLL_ENABLED", True
        ):
            return {"success": True, "skipped": True, "reason": "shopeemart_poll_disabled"}

        if not shopeemart_client.is_configured:
            return {"success": True, "skipped": True, "reason": "shopeemart_not_configured"}

        async with AsyncSessionLocal() as db:
            async with pg_advisory_lock(SHOPEEMART_SYNC_ADVISORY_LOCK_KEY, db) as acquired_lock:
                if not acquired_lock:
                    return {"success": True, "skipped": True, "reason": "advisory_lock_busy"}

                try:
                    await shopeemart_client.hydrate_from_db(db)
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    now = time.time()
                    refreshed_shops: List[str] = []
                    refresh_errors: List[Dict[str, str]] = []

                    for sid, entry in list(shopeemart_client._token_cache.items()):
                        if not isinstance(entry, dict) or entry.get("unlinked"):
                            continue
                        rt = str(entry.get("refresh_token") or "").strip()
                        if not rt:
                            continue
                        exp_ts = float(entry.get("expires_at") or 0.0)
                        if exp_ts <= (now + TOKEN_REFRESH_LEAD_SECONDS):
                            try:
                                await shopeemart_client.refresh_access_token(
                                    shop_id=str(sid),
                                    min_remaining_seconds=TOKEN_REFRESH_LEAD_SECONDS,
                                )
                                refreshed_shops.append(str(sid))
                            except Exception as ex:
                                refresh_errors.append({"shop_id": str(sid), "error": str(ex)})
                                logger.warning(f"ShopeeMart keepalive refresh failed for shop {sid}: {ex}")

                    valid_shops: List[str] = []
                    now_after = time.time()
                    for sid, entry in list(shopeemart_client._token_cache.items()):
                        if not isinstance(entry, dict) or entry.get("unlinked"):
                            continue
                        tok = str(entry.get("access_token") or "").strip()
                        exp_ts = float(entry.get("expires_at") or 0.0)
                        if tok and not tok.startswith("mock_") and exp_ts > now_after:
                            valid_shops.append(str(sid))

                    # Prefer polling active StoreChannelMapping outlet shops (skip unmapped root merchant shop)
                    poll_shops = list(valid_shops)
                    if valid_shops:
                        try:
                            from sqlalchemy import select
                            from app.models.channel import Channel
                            from app.models.store import StoreChannelMapping

                            mapped_rows = (
                                await db.execute(
                                    select(StoreChannelMapping.partner_store_id)
                                    .join(Channel, Channel.id == StoreChannelMapping.channel_id)
                                    .where(
                                        Channel.code.in_(["SHOPEEMART", "SHOPEE_MART"]),
                                        StoreChannelMapping.is_active == True,
                                    )
                                )
                            ).scalars().all()
                            mapped_set = {str(x).strip() for x in mapped_rows if x}
                            filtered_shops = [sid for sid in valid_shops if sid in mapped_set]
                            if filtered_shops:
                                poll_shops = filtered_shops
                            try:
                                await db.rollback()
                            except Exception:
                                pass
                        except Exception:
                            pass

                    poll_results: List[Dict[str, Any]] = []
                    total_checked = 0
                    newly_created = 0
                    status_synced = 0
                    if poll_shops:
                        adapter = ShopeeMartChannelAdapter()

                        async def _poll_single_shop(sid: str) -> Dict[str, Any]:
                            async with AsyncSessionLocal() as shop_db:
                                try:
                                    res = await adapter.poll_recent_orders(
                                        db=shop_db,
                                        shop_id=sid,
                                        hours_back=hours_back,
                                    )
                                    await shop_db.commit()
                                    return res
                                except Exception as shop_ex:
                                    try:
                                        await shop_db.rollback()
                                    except Exception:
                                        pass
                                    logger.warning(f"Polling ShopeeMart shop {sid} failed: {shop_ex}")
                                    return {
                                        "shops_polled": [sid],
                                        "total_checked": 0,
                                        "newly_created": 0,
                                        "status_synced": 0,
                                        "errors": [{"shop_id": sid, "error": str(shop_ex)}],
                                        "has_errors": True,
                                    }

                        poll_results = list(
                            await asyncio.gather(*(_poll_single_shop(sid) for sid in poll_shops))
                        )
                        for res in poll_results:
                            total_checked += int(res.get("total_checked", 0) or 0)
                            newly_created += int(res.get("newly_created", 0) or 0)
                            status_synced += int(res.get("status_synced", 0) or 0)

                    poll_has_errors = any(bool(r.get("has_errors")) for r in poll_results)
                    if valid_shops and not poll_has_errors:
                        from app.services.error_service import error_service

                        await error_service.auto_resolve_by_code(
                            db=db,
                            module="SHOPEEMART",
                            error_code="SHOPEEMART_ORDER_POLL_ERROR",
                            resolution_notes="ShopeeMart order polling đã khôi phục và hoạt động bình thường trên tất cả gian hàng.",
                        )
                        await db.commit()

                    self.last_sync_time = datetime.now(timezone.utc)
                    self.last_error = None
                    if (self.consecutive_failures > 0 or not getattr(self, "_recovery_checked", False)) and not refresh_errors:
                        from app.services.error_service import error_service

                        self.consecutive_failures = 0
                        self._recovery_checked = True
                        await error_service.report_worker_recovery(
                            module="SHOPEEMART",
                            error_code="SHOPEEMART_SYNC_FAILED",
                            resolution_notes="ShopeeMart Sync Worker đã khôi phục token keepalive & polling.",
                        )
                    summary = {
                        "success": True,
                        "refreshed_shops": refreshed_shops,
                        "refresh_errors": refresh_errors,
                        "valid_shops": valid_shops,
                        "total_checked": total_checked,
                        "newly_created": newly_created,
                        "status_synced": status_synced,
                        "poll_results": poll_results,
                    }
                    self.last_summary = summary
                    return summary
                except Exception as ex:
                    import traceback
                    from app.services.error_service import error_service

                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    self.last_sync_time = datetime.now(timezone.utc)
                    self.last_error = str(ex)
                    self.consecutive_failures += 1
                    logger.error(f"ShopeeMartSyncWorker cycle failed: {ex}")
                    await error_service.report_worker_failure(
                        module="SHOPEEMART",
                        worker_name="shopeemart_sync_worker",
                        error_code="SHOPEEMART_SYNC_FAILED",
                        error_message=f"Lỗi ShopeeMart Sync Worker: {ex}",
                        consecutive_failures=self.consecutive_failures,
                        stack_trace=traceback.format_exc(),
                    )
                    return {"success": False, "error": str(ex)}

    async def _run_loop(self) -> None:
        assert self._stop_event is not None
        while self._is_running and not self._stop_event.is_set():
            self._poll_cycle_count += 1
            hours_back = 24 if (self._poll_cycle_count == 1 or self._poll_cycle_count % 20 == 0) else 2
            try:
                await self.sync_once(hours_back=hours_back)
            except Exception as exc:
                self.last_error = str(exc)
                logger.error(f"ShopeeMartSyncWorker loop exception: {exc}")

            interval = max(
                10,
                int(getattr(self.settings, "SHOPEEMART_POLL_INTERVAL_SECONDS", 10) or 10),
            )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    def start_background_worker(self) -> None:
        self.settings = get_settings()
        if (
            str(self.settings.ENVIRONMENT).lower() == "test"
            or os.environ.get("ENVIRONMENT", "").lower() == "test"
        ):
            return
        if not getattr(self.settings, "SHOPEEMART_ENABLED", True) or not getattr(
            self.settings, "SHOPEEMART_POLL_ENABLED", True
        ):
            logger.info("ShopeeMartSyncWorker disabled by configuration.")
            return
        if self._is_running and self._background_task and not self._background_task.done():
            return
        self._is_running = True
        self._stop_event = asyncio.Event()
        self._background_task = asyncio.create_task(self._run_loop())
        logger.info("Started ShopeeMartSyncWorker (token keepalive + fallback order poll).")

    def stop_background_worker(self) -> None:
        self._is_running = False
        if self._stop_event is not None:
            self._stop_event.set()

    async def stop_and_wait(self) -> None:
        self.stop_background_worker()
        task = self._background_task
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(task, timeout=5.0)
        self._background_task = None


shopeemart_sync_worker = ShopeeMartSyncWorker()
