import asyncio
from contextlib import asynccontextmanager
import copy
from datetime import datetime, timezone
import inspect
import logging
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.models.haravan_decoy import HaravanDecoyOrder
from app.models.haravan_order import HaravanOrder
from app.modules.haravan.client import HaravanClient

logger = logging.getLogger("naman_portal.haravan.sync")

HARAVAN_ADVISORY_LOCK_KEY = 20261108
MAX_SEEN_ORDER_VERSIONS = 2000


class HaravanSyncWorker:
    """
    Background Worker đồng bộ đơn hàng từ Haravan Omnichannel về PostgreSQL (`haravan_orders`).
    Đồng bộ song song luồng updated_at desc và created_at desc để không sót đơn mới khi có bulk update.
    Đảm bảo 100% nguyên tắc bảo toàn trường 'internal' (phân tuyến & trạng thái xử lý).
    """

    def __init__(self, client: Optional[HaravanClient] = None, session_factory=None):
        self.settings = get_settings()
        self.client = client or HaravanClient()
        self._session_factory = session_factory
        self._is_running = False
        self._background_task: Optional[asyncio.Task] = None
        self._seen_order_versions: Dict[str, str] = {}

        # Statistics & Status
        self.last_sync_time: Optional[datetime] = None
        self.last_sync_count: int = 0
        self.total_synced_in_session: int = 0
        self.last_error: Optional[str] = None
        self.consecutive_failures: int = 0
        self._recovery_checked: bool = False

    def close(self):
        """No-op kept for clean application shutdown compatibility."""
        return None

    @asynccontextmanager
    async def _session_scope(self, db: Optional[AsyncSession] = None):
        if db is not None:
            yield db, False
            return
        factory = self._session_factory or AsyncSessionLocal
        async with factory() as session:
            try:
                yield session, True
            except Exception:
                await session.rollback()
                raise

    @staticmethod
    def normalize_order_doc(doc: Dict[str, Any]) -> Dict[str, Any]:
        """Chuẩn hóa cấu trúc đơn hàng trước khi upsert vào PostgreSQL."""
        clean_doc = copy.deepcopy(doc)
        if "id" in clean_doc:
            clean_doc["id"] = str(clean_doc["id"])

        # Luôn loại bỏ 'internal' khỏi payload cập nhật để không ghi đè dữ liệu phân tuyến
        clean_doc.pop("internal", None)
        return clean_doc

    @staticmethod
    def _order_fingerprint(order_doc: Dict[str, Any]) -> Optional[str]:
        """Return version fingerprint when `updated_at` is present, else None."""
        updated_at = order_doc.get("updated_at")
        if not updated_at:
            return None
        return (
            f"{updated_at}|{order_doc.get('financial_status')}|"
            f"{order_doc.get('fulfillment_status')}|{order_doc.get('cancelled_status')}"
        )

    def _record_seen_fingerprint(self, oid: str, fp: Optional[str]) -> None:
        if fp is None:
            return
        if len(self._seen_order_versions) >= MAX_SEEN_ORDER_VERSIONS and oid not in self._seen_order_versions:
            for drop_k in list(self._seen_order_versions.keys())[: MAX_SEEN_ORDER_VERSIONS // 4]:
                self._seen_order_versions.pop(drop_k, None)
        self._seen_order_versions[oid] = fp

    def _record_pending_fingerprints(
        self, pending_fps: List[Tuple[str, Optional[str]]]
    ) -> None:
        for oid, fp in pending_fps:
            self._record_seen_fingerprint(oid, fp)

    @staticmethod
    def _build_default_internal(
        order_doc: Dict[str, Any], sync_method: str = "BACKGROUND_WORKER"
    ) -> Dict[str, Any]:
        is_haravan_cancelled = str(order_doc.get("cancelled_status") or "").strip().lower() == "cancelled"
        now_utc_iso = datetime.now(timezone.utc).isoformat()

        default_internal: Dict[str, Any] = {
            "order_processing_status": "Đã hủy" if is_haravan_cancelled else "Đơn hàng mới",
            "assigned_store": None,
            "assignment_reason": None,
            "assignment_note": None,
            "assigned_at": None,
            "assigned_by": None,
            "history": [
                {
                    "timestamp": now_utc_iso,
                    "action": "Đồng bộ hủy từ Haravan" if is_haravan_cancelled else "Đồng bộ đơn hàng từ Haravan",
                    "user": "system_haravan_sync",
                    "details": (
                        "Đơn hàng đã bị hủy trên Haravan (cancelled_status=cancelled)"
                        if is_haravan_cancelled
                        else "Đơn hàng mới được tiếp nhận qua Haravan Omnichannel"
                    ),
                }
            ],
            "sync_info": {
                "sync_time": now_utc_iso,
                "sync_source": "HARAVAN",
                "sync_method": sync_method,
            },
        }
        if is_haravan_cancelled:
            default_internal["cancel_reason"] = "Đồng bộ hủy từ Haravan"
            default_internal["cancelled_by"] = "system_haravan_sync"
            default_internal["cancelled_at"] = now_utc_iso
        return default_internal

    @staticmethod
    def _apply_existing_order_update(
        row: HaravanOrder,
        norm_doc: Dict[str, Any],
        now_utc: datetime,
    ) -> None:
        """Update Haravan-owned payload & mirror fields while strictly preserving `internal`."""
        mirrors = HaravanOrder.extract_mirror_fields(norm_doc, row.internal)
        row.payload = norm_doc
        row.order_number = mirrors["order_number"]
        row.source = mirrors["source"]
        row.cancelled_status = mirrors["cancelled_status"]
        row.financial_status = mirrors["financial_status"]
        row.fulfillment_status = mirrors["fulfillment_status"]
        row.total_price = mirrors["total_price"]
        row.customer_name = mirrors["customer_name"]
        row.customer_phone = mirrors["customer_phone"]
        row.haravan_created_at = mirrors["haravan_created_at"]
        row.haravan_updated_at = mirrors["haravan_updated_at"]
        row.synced_at = now_utc

        is_haravan_cancelled = str(norm_doc.get("cancelled_status") or "").strip().lower() == "cancelled"
        if is_haravan_cancelled and row.order_processing_status not in ("Hoàn thành", "Đã hủy"):
            now_utc_iso = now_utc.isoformat()
            new_internal = copy.deepcopy(row.internal) if isinstance(row.internal, dict) else {}
            new_internal["order_processing_status"] = "Đã hủy"
            new_internal["cancel_reason"] = "Đồng bộ hủy từ Haravan"
            new_internal["cancelled_by"] = "system_haravan_sync"
            new_internal["cancelled_at"] = now_utc_iso
            history = list(new_internal.get("history") or [])
            history.append(
                {
                    "timestamp": now_utc_iso,
                    "action": "Đồng bộ hủy từ Haravan",
                    "user": "system_haravan_sync",
                    "details": "Đơn hàng đã bị hủy trên Haravan (cancelled_status=cancelled)",
                }
            )
            new_internal["history"] = history
            row.internal = new_internal
            row.order_processing_status = "Đã hủy"

    async def upsert_order(
        self,
        db: AsyncSession,
        order_doc: Dict[str, Any],
        sync_method: str = "BACKGROUND_WORKER",
    ) -> bool:
        """Upsert a single Haravan order document into PostgreSQL."""
        processed, _, _ = await self._upsert_orders_batch(
            db,
            [order_doc],
            sync_method=sync_method,
            bypass_fingerprint=True,
        )
        return processed > 0

    async def _upsert_orders_batch(
        self,
        db: AsyncSession,
        raw_orders: List[Dict[str, Any]],
        sync_method: str = "BACKGROUND_WORKER",
        bypass_fingerprint: bool = False,
        pending_fingerprints: Optional[List[Tuple[str, Optional[str]]]] = None,
    ) -> Tuple[int, int, int]:
        """Deduplicate and upsert a batch of raw Haravan orders into PostgreSQL."""
        candidates: List[Tuple[str, Dict[str, Any], Optional[str]]] = []
        seen_ids: set = set()
        skipped = 0
        unchanged = 0

        for raw in raw_orders:
            if not isinstance(raw, dict) or not raw.get("order_number") or not raw.get("id"):
                skipped += 1
                continue
            oid = str(raw["id"])
            if oid in seen_ids:
                continue
            seen_ids.add(oid)

            norm = self.normalize_order_doc(raw)
            fp = self._order_fingerprint(norm)
            if not bypass_fingerprint and fp is not None and self._seen_order_versions.get(oid) == fp:
                unchanged += 1
                continue
            candidates.append((oid, norm, fp))

        if not candidates:
            return 0, unchanged, skipped

        existing_map: Dict[str, HaravanOrder] = {}
        decoy_ids: set = set()
        candidate_ids = [oid for oid, _, _ in candidates]
        for idx in range(0, len(candidate_ids), 500):
            chunk = candidate_ids[idx : idx + 500]
            rows = (
                await db.execute(select(HaravanOrder).where(HaravanOrder.id.in_(chunk)))
            ).scalars().all()
            for r in rows:
                existing_map[str(r.id)] = r
            try:
                decoy_rows = (
                    await db.execute(
                        select(HaravanDecoyOrder.haravan_order_id).where(
                            HaravanDecoyOrder.haravan_order_id.in_(chunk)
                        )
                    )
                ).scalars().all()
                for did in decoy_rows:
                    decoy_ids.add(str(did))
            except Exception:
                pass

        now_utc = datetime.now(timezone.utc)
        processed = 0
        for oid, norm, fp in candidates:
            existing_row = existing_map.get(oid)
            is_decoy_order = oid in decoy_ids or bool(existing_row and getattr(existing_row, "is_decoy", False))
            if existing_row is not None:
                self._apply_existing_order_update(existing_row, norm, now_utc)
                if is_decoy_order:
                    existing_row.is_decoy = True
                    existing_row.order_processing_status = "Đã hủy"
                    existing_row.assigned_store = None
                    decoy_internal = copy.deepcopy(existing_row.internal) if isinstance(existing_row.internal, dict) else {}
                    decoy_internal["is_decoy"] = True
                    decoy_internal["order_processing_status"] = "Đã hủy"
                    decoy_internal["assigned_store"] = None
                    decoy_internal.setdefault("cancel_reason", "Hệ thống lọc tự động (Decoy/Anti-Leak)")
                    existing_row.internal = decoy_internal
            else:
                default_internal = self._build_default_internal(norm, sync_method=sync_method)
                if is_decoy_order:
                    now_iso = now_utc.isoformat()
                    default_internal["is_decoy"] = True
                    default_internal["order_processing_status"] = "Đã hủy"
                    default_internal["assigned_store"] = None
                    default_internal["cancel_reason"] = "Hệ thống lọc tự động (Decoy/Anti-Leak)"
                    default_internal["cancelled_by"] = "system_haravan_decoy"
                    default_internal["cancelled_at"] = now_iso
                mirrors = HaravanOrder.extract_mirror_fields(norm, default_internal)
                new_row = HaravanOrder(
                    id=oid,
                    **mirrors,
                    payload=norm,
                    internal=default_internal,
                    synced_at=now_utc,
                    is_decoy=is_decoy_order,
                )
                db.add(new_row)
                existing_map[oid] = new_row

            processed += 1
            if pending_fingerprints is not None:
                pending_fingerprints.append((oid, fp))

        await db.flush()
        return processed, unchanged, skipped

    @staticmethod
    def _merge_dedup_orders(*batches: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        merged: List[Dict[str, Any]] = []
        seen_ids: set = set()
        for batch in batches:
            for order in batch or []:
                oid = str(order.get("id") or "").strip() if isinstance(order, dict) else ""
                if not oid:
                    merged.append(order)
                    continue
                if oid not in seen_ids:
                    seen_ids.add(oid)
                    merged.append(order)
        return merged

    async def sync_once(
        self,
        limit: Optional[int] = None,
        include_created_sweep: bool = True,
        created_lookback_hours: int = 48,
        bypass_fingerprint: bool = False,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """
        Thực hiện một chu kỳ đồng bộ đơn hàng từ Haravan API về PostgreSQL (`haravan_orders`).
        Kết hợp `updated_at desc` + `created_at desc` (48h) để không bao giờ bị sót đơn mới khi Haravan bulk-update.
        """
        effective_limit = limit or self.settings.HARAVAN_SYNC_LIMIT
        logger.info(f"Bắt đầu đồng bộ Haravan (tối đa {effective_limit} đơn/luồng)...")

        try:
            updated_orders = await self.client.fetch_latest_orders(limit=effective_limit)
            created_orders: List[Dict[str, Any]] = []
            if include_created_sweep and hasattr(self.client, "fetch_recent_created_orders"):
                res_created = self.client.fetch_recent_created_orders(
                    hours=created_lookback_hours, limit=effective_limit
                )
                if inspect.isawaitable(res_created):
                    created_orders = await res_created or []

            orders = self._merge_dedup_orders(updated_orders or [], created_orders)
            if not orders:
                self.last_sync_time = datetime.now(timezone.utc)
                self.last_sync_count = 0
                return {"success": True, "processed": 0, "unchanged": 0, "skipped": 0, "total": 0}

            pending_fps: List[Tuple[str, Optional[str]]] = []
            async with self._session_scope(db) as (session, owns_session):
                processed, unchanged, skipped = await self._upsert_orders_batch(
                    session,
                    orders,
                    sync_method="BACKGROUND_WORKER",
                    bypass_fingerprint=bypass_fingerprint,
                    pending_fingerprints=pending_fps,
                )
                if owns_session and processed > 0:
                    await session.commit()
                    self._record_pending_fingerprints(pending_fps)

            self.last_sync_time = datetime.now(timezone.utc)
            self.last_sync_count = processed
            self.total_synced_in_session += processed
            self.last_error = None
            if self.consecutive_failures > 0 or not getattr(self, "_recovery_checked", False):
                from app.services.error_service import error_service

                self.consecutive_failures = 0
                self._recovery_checked = True
                await error_service.report_worker_recovery(
                    module="HARAVAN",
                    error_code="HARAVAN_SYNC_FAILED",
                    resolution_notes="Haravan Sync Worker đã đồng bộ thành công trở lại.",
                )

            logger.info(
                f"✅ Đồng bộ Haravan hoàn tất: {processed} đơn cập nhật, {unchanged} không đổi, {skipped} bỏ qua (tổng quét {len(orders)})."
            )
            return {
                "success": True,
                "processed": processed,
                "unchanged": unchanged,
                "skipped": skipped,
                "total": len(orders),
                "timestamp": self.last_sync_time.isoformat(),
            }

        except Exception as ex:
            import traceback
            from app.services.error_service import error_service

            error_msg = f"Lỗi trong chu kỳ đồng bộ Haravan: {str(ex)}"
            logger.error(error_msg)
            self.last_error = error_msg
            self.consecutive_failures += 1
            await error_service.report_worker_failure(
                module="HARAVAN",
                worker_name="haravan_sync_worker",
                error_code="HARAVAN_SYNC_FAILED",
                error_message=error_msg,
                consecutive_failures=self.consecutive_failures,
                stack_trace=traceback.format_exc(),
            )
            return {"success": False, "error": error_msg}

    async def sync_order_by_code(
        self, order_code: str, db: Optional[AsyncSession] = None
    ) -> Dict[str, Any]:
        """Tìm và kéo trực tiếp đơn hàng từ Haravan theo mã đơn vào PostgreSQL."""
        clean_code = str(order_code or "").strip()
        if not clean_code:
            return {"success": False, "error": "Thiếu mã đơn hàng cần đồng bộ.", "matched": 0, "processed": 0}

        try:
            orders = await self.client.fetch_orders_by_query(clean_code)
            if not orders:
                return {
                    "success": True,
                    "query": clean_code,
                    "matched": 0,
                    "processed": 0,
                    "order_numbers": [],
                }

            pending_fps: List[Tuple[str, Optional[str]]] = []
            async with self._session_scope(db) as (session, owns_session):
                processed, _, _ = await self._upsert_orders_batch(
                    session,
                    orders,
                    sync_method="MANUAL_QUERY",
                    bypass_fingerprint=True,
                    pending_fingerprints=pending_fps,
                )
                if owns_session and processed > 0:
                    await session.commit()
                    self._record_pending_fingerprints(pending_fps)

            return {
                "success": True,
                "query": clean_code,
                "matched": len(orders),
                "processed": processed,
                "order_numbers": [o.get("order_number") for o in orders if isinstance(o, dict)],
            }
        except Exception as ex:
            logger.error(f"Lỗi khi kéo đơn Haravan '{clean_code}': {ex}")
            return {"success": False, "query": clean_code, "error": str(ex), "matched": 0, "processed": 0}

    async def backfill_created_orders(
        self, days: int = 7, max_orders: int = 1000, db: Optional[AsyncSession] = None
    ) -> Dict[str, Any]:
        """Kéo bù toàn bộ đơn Haravan được tạo trong N ngày gần nhất vào PostgreSQL."""
        try:
            orders = await self.client.fetch_created_orders_since(days=days, max_orders=max_orders)
            if not orders:
                return {"success": True, "days": days, "fetched": 0, "processed": 0}

            pending_fps: List[Tuple[str, Optional[str]]] = []
            async with self._session_scope(db) as (session, owns_session):
                processed, unchanged, skipped = await self._upsert_orders_batch(
                    session,
                    orders,
                    sync_method="BACKFILL_CREATED",
                    bypass_fingerprint=True,
                    pending_fingerprints=pending_fps,
                )
                if owns_session and processed > 0:
                    await session.commit()
                    self._record_pending_fingerprints(pending_fps)

            return {
                "success": True,
                "days": days,
                "fetched": len(orders),
                "processed": processed,
                "unchanged": unchanged,
                "skipped": skipped,
            }
        except Exception as ex:
            logger.error(f"Lỗi khi kéo bù đơn Haravan {days} ngày gần nhất: {ex}")
            return {"success": False, "days": days, "error": str(ex)}

    async def _sync_once_with_advisory_lock(self) -> Dict[str, Any]:
        """Ensure only 1 Uvicorn worker executes periodic Haravan polling at a time."""
        try:
            factory = self._session_factory or AsyncSessionLocal
            async with factory() as lock_db:
                lock_res = await lock_db.execute(
                    text("SELECT pg_try_advisory_lock(:key)"),
                    {"key": HARAVAN_ADVISORY_LOCK_KEY},
                )
                if not bool(lock_res.scalar()):
                    return {"success": True, "skipped": True, "reason": "another_worker_running"}
                try:
                    return await self.sync_once()
                finally:
                    try:
                        await lock_db.execute(
                            text("SELECT pg_advisory_unlock(:key)"),
                            {"key": HARAVAN_ADVISORY_LOCK_KEY},
                        )
                    except Exception:
                        pass
        except Exception as ex:
            logger.warning(f"Haravan advisory lock unavailable, skipping sync cycle: {ex}")
            return {"success": False, "skipped": True, "reason": "advisory_lock_db_error", "error": str(ex)}

    async def _background_loop(self):
        """Vòng lặp chạy nền định kỳ mỗi HARAVAN_SYNC_INTERVAL_SECONDS."""
        interval = max(10, self.settings.HARAVAN_SYNC_INTERVAL_SECONDS)
        logger.info(f"🚀 Haravan Sync Worker đã kích hoạt (chu kỳ {interval}s).")
        self._is_running = True

        while self._is_running:
            try:
                await self._sync_once_with_advisory_lock()
            except asyncio.CancelledError:
                logger.info("Haravan Sync Worker nhận lệnh dừng.")
                break
            except Exception as e:
                logger.error(f"Ngoại lệ trong Haravan Sync loop: {e}")

            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break

        self._is_running = False
        logger.info("Haravan Sync Worker đã kết thúc an toàn.")

    def start_background_worker(self):
        """Khởi chạy worker ngầm nếu được cấu hình bật HARAVAN_ENABLED."""
        if not self.settings.HARAVAN_ENABLED:
            logger.info("Cấu hình HARAVAN_ENABLED=False. Bỏ qua chạy sync worker.")
            return

        if self._background_task is None or self._background_task.done():
            self._background_task = asyncio.create_task(self._background_loop())

    def stop_background_worker(self):
        """Dừng worker an toàn."""
        self._is_running = False
        if self._background_task and not self._background_task.done():
            self._background_task.cancel()

    async def stop_and_wait(self, timeout: float = 5.0) -> None:
        """Dừng worker an toàn và chờ task nền kết thúc trong giới hạn timeout."""
        self._is_running = False
        task = self._background_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=timeout)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        await self.client.close()

    def get_status(self) -> Dict[str, Any]:
        """Lấy thông tin trạng thái hoạt động của Worker."""
        return {
            "is_enabled": self.settings.HARAVAN_ENABLED,
            "is_running": self._is_running,
            "interval_seconds": self.settings.HARAVAN_SYNC_INTERVAL_SECONDS,
            "sync_limit": self.settings.HARAVAN_SYNC_LIMIT,
            "last_sync_time": (
                self.last_sync_time.isoformat() if self.last_sync_time else None
            ),
            "last_sync_count": self.last_sync_count,
            "total_synced_in_session": self.total_synced_in_session,
            "last_error": self.last_error,
        }


# Singleton worker instance
haravan_sync_worker = HaravanSyncWorker()
