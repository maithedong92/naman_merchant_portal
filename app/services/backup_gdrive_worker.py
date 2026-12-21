"""Background Async Scheduler for Tier 2 Offsite Google Drive Backup (UMP).

Checks every 30 minutes (`BACKUP_GDRIVE_CHECK_INTERVAL_SECONDS`):
- If Tier 2 Google Drive backup is enabled and credentials are configured:
  - During 02:00–03:59 ICT (+07:00), runs one `daily` upload per VN calendar day (30d Drive retention).
  - Otherwise, runs an `intraday` upload if the last successful upload is missing or >= 6 hours old (7d Drive retention).
- Uses PostgreSQL advisory lock (when running on PG) to guarantee single-flight across Uvicorn workers.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import logging
import os
from typing import Any, Dict, Optional

from sqlalchemy import text as sa_text

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.services.backup_monitor_service import (
    VN_TZ,
    BackupMonitorService,
    _latest_verified_local_dump,
    _parse_iso,
    _read_json,
    _state_dir,
)

logger = logging.getLogger("naman_portal.backup_gdrive_worker")
_PG_ADVISORY_LOCK_KEY = 8842107


class BackupGdriveWorker:
    """Periodic async worker uploading latest verified local PostgreSQL dumps to Google Drive."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self._is_running: bool = False
        self._stop_event: Optional[asyncio.Event] = None
        self._background_task: Optional[asyncio.Task] = None
        self.last_check_time: Optional[datetime] = None
        self.last_result: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None
        self.consecutive_failures: int = 0

    @staticmethod
    def _decide_due_kind(
        now_utc: datetime,
        gd_state: Dict[str, Any],
        min_interval_hours: float = 6.0,
    ) -> Optional[str]:
        now_vn = now_utc.astimezone(VN_TZ)
        today_vn = now_vn.date().isoformat()

        # Daily window: 02:00–03:59 ICT
        if 2 <= now_vn.hour <= 3:
            if gd_state.get("last_daily_success_date") != today_vn:
                return "daily"

        last_success_dt = _parse_iso(gd_state.get("last_success_at"))
        if last_success_dt is None:
            return "intraday"

        elapsed_hours = (now_utc - last_success_dt).total_seconds() / 3600.0
        if elapsed_hours >= float(min_interval_hours):
            return "intraday"
        return None

    async def run_check_once(self) -> Dict[str, Any]:
        self.settings = get_settings()
        if not getattr(self.settings, "BACKUP_GDRIVE_ENABLED_SCHEDULER", True):
            return {"ok": True, "skipped": True, "reason": "scheduler_disabled"}

        self.last_check_time = datetime.now(timezone.utc)
        lock_acquired = False

        async with AsyncSessionLocal() as db:
            cfg = await BackupMonitorService.get_gdrive_backup_settings(db)
            if not cfg.get("enabled"):
                self.last_error = None
                self.consecutive_failures = 0
                return {"ok": True, "skipped": True, "reason": "gdrive_disabled"}

            if not (cfg.get("client_id") and cfg.get("has_client_secret") and cfg.get("has_token")):
                return {"ok": True, "skipped": True, "reason": "gdrive_unconfigured"}

            if not _latest_verified_local_dump():
                return {"ok": True, "skipped": True, "reason": "no_local_dump"}

            gd_state = _read_json(_state_dir() / "gdrive_status.json") or {}
            min_hours = float(getattr(self.settings, "BACKUP_GDRIVE_MIN_UPLOAD_INTERVAL_HOURS", 6.0) or 6.0)
            due_kind = self._decide_due_kind(self.last_check_time, gd_state, min_interval_hours=min_hours)
            if not due_kind:
                return {"ok": True, "skipped": True, "reason": "not_due"}

            # Cross-worker PG advisory lock (best-effort; SQLite falls through cleanly)
            is_pg = bool(db.bind and db.bind.dialect.name == "postgresql")
            if is_pg:
                try:
                    got = (
                        await db.execute(
                            sa_text("SELECT pg_try_advisory_lock(:k)"),
                            {"k": _PG_ADVISORY_LOCK_KEY},
                        )
                    ).scalar()
                    if not got:
                        return {"ok": True, "skipped": True, "reason": "advisory_lock_held"}
                    lock_acquired = True
                except Exception as exc:
                    logger.warning(f"Cannot acquire PG advisory lock for backup gdrive worker: {exc}")

            try:
                res = await BackupMonitorService.run_gdrive_offsite_backup(
                    db,
                    kind=due_kind,
                    actor=f"scheduler_{due_kind}",
                )
                self.last_result = res
                if res.get("ok"):
                    self.last_error = None
                    self.consecutive_failures = 0
                else:
                    self.last_error = str(res.get("message") or "Google Drive backup failed")
                    self.consecutive_failures += 1
                return res
            finally:
                if lock_acquired:
                    try:
                        await db.execute(
                            sa_text("SELECT pg_advisory_unlock(:k)"),
                            {"k": _PG_ADVISORY_LOCK_KEY},
                        )
                    except Exception:
                        pass

    async def _loop(self) -> None:
        self._is_running = True
        interval = max(
            60,
            int(getattr(self.settings, "BACKUP_GDRIVE_CHECK_INTERVAL_SECONDS", 1800) or 1800),
        )
        logger.info(f"Khởi động BackupGdriveWorker (kiểm tra mỗi {interval}s).")
        try:
            # Small startup delay (90s) so container boot & initial local checks settle first
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=90.0)
                return
            except asyncio.TimeoutError:
                pass

            while not self._stop_event.is_set():
                try:
                    await self.run_check_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.last_error = str(exc)[:300]
                    self.consecutive_failures += 1
                    logger.error(f"BackupGdriveWorker error: {exc}", exc_info=True)

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=float(interval))
                    break
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            pass
        finally:
            self._is_running = False
            logger.info("Đã dừng BackupGdriveWorker.")

    def start_background_worker(self) -> None:
        if (
            self.settings.ENVIRONMENT.lower() == "test"
            or os.environ.get("ENVIRONMENT", "").lower() == "test"
        ):
            return
        if self._background_task and not self._background_task.done():
            return
        self._stop_event = asyncio.Event()
        self._background_task = asyncio.create_task(self._loop(), name="ump-backup-gdrive-worker")

    async def stop_and_wait(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._background_task is not None and not self._background_task.done():
            self._background_task.cancel()
            with suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(self._background_task, timeout=5.0)
        self._is_running = False


backup_gdrive_worker = BackupGdriveWorker()
