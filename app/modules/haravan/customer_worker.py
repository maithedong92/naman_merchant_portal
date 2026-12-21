import asyncio
from datetime import datetime, timezone
import logging
from typing import Optional

from app.core.database import AsyncSessionLocal, pg_advisory_lock
from app.modules.haravan.customer_service import (
    HaravanCustomerService,
    haravan_customer_service,
)

logger = logging.getLogger("naman_portal.haravan.customer_worker")

HARAVAN_CUSTOMER_SYNC_LOCK_KEY = 20261221
BACKFILL_TICK_SLEEP_SECONDS = 20.0
INCREMENTAL_TICK_SLEEP_SECONDS = 600.0
IDLE_SLEEP_SECONDS = 60.0


class HaravanCustomerSyncWorker:
    """
    Background worker keeping `haravan_customers` continuously synced with Haravan Omnichannel:
    1. One-time fast seed from real `haravan_orders` (~10k active customers in seconds).
    2. Gentle resumable `since_id` backfill of full Haravan customer directory (~82k),
       strictly filtering out decoy customers and respecting Haravan rate limits.
    3. Periodic 10-minute incremental sync (`updated_at_min`) once backfill completes.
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
                    # Step 1: Immediate local seed from real orders (runs once on first startup)
                    if setting.last_seeded_at is None:
                        seed_res = await self.service.seed_customers_from_local_orders(db)
                        logger.info("HaravanCustomerSyncWorker initial seed: %s", seed_res)
                        self.last_error = None
                        self.consecutive_failures = 0
                        return 10.0

                    # Step 2: Gentle resumable backfill until complete
                    if not setting.backfill_completed:
                        bf_res = await self.service.backfill_batch_from_haravan(db, max_pages=8)
                        logger.info(
                            "HaravanCustomerSyncWorker backfill batch: fetched=%s real=%s decoy=%s cursor=%s done=%s",
                            bf_res.get("fetched"),
                            bf_res.get("upserted_real"),
                            bf_res.get("skipped_decoy"),
                            bf_res.get("cursor_id"),
                            bf_res.get("completed"),
                        )
                        self.last_error = None
                        self.consecutive_failures = 0
                        return INCREMENTAL_TICK_SLEEP_SECONDS if bf_res.get("completed") else BACKFILL_TICK_SLEEP_SECONDS

                    # Step 3: Periodic incremental sync every 10 minutes
                    now_utc = datetime.now(timezone.utc)
                    if setting.last_incremental_at is not None:
                        last_inc = setting.last_incremental_at
                        if last_inc.tzinfo is None:
                            last_inc = last_inc.replace(tzinfo=timezone.utc)
                        elapsed = (now_utc - last_inc).total_seconds()
                        if elapsed < INCREMENTAL_TICK_SLEEP_SECONDS:
                            return max(30.0, INCREMENTAL_TICK_SLEEP_SECONDS - elapsed)

                    inc_res = await self.service.sync_incremental_from_haravan(db, max_pages=10)
                    if inc_res.get("fetched", 0) > 0:
                        logger.info(
                            "HaravanCustomerSyncWorker incremental sync: fetched=%s real=%s decoy=%s",
                            inc_res.get("fetched"),
                            inc_res.get("upserted_real"),
                            inc_res.get("skipped_decoy"),
                        )
                    self.last_error = None
                    self.consecutive_failures = 0
                    return INCREMENTAL_TICK_SLEEP_SECONDS
                except Exception as exc:
                    self.last_error = str(exc)[:400]
                    self.consecutive_failures += 1
                    logger.warning("HaravanCustomerSyncWorker cycle error: %s", exc)
                    try:
                        setting.last_error = self.last_error
                        await db.commit()
                    except Exception:
                        pass
                    return min(300.0, 60.0 * self.consecutive_failures)

    async def _loop(self) -> None:
        logger.info("Khởi động HaravanCustomerSyncWorker (Hybrid Seed + Backfill + Incremental 10m).")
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

    def start_background_worker(self) -> None:
        if self._is_running:
            return
        self._is_running = True
        self._background_task = asyncio.create_task(self._loop(), name="haravan_customer_sync_worker")

    async def stop_background_worker(self) -> None:
        self._is_running = False
        if self._background_task is not None:
            self._background_task.cancel()
            try:
                await self._background_task
            except asyncio.CancelledError:
                pass
            self._background_task = None


haravan_customer_worker = HaravanCustomerSyncWorker()
