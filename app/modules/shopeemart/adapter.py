from datetime import datetime, timezone
import inspect
import json
import logging
import traceback
from typing import Any, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.interfaces.channel_adapter import BaseChannelAdapter
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.product import Product
from app.models.store import Store, StoreChannelMapping
from app.schemas.order import OrderStatusUpdateSchema
from app.schemas.sync import SyncResult
from app.services.channel_service import channel_service
from app.services.error_service import error_service
from app.services.order_service import OrderService
from app.services.poppies_channel_push import apply_channel_governance_to_stock_items
from app.modules.shopeemart.service import shopeemart_client

logger = logging.getLogger("naman_portal.modules.shopeemart.adapter")

VALID_SHOPEE_CANCEL_REASONS = {
    "OUT_OF_STOCK",
    "CUSTOMER_REQUEST",
    "UNDELIVERABLE_AREA",
    "COD_NOT_SUPPORTED",
}


def normalize_shopee_cancel_reason(reason: Optional[str]) -> str:
    """Normalize arbitrary or Vietnamese cancellation reason to valid Shopee Open Platform v2 enum."""
    if not reason:
        return "OUT_OF_STOCK"
    cleaned = str(reason).strip().upper()
    if cleaned in VALID_SHOPEE_CANCEL_REASONS:
        return cleaned
    lower_r = str(reason).strip().lower()
    if "khu vực" in lower_r or "giao" in lower_r or "undeliverable" in lower_r:
        return "UNDELIVERABLE_AREA"
    if "khách" in lower_r or "customer" in lower_r or "buyer" in lower_r:
        return "CUSTOMER_REQUEST"
    if "cod" in lower_r:
        return "COD_NOT_SUPPORTED"
    return "OUT_OF_STOCK"


class ShopeeMartChannelAdapter(BaseChannelAdapter):
    """
    Production-grade Channel Adapter for ShopeeMart / Shopee Open Platform API v2.
    Integrates Nam An Market Unified Order lifecycle with Shopee Mart and Outlet models.
    """

    @property
    def channel_code(self) -> str:
        return "SHOPEEMART"

    @property
    def display_name(self) -> str:
        return "ShopeeMart / Shopee Fresh VN"

    # ==========================================================================
    # 1. Menu & Catalog Synchronization
    # ==========================================================================

    async def sync_menu(
        self,
        store_id: str,
        partner_store_id: str,
        db: AsyncSession
    ) -> SyncResult:
        """Synchronize product listings and prices to ShopeeMart shop."""
        enabled = await channel_service.is_feature_enabled(self.channel_code, "menu_sync_enabled", db)
        if not enabled:
            logger.info(f"Đồng bộ danh mục {self.channel_code} bị bỏ qua do tính năng đang TẮT.")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=False,
                message="Tính năng 'Đồng bộ thực đơn/danh mục' cho ShopeeMart hiện đang TẮT trong cài đặt quản trị.",
            )

        try:
            from app.models.product import ChannelProductMapping
            # Query active products excluding those explicitly disabled on SHOPEEMART
            disabled_shopee_subq = select(ChannelProductMapping.product_id).join(
                Channel, Channel.id == ChannelProductMapping.channel_id
            ).where(
                Channel.code.in_(["SHOPEEMART", "SHOPEE_MART"]),
                ChannelProductMapping.is_enabled == False
            )

            query = select(Product).where(
                Product.is_active == True,
                ~Product.id.in_(disabled_shopee_subq)
            )
            res = await db.execute(query)
            products = res.scalars().all()
            prod_by_sku = {p.sku: p for p in products}

            await shopeemart_client.hydrate_from_db(db)
            effective_shop_id = shopeemart_client._pick_best_shop_id(partner_store_id)

            all_item_ids: List[int] = []
            offset = 0
            last_resp: Dict[str, Any] = {}
            max_pages = 20 if shopeemart_client.is_configured else 1

            for _ in range(max_pages):
                resp = await shopeemart_client.call_api(
                    method="GET",
                    path="/api/v2/product/get_item_list",
                    shop_id=effective_shop_id,
                    params={"page_size": 50, "item_status": "NORMAL", "offset": offset}
                )
                last_resp = resp
                resp_body = resp.get("response") if isinstance(resp, dict) else None
                if not isinstance(resp_body, dict):
                    break
                shopee_items = resp_body.get("item", []) or []
                for it in shopee_items:
                    if isinstance(it, dict) and it.get("item_id"):
                        all_item_ids.append(int(it["item_id"]))
                if not resp_body.get("has_next_page"):
                    break
                next_offset = resp_body.get("next_offset")
                if next_offset is None or int(next_offset) <= offset:
                    break
                offset = int(next_offset)

            # Map Shopee item_id -> Product.metadata_json["shopee_item_id"] if returned by Shopee
            mapped_count = 0
            if all_item_ids:
                for idx in range(0, len(all_item_ids), 50):
                    chunk_ids = all_item_ids[idx:idx + 50]
                    try:
                        base_info_resp = await shopeemart_client.get_item_base_info(
                            item_id_list=chunk_ids,
                            shop_id=effective_shop_id
                        )
                        base_list = (base_info_resp.get("response") or {}).get("item_list") or []
                        chunk_skus = [
                            str(b_item.get("item_sku") or "").strip()
                            for b_item in base_list
                            if str(b_item.get("item_sku") or "").strip()
                        ]
                        chunk_prod_by_sku = dict(prod_by_sku)
                        if chunk_skus:
                            all_match_res = await db.execute(select(Product).where(Product.sku.in_(chunk_skus)))
                            for p_any in all_match_res.scalars().all():
                                chunk_prod_by_sku[p_any.sku] = p_any

                        for b_item in base_list:
                            s_sku = str(b_item.get("item_sku") or "").strip()
                            s_item_id = b_item.get("item_id")
                            if s_sku and s_item_id and s_sku in chunk_prod_by_sku:
                                p_obj = chunk_prod_by_sku[s_sku]
                                meta = dict(p_obj.metadata_json or {})
                                by_shop = dict(meta.get("shopee_items_by_shop") or {})
                                by_shop[str(effective_shop_id)] = int(s_item_id)
                                meta["shopee_items_by_shop"] = by_shop
                                meta["shopee_item_id"] = int(s_item_id)
                                meta["shopee_shop_id"] = str(effective_shop_id)
                                p_obj.metadata_json = meta
                                try:
                                    flag_modified(p_obj, "metadata_json")
                                except Exception:
                                    pass
                                mapped_count += 1
                    except Exception as map_ex:
                        logger.warning(f"Could not map Shopee item base info chunk: {map_ex}")
                if mapped_count > 0:
                    await db.commit()

            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=True,
                total_synced=len(all_item_ids) if shopeemart_client.is_configured else len(products),
                message=(
                    f"Đã đồng bộ danh mục ShopeeMart (Shop #{effective_shop_id}): "
                    f"quét {len(all_item_ids)} mặt hàng trên sàn, khớp {mapped_count} SKU nội bộ."
                    if shopeemart_client.is_configured
                    else f"Đã kích hoạt đồng bộ danh mục {len(products)} sản phẩm lên ShopeeMart shop {effective_shop_id}"
                ),
                details={
                    "response": last_resp,
                    "shopee_shop_id": effective_shop_id,
                    "shopee_items_scanned": len(all_item_ids),
                    "mapped_shopee_items": mapped_count,
                }
            )
        except Exception as ex:
            logger.error(f"Lỗi khi đồng bộ sản phẩm lên ShopeeMart: {str(ex)}")
            await self._record_operational_error(
                db=db,
                error_code="SHOPEEMART_MENU_SYNC_ERROR",
                message=f"Lỗi đồng bộ danh mục ShopeeMart: {str(ex)}",
                severity=ErrorSeverity.ERROR,
                endpoint="/api/v2/product/get_item_list",
                request_payload={"store_id": store_id, "partner_store_id": partner_store_id},
            )
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="MENU",
                success=False,
                message=str(ex)
            )

    # ==========================================================================
    # 2. Inventory & Stock Batch Update
    # ==========================================================================

    @staticmethod
    def _resolve_shop_item_id(meta: Optional[Dict[str, Any]], effective_shop_id: Optional[str]) -> Optional[int]:
        """Resolve Shopee item_id strictly scoped to effective_shop_id before legacy fallback."""
        if not isinstance(meta, dict):
            return None
        sid_str = str(effective_shop_id).strip() if effective_shop_id else ""
        by_shop = meta.get("shopee_items_by_shop")
        if sid_str and isinstance(by_shop, dict) and by_shop.get(sid_str):
            return int(by_shop[sid_str])
        legacy_item_id = meta.get("shopee_item_id")
        legacy_shop_id = meta.get("shopee_shop_id")
        if legacy_item_id and (not legacy_shop_id or not sid_str or str(legacy_shop_id).strip() == sid_str):
            return int(legacy_item_id)
        return None

    @staticmethod
    def _prune_stale_shopee_item_mapping(
        prod_obj: Optional[Product], effective_shop_id: Optional[str], stale_item_id: int
    ) -> bool:
        """Remove a deleted/wrong-shop Shopee item_id from Product.metadata_json."""
        if prod_obj is None or not isinstance(getattr(prod_obj, "metadata_json", None), dict):
            return False
        meta = dict(prod_obj.metadata_json)
        changed = False
        sid_str = str(effective_shop_id).strip() if effective_shop_id else ""
        by_shop = dict(meta.get("shopee_items_by_shop") or {})
        if sid_str and sid_str in by_shop and int(by_shop[sid_str] or 0) == int(stale_item_id):
            by_shop.pop(sid_str, None)
            meta["shopee_items_by_shop"] = by_shop
            changed = True
        if meta.get("shopee_item_id") and int(meta.get("shopee_item_id") or 0) == int(stale_item_id):
            legacy_sid = meta.get("shopee_shop_id")
            if not legacy_sid or not sid_str or str(legacy_sid).strip() == sid_str:
                meta.pop("shopee_item_id", None)
                meta.pop("shopee_shop_id", None)
                changed = True
        if changed:
            prod_obj.metadata_json = meta
            try:
                flag_modified(prod_obj, "metadata_json")
            except Exception:
                pass
        return changed

    @staticmethod
    def _is_stale_item_not_found_error(err_msg: str) -> bool:
        low = err_msg.lower()
        return "product.error_item_not_found" in low or "item_id is not found" in low

    async def sync_inventory(
        self,
        store_id: str,
        partner_store_id: str,
        stock_items: List[Dict[str, Any]],
        db: AsyncSession
    ) -> SyncResult:
        """Push batch stock updates to ShopeeMart (v2.product.update_stock)."""
        enabled = await channel_service.is_feature_enabled(self.channel_code, "stock_sync_enabled", db)
        if not enabled:
            logger.info(f"Đồng bộ tồn kho {self.channel_code} bị bỏ qua do tính năng đang TẮT.")
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=False,
                message="Tính năng 'Đồng bộ tồn kho' cho ShopeeMart hiện đang TẮT trong cài đặt quản trị.",
            )

        try:
            governed_items = await apply_channel_governance_to_stock_items(
                db=db, raw_channel_code="SHOPEEMART", stock_items=stock_items
            )
            await shopeemart_client.hydrate_from_db(db)
            effective_shop_id = shopeemart_client._pick_best_shop_id(partner_store_id)

            skus = [str(it.get("sku", "")) for it in governed_items if it.get("sku")]
            prod_by_sku: Dict[str, Product] = {}
            sku_to_item_id: Dict[str, int] = {}
            if skus:
                try:
                    prod_stmt = select(Product).where(Product.sku.in_(skus[:500]))
                    prod_res = await db.execute(prod_stmt)
                    scalars = prod_res.scalars() if hasattr(prod_res, "scalars") else None
                    if scalars is not None and hasattr(scalars, "all"):
                        prods = scalars.all()
                        if inspect.iscoroutine(prods):
                            prods = await prods
                        for p in prods:
                            prod_by_sku[p.sku] = p
                            matched_id = self._resolve_shop_item_id(getattr(p, "metadata_json", None), effective_shop_id)
                            if matched_id:
                                sku_to_item_id[p.sku] = matched_id
                except Exception as load_ex:
                    logger.warning(f"Could not load shopee_item_id from products: {load_ex}")

            stock_list = []
            for item in governed_items:
                sku_str = str(item.get("sku", ""))
                is_oos = bool(item.get("is_out_of_stock", False))
                qty = 0 if is_oos else max(0, int(float(item.get("available_stock", 0))))
                resolved_item_id = item.get("item_id") or sku_to_item_id.get(sku_str)
                model_id = int(item.get("model_id", 0))

                stock_entry: Dict[str, Any] = {
                    "seller_sku": sku_str,
                    "normal_stock": qty,
                    "model_id": model_id,
                    "seller_stock": [{"stock": qty}]
                }
                if resolved_item_id:
                    stock_entry["item_id"] = int(resolved_item_id)
                stock_list.append(stock_entry)

            if not shopeemart_client.is_configured:
                resp = await shopeemart_client.update_stock(
                    shop_id=effective_shop_id,
                    stock_list=stock_list
                )
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="STOCK",
                    success=True,
                    total_synced=len(stock_list),
                    message=f"Đã cập nhật tồn kho {len(stock_list)} SKU trên ShopeeMart shop {effective_shop_id}",
                    details={"response": resp}
                )

            mapped_entries = [e for e in stock_list if e.get("item_id")]
            if not mapped_entries:
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="STOCK",
                    success=True,
                    total_synced=0,
                    message=f"Các SKU này chưa được ánh xạ item_id trên ShopeeMart (Shop #{effective_shop_id}) nên bỏ qua cập nhật tồn kho.",
                    details={"skipped_unmapped": len(stock_list), "shopee_shop_id": effective_shop_id}
                )

            updated_ok = 0
            last_resp: Dict[str, Any] = {}
            stale_pruned_skus: List[str] = []
            item_errors: List[str] = []

            for entry in mapped_entries:
                entry_sku = str(entry.get("seller_sku") or "")
                entry_item_id = int(entry["item_id"])
                try:
                    last_resp = await shopeemart_client.update_stock(
                        shop_id=effective_shop_id,
                        item_id=entry_item_id,
                        stock_list=[{
                            "model_id": int(entry.get("model_id", 0)),
                            "seller_stock": entry["seller_stock"],
                        }],
                    )
                    updated_ok += 1
                except Exception as item_ex:
                    err_str = str(item_ex)
                    if self._is_stale_item_not_found_error(err_str):
                        self._prune_stale_shopee_item_mapping(
                            prod_by_sku.get(entry_sku), effective_shop_id, entry_item_id
                        )
                        stale_pruned_skus.append(entry_sku)
                        logger.warning(
                            f"Đã tự dọn shopee_item_id cũ ({entry_item_id}) của SKU '{entry_sku}' "
                            f"trên shop #{effective_shop_id} do item không còn tồn tại."
                        )
                        continue
                    item_errors.append(f"{entry_sku}: {err_str}")
                    if "oauth" in err_str.lower() or "error_auth" in err_str.lower() or "hết hạn" in err_str.lower():
                        break

            if stale_pruned_skus:
                try:
                    await db.commit()
                except Exception as commit_ex:
                    logger.warning(f"Failed to commit pruned Shopee item_id metadata: {commit_ex}")

            if item_errors:
                summary_err = item_errors[0]
                logger.error(f"Lỗi khi cập nhật tồn kho ShopeeMart: {summary_err}")
                await self._record_operational_error(
                    db=db,
                    error_code="SHOPEEMART_STOCK_SYNC_ERROR",
                    message=f"Lỗi cập nhật tồn kho ShopeeMart ({len(item_errors)} lỗi, thành công {updated_ok}): {summary_err}",
                    severity=ErrorSeverity.ERROR,
                    endpoint="/api/v2/product/update_stock",
                    request_payload={
                        "shop_id": effective_shop_id,
                        "item_count": len(stock_items),
                        "updated_ok": updated_ok,
                        "failed_count": len(item_errors),
                        "stale_pruned_count": len(stale_pruned_skus),
                    },
                )
                return SyncResult(
                    channel_code=self.channel_code,
                    store_id=store_id,
                    sync_type="STOCK",
                    success=False,
                    total_synced=updated_ok,
                    message=summary_err,
                    details={"stale_pruned_skus": stale_pruned_skus, "errors": item_errors[:5]},
                )

            try:
                await error_service.auto_resolve_by_code(
                    db=db,
                    module=self.channel_code,
                    error_code="SHOPEEMART_STOCK_SYNC_ERROR",
                    resolution_notes=(
                        f"Đồng bộ tồn kho ShopeeMart shop #{effective_shop_id} thành công "
                        f"({updated_ok} SKU, dọn {len(stale_pruned_skus)} item_id cũ)."
                    ),
                )
            except Exception as rec_ex:
                logger.debug(f"Auto-resolve skipped for SHOPEEMART_STOCK_SYNC_ERROR: {rec_ex}")

            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=True,
                total_synced=updated_ok,
                message=(
                    f"Đã cập nhật tồn kho {updated_ok} SKU trên ShopeeMart (Shop #{effective_shop_id})"
                    + (f" · Đã dọn {len(stale_pruned_skus)} item_id cũ" if stale_pruned_skus else "")
                ),
                details={
                    "response": last_resp,
                    "skipped_unmapped": len(stock_list) - len(mapped_entries),
                    "stale_pruned_skus": stale_pruned_skus,
                }
            )
        except Exception as ex:
            logger.error(f"Lỗi khi cập nhật tồn kho ShopeeMart: {str(ex)}")
            await self._record_operational_error(
                db=db,
                error_code="SHOPEEMART_STOCK_SYNC_ERROR",
                message=f"Lỗi cập nhật tồn kho ShopeeMart: {str(ex)}",
                severity=ErrorSeverity.ERROR,
                endpoint="/api/v2/product/update_stock",
                request_payload={"shop_id": partner_store_id, "item_count": len(stock_items)},
            )
            return SyncResult(
                channel_code=self.channel_code,
                store_id=store_id,
                sync_type="STOCK",
                success=False,
                message=str(ex)
            )

    # ==========================================================================
    # 3. Inbound Webhook: Order Creation & Status Changes
    # ==========================================================================

    async def handle_order_webhook(
        self,
        headers: Dict[str, str],
        raw_body: bytes,
        db: AsyncSession
    ) -> Dict[str, Any]:
        """
        Ingest incoming order push notification from ShopeeMart / Shopee Open Platform.
        Handles signature verification, automatic get_order_detail enrichment for lean push events,
        format normalization, and unified state transition.
        """
        enabled = await channel_service.is_feature_enabled(self.channel_code, "order_webhook_enabled", db)
        if not enabled:
            logger.warning("Nhận webhook đơn hàng ShopeeMart nhưng tính năng 'Nhận đơn qua Webhook' đang TẮT.")
            return {
                "code": -1,
                "message": "Tính năng nhận webhook đơn hàng ShopeeMart hiện đang tạm dừng bởi Quản trị viên."
            }

        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}

        # Handle Shopee Open Platform standard wrapper (ordersn vs order_sn)
        data = payload.get("data", payload)
        if not isinstance(data, dict):
            data = {}
        order_sn = str(
            data.get("order_sn")
            or data.get("ordersn")
            or payload.get("order_sn")
            or payload.get("ordersn")
            or ""
        ).strip()
        shop_id = str(data.get("shop_id") or payload.get("shop_id") or "")

        if not order_sn:
            logger.error(f"ShopeeMart webhook payload missing order_sn: {payload}")
            return {"code": 400, "message": "Missing order_sn in webhook payload"}

        # If Shopee sent a lean push notification without item_list, enrich via v2.order.get_order_detail
        if not data.get("item_list") and shopeemart_client.is_configured:
            try:
                detail_resp = await shopeemart_client.get_order_detail(order_sn=order_sn, shop_id=shop_id or None)
                order_list = (detail_resp.get("response") or {}).get("order_list") or []
                if order_list and isinstance(order_list[0], dict):
                    fetched_detail = order_list[0]
                    # Merge fetched detail into data while preserving push status if present
                    merged = {**fetched_detail, **data}
                    if fetched_detail.get("order_status") and not data.get("status"):
                        merged["status"] = fetched_detail["order_status"]
                    if fetched_detail.get("item_list"):
                        merged["item_list"] = fetched_detail["item_list"]
                    if fetched_detail.get("recipient_address"):
                        merged["recipient_address"] = fetched_detail["recipient_address"]
                    if fetched_detail.get("total_amount") is not None:
                        merged["total_amount"] = fetched_detail["total_amount"]
                    for meta_k in ("shipping_carrier", "cod", "package_list", "buyer_username"):
                        if fetched_detail.get(meta_k) is not None and meta_k not in data:
                            merged[meta_k] = fetched_detail[meta_k]
                    data = merged
            except Exception as detail_ex:
                logger.warning(f"Could not enrich ShopeeMart order {order_sn} via get_order_detail: {detail_ex}")

        auto_confirm = await channel_service.is_feature_enabled(self.channel_code, "auto_confirm_enabled", db)

        # Standard Shopee status mapping
        raw_status = str(data.get("status") or data.get("order_status") or "READY_TO_SHIP").strip().upper()
        status_map = {
            "UNPAID": UnifiedOrderStatus.PENDING,
            "READY_TO_SHIP": UnifiedOrderStatus.ACCEPTED,
            "RETRY_SHIP": UnifiedOrderStatus.ACCEPTED,
            "PROCESSED": UnifiedOrderStatus.PREPARING,
            "SHIPPED": UnifiedOrderStatus.PICKED_UP,
            "TO_CONFIRM_RECEIVE": UnifiedOrderStatus.PICKED_UP,
            "TO_RETURN": UnifiedOrderStatus.DELIVERED,
            "COMPLETED": UnifiedOrderStatus.DELIVERED,
            "CANCELLED": UnifiedOrderStatus.CANCELLED,
            "IN_CANCEL": UnifiedOrderStatus.CANCELLED,
        }
        # Terminal and post-acceptance progression states take priority over auto_confirm
        if raw_status in ("CANCELLED", "IN_CANCEL"):
            order_status = UnifiedOrderStatus.CANCELLED
        elif raw_status in ("COMPLETED", "TO_RETURN", "SHIPPED", "TO_CONFIRM_RECEIVE", "PROCESSED"):
            order_status = status_map[raw_status]
        elif raw_status == "UNPAID":
            order_status = UnifiedOrderStatus.PENDING
        elif auto_confirm:
            order_status = UnifiedOrderStatus.ACCEPTED
        else:
            order_status = status_map.get(raw_status, UnifiedOrderStatus.ACCEPTED)

        # Recipient address details (do not hardcode placeholder strings)
        recipient = data.get("recipient_address", {})
        customer_name = recipient.get("name") or data.get("buyer_username") or None
        customer_phone = recipient.get("phone") or None
        full_addr = recipient.get("full_address")
        if not full_addr:
            addr_parts = [recipient.get("address"), recipient.get("ward"), recipient.get("district"), recipient.get("city")]
            combined_addr = ", ".join([p for p in addr_parts if p])
            full_addr = combined_addr if combined_addr else None

        items_data = []
        raw_items = data.get("item_list", [])
        for itm in raw_items:
            qty = int(itm.get("model_quantity_purchased", itm.get("quantity", 1)))
            price = float(itm.get("model_discounted_price", itm.get("price", 0.0)))
            sku = str(itm.get("model_sku") or itm.get("item_sku") or itm.get("item_id") or "")
            base_item_name = str(itm.get("item_name") or "").strip()
            model_name = str(itm.get("model_name") or "").strip()
            if base_item_name and model_name and model_name not in base_item_name:
                name = f"{base_item_name} ({model_name})"
            else:
                name = base_item_name or model_name
            items_data.append({
                "sku": sku,
                "item_name": name,
                "quantity": qty,
                "unit_price": price,
                "total_price": price * qty
            })

        raw_create_time = data.get("create_time") or payload.get("create_time")
        order_time = datetime.now(timezone.utc)
        if raw_create_time is not None:
            try:
                order_time = datetime.fromtimestamp(float(raw_create_time), tz=timezone.utc)
            except (ValueError, TypeError, OSError):
                order_time = datetime.now(timezone.utc)

        items_subtotal = sum(float(it.get("total_price", 0.0)) for it in items_data)
        total_amt = float(data.get("total_amount", 0.0))
        subtotal_amt = items_subtotal if items_subtotal > 0 else float(data.get("subtotal_amount") or total_amt)

        raw_payload_to_store = dict(payload) if isinstance(payload, dict) else {"raw": payload}
        if raw_items and "item_list" not in raw_payload_to_store:
            raw_payload_to_store["item_list"] = raw_items
        for meta_k in ("shipping_carrier", "cod", "package_list", "order_status", "recipient_address", "buyer_username", "tracking_number"):
            if data.get(meta_k) is not None and meta_k not in raw_payload_to_store:
                raw_payload_to_store[meta_k] = data[meta_k]

        order_data = {
            "display_order_id": order_sn[-8:] if len(order_sn) >= 8 else order_sn,
            "initial_status": order_status,
            "subtotal_amount": subtotal_amt,
            "discount_amount": float(data.get("seller_discount", 0.0)),
            "delivery_fee": float(data.get("actual_shipping_fee", 0.0)),
            "total_amount": total_amt,
            "customer_name": customer_name,
            "customer_phone": customer_phone,
            "delivery_address": full_addr,
            "order_time": order_time,
            "raw_payload": raw_payload_to_store
        }

        try:
            order, created = await OrderService.create_or_get_inbound_order(
                channel_code=self.channel_code,
                partner_store_id=shop_id,
                channel_order_id=order_sn,
                order_data=order_data,
                items_data=items_data,
                db=db
            )

            # Enrich existing order metadata when re-polled with richer logistics/COD/address details
            meta_updated = False
            if not created:
                has_rich_meta = any(data.get(k) is not None for k in ("shipping_carrier", "cod", "package_list", "recipient_address"))
                if has_rich_meta:
                    prev_raw = dict(order.raw_payload) if isinstance(getattr(order, "raw_payload", None), dict) else {}
                    merged_raw = {**prev_raw, **raw_payload_to_store}
                    if merged_raw != prev_raw:
                        order.raw_payload = merged_raw
                        meta_updated = True
                if customer_name and not getattr(order, "customer_name", None):
                    order.customer_name = customer_name
                    meta_updated = True
                if customer_phone and not getattr(order, "customer_phone", None):
                    order.customer_phone = customer_phone
                    meta_updated = True
                if full_addr and not getattr(order, "delivery_address", None):
                    order.delivery_address = full_addr
                    meta_updated = True

            # If order already existed and status changed, update its status (ignore stale/out-of-order statuses)
            if not created and order.status != order_status:
                if OrderService.is_valid_transition(order.status, order_status):
                    order = await OrderService.update_order_status(
                        order_id=order.id,
                        payload=OrderStatusUpdateSchema(
                            new_status=order_status,
                            note=f"ShopeeMart Webhook status update: {raw_status}",
                            changed_by="SHOPEEMART_WEBHOOK",
                        ),
                        db=db,
                        sync_to_channel=False
                    )
                else:
                    logger.info(
                        f"Bỏ qua webhook ShopeeMart trạng thái cũ/ngoài thứ tự cho đơn {order_sn}: "
                        f"{order.status.value} -> {order_status.value}"
                    )
                    if meta_updated:
                        await db.commit()
            elif meta_updated:
                await db.commit()

            return {
                "code": 0,
                "message": "success",
                "order_sn": order.channel_order_id,
                "internal_order_code": order.order_code,
                "status": order.status.value if hasattr(order.status, "value") else str(order.status),
                "created": created
            }
        except Exception as ex:
            logger.error(f"Error handling ShopeeMart order webhook: {str(ex)}", exc_info=True)
            await self._record_operational_error(
                db=db,
                error_code="SHOPEEMART_SUBMIT_ORDER_ERROR",
                message=f"Lỗi khi tiếp nhận đơn hàng ShopeeMart {order_sn}: {str(ex)}",
                severity=ErrorSeverity.CRITICAL,
                endpoint="/shopeemart/webhooks/order",
                request_payload={"order_sn": order_sn, "shop_id": shop_id, "error": str(ex)},
            )
            return {"code": 500, "message": "Lỗi xử lý webhook đơn hàng ShopeeMart."}

    # ==========================================================================
    # 4. Outbound Status Transition (Ready to Ship / Cancel)
    # ==========================================================================

    async def update_order_status(
        self,
        channel_order_id: str,
        partner_store_id: str,
        new_status: UnifiedOrderStatus,
        db: AsyncSession,
        reason: Optional[str] = None,
        order: Optional[UnifiedOrder] = None,
        item_list: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """Call Shopee API to transition order state (e.g., ship order when READY or cancel)."""
        try:
            if new_status == UnifiedOrderStatus.READY:
                # Ready to ship: ONLY call /api/v2/logistics/ship_order when order is packed and READY
                await shopeemart_client.ship_order(
                    order_sn=channel_order_id,
                    shop_id=partner_store_id
                )
                logger.info(f"Đã gọi Shopee ship_order cho đơn {channel_order_id} shop {partner_store_id}")
                return True

            elif new_status == UnifiedOrderStatus.CANCELLED:
                cancel_reason = normalize_shopee_cancel_reason(reason)
                extracted_items: List[Dict[str, Any]] = list(item_list or [])

                if cancel_reason == "OUT_OF_STOCK" and not extracted_items:
                    ord_obj = order
                    if ord_obj is None and db is not None:
                        try:
                            ord_res = await db.execute(
                                select(UnifiedOrder).where(UnifiedOrder.channel_order_id == channel_order_id)
                            )
                            ord_obj = ord_res.scalar_one_or_none()
                            if inspect.iscoroutine(ord_obj):
                                ord_obj = await ord_obj
                        except Exception:
                            ord_obj = None

                    raw_payload = (
                        ord_obj.raw_payload
                        if (ord_obj is not None and isinstance(getattr(ord_obj, "raw_payload", None), dict))
                        else {}
                    )
                    source_items = (
                        raw_payload.get("cancel_item_list")
                        or raw_payload.get("item_list")
                        or (raw_payload.get("data", {}).get("item_list") if isinstance(raw_payload.get("data"), dict) else None)
                        or []
                    )
                    for it in source_items:
                        if isinstance(it, dict) and it.get("item_id") is not None:
                            extracted_items.append({
                                "item_id": it.get("item_id"),
                                "model_id": it.get("model_id", 0) or 0,
                            })

                # Cancel order: call /api/v2/order/cancel_order
                if extracted_items:
                    await shopeemart_client.cancel_order(
                        order_sn=channel_order_id,
                        shop_id=partner_store_id,
                        cancel_reason=cancel_reason,
                        item_list=extracted_items,
                    )
                else:
                    await shopeemart_client.cancel_order(
                        order_sn=channel_order_id,
                        shop_id=partner_store_id,
                        cancel_reason=cancel_reason,
                    )
                logger.info(f"Đã gọi Shopee cancel_order cho đơn {channel_order_id} shop {partner_store_id} ({cancel_reason})")
                return True

            return True
        except Exception as ex:
            logger.error(f"Lỗi khi cập nhật trạng thái đơn {channel_order_id} lên ShopeeMart: {str(ex)}")
            await self._record_operational_error(
                db=db,
                error_code="SHOPEEMART_SYNC_ORDER_STATUS_ERROR",
                message=f"Lỗi gửi cập nhật trạng thái đơn {channel_order_id} sang '{new_status}' lên ShopeeMart: {str(ex)}",
                severity=ErrorSeverity.ERROR,
                endpoint="/api/v2/logistics/ship_order",
                request_payload={"order_id": channel_order_id, "partner_store_id": partner_store_id, "new_status": str(new_status), "error": str(ex)},
            )
            return False

    # ==========================================================================
    # 5. Fallback Order Reconciliation Polling (get_order_list + get_order_detail)
    # ==========================================================================

    async def poll_recent_orders(
        self,
        db: AsyncSession,
        shop_id: Optional[str] = None,
        hours_back: int = 24
    ) -> Dict[str, Any]:
        """
        Query Shopee v2.order.get_order_list for recent orders and ingest any missed orders
        or status updates (fallback reconciliation when webhooks are delayed/missed).
        """
        import time as _time
        now_ts = int(_time.time())
        time_from = now_ts - (max(1, min(hours_back, 336)) * 3600)

        await shopeemart_client.hydrate_from_db(db)

        raw_shops: List[str] = []
        if shop_id:
            raw_shops.append(str(shop_id))
        else:
            stmt = (
                select(StoreChannelMapping)
                .join(Channel)
                .where(Channel.code == "SHOPEEMART", StoreChannelMapping.is_active == True)
            )
            res = await db.execute(stmt)
            for m in res.scalars().all():
                if m.partner_store_id and m.partner_store_id not in raw_shops:
                    raw_shops.append(str(m.partner_store_id))
            if not raw_shops and shopeemart_client.default_shop_id:
                raw_shops.append(str(shopeemart_client.default_shop_id))

        target_shops: List[str] = []
        for rs in raw_shops:
            resolved = shopeemart_client._pick_best_shop_id(rs)
            if resolved and resolved not in target_shops:
                target_shops.append(resolved)

        total_checked = 0
        newly_created = 0
        status_synced = 0
        errors: List[Dict[str, str]] = []

        for s_id in target_shops:
            try:
                try:
                    list_resp = await shopeemart_client.get_order_list(
                        time_from=time_from,
                        time_to=now_ts,
                        page_size=50,
                        shop_id=s_id,
                        time_range_field="update_time",
                    )
                except Exception:
                    list_resp = await shopeemart_client.get_order_list(
                        time_from=time_from,
                        time_to=now_ts,
                        page_size=50,
                        shop_id=s_id,
                        time_range_field="create_time",
                    )
                order_entries = (list_resp.get("response") or {}).get("order_list") or []
                for entry in order_entries:
                    o_sn = str(entry.get("order_sn") or "").strip()
                    if not o_sn:
                        continue
                    total_checked += 1
                    synth_payload = json.dumps({
                        "shop_id": s_id,
                        "data": {
                            "order_sn": o_sn,
                            "status": entry.get("order_status"),
                            "shop_id": s_id
                        }
                    }).encode("utf-8")
                    wh_res = await self.handle_order_webhook({}, synth_payload, db)
                    if wh_res.get("code") == 0:
                        if wh_res.get("created"):
                            newly_created += 1
                        else:
                            status_synced += 1
            except Exception as ex:
                logger.warning(f"Polling ShopeeMart orders for shop {s_id} encountered error: {ex}")
                errors.append({"shop_id": str(s_id), "error": str(ex)})
                await self._record_operational_error(
                    db=db,
                    error_code="SHOPEEMART_ORDER_POLL_ERROR",
                    message=f"Lỗi polling đơn hàng ShopeeMart cho shop {s_id}: {str(ex)}",
                    severity=ErrorSeverity.WARNING,
                    endpoint="/api/v1/shopeemart/orders/poll",
                    request_payload={"shop_id": str(s_id), "hours_back": hours_back},
                )

        return {
            "shops_polled": target_shops,
            "total_checked": total_checked,
            "newly_created": newly_created,
            "status_synced": status_synced,
            "errors": errors,
            "has_errors": len(errors) > 0,
        }

    # ==========================================================================
    # Helper: Record Operational Errors into Live System Status
    # ==========================================================================

    async def _record_operational_error(
        self,
        db: AsyncSession,
        error_code: str,
        message: str,
        severity: ErrorSeverity,
        endpoint: str,
        request_payload: Optional[Dict[str, Any]] = None,
    ):
        """Record operational error in an isolated session so caller sessions are never rolled back."""
        try:
            if isinstance(db, AsyncSession):
                from app.core.database import AsyncSessionLocal
                async with AsyncSessionLocal() as err_session:
                    await error_service.log_error(
                        db=err_session,
                        error_code=error_code,
                        message=message,
                        severity=severity,
                        module="SHOPEEMART",
                        stack_trace=traceback.format_exc(),
                        endpoint=endpoint,
                        http_method="POST",
                        request_payload=request_payload,
                    )
                    await err_session.commit()
                    return
            await error_service.log_error(
                db=db,
                error_code=error_code,
                message=message,
                severity=severity,
                module="SHOPEEMART",
                stack_trace=traceback.format_exc(),
                endpoint=endpoint,
                http_method="POST",
                request_payload=request_payload,
            )
        except Exception as log_ex:
            logger.error(f"Failed to record operational error for ShopeeMart: {log_ex}")
