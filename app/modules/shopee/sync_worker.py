"""
Background Sync Worker for Shopee Mall (`SHOPEE`).

Uses dedicated PostgreSQL AUTOCOMMIT advisory lock (`20261215`) so multi-worker Uvicorn
deployments never duplicate polling or leak idle locks:
1. Proactively refreshes Shopee Mall OAuth access token (40m before expiry).
2. Polls recent Shopee Mall orders every 30s (2h window on fast cycles, 24h every 20 cycles)
   when `ShopeeSyncSetting.order_sync_enabled` is True.
3. Triggers periodic stock sync (`stock_sync_interval_seconds`) when `auto_stock_sync_enabled` is True.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import logging
import os
import time
from typing import Any, Dict, Optional

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, pg_advisory_lock
from app.modules.shopee.adapter import ShopeeMallChannelAdapter
from app.modules.shopee.client import shopee_mall_client
from app.modules.shopee.inventory_price_service import shopee_catalog_service

logger = logging.getLogger("naman_portal.modules.shopee.worker")

SHOPEE_SYNC_ADVISORY_LOCK_KEY = 20261215
TOKEN_REFRESH_LEAD_SECONDS = 2400  # 40 minutes prior to expiry


class ShopeeSyncWorker:
    """Periodic background worker for Shopee Mall OAuth keepalive, order polling, and scheduled stock sync."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self._is_running: bool = False
        self._stop_event: Optional[asyncio.Event] = None
        self._background_task: Optional[asyncio.Task] = None
        self.last_sync_time: Optional[datetime] = None
        self.last_summary: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None
        self.consecutive_failures: int = 0
        self._poll_cycle_count: int = 0
        self._last_stock_sync_mono: float = 0.0

    async def sync_once(self, hours_back: int = 2) -> Dict[str, Any]:
        self.settings = get_settings()
        if not getattr(self.settings, "SHOPEE_ENABLED", True) or not getattr(
            self.settings, "SHOPEE_POLL_ENABLED", True
        ):
            return {"success": True, "skipped": True, "reason": "shopee_poll_disabled"}

        if not shopee_mall_client.is_configured:
            return {"success": True, "skipped": True, "reason": "shopee_not_configured"}

        async with AsyncSessionLocal() as db:
            async with pg_advisory_lock(SHOPEE_SYNC_ADVISORY_LOCK_KEY, db) as acquired:
                if not acquired:
                    return {"success": True, "skipped": True, "reason": "advisory_lock_busy"}

                try:
                    await shopee_mall_client.hydrate_from_db(db)
                    setting = await shopee_catalog_service.get_or_create_settings(db)
                    sid = shopee_mall_client.get_active_shop_id(setting.shop_id)

                    token_refreshed = False
                    refresh_error: Optional[str] = None
                    if sid:
                        entry = shopee_mall_client._token_cache.get(sid)
                        if isinstance(entry, dict) and not entry.get("unlinked") and entry.get("refresh_token"):
                            exp_ts = float(entry.get("expires_at") or 0.0)
                            if exp_ts <= (time.time() + TOKEN_REFRESH_LEAD_SECONDS):
                                try:
                                    await shopee_mall_client.refresh_access_token(
                                        shop_id=sid,
                                        min_remaining_seconds=TOKEN_REFRESH_LEAD_SECONDS,
                                    )
                                    token_refreshed = True
                                except Exception as ex:
                                    refresh_error = str(ex)
                                    logger.warning("Shopee Mall token refresh failed for shop %s: %s", sid, ex)

                    poll_summary: Optional[Dict[str, Any]] = None
                    if sid and shopee_mall_client.has_valid_token(sid) and bool(setting.order_sync_enabled):
                        adapter = ShopeeMallChannelAdapter()
                        async with AsyncSessionLocal() as poll_db:
                            poll_summary = await adapter.poll_recent_orders(
                                poll_db,
                                shop_id=sid,
                                hours_back=hours_back,
                            )

                    stock_summary: Optional[Dict[str, Any]] = None
                    interval_sec = max(300, int(setting.stock_sync_interval_seconds or 900))
                    now_mono = time.monotonic()
                    if (
                        sid
                        and shopee_mall_client.has_valid_token(sid)
                        and bool(setting.auto_stock_sync_enabled)
                        and (now_mono - self._last_stock_sync_mono >= interval_sec)
                    ):
                        self._last_stock_sync_mono = now_mono
                        try:
                            async with AsyncSessionLocal() as stock_db:
                                stock_summary = await shopee_catalog_service.sync_stock(
                                    stock_db,
                                    dry_run=False,
                                    triggered_by="WORKER",
                                )
                        except Exception as st_ex:
                            logger.warning("Shopee Mall periodic stock sync failed: %s", st_ex)
                            stock_summary = {"success": False, "error": str(st_ex)}

                    self.last_sync_time = datetime.now(timezone.utc)
                    self.last_error = refresh_error
                    if not refresh_error:
                        self.consecutive_failures = 0

                    summary = {
                        "success": refresh_error is None,
                        "shop_id": sid or None,
                        "token_refreshed": token_refreshed,
                        "refresh_error": refresh_error,
                        "order_poll": poll_summary,
                        "stock_sync": stock_summary,
                        "synced_at": self.last_sync_time.isoformat(),
                    }
                    self.last_summary = summary
                    return summary
                except Exception as ex:
                    self.consecutive_failures += 1
                    self.last_error = str(ex)
                    logger.error("ShopeeSyncWorker cycle error: %s", ex)
                    return {"success": False, "error": str(ex)}

    async def _run_loop(self) -> None:
        self._is_running = True
        self._stop_event = asyncio.Event()
        logger.info("Bắt đầu Shopee Mall Sync Worker (token keepalive + 30s order poll + stock schedule).")

        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), timeout=20.0)

        while not self._stop_event.is_set():
            try:
                self._poll_cycle_count += 1
                hours_back = 24 if (self._poll_cycle_count == 1 or self._poll_cycle_count % 20 == 0) else 2
                await self.sync_once(hours_back=hours_back)
            except Exception as ex:
                logger.error("ShopeeSyncWorker loop unhandled error: %s", ex)

            self.settings = get_settings()
            interval = max(20, int(getattr(self.settings, "SHOPEE_POLL_INTERVAL_SECONDS", 30) or 30))
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=float(interval))

        self._is_running = False

    def start_background_worker(self) -> None:
        if os.environ.get("ENVIRONMENT", "").lower() == "test":
            return
        if self._background_task is not None and not self._background_task.done():
            return
        self._background_task = asyncio.create_task(self._run_loop(), name="shopee_mall_sync_worker")

    def stop_background_worker(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._background_task is not None and not self._background_task.done():
            self._background_task.cancel()

    async def stop_and_wait(self) -> None:
        self.stop_background_worker()
        if self._background_task is not None and not self._background_task.done():
            with suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(self._background_task, timeout=5.0)
        self._is_running = False

    def get_status(self) -> Dict[str, Any]:
        return {
            "is_running": self._is_running,
            "is_configured": shopee_mall_client.is_configured,
            "active_shop_id": shopee_mall_client.get_active_shop_id() or None,
            "last_sync_time": self.last_sync_time.isoformat() if self.last_sync_time else None,
            "consecutive_failures": self.consecutive_failures,
            "last_error": self.last_error,
            "last_summary": self.last_summary,
        }


shopee_sync_worker = ShopeeSyncWorker()
