from datetime import datetime, time, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.haravan_decoy import HaravanDecoyOrder, HaravanDecoySetting
from app.models.haravan_inventory import HaravanInventorySyncSetting, HaravanVariantMapping
from app.models.haravan_order import HaravanOrder
from app.models.operational_error import ErrorSeverity
from app.models.product import Product
from app.modules.haravan.client import HaravanAPIError, HaravanClient
from app.modules.haravan.decoy_generator import (
    build_decoy_order_payload,
    normalize_phone_pool,
)
from app.services.error_service import error_service

logger = logging.getLogger("naman_portal.haravan.decoy")

VN_TZ = timezone(timedelta(hours=7))
MAX_DAILY_TARGET = 1000
MIN_DAILY_TARGET = 1
MIN_CANCEL_DELAY_HOURS = 12
MAX_CANCEL_DELAY_HOURS = 72
CIRCUIT_BREAKER_ERROR_THRESHOLD = 5
VALID_CANCEL_MODES = ("ROLLING_24H", "NEXT_DAY_ICT")


def _extract_qty_pair(row: Optional[Dict[str, Any]]) -> tuple[Optional[int], Optional[int]]:
    if not isinstance(row, dict):
        return None, None
    avail = row.get("qty_available")
    onhand = row.get("qty_onhand")
    try:
        a = int(round(float(avail))) if avail is not None else None
    except (TypeError, ValueError):
        a = None
    try:
        o = int(round(float(onhand))) if onhand is not None else None
    except (TypeError, ValueError):
        o = None
    return a, o


def _today_ict_utc_window(now_utc: Optional[datetime] = None) -> tuple[datetime, datetime]:
    now = now_utc or datetime.now(timezone.utc)
    now_vn = now.astimezone(VN_TZ)
    start_vn = datetime.combine(now_vn.date(), time.min, tzinfo=VN_TZ)
    end_vn = start_vn + timedelta(days=1)
    return start_vn.astimezone(timezone.utc), end_vn.astimezone(timezone.utc)


def _compute_cancel_after(
    created_utc: datetime,
    cancel_delay_hours: int,
    cancel_mode: str,
) -> datetime:
    if str(cancel_mode or "").upper() == "NEXT_DAY_ICT":
        vn_dt = created_utc.astimezone(VN_TZ)
        next_day_start_vn = datetime.combine(
            vn_dt.date() + timedelta(days=1),
            time(hour=0, minute=5),
            tzinfo=VN_TZ,
        )
        # Keep the same intra-day offset as creation so cancellations stay evenly spread
        intra_day_offset = timedelta(
            hours=vn_dt.hour,
            minutes=vn_dt.minute,
            seconds=vn_dt.second,
        )
        return (next_day_start_vn + intra_day_offset).astimezone(timezone.utc)
    return created_utc + timedelta(hours=max(MIN_CANCEL_DELAY_HOURS, int(cancel_delay_hours or 24)))


class HaravanDecoyService:
    """
    Service managing Haravan Anti-Leak Decoy Orders:
    - Webhook leak auditing (`GET /webhooks.json`)
    - Owned-phone-pool synthetic order generation with `inventory_behaviour="bypass"`
    - Immediate internal UMP cancellation & `is_decoy=True` filtering
    - Evenly-paced next-day Haravan order cancellation (`restock=False, email=False`)
    """

    def __init__(
        self,
        client: Optional[HaravanClient] = None,
        inventory_client: Optional[HaravanClient] = None,
    ):
        settings = get_settings()
        if client is not None:
            self.client = client
            self.inventory_client = inventory_client or client
        else:
            decoy_tok = str(getattr(settings, "HARAVAN_DECOY_TOKEN", "") or "").strip()
            main_tok = str(getattr(settings, "HARAVAN_TOKEN", "") or "").strip()
            self.client = HaravanClient(token=decoy_tok or main_tok)
            self.inventory_client = inventory_client or HaravanClient(token=main_tok)

    async def close(self) -> None:
        await self.client.close()
        if self.inventory_client is not self.client:
            await self.inventory_client.close()

    async def get_or_create_settings(self, db: AsyncSession) -> HaravanDecoySetting:
        setting = (
            await db.execute(
                select(HaravanDecoySetting).where(HaravanDecoySetting.id == "default")
            )
        ).scalar_one_or_none()
        if setting is None:
            setting = HaravanDecoySetting(
                id="default",
                enabled=False,
                dry_run=True,
                daily_target=1000,
                cancel_delay_hours=24,
                cancel_mode="ROLLING_24H",
                owned_phone_pool=[],
                consecutive_errors=0,
            )
            db.add(setting)
            await db.commit()
            await db.refresh(setting)
        return setting

    @staticmethod
    def serialize_settings(setting: HaravanDecoySetting) -> Dict[str, Any]:
        pool = list(setting.owned_phone_pool or [])
        return {
            "enabled": bool(setting.enabled),
            "dry_run": bool(setting.dry_run),
            "daily_target": int(setting.daily_target or 1000),
            "cancel_delay_hours": int(setting.cancel_delay_hours or 24),
            "cancel_mode": str(setting.cancel_mode or "ROLLING_24H"),
            "owned_phone_pool_count": len(pool),
            "owned_phone_pool_preview": pool[:10],
            "consecutive_errors": int(setting.consecutive_errors or 0),
            "auto_paused_reason": setting.auto_paused_reason,
            "last_created_at": setting.last_created_at.isoformat() if setting.last_created_at else None,
            "last_cancelled_at": setting.last_cancelled_at.isoformat() if setting.last_cancelled_at else None,
            "last_error": setting.last_error,
            "updated_by": setting.updated_by,
        }

    async def update_settings(
        self,
        db: AsyncSession,
        *,
        enabled: Optional[bool] = None,
        dry_run: Optional[bool] = None,
        daily_target: Optional[int] = None,
        cancel_delay_hours: Optional[int] = None,
        cancel_mode: Optional[str] = None,
        owned_phone_pool: Optional[Sequence[Any]] = None,
        append_phone_pool: Optional[Sequence[Any]] = None,
        reset_errors: bool = False,
        updated_by: str = "SUPER_ADMIN",
    ) -> HaravanDecoySetting:
        setting = await self.get_or_create_settings(db)
        old_pool_set = set(setting.owned_phone_pool or [])

        if owned_phone_pool is not None:
            setting.owned_phone_pool = normalize_phone_pool(owned_phone_pool)
        if append_phone_pool is not None:
            merged = list(setting.owned_phone_pool or []) + list(append_phone_pool)
            setting.owned_phone_pool = normalize_phone_pool(merged)

        if daily_target is not None:
            setting.daily_target = max(MIN_DAILY_TARGET, min(MAX_DAILY_TARGET, int(daily_target)))
        if cancel_delay_hours is not None:
            setting.cancel_delay_hours = max(
                MIN_CANCEL_DELAY_HOURS, min(MAX_CANCEL_DELAY_HOURS, int(cancel_delay_hours))
            )
        if cancel_mode is not None:
            cm = str(cancel_mode).strip().upper()
            if cm not in VALID_CANCEL_MODES:
                raise ValueError(f"cancel_mode phải thuộc {VALID_CANCEL_MODES}")
            setting.cancel_mode = cm

        target_dry_run = bool(dry_run) if dry_run is not None else bool(setting.dry_run)
        target_enabled = bool(enabled) if enabled is not None else bool(setting.enabled)

        # Safety invariant: never enable LIVE mode without an owned phone pool
        if target_enabled and not target_dry_run and not (setting.owned_phone_pool or []):
            raise ValueError(
                "Không thể bật chế độ LIVE khi `owned_phone_pool` đang trống. "
                "Vui lòng nạp danh sách SĐT trước."
            )

        setting.dry_run = target_dry_run
        setting.enabled = target_enabled
        if target_enabled or reset_errors:
            setting.consecutive_errors = 0
            setting.auto_paused_reason = None
            if reset_errors:
                setting.last_error = None
        setting.updated_by = updated_by
        if owned_phone_pool is not None or append_phone_pool is not None:
            try:
                from app.modules.haravan.customer_service import haravan_customer_service

                current_pool = list(setting.owned_phone_pool or [])
                newly_added = [p for p in current_pool if p not in old_pool_set]
                phones_to_flag = (
                    newly_added
                    if (old_pool_set and (owned_phone_pool is None or len(current_pool) > 50))
                    else current_pool
                )
                if phones_to_flag:
                    async with db.begin_nested():
                        await haravan_customer_service.flag_decoy_customers_by_phones(
                            db, phones_to_flag
                        )
                haravan_customer_service.invalidate_decoy_phone_cache()
            except Exception as flag_ex:
                logger.warning("Best-effort decoy customer phone flagging failed during settings update: %s", flag_ex)
        await db.commit()
        if target_enabled or reset_errors:
            try:
                await error_service.auto_resolve_by_code(
                    db=db,
                    module="HARAVAN",
                    error_code="HARAVAN_DECOY_AUTO_PAUSED",
                    resolution_notes="Đã bật lại/reset trạng thái lỗi Haravan Decoy từ cấu hình quản trị.",
                    resolved_by=updated_by,
                )
            except Exception:
                pass
        await db.refresh(setting)
        return setting

    async def emergency_stop(
        self,
        db: AsyncSession,
        *,
        reason: str = "SuperAdmin emergency stop",
        updated_by: str = "SUPER_ADMIN",
    ) -> HaravanDecoySetting:
        setting = await self.get_or_create_settings(db)
        setting.enabled = False
        setting.auto_paused_reason = reason
        setting.updated_by = updated_by
        await db.commit()
        await db.refresh(setting)
        return setting

    async def audit_haravan_webhooks(self) -> Dict[str, Any]:
        """Inspect all registered webhooks on the Haravan store to surface leak/third-party risks."""
        webhooks = await self.inventory_client.list_webhooks()
        order_topics = []
        other_topics = []
        for wh in webhooks:
            if not isinstance(wh, dict):
                continue
            topic = str(wh.get("topic") or "").strip()
            address = str(wh.get("address") or "").strip()
            host = urlparse(address).netloc.lower() if address else ""
            is_naman_owned = host.endswith("namanmarket.com")
            entry = {
                "id": wh.get("id"),
                "topic": topic,
                "address": address,
                "host": host,
                "is_naman_owned": is_naman_owned,
                "created_at": wh.get("created_at"),
                "updated_at": wh.get("updated_at"),
            }
            if "order" in topic.lower():
                order_topics.append(entry)
            else:
                other_topics.append(entry)

        external_order_hooks = [e for e in order_topics if not e["is_naman_owned"]]
        return {
            "total_webhooks": len(webhooks),
            "order_webhooks_count": len(order_topics),
            "external_order_webhooks_count": len(external_order_hooks),
            "order_webhooks": order_topics,
            "other_webhooks": other_topics,
            "warning": (
                f"Phát hiện {len(external_order_hooks)} webhook ngoài domain namanmarket.com đang lắng nghe sự kiện đơn hàng!"
                if external_order_hooks
                else None
            ),
        }

    async def _load_catalog_variants(self, db: AsyncSession, limit: int = 300) -> List[Dict[str, Any]]:
        rows = (
            await db.execute(
                select(
                    HaravanVariantMapping.haravan_variant_id,
                    HaravanVariantMapping.haravan_product_id,
                    HaravanVariantMapping.sku,
                    HaravanVariantMapping.product_title,
                    Product.base_price,
                )
                .join(Product, Product.sku == HaravanVariantMapping.sku)
                .where(
                    HaravanVariantMapping.sync_eligible.is_(True),
                    Product.is_active.is_(True),
                    Product.base_price > 0,
                )
                .limit(limit)
            )
        ).all()

        variants: List[Dict[str, Any]] = []
        seen_vids = set()
        for vid, pid, sku, title, base_price in rows:
            try:
                vid_int = int(vid)
            except (TypeError, ValueError):
                continue
            if vid_int <= 0 or vid_int in seen_vids:
                continue
            seen_vids.add(vid_int)
            variants.append(
                {
                    "variant_id": vid_int,
                    "product_id": int(pid) if pid else 0,
                    "sku": str(sku or "").strip(),
                    "title": str(title or sku or "Sản phẩm"),
                    "price": float(base_price or 50000.0),
                }
            )
        return variants

    async def _resolve_haravan_location_id(self, db: AsyncSession) -> Optional[int]:
        row = (
            await db.execute(
                select(HaravanInventorySyncSetting.location_id).where(
                    HaravanInventorySyncSetting.id == "default"
                )
            )
        ).first()
        if row and row[0]:
            try:
                return int(row[0])
            except (TypeError, ValueError):
                return None
        return None

    async def count_created_today_ict(self, db: AsyncSession) -> int:
        start_utc, end_utc = _today_ict_utc_window()
        cnt = (
            await db.execute(
                select(func.count(HaravanDecoyOrder.id)).where(
                    HaravanDecoyOrder.status != "DRY_RUN",
                    HaravanDecoyOrder.created_at >= start_utc,
                    HaravanDecoyOrder.created_at < end_utc,
                )
            )
        ).scalar()
        return int(cnt or 0)

    async def _record_error_and_maybe_pause(
        self,
        db: AsyncSession,
        setting: HaravanDecoySetting,
        exc: Exception,
        *,
        endpoint: str,
    ) -> None:
        setting.consecutive_errors = int(setting.consecutive_errors or 0) + 1
        setting.last_error = str(exc)[:1000]
        is_auth_err = isinstance(exc, HaravanAPIError) and exc.status_code in (401, 403)
        if is_auth_err or setting.consecutive_errors >= CIRCUIT_BREAKER_ERROR_THRESHOLD:
            reason = (
                f"Auto-paused do lỗi quyền/xác thực Haravan (HTTP {exc.status_code}): {exc}"
                if is_auth_err
                else f"Auto-paused sau {setting.consecutive_errors} lỗi liên tiếp: {exc}"
            )
            setting.enabled = False
            setting.auto_paused_reason = reason[:1000]
            try:
                await error_service.log_error(
                    db=db,
                    module="HARAVAN",
                    error_code="HARAVAN_DECOY_AUTO_PAUSED",
                    message=setting.auto_paused_reason,
                    severity=ErrorSeverity.WARNING,
                    endpoint=endpoint,
                )
            except Exception:
                pass
        await db.commit()

    async def create_one_decoy_order(
        self,
        db: AsyncSession,
        *,
        dry_run: Optional[bool] = None,
        verify_inventory: bool = False,
        actor: str = "worker",
    ) -> Dict[str, Any]:
        """
        Generate and (when not dry_run) create a single decoy order on Haravan,
        immediately mark it `is_decoy=True` + `"Đã hủy"` inside UMP `haravan_orders`,
        and schedule Haravan-side cancellation for `cancel_delay_hours` later.
        """
        setting = await self.get_or_create_settings(db)
        effective_dry_run = bool(setting.dry_run) if dry_run is None else bool(dry_run)
        variants = await self._load_catalog_variants(db)

        payload = build_decoy_order_payload(
            owned_phone_pool=setting.owned_phone_pool or [],
            catalog_variants=variants,
            dry_run=effective_dry_run,
        )
        # Belt-and-suspenders safety enforcement
        payload["inventory_behaviour"] = "bypass"
        payload["send_receipt"] = False
        payload["send_fulfillment_receipt"] = False

        if effective_dry_run:
            return {
                "success": True,
                "dry_run": True,
                "payload": payload,
                "message": "Dry-Run thành công — chưa gửi đơn lên Haravan.",
            }

        # Optional pre-creation inventory snapshot (used in Canary single-order test)
        location_id: Optional[int] = None
        before_inv: Dict[int, tuple[Optional[int], Optional[int]]] = {}
        variant_ids = [int(li["variant_id"]) for li in payload["line_items"]]
        if verify_inventory:
            location_id = await self._resolve_haravan_location_id(db)
            if location_id:
                raw_before = await self.inventory_client.fetch_inventory_locations(location_id, variant_ids)
                for vid in variant_ids:
                    before_inv[vid] = _extract_qty_pair(raw_before.get(vid))

        try:
            created = await self.client.create_order(payload)
        except Exception as exc:
            await self._record_error_and_maybe_pause(db, setting, exc, endpoint="POST /orders.json")
            raise

        hrv_order_id = str(created.get("id") or "").strip()
        hrv_order_number = str(created.get("order_number") or created.get("name") or "").strip() or None
        if not hrv_order_id:
            err = RuntimeError("Haravan POST /orders.json không trả về order.id")
            await self._record_error_and_maybe_pause(db, setting, err, endpoint="POST /orders.json")
            raise err

        # Verify inventory zero-delta if requested
        inv_zero_delta: Optional[bool] = None
        inv_deltas: List[Dict[str, Any]] = []
        if verify_inventory and location_id and before_inv:
            raw_after = await self.inventory_client.fetch_inventory_locations(location_id, variant_ids)
            inv_zero_delta = True
            for vid in variant_ids:
                b_avail, b_onhand = before_inv.get(vid, (None, None))
                a_avail, a_onhand = _extract_qty_pair(raw_after.get(vid))
                if (b_avail is not None and a_avail is not None and a_avail != b_avail) or (
                    b_onhand is not None and a_onhand is not None and a_onhand != b_onhand
                ):
                    inv_zero_delta = False
                    inv_deltas.append(
                        {
                            "variant_id": vid,
                            "before_avail": b_avail,
                            "after_avail": a_avail,
                            "before_onhand": b_onhand,
                            "after_onhand": a_onhand,
                        }
                    )

            if inv_zero_delta is False:
                # Immediately cancel and restore stock + auto-pause!
                try:
                    await self.client.cancel_order(hrv_order_id, reason="other", restock=True, email=False)
                except Exception as cancel_ex:
                    logger.error("Failed emergency cancel after inventory delta: %s", cancel_ex)
                setting.enabled = False
                setting.auto_paused_reason = (
                    f"Canary phát hiện Haravan trừ tồn kho dù đã gửi inventory_behaviour=bypass: {inv_deltas}"
                )
                await db.commit()
                return {
                    "success": False,
                    "dry_run": False,
                    "haravan_order_id": hrv_order_id,
                    "haravan_order_number": hrv_order_number,
                    "inventory_verified_zero_delta": False,
                    "inventory_deltas": inv_deltas,
                    "message": "CẢNH BÁO: Tồn kho Haravan thay đổi sau khi tạo đơn! Đã hủy đơn ngay và tự khóa chế độ live.",
                }

        now_utc = datetime.now(timezone.utc)
        cancel_after = _compute_cancel_after(
            now_utc,
            int(setting.cancel_delay_hours or 24),
            str(setting.cancel_mode or "ROLLING_24H"),
        )
        total_price = float(
            HaravanOrder.parse_money(created.get("total_price"))
            or sum(float(li["price"]) * int(li["quantity"]) for li in payload["line_items"])
        )
        cust = payload.get("customer") or {}
        cust_name = f"{cust.get('last_name', '')} {cust.get('first_name', '')}".strip()
        cust_phone = str(cust.get("phone") or "")

        decoy_row = HaravanDecoyOrder(
            haravan_order_id=hrv_order_id,
            haravan_order_number=hrv_order_number,
            status="CREATED",
            customer_name=cust_name,
            customer_phone=cust_phone,
            total_price=total_price,
            item_count=len(payload["line_items"]),
            inventory_verified_zero_delta=inv_zero_delta,
            cancel_after_at=cancel_after,
            meta_json={"actor": actor, "variant_ids": variant_ids},
        )
        db.add(decoy_row)

        # Pre-seed haravan_orders immediately with is_decoy=True & status='Đã hủy' (zero race window!)
        now_iso = now_utc.isoformat()
        internal_doc = {
            "is_decoy": True,
            "order_processing_status": "Đã hủy",
            "assigned_store": None,
            "cancel_reason": "Hệ thống lọc tự động (Decoy/Anti-Leak)",
            "cancelled_by": "system_haravan_decoy",
            "cancelled_at": now_iso,
            "history": [
                {
                    "timestamp": now_iso,
                    "action": "Lọc & hủy tự động trên UMP (Decoy/Anti-Leak)",
                    "user": "system_haravan_decoy",
                    "details": f"Đơn nhiễu hẹn hủy trên Haravan sau {cancel_after.isoformat()}",
                }
            ],
            "sync_info": {
                "sync_time": now_iso,
                "sync_source": "HARAVAN_DECOY",
                "sync_method": actor,
            },
        }
        norm_created = dict(created)
        norm_created["id"] = hrv_order_id
        norm_created.pop("internal", None)
        mirrors = HaravanOrder.extract_mirror_fields(norm_created, internal_doc)
        existing_hrv = (
            await db.execute(select(HaravanOrder).where(HaravanOrder.id == hrv_order_id))
        ).scalar_one_or_none()
        if existing_hrv is None:
            db.add(
                HaravanOrder(
                    id=hrv_order_id,
                    **mirrors,
                    payload=norm_created,
                    internal=internal_doc,
                    synced_at=now_utc,
                    is_decoy=True,
                )
            )
        else:
            existing_hrv.is_decoy = True
            existing_hrv.order_processing_status = "Đã hủy"
            existing_hrv.assigned_store = None
            existing_hrv.internal = internal_doc
            existing_hrv.payload = norm_created
            existing_hrv.synced_at = now_utc

        setting.consecutive_errors = 0
        setting.last_created_at = now_utc
        setting.last_error = None
        try:
            from app.modules.haravan.customer_service import haravan_customer_service

            async with db.begin_nested():
                await haravan_customer_service.flag_decoy_customers_by_phones(
                    db, [mirrors.get("customer_phone"), cust_phone]
                )
            haravan_customer_service.invalidate_decoy_phone_cache()
        except Exception as flag_ex:
            logger.warning("Best-effort decoy customer phone flagging failed after decoy order creation: %s", flag_ex)
        await db.commit()

        try:
            await error_service.auto_resolve_by_code(
                db=db,
                module="HARAVAN",
                error_code="HARAVAN_DECOY_AUTO_PAUSED",
                resolution_notes=(
                    f"Đã tạo thành công đơn nhiễu #{hrv_order_number or hrv_order_id} qua Haravan API."
                ),
            )
        except Exception:
            pass

        return {
            "success": True,
            "dry_run": False,
            "decoy_id": decoy_row.id,
            "haravan_order_id": hrv_order_id,
            "haravan_order_number": hrv_order_number,
            "customer_name": cust_name,
            "customer_phone": cust_phone,
            "total_price": total_price,
            "item_count": len(payload["line_items"]),
            "inventory_verified_zero_delta": inv_zero_delta,
            "cancel_after_at": cancel_after.isoformat(),
            "ump_status": "Đã hủy (is_decoy=True)",
        }

    async def cancel_due_decoy_orders(
        self,
        db: AsyncSession,
        *,
        max_batch: int = 5,
        force_haravan_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Cancel decoy orders on Haravan once `cancel_after_at <= now_utc`
        (or a single forced order ID for Canary cleanup).
        Always sends `restock=False, email=False, reason="other"`.
        """
        now_utc = datetime.now(timezone.utc)
        setting = await self.get_or_create_settings(db)

        stmt = select(HaravanDecoyOrder).where(
            HaravanDecoyOrder.status.in_(["CREATED", "CANCEL_FAILED"])
        )
        if force_haravan_order_id:
            stmt = stmt.where(HaravanDecoyOrder.haravan_order_id == str(force_haravan_order_id).strip())
        else:
            stmt = (
                stmt.where(
                    HaravanDecoyOrder.cancel_after_at <= now_utc,
                    HaravanDecoyOrder.cancel_attempts < 5,
                )
                .order_by(HaravanDecoyOrder.cancel_after_at.asc())
                .limit(max(1, int(max_batch)))
            )

        due_rows = (await db.execute(stmt)).scalars().all()
        if not due_rows:
            return {"success": True, "checked": 0, "cancelled": 0, "failed": 0, "details": []}

        cancelled = 0
        failed = 0
        details: List[Dict[str, Any]] = []

        for row in due_rows:
            row.cancel_attempts = int(row.cancel_attempts or 0) + 1
            try:
                await self.client.cancel_order(
                    row.haravan_order_id,
                    reason="other",
                    restock=False,
                    email=False,
                )
                row.status = "CANCELLED_ON_HARAVAN"
                row.cancelled_on_haravan_at = datetime.now(timezone.utc)
                row.last_error = None
                setting.last_cancelled_at = row.cancelled_on_haravan_at

                hrv_row = (
                    await db.execute(
                        select(HaravanOrder).where(HaravanOrder.id == row.haravan_order_id)
                    )
                ).scalar_one_or_none()
                if hrv_row is not None:
                    hrv_row.cancelled_status = "cancelled"
                    hrv_row.is_decoy = True
                    hrv_row.order_processing_status = "Đã hủy"

                cancelled += 1
                details.append({"haravan_order_id": row.haravan_order_id, "status": "CANCELLED_ON_HARAVAN"})
            except Exception as exc:
                row.status = "CANCEL_FAILED"
                row.last_error = str(exc)[:500]
                failed += 1
                details.append({"haravan_order_id": row.haravan_order_id, "status": "CANCEL_FAILED", "error": str(exc)[:200]})
                if isinstance(exc, HaravanAPIError) and exc.status_code in (401, 403):
                    await self._record_error_and_maybe_pause(
                        db, setting, exc, endpoint=f"POST /orders/{row.haravan_order_id}/cancel.json"
                    )
                    break

        await db.commit()
        return {
            "success": failed == 0,
            "checked": len(due_rows),
            "cancelled": cancelled,
            "failed": failed,
            "details": details,
        }

    async def get_status_summary(self, db: AsyncSession) -> Dict[str, Any]:
        setting = await self.get_or_create_settings(db)
        created_today = await self.count_created_today_ict(db)
        now_utc = datetime.now(timezone.utc)

        pending_cancel = int(
            (
                await db.execute(
                    select(func.count(HaravanDecoyOrder.id)).where(
                        HaravanDecoyOrder.status == "CREATED"
                    )
                )
            ).scalar()
            or 0
        )
        due_cancel_now = int(
            (
                await db.execute(
                    select(func.count(HaravanDecoyOrder.id)).where(
                        HaravanDecoyOrder.status.in_(["CREATED", "CANCEL_FAILED"]),
                        HaravanDecoyOrder.cancel_after_at <= now_utc,
                    )
                )
            ).scalar()
            or 0
        )
        total_cancelled = int(
            (
                await db.execute(
                    select(func.count(HaravanDecoyOrder.id)).where(
                        HaravanDecoyOrder.status == "CANCELLED_ON_HARAVAN"
                    )
                )
            ).scalar()
            or 0
        )
        total_failed = int(
            (
                await db.execute(
                    select(func.count(HaravanDecoyOrder.id)).where(
                        HaravanDecoyOrder.status == "CANCEL_FAILED"
                    )
                )
            ).scalar()
            or 0
        )

        return {
            "settings": self.serialize_settings(setting),
            "metrics": {
                "created_today_ict": created_today,
                "daily_target": int(setting.daily_target or 1000),
                "remaining_today_ict": max(0, int(setting.daily_target or 1000) - created_today),
                "pending_haravan_cancel": pending_cancel,
                "due_haravan_cancel_now": due_cancel_now,
                "total_cancelled_on_haravan": total_cancelled,
                "total_cancel_failed": total_failed,
            },
        }

    async def list_decoy_orders(
        self,
        db: AsyncSession,
        *,
        status: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        stmt = select(HaravanDecoyOrder).order_by(HaravanDecoyOrder.created_at.desc())
        count_stmt = select(func.count(HaravanDecoyOrder.id))
        if status and status.strip():
            st = status.strip().upper()
            stmt = stmt.where(HaravanDecoyOrder.status == st)
            count_stmt = count_stmt.where(HaravanDecoyOrder.status == st)

        total = int((await db.execute(count_stmt)).scalar() or 0)
        offset = max(0, (max(1, page) - 1) * max(1, min(200, page_size)))
        rows = (await db.execute(stmt.offset(offset).limit(max(1, min(200, page_size))))).scalars().all()
        return {
            "total": total,
            "page": max(1, page),
            "page_size": max(1, min(200, page_size)),
            "items": [
                {
                    "id": r.id,
                    "haravan_order_id": r.haravan_order_id,
                    "haravan_order_number": r.haravan_order_number,
                    "status": r.status,
                    "customer_name": r.customer_name,
                    "customer_phone": r.customer_phone,
                    "total_price": float(r.total_price or 0.0),
                    "item_count": int(r.item_count or 0),
                    "inventory_verified_zero_delta": r.inventory_verified_zero_delta,
                    "cancel_after_at": r.cancel_after_at.isoformat() if r.cancel_after_at else None,
                    "cancelled_on_haravan_at": r.cancelled_on_haravan_at.isoformat() if r.cancelled_on_haravan_at else None,
                    "cancel_attempts": int(r.cancel_attempts or 0),
                    "last_error": r.last_error,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ],
        }


haravan_decoy_service = HaravanDecoyService()
