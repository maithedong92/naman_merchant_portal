"""
Background Worker for Periodic GrabMart Order State Reconciliation.
Queries GrabMart Partner API for non-terminal orders older than a configurable age
and catches up missed final state webhooks (DELIVERED, CANCELLED, PICKED_UP, READY).
"""

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import logging
import os
from typing import Any, Dict, Optional

from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.modules.grabmart.adapter import GrabMartChannelAdapter
from app.modules.grabmart.service import grabmart_client

logger = logging.getLogger("naman_portal.grabmart.worker")

GRABMART_RECONCILE_ADVISORY_LOCK_KEY = 20261126


class GrabMartSyncWorker:
    """Periodic background worker reconciling stale GrabMart orders against Partner API."""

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

    async def reconcile_once(
        self,
        min_age_minutes: Optional[int] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """Execute one GrabMart stale-order reconciliation cycle under a PG advisory lock."""
        self.settings = get_settings()
        if not getattr(self.settings, "GRABMART_ENABLED", True) or not getattr(
            self.settings, "GRABMART_RECONCILE_ENABLED", True
        ):
            return {"success": True, "skipped": True, "reason": "grabmart_reconcile_disabled"}

        if not grabmart_client.is_configured:
            return {"success": True, "skipped": True, "reason": "grabmart_not_configured"}

        effective_min_age = (
            int(min_age_minutes)
            if min_age_minutes is not None
            else int(getattr(self.settings, "GRABMART_RECONCILE_MIN_AGE_MINUTES", 15) or 15)
        )

        async with AsyncSessionLocal() as db:
            acquired_lock = False
            is_pg = db.bind is not None and db.bind.dialect.name == "postgresql"
            if is_pg:
                lock_res = await db.execute(
                    text("SELECT pg_try_advisory_lock(:lock_id)"),
                    {"lock_id": GRABMART_RECONCILE_ADVISORY_LOCK_KEY},
                )
                acquired_lock = bool(lock_res.scalar())
                if not acquired_lock:
                    return {"success": True, "skipped": True, "reason": "advisory_lock_busy"}

            try:
                if is_pg and acquired_lock:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                adapter = GrabMartChannelAdapter()
                async with AsyncSessionLocal() as work_db:
                    try:
                        result = await adapter.reconcile_stale_orders(
                            db=work_db,
                            min_age_minutes=effective_min_age,
                            limit=limit,
                        )
                        await work_db.commit()
                    except Exception:
                        try:
                            await work_db.rollback()
                        except Exception:
                            pass
                        raise
                self.last_sync_time = datetime.now(timezone.utc)
                self.last_error = None
                if (self.consecutive_failures > 0 or not getattr(self, "_recovery_checked", False)) and not result.get("errors"):
                    from app.services.error_service import error_service

                    self.consecutive_failures = 0
                    self._recovery_checked = True
                    await error_service.report_worker_recovery(
                        module="GRABMART",
                        error_code="GRABMART_RECONCILE_FAILED",
                        resolution_notes="GrabMart Reconcile Worker đã khôi phục đối soát đơn hàng.",
                    )
                summary = {"success": True, **result}
                self.last_summary = summary
                if result.get("updated", 0) > 0:
                    logger.info(
                        f"GrabMartReconciler reconciled {result['checked']} orders, updated {result['updated']}."
                    )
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
                logger.error(f"GrabMartSyncWorker cycle failed: {ex}")
                await error_service.report_worker_failure(
                    module="GRABMART",
                    worker_name="grabmart_sync_worker",
                    error_code="GRABMART_RECONCILE_FAILED",
                    error_message=f"Lỗi GrabMart Reconcile Worker: {ex}",
                    consecutive_failures=self.consecutive_failures,
                    stack_trace=traceback.format_exc(),
                )
                return {"success": False, "error": str(ex)}
            finally:
                if is_pg and acquired_lock:
                    try:
                        await db.execute(
                            text("SELECT pg_advisory_unlock(:lock_id)"),
                            {"lock_id": GRABMART_RECONCILE_ADVISORY_LOCK_KEY},
                        )
                    except Exception:
                        pass

    async def _run_loop(self) -> None:
        assert self._stop_event is not None
        while self._is_running and not self._stop_event.is_set():
            try:
                await self.reconcile_once()
            except Exception as exc:
                self.last_error = str(exc)
                logger.error(f"GrabMartSyncWorker loop exception: {exc}")

            interval = max(
                60,
                int(getattr(self.settings, "GRABMART_RECONCILE_INTERVAL_SECONDS", 300) or 300),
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
        if not getattr(self.settings, "GRABMART_ENABLED", True) or not getattr(
            self.settings, "GRABMART_RECONCILE_ENABLED", True
        ):
            logger.info("GrabMartSyncWorker disabled by configuration.")
            return
        if self._is_running and self._background_task and not self._background_task.done():
            return
        self._is_running = True
        self._stop_event = asyncio.Event()
        self._background_task = asyncio.create_task(self._run_loop())
        logger.info("Started GrabMartSyncWorker (periodic order state reconciliation).")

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


grabmart_sync_worker = GrabMartSyncWorker()
