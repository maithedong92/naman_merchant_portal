"""
Shopee Mall (Standard Seller Shop, `SHOPEE`) Channel Adapter.

Implements `BaseChannelAdapter` for standard Shopee Open Platform v2 Seller Shops:
- Inbound order webhook + 30s fallback reconciliation polling (`get_order_list` + `get_order_detail`).
- Order routing to configurable default store (`10008` Kho Online Ecom) + CS multi-store reassignment
  (`10001`, `10004`, `10005`, `10006`, `10008`) with clean virtual-stock transfer.
- Outbound order shipping (`ship_order`), cancellation (`cancel_order`), and buyer cancel decisions.
- Menu/catalog & inventory delegation to `shopee_catalog_service`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import time
import traceback
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.core.exceptions import NotFoundError, ValidationError
from app.interfaces.channel_adapter import BaseChannelAdapter
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity
from app.models.order import OrderStatusHistory, UnifiedOrder, UnifiedOrderStatus
from app.models.store import Store
from app.modules.shopee.client import ShopeeMallClient, shopee_mall_client
from app.modules.shopee.inventory_price_service import (
    ShopeeCatalogPriceStockService,
    shopee_catalog_service,
)
from app.schemas.order import OrderStatusUpdateSchema
from app.schemas.sync import SyncResult
from app.services.error_service import error_service
from app.services.order_service import OrderService

logger = logging.getLogger("naman_portal.modules.shopee.adapter")

VALID_SHOPEE_CANCEL_REASONS = {
    "OUT_OF_STOCK",
    "CUSTOMER_REQUEST",
    "UNDELIVERABLE_AREA",
    "COD_NOT_SUPPORTED",
}

SHOPEE_STATUS_TO_UNIFIED: Dict[str, UnifiedOrderStatus] = {
    "UNPAID": UnifiedOrderStatus.PENDING,
    "READY_TO_SHIP": UnifiedOrderStatus.ACCEPTED,
    "RETRY_SHIP": UnifiedOrderStatus.ACCEPTED,
    "PROCESSED": UnifiedOrderStatus.READY,
    "SHIPPED": UnifiedOrderStatus.PICKED_UP,
    "TO_CONFIRM_RECEIVE": UnifiedOrderStatus.PICKED_UP,
    "COMPLETED": UnifiedOrderStatus.DELIVERED,
    "CANCELLED": UnifiedOrderStatus.CANCELLED,
    "IN_CANCEL": UnifiedOrderStatus.CANCELLED,
    "TO_RETURN": UnifiedOrderStatus.CANCELLED,
}

TERMINAL_DB_STATUSES = {UnifiedOrderStatus.DELIVERED, UnifiedOrderStatus.CANCELLED}
TERMINAL_SHOPEE_STATUSES = {"COMPLETED", "CANCELLED", "IN_CANCEL", "TO_RETURN"}


def normalize_shopee_mall_cancel_reason(reason: Optional[str]) -> str:
    if not reason:
        return "OUT_OF_STOCK"
    cleaned = str(reason).strip().upper()
    if cleaned in VALID_SHOPEE_CANCEL_REASONS:
        return cleaned
    lower = str(reason).strip().lower()
    if "khu vực" in lower or "undeliverable" in lower:
        return "UNDELIVERABLE_AREA"
    if (
        "khách" in lower
        or "customer" in lower
        or "buyer" in lower
        or "giả mạo" in lower
        or "lừa đảo" in lower
        or "fraud" in lower
        or "fake" in lower
        or "không liên hệ" in lower
    ):
        return "CUSTOMER_REQUEST"
    if "cod" in lower:
        return "COD_NOT_SUPPORTED"
    return "OUT_OF_STOCK"


def map_shopee_order_status(raw_status: Optional[str]) -> UnifiedOrderStatus:
    key = str(raw_status or "").strip().upper()
    return SHOPEE_STATUS_TO_UNIFIED.get(key, UnifiedOrderStatus.PENDING)


class ShopeeMallChannelAdapter(BaseChannelAdapter):
    """Channel Adapter for Shopee Mall Nam An (`SHOPEE`), 100% isolated from `SHOPEEMART`."""

    def __init__(
        self,
        client: Optional[ShopeeMallClient] = None,
        catalog_service: Optional[ShopeeCatalogPriceStockService] = None,
    ) -> None:
        self.client: ShopeeMallClient = client or shopee_mall_client
        self.catalog_service: ShopeeCatalogPriceStockService = catalog_service or shopee_catalog_service

    @property
    def channel_code(self) -> str:
        return "SHOPEE"

    @property
    def display_name(self) -> str:
        return "Shopee Mall Nam An"

    # ------------------------------------------------------------------
    # 1. Catalog / Menu & Inventory Delegation
    # ------------------------------------------------------------------
    async def sync_menu(
        self,
        store_id: str,
        partner_store_id: str,
        db: AsyncSession,
        **kwargs,
    ) -> SyncResult:
        try:
            cat_res = await self.catalog_service.sync_catalog_mappings(
                db,
                shop_id=kwargs.get("shop_id"),
            )
            return SyncResult(
                channel_code=self.channel_code,
                store_id=str(store_id),
                sync_type="MENU",
                success=True,
                total_synced=int(cat_res.get("matched_variants", 0)),
                failed_count=int(cat_res.get("unmatched_variants", 0)),
                message=(
                    f"Shopee Mall catalog sync thành công: {cat_res.get('matched_variants', 0)}/"
                    f"{cat_res.get('total_variants', 0)} variants khớp SKU."
                ),
                details=cat_res,
            )
        except Exception as ex:
            logger.error("Shopee Mall sync_menu failed: %s", ex)
            return SyncResult(
                channel_code=self.channel_code,
                store_id=str(store_id),
                sync_type="MENU",
                success=False,
                total_synced=0,
                failed_count=1,
                message=f"Lỗi đồng bộ danh mục Shopee Mall: {ex}",
            )

    async def sync_inventory(
        self,
        store_id: str,
        partner_store_id: str,
        stock_items: List[Dict[str, Any]],
        db: AsyncSession,
        **kwargs,
    ) -> SyncResult:
        try:
            skus = [str(it.get("sku") or "").strip() for it in (stock_items or []) if it.get("sku")]
            res = await self.catalog_service.sync_stock(
                db,
                dry_run=kwargs.get("dry_run"),
                skus=skus or None,
                force_all=bool(kwargs.get("force_all", False)),
                triggered_by="ADAPTER",
            )
            return SyncResult(
                channel_code=self.channel_code,
                store_id=str(store_id),
                sync_type="STOCK",
                success=bool(res.get("success", True)),
                total_synced=int(res.get("pushed", 0) if not res.get("dry_run") else res.get("changed", 0)),
                failed_count=int(res.get("failed", 0)),
                message=(
                    f"Shopee Mall stock sync ({'DRY-RUN' if res.get('dry_run') else 'LIVE'}): "
                    f"changed={res.get('changed', 0)}, pushed={res.get('pushed', 0)}, failed={res.get('failed', 0)}"
                ),
                details=res,
            )
        except Exception as ex:
            logger.error("Shopee Mall sync_inventory failed: %s", ex)
            return SyncResult(
                channel_code=self.channel_code,
                store_id=str(store_id),
                sync_type="STOCK",
                success=False,
                total_synced=0,
                failed_count=len(stock_items or []) or 1,
                message=f"Lỗi đồng bộ tồn Shopee Mall: {ex}",
            )

    # ------------------------------------------------------------------
    # 2. Inbound Order Webhook & Enriched Order Ingestion
    # ------------------------------------------------------------------
    async def handle_order_webhook(
        self,
        headers: Dict[str, str],
        raw_body: bytes,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception as ex:
            return {"code": 400, "message": f"Invalid JSON payload: {ex}"}

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        order_sn = str(
            data.get("ordersn")
            or data.get("order_sn")
            or payload.get("ordersn")
            or payload.get("order_sn")
            or ""
        ).strip()
        if not order_sn:
            # Non-order Shopee push event (e.g. authorization, shop update) -> ACK cleanly
            return {"code": 0, "message": "Ignored non-order webhook event", "created": False}

        setting = await self.catalog_service.get_or_create_settings(db)
        shop_id = str(
            payload.get("shop_id")
            or data.get("shop_id")
            or setting.shop_id
            or self.client.get_active_shop_id()
            or ""
        ).strip()

        detail_obj: Dict[str, Any] = {}
        if shop_id and self.client.has_valid_token(shop_id):
            try:
                det_resp = await self.client.get_order_detail([order_sn], shop_id=shop_id)
                olist = (det_resp.get("response") or {}).get("order_list") or []
                if olist and isinstance(olist[0], dict):
                    detail_obj = olist[0]
            except Exception as ex:
                logger.warning("Shopee Mall get_order_detail fallback for %s: %s", order_sn, ex)

        raw_status = str(
            detail_obj.get("order_status")
            or data.get("status")
            or payload.get("order_status")
            or "READY_TO_SHIP"
        ).strip().upper()
        target_status = map_shopee_order_status(raw_status)

        recipient = detail_obj.get("recipient_address") if isinstance(detail_obj.get("recipient_address"), dict) else {}
        customer_name = str(
            recipient.get("name")
            or detail_obj.get("buyer_username")
            or data.get("buyer_username")
            or "Khách Shopee Mall"
        ).strip()
        customer_phone = str(recipient.get("phone") or "").strip() or None
        delivery_address = str(recipient.get("full_address") or "").strip() or None
        total_amount = float(detail_obj.get("total_amount") or data.get("total_amount") or 0.0)
        shipping_carrier = str(detail_obj.get("shipping_carrier") or "").strip()
        note_parts = []
        if detail_obj.get("message_to_seller"):
            note_parts.append(str(detail_obj["message_to_seller"]).strip())
        if shipping_carrier:
            note_parts.append(f"ĐVVC: {shipping_carrier}")
        customer_note = " | ".join(note_parts) or None

        items_data: List[Dict[str, Any]] = []
        raw_items = detail_obj.get("item_list") or data.get("item_list") or []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            sku = str(it.get("model_sku") or it.get("item_sku") or it.get("item_id") or "UNKNOWN").strip()
            name = str(it.get("item_name") or "Sản phẩm Shopee Mall").strip()
            model_name = str(it.get("model_name") or "").strip()
            if model_name:
                name = f"{name} ({model_name})"
            qty = max(1, int(it.get("model_quantity_purchased") or it.get("quantity") or 1))
            unit_price = float(
                it.get("model_discounted_price")
                or it.get("model_original_price")
                or it.get("unit_price")
                or 0.0
            )
            items_data.append({
                "sku": sku,
                "item_name": name[:255],
                "quantity": qty,
                "unit_price": unit_price,
                "channel_item_id": str(it.get("item_id") or ""),
            })

        packages = detail_obj.get("package_list") if isinstance(detail_obj.get("package_list"), list) else []
        first_pkg = packages[0] if packages and isinstance(packages[0], dict) else {}
        tracking_no = str(
            detail_obj.get("tracking_no")
            or first_pkg.get("tracking_number")
            or data.get("tracking_no")
            or ""
        ).strip()
        if (
            not tracking_no
            and raw_status in ("PROCESSED", "SHIPPED", "TO_CONFIRM_RECEIVE", "COMPLETED")
            and shop_id
            and self.client.has_valid_token(shop_id)
        ):
            try:
                tn_resp = await self.client.get_tracking_number(
                    order_sn=order_sn,
                    package_number=str(first_pkg.get("package_number") or "").strip() or None,
                    shop_id=shop_id,
                )
                tracking_no = str((tn_resp.get("response") or {}).get("tracking_number") or "").strip()
            except Exception as tn_ex:
                logger.debug("Shopee Mall get_tracking_number skipped for %s: %s", order_sn, tn_ex)

        order_time = datetime.now(timezone.utc)
        raw_create_time = detail_obj.get("create_time") or data.get("create_time")
        if raw_create_time is not None:
            try:
                ct_int = int(raw_create_time)
                if ct_int > 0:
                    order_time = datetime.fromtimestamp(ct_int, tz=timezone.utc)
            except (TypeError, ValueError, OSError):
                pass

        merged_raw: Dict[str, Any] = {
            "shop_id": shop_id,
            "order_sn": order_sn,
            "order_status": raw_status,
            "shipping_carrier": shipping_carrier,
            "cod": detail_obj.get("cod"),
            "payment_method": detail_obj.get("payment_method"),
            "message_to_seller": detail_obj.get("message_to_seller"),
            "package_list": packages,
            "item_list": raw_items,
            "webhook": payload,
        }
        if tracking_no:
            merged_raw["tracking_no"] = tracking_no

        default_store_code = str(setting.default_order_store_code or "10008").strip() or "10008"
        order_data = {
            "display_order_id": order_sn,
            "customer_name": customer_name,
            "customer_phone": customer_phone,
            "delivery_address": delivery_address,
            "customer_note": customer_note,
            "total_amount": total_amount,
            "subtotal_amount": total_amount,
            "initial_status": target_status,
            "order_time": order_time,
            "raw_payload": merged_raw,
        }

        try:
            order, created = await OrderService.create_or_get_inbound_order(
                channel_code=self.channel_code,
                partner_store_id=default_store_code,
                channel_order_id=order_sn,
                order_data=order_data,
                items_data=items_data,
                db=db,
            )
        except Exception as ex:
            logger.error("Failed to ingest Shopee Mall order %s: %s", order_sn, ex)
            await self._record_error(
                db=db,
                error_code="SHOPEE_ORDER_INGEST_ERROR",
                message=f"Lỗi tiếp nhận đơn Shopee Mall {order_sn}: {ex}",
                severity=ErrorSeverity.ERROR,
                endpoint="/api/v1/shopee/webhooks/order",
                request_payload={"order_sn": order_sn, "shop_id": shop_id},
            )
            return {"code": 500, "message": str(ex), "created": False}

        # Existing order: preserve store_id (CS routing) & existing tracking_no, refresh raw_payload and advance status if needed
        if not created:
            prev_raw = dict(order.raw_payload) if isinstance(order.raw_payload, dict) else {}
            if not merged_raw.get("tracking_no") and prev_raw.get("tracking_no"):
                merged_raw["tracking_no"] = prev_raw["tracking_no"]
            prev_raw.update(merged_raw)
            order.raw_payload = prev_raw
            try:
                flag_modified(order, "raw_payload")
            except Exception:
                pass
            if customer_phone and not order.customer_phone:
                order.customer_phone = customer_phone
            if delivery_address and not order.delivery_address:
                order.delivery_address = delivery_address

        if order.status != target_status and order.status not in TERMINAL_DB_STATUSES:
            try:
                order = await OrderService.update_order_status(
                    order_id=order.id,
                    update_data=OrderStatusUpdateSchema(
                        new_status=target_status,
                        note=f"Đồng bộ từ Shopee Mall ({raw_status})",
                        changed_by="SHOPEE_SYNC",
                    ),
                    db=db,
                    sync_to_channel=False,
                )
            except Exception as st_ex:
                logger.debug("Shopee Mall status transition skip for %s (%s->%s): %s", order_sn, order.status, target_status, st_ex)

        return {
            "code": 0,
            "message": "OK",
            "order_id": str(order.id),
            "order_sn": order_sn,
            "created": created,
            "status": str(order.status.value if hasattr(order.status, "value") else order.status),
        }

    # ------------------------------------------------------------------
    # 3. Outbound Order Status Update (Ship / Cancel)
    # ------------------------------------------------------------------
    async def update_order_status(
        self,
        channel_order_id: str,
        partner_store_id: str,
        new_status: UnifiedOrderStatus,
        db: Optional[AsyncSession] = None,
        reason: Optional[str] = None,
        item_list: Optional[List[Dict[str, Any]]] = None,
        order: Optional[UnifiedOrder] = None,
        **kwargs,
    ) -> bool:
        try:
            shop_id = self.client.get_active_shop_id(
                (order.raw_payload.get("shop_id") if order and isinstance(order.raw_payload, dict) else None)
            )
            if new_status == UnifiedOrderStatus.READY:
                try:
                    await self.client.ship_order(order_sn=channel_order_id, shop_id=shop_id or None)
                except Exception as ship_ex:
                    low = str(ship_ex).lower()
                    if "already_shipped" in low or "already been shipped" in low or "not_ready_to_ship" in low:
                        try:
                            det = await self.client.get_order_detail([channel_order_id], shop_id=shop_id or None)
                            olist = (det.get("response") or {}).get("order_list") or []
                            live_st = str(olist[0].get("order_status") or "").upper() if olist else ""
                            if live_st in ("PROCESSED", "SHIPPED", "TO_CONFIRM_RECEIVE", "COMPLETED"):
                                return True
                        except Exception:
                            pass
                    raise
                return True

            if new_status == UnifiedOrderStatus.CANCELLED:
                cancel_reason = normalize_shopee_mall_cancel_reason(reason)
                extracted_items = list(item_list or [])
                if cancel_reason == "OUT_OF_STOCK" and not extracted_items and order and isinstance(order.raw_payload, dict):
                    for it in order.raw_payload.get("item_list") or []:
                        if isinstance(it, dict) and it.get("item_id") is not None:
                            extracted_items.append({
                                "item_id": int(it["item_id"]),
                                "model_id": int(it.get("model_id") or 0),
                            })
                await self.client.cancel_order(
                    order_sn=channel_order_id,
                    cancel_reason=cancel_reason,
                    item_list=extracted_items or None,
                    shop_id=shop_id or None,
                )
                return True

            return True
        except Exception as ex:
            logger.error("Shopee Mall outbound update_order_status failed for %s: %s", channel_order_id, ex)
            if db is not None:
                await self._record_error(
                    db=db,
                    error_code="SHOPEE_SYNC_ORDER_STATUS_ERROR",
                    message=f"Lỗi cập nhật trạng thái đơn Shopee Mall {channel_order_id} -> {new_status}: {ex}",
                    severity=ErrorSeverity.ERROR,
                    endpoint="/api/v2/logistics/ship_order",
                    request_payload={"order_sn": channel_order_id, "new_status": str(new_status)},
                )
            return False

    # ------------------------------------------------------------------
    # 4. CS Multi-Store Reassignment (10008 -> 10001/10004/10005/10006)
    # ------------------------------------------------------------------
    async def reassign_order_store(
        self,
        order_sn: str,
        target_store_code: str,
        *,
        changed_by: str,
        note: Optional[str],
        db: AsyncSession,
    ) -> UnifiedOrder:
        """Reassign a Shopee Mall order to another Nam An store and move virtual stock reservation cleanly."""
        channel = (
            await db.execute(select(Channel).where(Channel.code == "SHOPEE").limit(1))
        ).scalar_one_or_none()
        if channel is None:
            raise NotFoundError("Channel", "SHOPEE")

        order = (
            await db.execute(
                select(UnifiedOrder)
                .where(
                    UnifiedOrder.channel_id == channel.id,
                    (UnifiedOrder.channel_order_id == order_sn) | (UnifiedOrder.id == order_sn),
                )
                .options(selectinload(UnifiedOrder.items), selectinload(UnifiedOrder.store))
            )
        ).scalar_one_or_none()
        if order is None:
            raise NotFoundError("UnifiedOrder", order_sn)

        target_store = (
            await db.execute(select(Store).where(Store.code == str(target_store_code).strip()).limit(1))
        ).scalar_one_or_none()
        if target_store is None:
            raise ValidationError(f"Không tìm thấy chi nhánh mã '{target_store_code}'.")

        old_store_id = order.store_id
        old_store_code = order.store.code if getattr(order, "store", None) else old_store_id
        if old_store_id == target_store.id:
            return order

        # Transfer virtual stock reservation when order is still open
        if order.status not in TERMINAL_DB_STATUSES:
            qty_map = OrderService._extract_snapshotted_reserved_qty_map(order)
            if not qty_map and order.items:
                qty_map = await OrderService._aggregate_order_qty_map(
                    list(order.items), db, channel_id=channel.id
                )
            if qty_map:
                sorted_skus = sorted(qty_map.keys())
                old_invs = await OrderService._lock_inventories_sorted(old_store_id, sorted_skus, db)
                for sku, qty in qty_map.items():
                    inv = old_invs.get(sku)
                    if inv is not None:
                        inv.reserved_stock = max(0.0, round(float(inv.reserved_stock or 0.0) - float(qty), 4))
                new_invs = await OrderService._lock_inventories_sorted(target_store.id, sorted_skus, db)
                for sku, qty in qty_map.items():
                    inv = new_invs.get(sku)
                    if inv is not None:
                        inv.reserved_stock = round(float(inv.reserved_stock or 0.0) + float(qty), 4)
                OrderService._store_reserved_qty_snapshot(order, qty_map)

        order.store_id = target_store.id
        history = OrderStatusHistory(
            order_id=order.id,
            from_status=order.status,
            to_status=order.status,
            changed_by=changed_by,
            note=f"CS điều phối chi nhánh: {old_store_code} -> {target_store.code}" + (f" ({note})" if note else ""),
        )
        db.add(history)
        await db.commit()
        await db.refresh(order)
        return order

    # ------------------------------------------------------------------
    # 5. Fallback Order Reconciliation Polling
    # ------------------------------------------------------------------
    async def poll_recent_orders(
        self,
        db: AsyncSession,
        *,
        shop_id: Optional[str] = None,
        hours_back: int = 2,
    ) -> Dict[str, Any]:
        now_ts = int(time.time())
        time_from = now_ts - (max(1, min(hours_back, 336)) * 3600)

        await self.client.hydrate_from_db(db)
        setting = await self.catalog_service.get_or_create_settings(db)
        sid = self.client.get_active_shop_id(shop_id or setting.shop_id)
        if not sid:
            return {
                "shop_id": None,
                "total_checked": 0,
                "newly_created": 0,
                "status_synced": 0,
                "errors": [],
                "has_errors": False,
                "skipped": True,
                "reason": "no_active_shop_id",
            }

        total_checked = 0
        newly_created = 0
        status_synced = 0
        errors: List[Dict[str, str]] = []

        try:
            order_entries: List[Dict[str, Any]] = []
            seen_sns = set()
            cursor: Optional[str] = None
            for _ in range(5):
                try:
                    resp = await self.client.get_order_list(
                        time_from=time_from,
                        time_to=now_ts,
                        time_range_field="update_time",
                        page_size=50,
                        cursor=cursor,
                        shop_id=sid,
                    )
                except Exception:
                    resp = await self.client.get_order_list(
                        time_from=time_from,
                        time_to=now_ts,
                        time_range_field="create_time",
                        page_size=50,
                        cursor=cursor,
                        shop_id=sid,
                    )
                body = resp.get("response") or {}
                for entry in body.get("order_list") or []:
                    if isinstance(entry, dict) and entry.get("order_sn"):
                        sn = str(entry["order_sn"]).strip()
                        if sn and sn not in seen_sns:
                            seen_sns.add(sn)
                            order_entries.append(entry)
                has_more = bool(body.get("more"))
                next_cursor = str(body.get("next_cursor") or "").strip()
                if not has_more or not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor

            existing_statuses: Dict[str, UnifiedOrderStatus] = {}
            if order_entries and isinstance(db, AsyncSession) and isinstance(getattr(db, "bind", None), AsyncEngine):
                sns = [str(e["order_sn"]).strip() for e in order_entries]
                rows = (
                    await db.execute(
                        select(UnifiedOrder.channel_order_id, UnifiedOrder.status)
                        .join(Channel, Channel.id == UnifiedOrder.channel_id)
                        .where(Channel.code == self.channel_code, UnifiedOrder.channel_order_id.in_(sns))
                    )
                ).all()
                existing_statuses = {str(oid): st for oid, st in rows}

            for entry in order_entries:
                o_sn = str(entry.get("order_sn") or "").strip()
                if not o_sn:
                    continue
                total_checked += 1
                raw_st = str(entry.get("order_status") or "").strip().upper()
                if existing_statuses.get(o_sn) in TERMINAL_DB_STATUSES and raw_st in TERMINAL_SHOPEE_STATUSES:
                    continue

                synth = json.dumps({
                    "shop_id": sid,
                    "data": {"order_sn": o_sn, "status": raw_st, "shop_id": sid},
                }).encode("utf-8")
                wh_res = await self.handle_order_webhook({}, synth, db)
                if wh_res.get("code") == 0:
                    await db.commit()
                    if wh_res.get("created"):
                        newly_created += 1
                    else:
                        status_synced += 1
                else:
                    await db.rollback()
                    errors.append({"order_sn": o_sn, "error": str(wh_res.get("message") or "ingest_failed")})

            setting.last_order_poll_at = datetime.now(timezone.utc)
            if not errors:
                setting.last_error = None
            await db.commit()
        except Exception as ex:
            logger.warning("Shopee Mall poll_recent_orders failed for shop %s: %s", sid, ex)
            errors.append({"shop_id": sid, "error": str(ex)})
            await self._record_error(
                db=db,
                error_code="SHOPEE_ORDER_POLL_ERROR",
                message=f"Lỗi polling đơn Shopee Mall (shop {sid}): {ex}",
                severity=ErrorSeverity.WARNING,
                endpoint="/api/v1/shopee/orders/poll",
                request_payload={"shop_id": sid, "hours_back": hours_back},
            )

        return {
            "shop_id": sid,
            "total_checked": total_checked,
            "newly_created": newly_created,
            "status_synced": status_synced,
            "errors": errors,
            "has_errors": len(errors) > 0,
        }

    async def _record_error(
        self,
        *,
        db: AsyncSession,
        error_code: str,
        message: str,
        severity: ErrorSeverity,
        endpoint: str,
        request_payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        try:
            await error_service.log_error(
                db=db,
                error_code=error_code,
                message=message,
                severity=severity,
                module="SHOPEE",
                stack_trace=traceback.format_exc(),
                endpoint=endpoint,
                http_method="POST",
                request_payload=request_payload,
            )
        except Exception as ex:
            logger.debug("Could not log Shopee Mall error: %s", ex)
