import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import logging
import os
import random
from typing import Optional

from app.core.config import get_settings

from app.core.database import AsyncSessionLocal, pg_advisory_lock
from app.modules.haravan.decoy_service import HaravanDecoyService, haravan_decoy_service

logger = logging.getLogger("naman_portal.haravan.decoy_worker")

HARAVAN_DECOY_ADVISORY_LOCK_KEY = 20261218
IDLE_SLEEP_SECONDS = 30.0
MIN_TICK_SLEEP_SECONDS = 15.0
MAX_TICK_SLEEP_SECONDS = 180.0


class HaravanDecoyWorker:
    """
    Background worker that evenly spaces decoy order creation across 24 hours
    (e.g. 1,000/day ≈ 1 order every ~86.4s ± 20% jitter) and evenly cancels
    previous-day decoy orders on Haravan (`cancel_after_at <= now_utc`).

    Protected by a dedicated AUTOCOMMIT PostgreSQL advisory lock (`pg_advisory_lock`)
    so `db.commit()` never leaks locked connections back to the pool, and paced via
    persisted `setting.last_created_at` so multiple uvicorn workers never double-fire.
    """

    def __init__(
        self,
        service: Optional[HaravanDecoyService] = None,
        session_factory=None,
    ):
        self.service = service or haravan_decoy_service
        self._session_factory = session_factory
        self._is_running = False
        self._background_task: Optional[asyncio.Task] = None
        self._target_interval_seconds: Optional[float] = None

    def _get_session_factory(self):
        return self._session_factory or AsyncSessionLocal

    @staticmethod
    def compute_jittered_interval_seconds(daily_target: int) -> float:
        target = max(1, min(1000, int(daily_target or 1000)))
        base_interval = 86400.0 / float(target)
        jitter = random.uniform(0.80, 1.20)
        return max(MIN_TICK_SLEEP_SECONDS, min(MAX_TICK_SLEEP_SECONDS, base_interval * jitter))

    async def run_cycle_once(self) -> float:
        """
        Execute one safe cycle:
        1. Always process up to 2 due next-day Haravan cancellations (even if creation is paused,
           so previously created decoy orders still get cleaned up on Haravan after 24h!).
        2. If `enabled=True` and `dry_run=False` and `created_today_ict < daily_target` and
           persisted DB pacing interval (`last_created_at`) has elapsed, create 1 decoy order
           and schedule next jittered interval.
        Returns recommended sleep seconds before the next tick.
        """
        factory = self._get_session_factory()
        async with factory() as db:
            async with pg_advisory_lock(HARAVAN_DECOY_ADVISORY_LOCK_KEY, db=db) as locked:
                if not locked:
                    return IDLE_SLEEP_SECONDS

                setting = await self.service.get_or_create_settings(db)

                # Step 1: Always cancel due orders (created >= 24h ago) cleanly, max 2 per tick
                try:
                    cancel_res = await self.service.cancel_due_decoy_orders(db, max_batch=2)
                    if cancel_res.get("cancelled", 0) > 0:
                        logger.info(
                            "HaravanDecoyWorker: đã hủy %s đơn nhiễu đến hạn trên Haravan.",
                            cancel_res["cancelled"],
                        )
                except Exception as cancel_ex:
                    logger.warning("HaravanDecoyWorker cancel step error: %s", cancel_ex)

                # Step 2: Create 1 decoy order if live enabled and under daily ICT cap
                if not setting.enabled or setting.dry_run:
                    return IDLE_SLEEP_SECONDS

                if not (setting.owned_phone_pool or []):
                    return IDLE_SLEEP_SECONDS

                daily_target = max(1, min(1000, int(setting.daily_target or 1000)))
                created_today = await self.service.count_created_today_ict(db)
                if created_today >= daily_target:
                    return 60.0

                base_interval = 86400.0 / float(daily_target)
                min_allowed = max(MIN_TICK_SLEEP_SECONDS, min(MAX_TICK_SLEEP_SECONDS, base_interval * 0.80))
                max_allowed = max(MIN_TICK_SLEEP_SECONDS, min(MAX_TICK_SLEEP_SECONDS, base_interval * 1.20))
                if (
                    self._target_interval_seconds is None
                    or self._target_interval_seconds < min_allowed
                    or self._target_interval_seconds > max_allowed
                ):
                    self._target_interval_seconds = self.compute_jittered_interval_seconds(daily_target)

                now_utc = datetime.now(timezone.utc)
                last_created_at = setting.last_created_at
                if last_created_at is not None:
                    if last_created_at.tzinfo is None:
                        last_created_at = last_created_at.replace(tzinfo=timezone.utc)
                    elapsed = (now_utc - last_created_at).total_seconds()
                    if elapsed < self._target_interval_seconds:
                        remaining = self._target_interval_seconds - elapsed
                        return min(IDLE_SLEEP_SECONDS, max(5.0, remaining))

                try:
                    res = await self.service.create_one_decoy_order(
                        db, dry_run=False, verify_inventory=False, actor="decoy_worker"
                    )
                    logger.info(
                        "HaravanDecoyWorker: tạo đơn nhiễu #%s (id=%s) [%s/%s hôm nay]",
                        res.get("haravan_order_number"),
                        res.get("haravan_order_id"),
                        created_today + 1,
                        daily_target,
                    )
                except Exception as create_ex:
                    logger.warning("HaravanDecoyWorker create step error: %s", create_ex)
                    return 60.0

                next_sleep = self.compute_jittered_interval_seconds(daily_target)
                self._target_interval_seconds = next_sleep
                return min(IDLE_SLEEP_SECONDS, max(5.0, next_sleep))

    async def _loop(self) -> None:
        logger.info("Khởi động HaravanDecoyWorker (mặc định ngủ nhẹ nếu chưa bật live).")
        await asyncio.sleep(15.0)
        while self._is_running:
            sleep_s = IDLE_SLEEP_SECONDS
            try:
                sleep_s = await self.run_cycle_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("HaravanDecoyWorker unexpected error: %s", exc)
                sleep_s = 60.0
            try:
                await asyncio.sleep(max(5.0, float(sleep_s)))
            except asyncio.CancelledError:
                break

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
        self._background_task = asyncio.create_task(self._loop(), name="haravan_decoy_worker")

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


haravan_decoy_worker = HaravanDecoyWorker()
