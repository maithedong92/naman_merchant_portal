"""
Scheduled Background Worker for Poppies -> GrabMart & ShopeeMart Promotion Synchronization.
Periodically pulls delta promotions from Poppies ERP, stops deactivated/ended UMP campaigns,
evaluates dry-run previews (when `auto_sync_enabled=False`) or executes live sync & rollovers.
"""

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import gc
import logging
import os
from typing import Any, Dict, Optional

from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.services.promotion_sync_service import (
    PROMOTION_SYNC_ADVISORY_LOCK_KEY,
    promotion_sync_service,
)

logger = logging.getLogger("naman_portal.promotion.worker")


class PromotionSyncWorker:
    """Periodic worker coordinating Poppies promotion reconciliation across Uvicorn processes."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self._is_running: bool = False
        self._stop_event: Optional[asyncio.Event] = None
        self._background_task: Optional[asyncio.Task] = None
        self.last_sync_time: Optional[datetime] = None
        self.last_summary: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None
        self.consecutive_failures: int = 0

    async def sync_once(self) -> Dict[str, Any]:
        """Run one full pull + stop-stale + eligible sync/dry-run cycle under PG advisory lock."""
        self.settings = get_settings()
        if not getattr(self.settings, "PROMOTION_SYNC_ENABLED", True):
            return {"success": True, "skipped": True, "reason": "promotion_sync_disabled"}

        async with AsyncSessionLocal() as db:
            is_postgres = False
            try:
                is_postgres = bool(db.bind and db.bind.dialect.name == "postgresql")
            except Exception:
                is_postgres = False

            async def _run_cycle() -> Dict[str, Any]:
                try:
                    pull_res = await promotion_sync_service.pull_promotions_from_poppies(
                        db=db,
                        status="active",
                    )
                    sync_res = await promotion_sync_service.sync_all_eligible(
                        db=db,
                        dry_run=None,
                    )
                    summary = {
                        "success": True,
                        "pulled": pull_res,
                        "synced": sync_res,
                    }
                    self.last_sync_time = datetime.now(timezone.utc)
                    self.last_summary = summary
                    self.last_error = None
                    self.consecutive_failures = 0
                    return summary
                except Exception as ex:
                    self.last_sync_time = datetime.now(timezone.utc)
                    self.last_error = str(ex)
                    self.consecutive_failures += 1
                    logger.error(f"PromotionSyncWorker cycle failed: {ex}")
                    return {"success": False, "error": str(ex)}
                finally:
                    with suppress(Exception):
                        db.expunge_all()
                    gc.collect()

            if not is_postgres:
                return await _run_cycle()

            async with db.bind.connect() as raw_conn:
                lock_conn = await raw_conn.execution_options(isolation_level="AUTOCOMMIT")
                lock_res = await lock_conn.execute(
                    text("SELECT pg_try_advisory_lock(:key)"),
                    {"key": PROMOTION_SYNC_ADVISORY_LOCK_KEY},
                )
                acquired = bool(lock_res.scalar())
                if not acquired:
                    return {"success": True, "skipped": True, "reason": "another_worker_running"}
                try:
                    return await _run_cycle()
                finally:
                    with suppress(Exception):
                        await lock_conn.execute(
                            text("SELECT pg_advisory_unlock(:key)"),
                            {"key": PROMOTION_SYNC_ADVISORY_LOCK_KEY},
                        )

    async def _background_loop(self) -> None:
        assert self._stop_event is not None
        interval = max(120, int(getattr(self.settings, "PROMOTION_SYNC_INTERVAL_SECONDS", 900)))
        logger.info("PromotionSyncWorker started (interval=%ss).", interval)

        # Short startup delay to let Uvicorn + ShopeeMart token hydration settle cleanly.
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=35.0)
            return
        except asyncio.TimeoutError:
            pass

        while self._is_running and not self._stop_event.is_set():
            try:
                await self.sync_once()
            except asyncio.CancelledError:
                break
            except Exception as ex:
                self.last_error = str(ex)
                self.consecutive_failures += 1
                logger.error(f"PromotionSyncWorker loop exception: {ex}")

            self.settings = get_settings()
            interval = max(120, int(getattr(self.settings, "PROMOTION_SYNC_INTERVAL_SECONDS", 900)))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass

    def start_background_worker(self) -> None:
        self.settings = get_settings()
        if (
            str(self.settings.ENVIRONMENT).lower() == "test"
            or os.environ.get("ENVIRONMENT", "").lower() == "test"
            or os.environ.get("PYTEST_CURRENT_TEST")
        ):
            return
        if not getattr(self.settings, "PROMOTION_SYNC_ENABLED", True):
            logger.info("PromotionSyncWorker disabled by configuration.")
            return
        if self._is_running and self._background_task and not self._background_task.done():
            return
        self._is_running = True
        self._stop_event = asyncio.Event()
        self._background_task = asyncio.create_task(self._background_loop())

    def stop_background_worker(self) -> None:
        self._is_running = False
        if self._stop_event is not None:
            self._stop_event.set()
        if self._background_task is not None and not self._background_task.done():
            self._background_task.cancel()

    async def stop_and_wait(self, timeout: float = 5.0) -> None:
        self.stop_background_worker()
        task = self._background_task
        if task is not None and not task.done():
            with suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(task, timeout=timeout)
        self._background_task = None


promotion_sync_worker = PromotionSyncWorker()
