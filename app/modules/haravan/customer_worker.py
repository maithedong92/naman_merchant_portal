import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import logging
import os
from typing import Optional

from sqlalchemy import update

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, pg_advisory_lock
from app.models.haravan_customer import HaravanCustomerSyncSetting
from app.modules.haravan.customer_service import (
    HaravanCustomerService,
    _ensure_utc_dt,
    haravan_customer_service,
)

logger = logging.getLogger("naman_portal.haravan.customer_worker")

HARAVAN_CUSTOMER_SYNC_LOCK_KEY = 20261221
BACKFILL_TICK_SLEEP_SECONDS = 20.0
INCREMENTAL_TICK_SLEEP_SECONDS = 600.0
INCREMENTAL_CATCHUP_SLEEP_SECONDS = 15.0
IDLE_SLEEP_SECONDS = 60.0


class HaravanCustomerSyncWorker:
    """
    Background worker keeping `haravan_customers` continuously synced with Haravan Omnichannel:
    1. One-time fast seed from real `haravan_orders` (~10k active customers in seconds).
    2. Gentle resumable `since_id` backfill of full Haravan customer directory (~82k),
       strictly filtering out decoy customers and respecting Haravan rate limits.
    3. Periodic 10-minute incremental sync (`updated_at_min`, ordered `updated_at asc`) once backfill completes.
    """

    def __init__(
        self,
        service: Optional[HaravanCustomerService] = None,
        session_factory=None,
    ):
        self.service = service or haravan_customer_service
        self._session_factory = session_factory
        self._is_running = False
        self._background_task: Optional[asyncio.Task] = None
        self.last_error: Optional[str] = None
        self.consecutive_failures: int = 0
        self._incremental_catchup_pending: bool = False
        self._incremental_catchup_page: int = 1
        self._incremental_catchup_since_at: Optional[datetime] = None
        self._incremental_catchup_watermark: Optional[datetime] = None

    def reset_incremental_catchup_state(self) -> None:
        self._incremental_catchup_pending = False
        self._incremental_catchup_page = 1
        self._incremental_catchup_since_at = None
        self._incremental_catchup_watermark = None

    async def _report_recovery_if_needed(self, prev_failures: int) -> None:
        if prev_failures <= 0 or self._session_factory is not None:
            return
        try:
            from app.services.error_service import error_service

            await error_service.report_worker_recovery(
                module="HARAVAN",
                error_code="HARAVAN_CUSTOMER_SYNC_FAILED",
                resolution_notes="Haravan Customer Sync Worker đã đồng bộ thành công trở lại.",
            )
        except Exception:
            pass

    async def _report_failure_if_production(self, error_msg: str, stack_trace: Optional[str] = None) -> None:
        if self._session_factory is not None:
            return
        try:
            from app.services.error_service import error_service

            await error_service.report_worker_failure(
                module="HARAVAN",
                worker_name="haravan_customer_sync_worker",
                error_code="HARAVAN_CUSTOMER_SYNC_FAILED",
                error_message=error_msg,
                consecutive_failures=self.consecutive_failures,
                stack_trace=stack_trace,
            )
        except Exception:
            pass

    def _get_session_factory(self):
        return self._session_factory or AsyncSessionLocal

    async def run_cycle_once(self) -> float:
        factory = self._get_session_factory()
        async with factory() as db:
            async with pg_advisory_lock(HARAVAN_CUSTOMER_SYNC_LOCK_KEY, db=db) as locked:
                if not locked:
                    return IDLE_SLEEP_SECONDS

                setting = await self.service.get_or_create_settings(db)
                if not setting.sync_enabled:
                    return IDLE_SLEEP_SECONDS

                try:
                    prev_failures = self.consecutive_failures
                    # Step 1: Immediate local seed from real orders (runs once on first startup)
                    if setting.last_seeded_at is None:
                        seed_res = await self.service.seed_customers_from_local_orders(db)
                        logger.info("HaravanCustomerSyncWorker initial seed: %s", seed_res)
                        self.last_error = None
                        self.consecutive_failures = 0
                        await self._report_recovery_if_needed(prev_failures)
                        return 10.0

                    # Step 2: Gentle resumable backfill until complete
                    if not setting.backfill_completed:
                        bf_res = await self.service.backfill_batch_from_haravan(db, max_pages=8)
                        logger.info(
                            "HaravanCustomerSyncWorker backfill batch: fetched=%s real=%s decoy=%s cursor=%s done=%s stalled=%s",
                            bf_res.get("fetched"),
                            bf_res.get("upserted_real"),
                            bf_res.get("skipped_decoy"),
                            bf_res.get("cursor_id"),
                            bf_res.get("completed"),
                            bf_res.get("stalled"),
                        )
                        if bf_res.get("stalled"):
                            self.consecutive_failures += 1
                            self.last_error = f"Backfill stalled at cursor={bf_res.get('cursor_id')}"
                            await self._report_failure_if_production(self.last_error)
                            return min(300.0, 60.0 * self.consecutive_failures)
                        self.last_error = None
                        self.consecutive_failures = 0
                        await self._report_recovery_if_needed(prev_failures)
                        return INCREMENTAL_CATCHUP_SLEEP_SECONDS if bf_res.get("completed") else BACKFILL_TICK_SLEEP_SECONDS

                    # Step 3: Periodic incremental sync every 10 minutes (bypass throttle during has_more catch-up)
                    now_utc = datetime.now(timezone.utc)
                    db_watermark = _ensure_utc_dt(setting.last_incremental_at)
                    # Reset in-memory catch-up cursor if an external manual trigger moved last_incremental_at
                    if (
                        self._incremental_catchup_pending
                        and self._incremental_catchup_watermark is not None
                        and db_watermark != self._incremental_catchup_watermark
                    ):
                        self.reset_incremental_catchup_state()

                    if not self._incremental_catchup_pending and db_watermark is not None:
                        elapsed = (now_utc - db_watermark).total_seconds()
                        if elapsed < INCREMENTAL_TICK_SLEEP_SECONDS:
                            return max(30.0, INCREMENTAL_TICK_SLEEP_SECONDS - elapsed)

                    inc_res = await self.service.sync_incremental_from_haravan(
                        db,
                        max_pages=10,
                        catchup_mode=self._incremental_catchup_pending,
                        start_page=self._incremental_catchup_page,
                        since_override=self._incremental_catchup_since_at,
                    )
                    if inc_res.get("fetched", 0) > 0:
                        logger.info(
                            "HaravanCustomerSyncWorker incremental sync: fetched=%s real=%s decoy=%s has_more=%s next_page=%s next_since=%s",
                            inc_res.get("fetched"),
                            inc_res.get("upserted_real"),
                            inc_res.get("skipped_decoy"),
                            inc_res.get("has_more"),
                            inc_res.get("next_page"),
                            inc_res.get("next_since_at"),
                        )
                    if inc_res.get("stalled"):
                        self.reset_incremental_catchup_state()
                        self.consecutive_failures += 1
                        self.last_error = "Incremental sync stalled without parseable updated_at"
                        await self._report_failure_if_production(self.last_error)
                        return min(300.0, 60.0 * self.consecutive_failures)
                    self.last_error = None
                    self.consecutive_failures = 0
                    await self._report_recovery_if_needed(prev_failures)
                    if inc_res.get("has_more"):
                        self._incremental_catchup_pending = True
                        self._incremental_catchup_page = int(inc_res.get("next_page") or 1)
                        raw_next_since = inc_res.get("next_since_at")
                        self._incremental_catchup_since_at = (
                            _ensure_utc_dt(datetime.fromisoformat(raw_next_since))
                            if isinstance(raw_next_since, str) and raw_next_since
                            else None
                        )
                        raw_eff_wm = inc_res.get("effective_watermark")
                        self._incremental_catchup_watermark = (
                            _ensure_utc_dt(datetime.fromisoformat(raw_eff_wm))
                            if isinstance(raw_eff_wm, str) and raw_eff_wm
                            else _ensure_utc_dt(setting.last_incremental_at)
                        )
                        return INCREMENTAL_CATCHUP_SLEEP_SECONDS
                    self.reset_incremental_catchup_state()
                    return INCREMENTAL_TICK_SLEEP_SECONDS
                except Exception as exc:
                    import traceback

                    self.last_error = str(exc)[:400]
                    self.consecutive_failures += 1
                    logger.warning("HaravanCustomerSyncWorker cycle error: %s", exc)
                    try:
                        await db.rollback()
                        await db.execute(
                            update(HaravanCustomerSyncSetting)
                            .where(HaravanCustomerSyncSetting.id == "default")
                            .values(last_error=self.last_error)
                        )
                        await db.commit()
                    except Exception:
                        with suppress(Exception):
                            await db.rollback()
                    await self._report_failure_if_production(self.last_error, traceback.format_exc())
                    return min(300.0, 60.0 * self.consecutive_failures)

    async def _loop(self) -> None:
        logger.info("Khởi động HaravanCustomerSyncWorker (Hybrid Seed + Backfill + Incremental 10m).")
        try:
            await asyncio.sleep(25.0)
            while self._is_running:
                sleep_s = IDLE_SLEEP_SECONDS
                try:
                    sleep_s = await self.run_cycle_once()
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    self.last_error = str(exc)[:400]
                    logger.error("HaravanCustomerSyncWorker unexpected error: %s", exc)
                    sleep_s = 120.0
                try:
                    await asyncio.sleep(max(10.0, float(sleep_s)))
                except asyncio.CancelledError:
                    break
        except asyncio.CancelledError:
            pass
        finally:
            self._is_running = False

    def start_background_worker(self) -> None:
        app_settings = get_settings()
        if not app_settings.HARAVAN_ENABLED:
            return
        if (
            app_settings.ENVIRONMENT.lower() == "test"
            or os.environ.get("ENVIRONMENT", "").lower() == "test"
            or os.environ.get("PYTEST_CURRENT_TEST")
        ):
            return
        if self._is_running and self._background_task is not None and not self._background_task.done():
            return
        self._is_running = True
        self._background_task = asyncio.create_task(self._loop(), name="haravan_customer_sync_worker")

    def stop_background_worker(self) -> None:
        self._is_running = False
        task = self._background_task
        if task is not None and not task.done():
            with suppress(RuntimeError):
                if not task.get_loop().is_closed():
                    task.cancel()

    async def stop_and_wait(self, timeout: float = 5.0) -> None:
        self.stop_background_worker()
        task = self._background_task
        self._background_task = None
        if task is not None and not task.done():
            with suppress(asyncio.CancelledError, asyncio.TimeoutError, RuntimeError):
                if not task.get_loop().is_closed() and task.get_loop() is asyncio.get_running_loop():
                    await asyncio.wait_for(task, timeout=timeout)


haravan_customer_worker = HaravanCustomerSyncWorker()
