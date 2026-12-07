"""
Scheduled Background Worker for Arito/UMP -> Haravan Website Inventory Synchronization.

Coordinates across multiple Uvicorn workers using a PostgreSQL `AUTOCOMMIT` advisory lock.
Each cycle performs:
1. Catalog variant mapping sync (delta every cycle, full reconcile every `full_reconcile_hours`).
2. Inventory evaluation & push (Dry-Run when `auto_sync_enabled=False`, Live when `True`).
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import gc
import logging
import os
import traceback
from typing import Any, Dict, Optional

from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.modules.haravan.inventory_sync_service import (
    HARAVAN_INVENTORY_ADVISORY_LOCK_KEY,
    haravan_inventory_sync_service,
)

logger = logging.getLogger("naman_portal.haravan.inventory_worker")


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class HaravanInventorySyncWorker:
    """Periodic background worker synchronizing Arito/UMP stock to Haravan Website."""

    def __init__(self, session_factory=None) -> None:
        self.settings = get_settings()
        self._session_factory = session_factory
        self._is_running: bool = False
        self._stop_event: Optional[asyncio.Event] = None
        self._background_task: Optional[asyncio.Task] = None
        self.last_sync_time: Optional[datetime] = None
        self.last_summary: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None
        self.consecutive_failures: int = 0
        self._recovery_checked: bool = False
        self._effective_interval_seconds: int = max(
            300,
            min(
                86400,
                int(getattr(self.settings, "HARAVAN_INVENTORY_SYNC_INTERVAL_SECONDS", 1800)),
            ),
        )

    async def sync_once(self) -> Dict[str, Any]:
        """Run one catalog + inventory sync cycle under PG AUTOCOMMIT advisory lock."""
        self.settings = get_settings()
        if not getattr(self.settings, "HARAVAN_INVENTORY_SYNC_ENABLED", True):
            return {
                "success": True,
                "skipped": True,
                "reason": "haravan_inventory_sync_disabled",
            }

        factory = self._session_factory or AsyncSessionLocal
        async with factory() as db:
            is_postgres = False
            try:
                is_postgres = bool(db.bind and db.bind.dialect.name == "postgresql")
            except Exception:
                is_postgres = False

            async def _run_cycle() -> Dict[str, Any]:
                from app.services.error_service import error_service

                try:
                    setting = await haravan_inventory_sync_service.get_or_create_settings(db)
                    self._effective_interval_seconds = max(
                        300, min(86400, int(setting.interval_seconds or 1800))
                    )
                    now_utc = datetime.now(timezone.utc)
                    reconcile_hours = max(1, int(setting.full_reconcile_hours or 24))
                    last_full = _as_utc(setting.last_full_reconcile_at)
                    is_full_reconcile = (
                        setting.last_catalog_sync_at is None
                        or last_full is None
                        or (now_utc - last_full) >= timedelta(hours=reconcile_hours)
                    )

                    catalog_res = await haravan_inventory_sync_service.sync_catalog_mappings(
                        db,
                        full_sync=is_full_reconcile,
                    )
                    stock_res = await haravan_inventory_sync_service.sync_inventory(
                        db,
                        dry_run=None,
                        force_all=False,
                        fetch_live_haravan=is_full_reconcile,
                        triggered_by="WORKER",
                        reason="scheduled_full" if is_full_reconcile else "scheduled_delta",
                    )

                    if is_full_reconcile and stock_res.get("success"):
                        refreshed = await haravan_inventory_sync_service.get_or_create_settings(db)
                        if refreshed.last_full_reconcile_at is None or (
                            last_full is not None
                            and _as_utc(refreshed.last_full_reconcile_at) == last_full
                        ):
                            refreshed.last_full_reconcile_at = datetime.now(timezone.utc)
                            await db.commit()

                    summary = {
                        "success": bool(stock_res.get("success")),
                        "is_full_reconcile": is_full_reconcile,
                        "catalog": catalog_res,
                        "inventory": stock_res,
                    }
                    self.last_sync_time = datetime.now(timezone.utc)
                    self.last_summary = summary

                    if not stock_res.get("success"):
                        err_msg = str(
                            stock_res.get("error")
                            or "Chu kỳ đồng bộ tồn kho Haravan thất bại."
                        )
                        self.last_error = err_msg
                        self.consecutive_failures += 1
                        await error_service.report_worker_failure(
                            module="HARAVAN",
                            worker_name="haravan_inventory_sync_worker",
                            error_code="HARAVAN_INVENTORY_SYNC_FAILED",
                            error_message=err_msg,
                            consecutive_failures=self.consecutive_failures,
                        )
                        return summary

                    prev_failures = self.consecutive_failures
                    self.last_error = None
                    self.consecutive_failures = 0
                    if prev_failures > 0 or not self._recovery_checked:
                        self._recovery_checked = True
                        await error_service.report_worker_recovery(
                            module="HARAVAN",
                            error_code="HARAVAN_INVENTORY_SYNC_FAILED",
                            resolution_notes=(
                                "Haravan Inventory Sync Worker đã đồng bộ thành công trở lại."
                            ),
                        )
                    return summary
                except Exception as ex:
                    err_msg = f"Lỗi chu kỳ HaravanInventorySyncWorker: {ex}"
                    logger.error(err_msg)
                    self.last_sync_time = datetime.now(timezone.utc)
                    self.last_error = err_msg
                    self.consecutive_failures += 1
                    await error_service.report_worker_failure(
                        module="HARAVAN",
                        worker_name="haravan_inventory_sync_worker",
                        error_code="HARAVAN_INVENTORY_SYNC_FAILED",
                        error_message=err_msg,
                        consecutive_failures=self.consecutive_failures,
                        stack_trace=traceback.format_exc(),
                    )
                    return {"success": False, "error": err_msg}
                finally:
                    with suppress(Exception):
                        db.expunge_all()
                    gc.collect()

            if not is_postgres:
                return await _run_cycle()

            async with db.bind.connect() as raw_conn:
                lock_conn = await raw_conn.execution_options(
                    isolation_level="AUTOCOMMIT"
                )
                lock_res = await lock_conn.execute(
                    text("SELECT pg_try_advisory_lock(:key)"),
                    {"key": HARAVAN_INVENTORY_ADVISORY_LOCK_KEY},
                )
                acquired = bool(lock_res.scalar())
                if not acquired:
                    return {
                        "success": True,
                        "skipped": True,
                        "reason": "another_worker_running",
                    }
                try:
                    return await _run_cycle()
                finally:
                    with suppress(Exception):
                        await lock_conn.execute(
                            text("SELECT pg_advisory_unlock(:key)"),
                            {"key": HARAVAN_INVENTORY_ADVISORY_LOCK_KEY},
                        )

    async def _background_loop(self) -> None:
        assert self._stop_event is not None
        logger.info(
            "HaravanInventorySyncWorker started (interval=%ss).",
            self._effective_interval_seconds,
        )

        # Short startup delay so DB & other workers finish booting cleanly
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=45.0)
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
                logger.error("HaravanInventorySyncWorker loop exception: %s", ex)

            interval = max(300, min(86400, int(self._effective_interval_seconds or 1800)))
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
        if not getattr(self.settings, "HARAVAN_INVENTORY_SYNC_ENABLED", True):
            logger.info("HaravanInventorySyncWorker disabled by configuration.")
            return
        if (
            self._is_running
            and self._background_task is not None
            and not self._background_task.done()
        ):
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

    def get_status(self) -> Dict[str, Any]:
        return {
            "is_enabled": bool(
                getattr(get_settings(), "HARAVAN_INVENTORY_SYNC_ENABLED", True)
            ),
            "is_running": bool(self._is_running),
            "interval_seconds": int(self._effective_interval_seconds),
            "last_sync_time": (
                self.last_sync_time.isoformat() if self.last_sync_time else None
            ),
            "last_error": self.last_error,
            "consecutive_failures": int(self.consecutive_failures),
            "last_summary": self.last_summary,
        }


haravan_inventory_sync_worker = HaravanInventorySyncWorker()
