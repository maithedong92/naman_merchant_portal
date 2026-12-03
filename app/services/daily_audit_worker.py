"""
Scheduled Background Worker for Daily 04:00 AM (Asia/Ho_Chi_Minh) Full Anomaly Audit.
Coordinates wall-clock scheduling across Uvicorn workers via DB lease + PG advisory lock.
"""

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import logging
import os
from typing import Any, Dict, Optional, Set

from app.core.config import get_settings
from app.services.daily_audit_service import daily_audit_service, get_audit_timezone

logger = logging.getLogger("naman_portal.daily_audit.worker")


def compute_next_run_time(
    now_utc: Optional[datetime] = None,
    hour: int = 4,
    minute: int = 0,
    tz_name: str = "Asia/Ho_Chi_Minh",
) -> datetime:
    """Return the next scheduled UTC datetime matching HH:MM in the target local timezone."""
    base_utc = now_utc or datetime.now(timezone.utc)
    if base_utc.tzinfo is None:
        base_utc = base_utc.replace(tzinfo=timezone.utc)
    else:
        base_utc = base_utc.astimezone(timezone.utc)

    tz = get_audit_timezone(tz_name)
    local_now = base_utc.astimezone(tz)
    target_local = local_now.replace(
        hour=max(0, min(23, int(hour))),
        minute=max(0, min(59, int(minute))),
        second=0,
        microsecond=0,
    )
    if target_local <= local_now:
        target_local = target_local + timedelta(days=1)
    return target_local.astimezone(timezone.utc)


class DailyAuditWorker:
    """Daily wall-clock scheduler and async manual runner for full-system anomaly audits."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self._is_running: bool = False
        self._stop_event: Optional[asyncio.Event] = None
        self._background_task: Optional[asyncio.Task] = None
        self._manual_tasks: Set[asyncio.Task] = set()
        self.last_sync_time: Optional[datetime] = None
        self.last_summary: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None
        self.consecutive_failures: int = 0
        self._recovery_checked: bool = False
        self.next_run_time: Optional[datetime] = None

    async def run_scheduled_once(self) -> Dict[str, Any]:
        """Run one scheduled audit cycle and update worker health telemetry."""
        self.settings = get_settings()
        if not getattr(self.settings, "DAILY_AUDIT_ENABLED", True):
            return {"success": True, "skipped": True, "reason": "daily_audit_disabled"}

        result = await daily_audit_service.run_full_audit(
            trigger_type="SCHEDULED",
            triggered_by="scheduler_0400",
            include_live_channels=True,
        )
        self.last_sync_time = datetime.now(timezone.utc)
        self.last_summary = result
        if result.get("success"):
            self.last_error = None
            if not result.get("skipped") and (self.consecutive_failures > 0 or not self._recovery_checked):
                from app.services.error_service import error_service

                self.consecutive_failures = 0
                self._recovery_checked = True
                await error_service.report_worker_recovery(
                    module="SYSTEM",
                    error_code="DAILY_AUDIT_EXECUTION_FAILED",
                    resolution_notes="Daily Audit Worker lúc 04:00 đã chạy thành công trở lại.",
                )
        else:
            self.last_error = str(result.get("error") or "Daily audit failed")
            self.consecutive_failures += 1
        return result

    def schedule_manual_run(self, report_id: str, triggered_by: str) -> asyncio.Task:
        """Launch a pre-allocated manual audit in the background and track its task lifecycle."""

        async def _runner() -> None:
            res = await daily_audit_service.run_full_audit(
                trigger_type="MANUAL",
                triggered_by=triggered_by,
                report_id=report_id,
                include_live_channels=True,
            )
            self.last_sync_time = datetime.now(timezone.utc)
            self.last_summary = res
            if res.get("success"):
                self.last_error = None
                if not res.get("skipped") and (self.consecutive_failures > 0 or not self._recovery_checked):
                    from app.services.error_service import error_service

                    self.consecutive_failures = 0
                    self._recovery_checked = True
                    await error_service.report_worker_recovery(
                        module="SYSTEM",
                        error_code="DAILY_AUDIT_EXECUTION_FAILED",
                        resolution_notes="Daily Audit Worker đã chạy thành công trở lại.",
                    )
            else:
                self.last_error = str(res.get("error") or "Manual audit failed")

        task = asyncio.create_task(_runner())
        self._manual_tasks.add(task)

        def _on_done(done_task: asyncio.Task) -> None:
            self._manual_tasks.discard(done_task)
            try:
                exc = done_task.exception()
                if exc is not None:
                    self.last_error = str(exc)
                    logger.error(f"Manual DailyAudit task error ({report_id}): {exc}")
            except asyncio.CancelledError:
                pass

        task.add_done_callback(_on_done)
        return task

    async def _run_loop(self) -> None:
        assert self._stop_event is not None
        while self._is_running and not self._stop_event.is_set():
            self.settings = get_settings()
            hour = int(getattr(self.settings, "DAILY_AUDIT_HOUR", 4))
            minute = int(getattr(self.settings, "DAILY_AUDIT_MINUTE", 0))
            tz_name = str(
                getattr(self.settings, "DAILY_AUDIT_TIMEZONE", "Asia/Ho_Chi_Minh")
                or "Asia/Ho_Chi_Minh"
            )
            now_utc = datetime.now(timezone.utc)
            next_dt = compute_next_run_time(
                now_utc=now_utc,
                hour=hour,
                minute=minute,
                tz_name=tz_name,
            )
            self.next_run_time = next_dt
            wait_seconds = max(1.0, (next_dt - datetime.now(timezone.utc)).total_seconds())
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_seconds)
                break
            except asyncio.TimeoutError:
                pass

            if not self._is_running or self._stop_event.is_set():
                break

            try:
                res = await self.run_scheduled_once()
                if not res.get("skipped"):
                    logger.info(f"DailyAuditWorker 04:00 cycle finished: {res}")
            except Exception as exc:
                self.last_error = str(exc)
                self.consecutive_failures += 1
                logger.error(f"DailyAuditWorker loop exception: {exc}")

        self.next_run_time = None

    def start_background_worker(self) -> None:
        self.settings = get_settings()
        if (
            str(self.settings.ENVIRONMENT).lower() == "test"
            or os.environ.get("ENVIRONMENT", "").lower() == "test"
        ):
            return
        if not getattr(self.settings, "DAILY_AUDIT_ENABLED", True):
            logger.info("DailyAuditWorker disabled by configuration.")
            return
        if self._is_running and self._background_task and not self._background_task.done():
            return
        self._is_running = True
        self._stop_event = asyncio.Event()
        self._background_task = asyncio.create_task(self._run_loop())
        logger.info(
            "Started DailyAuditWorker (daily %02d:%02d %s).",
            int(getattr(self.settings, "DAILY_AUDIT_HOUR", 4)),
            int(getattr(self.settings, "DAILY_AUDIT_MINUTE", 0)),
            getattr(self.settings, "DAILY_AUDIT_TIMEZONE", "Asia/Ho_Chi_Minh"),
        )

    def stop_background_worker(self) -> None:
        self._is_running = False
        if self._stop_event is not None:
            self._stop_event.set()

    async def stop_and_wait(self) -> None:
        self.stop_background_worker()
        tasks = []
        if self._background_task is not None and not self._background_task.done():
            tasks.append(self._background_task)
        for mt in list(self._manual_tasks):
            if not mt.done():
                tasks.append(mt)
        for t in tasks:
            t.cancel()
        for t in tasks:
            with suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(t, timeout=5.0)
        self._background_task = None
        self.next_run_time = None


daily_audit_worker = DailyAuditWorker()
