from datetime import datetime, timedelta, timezone
import logging
import secrets
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestError, ForbiddenError
from app.models.haravan_customer import DEFAULT_QUICK_ORDER_ALLOWED_ROLES
from app.models.haravan_order import HaravanOrder
from app.models.inventory import StoreInventory
from app.models.product import Product
from app.models.store import Store
from app.models.user import User, UserRole
from app.modules.haravan.customer_service import (
    HaravanCustomerService,
    haravan_customer_service,
    normalize_vn_phone,
)
from app.schemas.quick_order import QuickOrderCreateRequest
from app.services.haravan_order_service import HaravanOrderService, haravan_order_service

logger = logging.getLogger("naman_portal.quick_order")

VN_TZ = timezone(timedelta(hours=7))
ALL_CONFIGURABLE_ROLES = [
    UserRole.SUPER_ADMIN.value,
    UserRole.CS.value,
    UserRole.STORE_MANAGER.value,
    UserRole.STAFF.value,
    UserRole.HQ_AUDITOR.value,
    UserRole.READ_ONLY.value,
]
PAYMENT_METHOD_META = {
    "COD": ("Thanh toán khi nhận hàng (COD)", "pending"),
    "BANK_TRANSFER": ("Chuyển khoản ngân hàng", "pending"),
    "PAID": ("Đã thanh toán trước", "paid"),
}
SOURCE_LABEL_MAP = {
    "zalo": "Zalo OA",
    "phone": "Hotline / Điện thoại",
    "fb": "Facebook",
    "web": "Website Nam An",
    "staff": "Nhân viên tạo (Tại quầy)",
}


class QuickOrderService:
    """
    Creates Haravan-style quick orders strictly INSIDE UMP PostgreSQL (`haravan_orders`)
    with `id='ump-...'` and `order_number='#NA-UMP-YYMMDD-XXXX'`.
    NEVER sends customer phone numbers or orders out to Haravan API (privacy-first anti-leak design).
    """

    def __init__(self, customer_service: Optional[HaravanCustomerService] = None):
        self.customer_service = customer_service or haravan_customer_service

    async def get_allowed_roles(self, db: AsyncSession) -> List[str]:
        setting = await self.customer_service.get_or_create_settings(db)
        raw_roles = setting.quick_order_allowed_roles
        if not isinstance(raw_roles, list):
            raw_roles = list(DEFAULT_QUICK_ORDER_ALLOWED_ROLES)
        cleaned = [r for r in raw_roles if r in ALL_CONFIGURABLE_ROLES]
        if UserRole.SUPER_ADMIN.value not in cleaned:
            cleaned.insert(0, UserRole.SUPER_ADMIN.value)
        return cleaned

    async def update_allowed_roles(
        self,
        db: AsyncSession,
        allowed_roles: List[str],
        *,
        updated_by: str,
    ) -> List[str]:
        normalized: List[str] = []
        for r in allowed_roles:
            val = str(r or "").strip().upper()
            if val in ALL_CONFIGURABLE_ROLES and val not in normalized:
                normalized.append(val)
        if UserRole.SUPER_ADMIN.value not in normalized:
            normalized.insert(0, UserRole.SUPER_ADMIN.value)

        setting = await self.customer_service.get_or_create_settings(db)
        setting.quick_order_allowed_roles = normalized
        setting.updated_by = updated_by
        await db.commit()
        await db.refresh(setting)
        return list(setting.quick_order_allowed_roles or normalized)

    async def get_user_quick_order_permission(self, db: AsyncSession, current_user: User) -> Dict[str, Any]:
        allowed_roles = await self.get_allowed_roles(db)
        role_val = (
            current_user.role.value
            if hasattr(current_user.role, "value")
            else str(current_user.role or "")
        ).upper()
        can_create = bool(current_user.is_superuser or role_val == UserRole.SUPER_ADMIN.value or role_val in allowed_roles)

        has_global = haravan_order_service._has_global_access(current_user)
        user_store = haravan_order_service._get_user_store(current_user)
        locked_store_code = None if has_global else user_store

        return {
            "can_create": can_create,
            "role": role_val,
            "allowed_roles": allowed_roles,
            "all_roles": list(ALL_CONFIGURABLE_ROLES),
            "locked_store_code": locked_store_code,
            "stores": HaravanOrderService.ASSIGNMENT_STORES,
            "sources": SOURCE_LABEL_MAP,
        }

    async def require_quick_order_permission(self, db: AsyncSession, current_user: User) -> Dict[str, Any]:
        perm = await self.get_user_quick_order_permission(db, current_user)
        if not perm["can_create"]:
            raise ForbiddenError(
                f"Vai trò '{perm['role']}' chưa được cấp quyền sử dụng tính năng Tạo đơn nhanh. "
                "Vui lòng liên hệ SuperAdmin bật quyền tại mục Phân quyền."
            )
        return perm

    async def search_products_for_quick_order(
        self,
        db: AsyncSession,
        q: str,
        *,
        store_code: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Search active Poppies catalog products with real-time per-store Arito stock."""
        clean_q = str(q or "").strip()
        safe_limit = min(40, max(1, int(limit)))

        stmt = select(Product).where(Product.is_active.is_(True))
        if clean_q:
            kw = f"%{clean_q}%"
            stmt = stmt.where(
                or_(
                    Product.sku.ilike(kw),
                    Product.name.ilike(kw),
                    Product.barcode.ilike(kw),
                )
            )
        stmt = stmt.order_by(Product.name.asc()).limit(safe_limit)
        products = (await db.execute(stmt)).scalars().all()
        if not products:
            return []

        product_ids = [p.id for p in products]
        store_rows = (await db.execute(select(Store.id, Store.code))).all()
        store_code_by_id = {str(sid): str(code) for sid, code in store_rows}

        inv_rows = (
            await db.execute(
                select(StoreInventory).where(StoreInventory.product_id.in_(product_ids))
            )
        ).scalars().all()

        stock_map: Dict[str, Dict[str, float]] = {}
        for inv in inv_rows:
            pid = str(inv.product_id)
            scode = store_code_by_id.get(str(inv.store_id))
            if not scode:
                continue
            stock_map.setdefault(pid, {})[scode] = round(float(inv.available_stock or 0.0), 3)

        norm_store = str(store_code or "").strip() or None
        results: List[Dict[str, Any]] = []
        for p in products:
            by_store = stock_map.get(str(p.id), {})
            total_avail = round(sum(by_store.values()), 3)
            selected_avail = by_store.get(norm_store, 0.0) if norm_store else total_avail
            results.append(
                {
                    "product_id": str(p.id),
                    "sku": p.sku,
                    "barcode": p.barcode,
                    "name": p.name,
                    "unit": p.unit or "Cái",
                    "base_price": float(p.base_price or 0.0),
                    "image_url": p.image_url,
                    "conversion_rate": float(p.conversion_rate or 1.0),
                    "stock_by_store": by_store,
                    "selected_store_stock": selected_avail,
                    "total_stock": total_avail,
                    "is_out_of_stock": selected_avail <= 0.0,
                }
            )
        return results

    @staticmethod
    def _generate_ump_order_identifiers(now_utc: datetime) -> Tuple[str, str]:
        now_vn = now_utc.astimezone(VN_TZ)
        suffix = secrets.token_hex(2).upper()
        order_id = f"ump-{now_vn.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        order_number = f"#NA-UMP-{now_vn.strftime('%y%m%d')}-{suffix}"
        return order_id, order_number

    async def create_quick_order(
        self,
        db: AsyncSession,
        payload: QuickOrderCreateRequest,
        current_user: User,
    ) -> Dict[str, Any]:
        """
        Validate permissions & totals server-side, persist an UMP-local Haravan-format order
        inside `haravan_orders`, upsert the customer locally, and NEVER call Haravan API.
        """
        perm = await self.require_quick_order_permission(db, current_user)

        # Enforce branch isolation for branch-bound users
        effective_store = (str(payload.assigned_store or "").strip() or None)
        if perm["locked_store_code"]:
            if effective_store and effective_store != perm["locked_store_code"]:
                raise ForbiddenError(
                    f"Tài khoản thuộc chi nhánh {perm['locked_store_code']} chỉ được tạo đơn cho đúng chi nhánh này."
                )
            effective_store = perm["locked_store_code"]
        elif effective_store and effective_store not in HaravanOrderService.ASSIGNMENT_STORES:
            raise BadRequestError(
                f"Chi nhánh phân tuyến '{effective_store}' không hợp lệ "
                f"(hợp lệ: {', '.join(HaravanOrderService.ASSIGNMENT_STORES.keys())})."
            )

        norm_phone = normalize_vn_phone(payload.customer.phone)
        if not norm_phone:
            raise BadRequestError("Số điện thoại khách hàng không hợp lệ (cần 8–12 chữ số).")

        # Server-side price & discount calculation
        subtotal = 0.0
        total_line_discounts = 0.0
        haravan_line_items: List[Dict[str, Any]] = []
        for idx, item in enumerate(payload.line_items, start=1):
            qty = float(item.quantity)
            unit_price = float(item.unit_price)
            gross = round(qty * unit_price, 2)
            line_disc = min(gross, max(0.0, float(item.discount_amount or 0.0)))
            subtotal += gross
            total_line_discounts += line_disc
            haravan_line_items.append(
                {
                    "id": idx,
                    "product_id": item.product_id,
                    "sku": item.sku.strip(),
                    "title": item.title.strip(),
                    "name": item.title.strip(),
                    "variant_title": item.unit or "",
                    "quantity": qty,
                    "price": round(unit_price, 2),
                    "total_discount": round(line_disc, 2),
                    "properties": (
                        [{"name": "Ghi chú", "value": item.note.strip()}]
                        if item.note and item.note.strip()
                        else []
                    ),
                }
            )

        after_line_disc = max(0.0, subtotal - total_line_discounts)
        if payload.order_discount_type == "percent":
            pct = min(100.0, max(0.0, float(payload.order_discount_value or 0.0)))
            order_discount = round(after_line_disc * (pct / 100.0), 0)
            discount_label = f"GIAM_{int(pct)}PCT"
        else:
            order_discount = min(after_line_disc, max(0.0, float(payload.order_discount_value or 0.0)))
            discount_label = "GIAM_GIA_TRUC_TIEP"

        total_discounts = round(total_line_discounts + order_discount, 2)
        shipping_fee = round(max(0.0, float(payload.shipping_fee or 0.0)), 2)
        total_price = round(max(0.0, subtotal - total_discounts + shipping_fee), 2)

        gateway_label, financial_status = PAYMENT_METHOD_META.get(
            payload.payment_method, PAYMENT_METHOD_META["COD"]
        )

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        order_id, order_number = self._generate_ump_order_identifiers(now_utc)

        # Build customer & shipping address structures matching HaravanOrder.extract_mirror_fields
        clean_name = payload.customer.full_name.strip()
        name_parts = clean_name.split(" ", 1)
        last_name = name_parts[0] if len(name_parts) > 1 else ""
        first_name = name_parts[1] if len(name_parts) > 1 else clean_name
        recipient_name = (payload.shipping_address.recipient_name or "").strip() or clean_name
        recipient_phone = normalize_vn_phone(payload.shipping_address.phone) or norm_phone

        shipping_addr_dict = {
            "name": recipient_name,
            "first_name": first_name,
            "last_name": last_name,
            "phone": recipient_phone,
            "address1": payload.shipping_address.address1.strip(),
            "ward": (payload.shipping_address.ward or "").strip(),
            "ward_code": (payload.shipping_address.ward_code or "").strip() or None,
            "district": (payload.shipping_address.district or "").strip(),
            "district_code": (payload.shipping_address.district_code or "").strip() or None,
            "province": (payload.shipping_address.province or "").strip(),
            "province_code": (payload.shipping_address.province_code or "").strip() or None,
            "city": (payload.shipping_address.province or "").strip(),
            "country": "Vietnam",
            "country_code": "VN",
        }

        customer_dict = {
            "id": payload.customer.customer_id or None,
            "first_name": first_name,
            "last_name": last_name,
            "phone": norm_phone,
            "email": (payload.customer.email or "").strip().lower() or None,
        }

        combined_tags = ", ".join(
            t for t in ("UMP_QUICK_ORDER", (payload.tags or "").strip()) if t
        )

        order_payload_doc: Dict[str, Any] = {
            "id": order_id,
            "order_number": order_number,
            "name": order_number,
            "source_name": payload.source,
            "source": payload.source,
            "financial_status": financial_status,
            "fulfillment_status": "notfulfilled",
            "cancelled_status": "uncancelled",
            "gateway": gateway_label,
            "payment_method": payload.payment_method,
            "currency": "VND",
            "subtotal_price": round(subtotal, 2),
            "total_discounts": total_discounts,
            "total_line_items_price": round(subtotal, 2),
            "total_price": total_price,
            "shipping_lines": (
                [{"title": "Phí giao hàng", "price": shipping_fee}]
                if shipping_fee > 0
                else []
            ),
            "discount_codes": (
                [
                    {
                        "code": discount_label,
                        "amount": round(order_discount, 2),
                        "type": payload.order_discount_type,
                    }
                ]
                if order_discount > 0
                else []
            ),
            "note": (payload.delivery_note or "").strip() or None,
            "tags": combined_tags,
            "customer": customer_dict,
            "billing_address": dict(shipping_addr_dict),
            "shipping_address": shipping_addr_dict,
            "line_items": haravan_line_items,
            "created_at": now_iso,
            "updated_at": now_iso,
        }

        # Build internal workflow document
        actor_label = current_user.full_name or current_user.username
        processing_status = "Đã phân tuyến" if effective_store else "Đơn hàng mới"
        history_entries = [
            {
                "timestamp": now_iso,
                "action": "Tạo đơn nhanh nội bộ UMP",
                "user": current_user.username,
                "user_name": actor_label,
                "details": (
                    f"Nguồn: {SOURCE_LABEL_MAP.get(payload.source, payload.source)} · "
                    f"{len(haravan_line_items)} món · Tổng {int(round(total_price)):,}đ"
                    + (f" · Phân tuyến ngay về CN {effective_store}" if effective_store else "")
                ),
            }
        ]
        internal_doc: Dict[str, Any] = {
            "is_ump_quick_order": True,
            "order_processing_status": processing_status,
            "assigned_store": effective_store,
            "assignment_reason": "Phân tuyến khi tạo đơn nhanh" if effective_store else None,
            "assignment_note": (payload.internal_note or "").strip() or None,
            "assigned_at": now_iso if effective_store else None,
            "assigned_by": current_user.username if effective_store else None,
            "created_by_user_id": current_user.id,
            "created_by_username": current_user.username,
            "created_by_name": actor_label,
            "internal_note": (payload.internal_note or "").strip() or None,
            "history": history_entries,
            "sync_info": {
                "sync_time": now_iso,
                "sync_source": "UMP_QUICK_ORDER",
                "sync_method": "QUICK_ORDER_UI",
                "pushed_to_haravan": False,
            },
        }

        mirrors = HaravanOrder.extract_mirror_fields(order_payload_doc, internal_doc)
        order_row = HaravanOrder(
            id=order_id,
            **mirrors,
            payload=order_payload_doc,
            internal=internal_doc,
            synced_at=now_utc,
            is_decoy=False,
        )
        db.add(order_row)

        # Upsert customer locally (never calls Haravan API)
        cust_row = await self.customer_service.upsert_local_customer_from_quick_order(
            db=db,
            customer_id=payload.customer.customer_id,
            full_name=clean_name,
            phone=norm_phone,
            email=payload.customer.email,
            shipping_address=shipping_addr_dict,
            order_id=order_id,
            order_number=order_number,
            total_price=total_price,
        )

        await db.commit()
        logger.info(
            "Đã tạo đơn nhanh nội bộ UMP %s (id=%s, source=%s, store=%s, total=%s) bởi %s",
            order_number,
            order_id,
            payload.source,
            effective_store,
            total_price,
            current_user.username,
        )
        return {
            "id": order_id,
            "order_number": order_number,
            "source": payload.source,
            "assigned_store": effective_store,
            "order_processing_status": processing_status,
            "subtotal": round(subtotal, 2),
            "total_discounts": total_discounts,
            "shipping_fee": shipping_fee,
            "total_price": total_price,
            "financial_status": financial_status,
            "customer_id": cust_row.id,
            "customer_name": cust_row.full_name,
            "customer_phone": cust_row.phone,
            "pushed_to_haravan": False,
            "order": order_row.to_dict(),
        }


quick_order_service = QuickOrderService()
