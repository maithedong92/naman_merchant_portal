import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import logging
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.exceptions import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from app.models.haravan_customer import DEFAULT_QUICK_ORDER_ALLOWED_ROLES
from app.models.haravan_order import HaravanOrder
from app.models.inventory import StoreInventory
from app.models.product import Product
from app.models.store import Store
from app.models.user import User, UserRole
from app.modules.haravan.customer_service import (
    HaravanCustomerService,
    _escape_like,
    haravan_customer_service,
    normalize_vn_phone,
)
from app.schemas.quick_order import (
    CONFIGURABLE_QUICK_ORDER_ROLES,
    QuickOrderCreateRequest,
    QuickOrderUpdateRequest,
)
from app.services.auth_service import auth_service
from app.services.authz_service import authz_service
from app.services.haravan_order_service import HaravanOrderService, haravan_order_service

logger = logging.getLogger("naman_portal.quick_order")

VN_TZ = timezone(timedelta(hours=7))
ALL_CONFIGURABLE_ROLES = list(CONFIGURABLE_QUICK_ORDER_ROLES)
PRICE_OVERRIDE_PRIVILEGED_ROLES = {
    UserRole.SUPER_ADMIN.value,
    UserRole.CS.value,
    UserRole.STORE_MANAGER.value,
}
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


def _d(val: Any) -> Decimal:
    return Decimal(str(val if val is not None else 0))


def _round_vnd(val: Decimal) -> Decimal:
    return val.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def _round_2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class QuickOrderService:
    """
    Creates Haravan-style quick orders strictly INSIDE UMP PostgreSQL (`haravan_orders`)
    with `id='ump-...'` and `order_number='#NA-UMP-YYMMDD-XXXXXX'`.
    NEVER sends customer phone numbers or orders out to Haravan API (privacy-first anti-leak design).
    """

    def __init__(self, customer_service: Optional[HaravanCustomerService] = None):
        self.customer_service = customer_service or haravan_customer_service

    async def get_allowed_roles(self, db: AsyncSession) -> List[str]:
        setting = await self.customer_service.get_or_create_settings(db)
        raw_roles = setting.quick_order_allowed_roles
        # Fail closed to SUPER_ADMIN only if stored JSON is corrupted/non-list
        if not isinstance(raw_roles, list):
            return [UserRole.SUPER_ADMIN.value]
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
        actor_user_id: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> List[str]:
        normalized: List[str] = []
        invalid: List[str] = []
        for r in allowed_roles:
            val = str(r or "").strip().upper()
            if val not in ALL_CONFIGURABLE_ROLES:
                invalid.append(str(r))
                continue
            if val not in normalized:
                normalized.append(val)
        if invalid:
            raise BadRequestError(
                f"Vai trò không hợp lệ cho Tạo đơn nhanh: {', '.join(invalid)}."
            )
        if UserRole.SUPER_ADMIN.value not in normalized:
            normalized.insert(0, UserRole.SUPER_ADMIN.value)

        setting = await self.customer_service.get_or_create_settings(db)
        old_roles = list(setting.quick_order_allowed_roles) if isinstance(setting.quick_order_allowed_roles, list) else []
        setting.quick_order_allowed_roles = normalized
        setting.updated_by = updated_by

        await auth_service.log_security_event(
            db=db,
            event_type="QUICK_ORDER_RBAC_UPDATED",
            user_id=actor_user_id,
            username=updated_by,
            ip_address=ip_address,
            user_agent=user_agent,
            details={"old_roles": old_roles, "new_roles": normalized},
        )
        await db.commit()
        await db.refresh(setting)
        return list(setting.quick_order_allowed_roles or normalized)

    async def get_user_quick_order_permission(self, db: AsyncSession, current_user: User) -> Dict[str, Any]:
        allowed_roles = await self.get_allowed_roles(db)
        ctx = await authz_service.resolve_context(current_user, db)
        role_val = (
            current_user.role.value
            if hasattr(current_user.role, "value")
            else str(current_user.role or "")
        ).upper()

        has_global = ctx.store_scope == "ALL_STORES"
        allowed_codes = sorted(ctx.allowed_store_codes)
        primary_code = ctx.primary_store_code or (allowed_codes[0] if allowed_codes else None)
        locked_store_code = None if has_global else primary_code
        missing_store_assignment = (ctx.store_scope == "UNASSIGNED") or (
            ctx.store_scope == "SELECTED_STORES" and len(allowed_codes) == 0
        )

        # Map v2 role_code to legacy configurable quick_order_allowed_roles key (Phase 1-3A compatibility)
        config_role_key = {
            "SUPER_ADMIN": "SUPER_ADMIN",
            "HEAD_OFFICE_MANAGER": "STORE_MANAGER",
            "CLUSTER_MANAGER": "STORE_MANAGER",
            "STORE_MANAGER": "STORE_MANAGER",
            "CS_DISPATCHER": "CS",
            "STORE_STAFF": "STAFF",
        }.get(ctx.role_code, role_val)

        cap_allowed = ctx.can("orders.quick_create")
        role_config_allowed = (
            ctx.role_code == "SUPER_ADMIN"
            or config_role_key not in ALL_CONFIGURABLE_ROLES
            or config_role_key in allowed_roles
        )
        can_create = bool(cap_allowed and role_config_allowed and not missing_store_assignment)
        can_override_price = bool(ctx.can("orders.price_override"))

        if has_global:
            store_selector_mode = "ALL_STORES"
            selector_stores = [
                {"code": c, "name": label, "is_primary": False}
                for c, label in HaravanOrderService.ASSIGNMENT_STORES.items()
            ]
        elif len(allowed_codes) > 1:
            store_selector_mode = "MULTI_BOUNDED"
            selector_stores = [dict(s) for s in ctx.allowed_stores]
        else:
            store_selector_mode = "SINGLE_LOCKED"
            selector_stores = [dict(s) for s in ctx.allowed_stores]

        return {
            "can_create": can_create,
            "can_override_price": can_override_price,
            "role": ctx.role_code,
            "legacy_role": role_val,
            "allowed_roles": allowed_roles,
            "all_roles": list(ALL_CONFIGURABLE_ROLES),
            "has_global_access": has_global,
            "store_selector_mode": store_selector_mode,
            "allowed_stores": selector_stores,
            "allowed_store_codes": allowed_codes,
            "primary_store_code": primary_code,
            "locked_store_code": locked_store_code,
            "missing_store_assignment": missing_store_assignment,
            "stores": HaravanOrderService.ASSIGNMENT_STORES,
            "sources": SOURCE_LABEL_MAP,
        }

    async def require_quick_order_permission(self, db: AsyncSession, current_user: User) -> Dict[str, Any]:
        perm = await self.get_user_quick_order_permission(db, current_user)
        if not perm["can_create"]:
            if perm.get("missing_store_assignment"):
                raise ForbiddenError(
                    "Tài khoản chưa được gán chi nhánh phụ trách nên không thể sử dụng tính năng Tạo đơn nhanh."
                )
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
        restrict_to_store: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Search active Poppies catalog products with real-time per-store Arito stock."""
        clean_q = str(q or "").strip()
        safe_limit = min(40, max(1, int(limit)))

        stmt = select(Product).where(Product.is_active.is_(True))
        if clean_q:
            kw = f"%{_escape_like(clean_q)}%"
            stmt = stmt.where(
                or_(
                    Product.sku.ilike(kw, escape="\\"),
                    Product.name.ilike(kw, escape="\\"),
                    Product.barcode.ilike(kw, escape="\\"),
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

        locked_store = str(restrict_to_store or "").strip() or None
        norm_store = locked_store or (str(store_code or "").strip() or None)
        results: List[Dict[str, Any]] = []
        for p in products:
            by_store = stock_map.get(str(p.id), {})
            if locked_store:
                selected_avail = by_store.get(locked_store, 0.0)
                exposed_by_store = {locked_store: selected_avail}
                total_avail = selected_avail
            else:
                exposed_by_store = by_store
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
                    "stock_by_store": exposed_by_store,
                    "selected_store_stock": selected_avail,
                    "total_stock": total_avail,
                    "is_out_of_stock": selected_avail <= 0.0,
                }
            )
        return results

    DRAFT_STATUS = "Đơn nháp"

    @staticmethod
    def _generate_ump_order_identifiers(
        now_utc: datetime,
        *,
        idempotency_order_id: Optional[str] = None,
        sequence_number: Optional[int] = None,
        is_draft: bool = False,
    ) -> Tuple[str, str]:
        now_vn = now_utc.astimezone(VN_TZ)
        prefix = "ump-draft" if is_draft else "ump"
        order_id = idempotency_order_id or f"{prefix}-{now_vn.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        seq = int(sequence_number) if sequence_number is not None and int(sequence_number) > 0 else 1
        order_number = f"#NHAP{seq:06d}" if is_draft else f"#UMP{seq:06d}"
        return order_id, order_number

    @staticmethod
    async def _next_ump_order_sequence(db: AsyncSession, *, is_draft: bool = False) -> int:
        """
        Allocate next sequential integer for `#UMP000001` (or `#NHAP000001` for drafts).
        Acquires a PostgreSQL transaction-scoped advisory lock when running on Postgres to prevent races.
        """
        lock_key = 78678602 if is_draft else 78678601
        num_prefix = "#NHAP" if is_draft else "#UMP"
        try:
            bind = db.get_bind()
            dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
            if dialect_name == "postgresql":
                await db.execute(text(f"SELECT pg_advisory_xact_lock({lock_key})"))
        except Exception:
            pass

        existing_nums = (
            await db.execute(
                select(HaravanOrder.order_number).where(
                    HaravanOrder.order_number.like(f"{num_prefix}%")
                )
            )
        ).scalars().all()
        max_seq = 0
        pattern = re.compile(rf"^{re.escape(num_prefix)}(\d+)$")
        for raw_num in existing_nums:
            m = pattern.match(str(raw_num or "").strip())
            if m:
                val = int(m.group(1))
                if val > max_seq:
                    max_seq = val
        return max_seq + 1

    async def _validate_and_compute_order_fields(
        self,
        db: AsyncSession,
        payload: QuickOrderCreateRequest,
        perm: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Validate branch scope, phone, catalog SKUs, price overrides, discounts & totals server-side."""
        effective_store = str(payload.assigned_store or "").strip() or None
        if not perm["has_global_access"]:
            allowed_codes = list(perm.get("allowed_store_codes") or [])
            locked_store = perm["locked_store_code"]
            if not allowed_codes and not locked_store:
                raise ForbiddenError(
                    "Tài khoản chưa được gán chi nhánh phụ trách nên không thể tạo/sửa đơn nhanh."
                )
            if effective_store:
                if effective_store not in allowed_codes and effective_store != locked_store:
                    raise ForbiddenError(
                        f"Tài khoản thuộc chi nhánh {locked_store or ', '.join(allowed_codes)} chỉ được thao tác đơn cho chi nhánh được phân công."
                    )
            else:
                effective_store = locked_store or (allowed_codes[0] if len(allowed_codes) == 1 else None)
                if not effective_store:
                    raise BadRequestError("Vui lòng chọn chi nhánh tạo/xử lý đơn.")
        elif effective_store and effective_store not in HaravanOrderService.ASSIGNMENT_STORES:
            raise BadRequestError(
                f"Chi nhánh phân tuyến '{effective_store}' không hợp lệ "
                f"(hợp lệ: {', '.join(HaravanOrderService.ASSIGNMENT_STORES.keys())})."
            )

        is_draft = bool(getattr(payload, "is_draft", False))
        raw_phone = str(payload.customer.phone or "").strip()
        norm_phone = normalize_vn_phone(raw_phone) if raw_phone else None
        if not is_draft and not norm_phone:
            raise BadRequestError("Số điện thoại khách hàng không hợp lệ (cần 8–12 chữ số).")
        effective_phone = norm_phone or raw_phone

        submitted_pids = {str(it.product_id).strip() for it in payload.line_items if it.product_id}
        submitted_skus = {str(it.sku).strip() for it in payload.line_items if it.sku}
        prod_clauses = []
        if submitted_pids:
            prod_clauses.append(Product.id.in_(list(submitted_pids)))
        if submitted_skus:
            prod_clauses.append(Product.sku.in_(list(submitted_skus)))

        catalog_by_id: Dict[str, Product] = {}
        catalog_by_sku: Dict[str, Product] = {}
        if prod_clauses:
            prod_rows = (
                await db.execute(
                    select(Product).where(Product.is_active.is_(True), or_(*prod_clauses))
                )
            ).scalars().all()
            for p in prod_rows:
                catalog_by_id[str(p.id)] = p
                if p.sku:
                    catalog_by_sku[str(p.sku).strip()] = p

        can_override_price = bool(perm["can_override_price"])
        if payload.payment_method == "PAID" and not can_override_price:
            raise ForbiddenError(
                f"Vai trò '{perm['role']}' không có quyền tự đánh dấu 'Đã thanh toán trước' (PAID). "
                "Vui lòng chọn COD hoặc Chuyển khoản chờ xác nhận."
            )

        subtotal_dec = Decimal("0")
        total_line_discounts_dec = Decimal("0")
        haravan_line_items: List[Dict[str, Any]] = []
        price_override_notes: List[str] = []
        discount_override_notes: List[str] = []

        for idx, item in enumerate(payload.line_items, start=1):
            sku_clean = item.sku.strip()
            pid_clean = str(item.product_id).strip() if item.product_id else None
            by_id_prod = catalog_by_id.get(pid_clean) if pid_clean else None
            by_sku_prod = catalog_by_sku.get(sku_clean)
            if pid_clean:
                if by_id_prod is None:
                    raise BadRequestError(
                        f"Sản phẩm product_id '{pid_clean}' (SKU '{sku_clean}') không tồn tại hoặc đã ngừng kinh doanh."
                    )
                if (by_id_prod.sku or "").strip() != sku_clean:
                    raise BadRequestError(
                        f"Thông tin sản phẩm không khớp: product_id '{pid_clean}' thuộc SKU '{by_id_prod.sku}', không phải '{sku_clean}'."
                    )
                catalog_prod = by_id_prod
            else:
                catalog_prod = by_sku_prod
            if catalog_prod is None:
                raise BadRequestError(
                    f"Sản phẩm SKU '{sku_clean}' không tồn tại hoặc đã ngừng kinh doanh trong danh mục."
                )

            base_price_dec = _round_vnd(_d(catalog_prod.base_price or 0))
            submitted_price_dec = _round_vnd(_d(item.unit_price))
            if submitted_price_dec != base_price_dec:
                if not can_override_price:
                    raise ForbiddenError(
                        f"Vai trò '{perm['role']}' không có quyền tự chỉnh đơn giá cho sản phẩm '{catalog_prod.sku}' "
                        f"(giá niêm yết {int(base_price_dec):,}đ)."
                    )
                price_override_notes.append(
                    f"{catalog_prod.sku}: {int(base_price_dec):,}đ -> {int(submitted_price_dec):,}đ"
                )
                unit_price_dec = submitted_price_dec
            else:
                unit_price_dec = base_price_dec

            qty_dec = _d(item.quantity)
            gross_dec = _round_vnd(qty_dec * unit_price_dec)
            raw_line_disc_dec = _round_vnd(max(Decimal("0"), _d(item.discount_amount or 0)))
            if raw_line_disc_dec > Decimal("0"):
                if not can_override_price:
                    raise ForbiddenError(
                        f"Vai trò '{perm['role']}' không có quyền tự áp dụng giảm giá trên dòng sản phẩm '{catalog_prod.sku}'."
                    )
                if raw_line_disc_dec > gross_dec:
                    raise BadRequestError(
                        f"Giảm giá dòng sản phẩm '{catalog_prod.sku}' ({int(raw_line_disc_dec):,}đ) "
                        f"không được vượt quá thành tiền dòng ({int(gross_dec):,}đ)."
                    )
                discount_override_notes.append(
                    f"Giảm dòng {catalog_prod.sku}: -{int(raw_line_disc_dec):,}đ"
                )
            line_disc_dec = raw_line_disc_dec
            subtotal_dec += gross_dec
            total_line_discounts_dec += line_disc_dec

            resolved_title = (catalog_prod.name or item.title).strip()
            resolved_unit = (catalog_prod.unit or item.unit or "").strip()
            haravan_line_items.append(
                {
                    "id": idx,
                    "product_id": str(catalog_prod.id),
                    "sku": catalog_prod.sku,
                    "title": resolved_title,
                    "name": resolved_title,
                    "variant_title": resolved_unit,
                    "quantity": float(qty_dec),
                    "price": float(unit_price_dec),
                    "total_discount": float(line_disc_dec),
                    "properties": (
                        [{"name": "Ghi chú", "value": item.note.strip()}]
                        if item.note and item.note.strip()
                        else []
                    ),
                }
            )

        after_line_disc_dec = max(Decimal("0"), subtotal_dec - total_line_discounts_dec)
        raw_order_disc_val = max(Decimal("0"), _d(payload.order_discount_value or 0))
        if raw_order_disc_val > Decimal("0") and not can_override_price:
            raise ForbiddenError(
                f"Vai trò '{perm['role']}' không có quyền tự áp dụng giảm giá toàn đơn."
            )
        if payload.order_discount_type == "percent":
            pct_dec = min(Decimal("100"), raw_order_disc_val)
            order_discount_dec = min(
                after_line_disc_dec,
                _round_vnd(after_line_disc_dec * (pct_dec / Decimal("100"))),
            )
            discount_label = f"GIAM_{float(pct_dec):g}PCT"
            if order_discount_dec > Decimal("0"):
                discount_override_notes.append(
                    f"Giảm toàn đơn {float(pct_dec):g}% (-{int(order_discount_dec):,}đ)"
                )
        else:
            raw_order_amount_dec = _round_vnd(raw_order_disc_val)
            if raw_order_amount_dec > after_line_disc_dec:
                raise BadRequestError(
                    f"Giảm giá toàn đơn ({int(raw_order_amount_dec):,}đ) "
                    f"không được vượt quá tạm tính sau giảm dòng ({int(after_line_disc_dec):,}đ)."
                )
            order_discount_dec = raw_order_amount_dec
            discount_label = "GIAM_GIA_TRUC_TIEP"
            if order_discount_dec > Decimal("0"):
                discount_override_notes.append(
                    f"Giảm toàn đơn trực tiếp -{int(order_discount_dec):,}đ"
                )

        total_discounts_dec = _round_vnd(total_line_discounts_dec + order_discount_dec)
        shipping_fee_dec = _round_vnd(max(Decimal("0"), _d(payload.shipping_fee or 0)))
        subtotal_after_disc_dec = _round_vnd(max(Decimal("0"), subtotal_dec - total_discounts_dec))
        total_price_dec = _round_vnd(max(Decimal("0"), subtotal_after_disc_dec + shipping_fee_dec))

        gateway_label, financial_status = PAYMENT_METHOD_META.get(
            payload.payment_method, PAYMENT_METHOD_META["COD"]
        )
        clean_name = (payload.customer.full_name or "").strip()
        recipient_name = (payload.shipping_address.recipient_name or "").strip() or clean_name
        recipient_phone = normalize_vn_phone(payload.shipping_address.phone) or effective_phone

        shipping_addr_dict = {
            "name": recipient_name,
            "first_name": recipient_name,
            "last_name": "",
            "phone": recipient_phone,
            "address1": (payload.shipping_address.address1 or "").strip(),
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
        clean_delivery_time = (getattr(payload, "delivery_time", None) or "").strip() or None

        return {
            "is_draft": is_draft,
            "effective_store": effective_store,
            "norm_phone": effective_phone,
            "clean_name": clean_name,
            "shipping_addr_dict": shipping_addr_dict,
            "haravan_line_items": haravan_line_items,
            "price_override_notes": price_override_notes,
            "discount_override_notes": discount_override_notes,
            "subtotal": float(_round_vnd(subtotal_dec)),
            "subtotal_after_disc": float(subtotal_after_disc_dec),
            "total_discounts": float(total_discounts_dec),
            "order_discount": float(_round_vnd(order_discount_dec)),
            "discount_label": discount_label,
            "shipping_fee": float(shipping_fee_dec),
            "total_price": float(total_price_dec),
            "total_price_dec": total_price_dec,
            "gateway_label": gateway_label,
            "financial_status": financial_status,
            "delivery_time": clean_delivery_time,
        }

    @staticmethod
    def _build_idempotency_order_id(user_id: str, idempotency_key: str) -> str:
        digest = hashlib.sha256(f"{user_id}:{idempotency_key}".encode("utf-8")).hexdigest()[:24]
        return f"ump-idem-{digest}"

    @staticmethod
    def _build_request_fingerprint(payload: QuickOrderCreateRequest, effective_store: Optional[str]) -> str:
        canonical = {
            "effective_store": effective_store,
            "payload": payload.model_dump(mode="json", exclude={"client_request_id"}),
        }
        raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _validate_and_serialize_idempotent_replay(
        self,
        existing_order: HaravanOrder,
        perm: Dict[str, Any],
        request_hash: str,
    ) -> Dict[str, Any]:
        allowed_codes = set(perm.get("allowed_store_codes") or [])
        if perm.get("locked_store_code"):
            allowed_codes.add(str(perm["locked_store_code"]))
        if not perm["has_global_access"] and existing_order.assigned_store not in allowed_codes:
            raise ForbiddenError(
                "Khóa Idempotency-Key thuộc đơn hàng của chi nhánh khác, không thể truy cập."
            )
        internal_doc = existing_order.internal if isinstance(existing_order.internal, dict) else {}
        stored_hash = internal_doc.get("idempotency_payload_hash")
        if stored_hash and stored_hash != request_hash:
            raise ConflictError(
                "Khóa Idempotency-Key đã được dùng cho một đơn hàng khác. Vui lòng tạo lại yêu cầu mới."
            )
        return self._serialize_existing_quick_order(existing_order)

    @staticmethod
    def _serialize_existing_quick_order(order_row: HaravanOrder) -> Dict[str, Any]:
        payload_doc = order_row.payload if isinstance(order_row.payload, dict) else {}
        shipping_lines = payload_doc.get("shipping_lines") or []
        ship_fee = float(shipping_lines[0].get("price", 0.0)) if shipping_lines and isinstance(shipping_lines[0], dict) else 0.0
        cust_doc = payload_doc.get("customer") if isinstance(payload_doc.get("customer"), dict) else {}
        return {
            "id": order_row.id,
            "order_number": order_row.order_number,
            "source": order_row.source,
            "assigned_store": order_row.assigned_store,
            "order_processing_status": order_row.order_processing_status,
            "subtotal": float(payload_doc.get("total_line_items_price") or 0.0),
            "total_discounts": float(payload_doc.get("total_discounts") or 0.0),
            "shipping_fee": ship_fee,
            "total_price": float(order_row.total_price or 0.0),
            "financial_status": order_row.financial_status,
            "customer_id": cust_doc.get("id"),
            "customer_name": order_row.customer_name,
            "customer_phone": order_row.customer_phone,
            "pushed_to_haravan": False,
            "idempotent_replay": True,
            "order": order_row.to_dict(),
        }

    async def create_quick_order(
        self,
        db: AsyncSession,
        payload: QuickOrderCreateRequest,
        current_user: User,
        *,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Validate permissions, catalog SKUs, price overrides & totals server-side,
        persist an UMP-local Haravan-format order inside `haravan_orders` with `#UMP000001` format,
        upsert the customer locally, and NEVER call Haravan API.
        """
        perm = await self.require_quick_order_permission(db, current_user)

        # Compute validated effective_store first for idempotency fingerprint check
        computed = await self._validate_and_compute_order_fields(db, payload, perm)
        effective_store = computed["effective_store"]

        # Idempotency deduplication (via Idempotency-Key header or payload.client_request_id)
        clean_idem_key = (
            str(idempotency_key or "").strip() or str(payload.client_request_id or "").strip()
        ) or None
        idem_order_id: Optional[str] = None
        request_hash = self._build_request_fingerprint(payload, effective_store)
        if clean_idem_key:
            idem_order_id = self._build_idempotency_order_id(str(current_user.id), clean_idem_key)
            existing_order = (
                await db.execute(select(HaravanOrder).where(HaravanOrder.id == idem_order_id))
            ).scalar_one_or_none()
            if existing_order is not None:
                return self._validate_and_serialize_idempotent_replay(existing_order, perm, request_hash)

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        is_draft = bool(computed["is_draft"])

        # Allocate sequential `#UMP000001` (official) or `#NHAP000001` (draft) order_number
        next_seq = await self._next_ump_order_sequence(db, is_draft=is_draft)
        order_id, order_number = self._generate_ump_order_identifiers(
            now_utc, idempotency_order_id=idem_order_id, sequence_number=next_seq, is_draft=is_draft
        )
        for _ in range(10):
            dup_num = (
                await db.execute(
                    select(HaravanOrder.id).where(HaravanOrder.order_number == order_number).limit(1)
                )
            ).scalar_one_or_none()
            if dup_num is None:
                break
            next_seq += 1
            _, order_number = self._generate_ump_order_identifiers(
                now_utc, idempotency_order_id=idem_order_id, sequence_number=next_seq, is_draft=is_draft
            )

        clean_name = computed["clean_name"]
        norm_phone = computed["norm_phone"]
        shipping_addr_dict = computed["shipping_addr_dict"]
        haravan_line_items = computed["haravan_line_items"]
        price_override_notes = computed["price_override_notes"]
        discount_override_notes = computed["discount_override_notes"]
        subtotal = computed["subtotal"]
        subtotal_after_disc = computed["subtotal_after_disc"]
        total_discounts = computed["total_discounts"]
        order_discount = computed["order_discount"]
        discount_label = computed["discount_label"]
        shipping_fee = computed["shipping_fee"]
        total_price = computed["total_price"]
        total_price_dec = computed["total_price_dec"]
        gateway_label = computed["gateway_label"]
        financial_status = computed["financial_status"]
        clean_delivery_time = computed["delivery_time"]

        # Only upsert customer stats (`orders_count`, `total_spent`) for OFFICIAL orders (never inflate for drafts)
        cust_id_out: Optional[str] = payload.customer.customer_id
        cust_name_out = clean_name
        cust_phone_out = norm_phone
        if not is_draft:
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
            cust_id_out = cust_row.id
            cust_name_out = cust_row.full_name
            cust_phone_out = cust_row.phone

        customer_dict = {
            "id": cust_id_out,
            "first_name": clean_name,
            "last_name": "",
            "phone": norm_phone or None,
            "email": (payload.customer.email or "").strip().lower() or None,
        }

        base_tags = ["UMP_QUICK_ORDER"]
        if is_draft:
            base_tags.append("UMP_DRAFT")
        extra_tags = [
            t.strip()
            for t in str(payload.tags or "").split(",")
            if t.strip() and t.strip() not in ("UMP_QUICK_ORDER", "UMP_DRAFT")
        ]
        combined_tags = ", ".join([*base_tags, *extra_tags])
        note_attributes = (
            [{"name": "Thời gian giao hàng", "value": clean_delivery_time}]
            if clean_delivery_time
            else []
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
            "subtotal_price": subtotal_after_disc,
            "total_discounts": total_discounts,
            "total_line_items_price": subtotal,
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
                        "amount": order_discount,
                        "type": payload.order_discount_type,
                        "value": float(payload.order_discount_value or 0.0),
                    }
                ]
                if order_discount > 0
                else []
            ),
            "note": (payload.delivery_note or "").strip() or None,
            "note_attributes": note_attributes,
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
        processing_status = (
            self.DRAFT_STATUS
            if is_draft
            else ("Đã phân tuyến" if effective_store else "Đơn hàng mới")
        )
        history_entries = [
            {
                "timestamp": now_iso,
                "action": "Lưu nháp đơn hàng nội bộ UMP" if is_draft else "Tạo đơn nhanh nội bộ UMP",
                "user": current_user.username,
                "user_name": actor_label,
                "details": (
                    f"Nguồn: {SOURCE_LABEL_MAP.get(payload.source, payload.source)} · "
                    f"{len(haravan_line_items)} món · Tổng {int(_round_vnd(total_price_dec)):,}đ"
                    + (f" · Chi nhánh dự kiến: CN {effective_store}" if (is_draft and effective_store) else "")
                    + (f" · Phân tuyến ngay về CN {effective_store}" if (not is_draft and effective_store) else "")
                    + (f" · Điều chỉnh giá: {'; '.join(price_override_notes)}" if price_override_notes else "")
                    + (f" · Giảm giá: {'; '.join(discount_override_notes)}" if discount_override_notes else "")
                ),
            }
        ]
        internal_doc: Dict[str, Any] = {
            "is_ump_quick_order": True,
            "is_draft": is_draft,
            "idempotency_key": clean_idem_key,
            "idempotency_payload_hash": request_hash if clean_idem_key else None,
            "order_processing_status": processing_status,
            "assigned_store": effective_store,
            "assignment_reason": (
                None if is_draft else ("Phân tuyến khi tạo đơn nhanh" if effective_store else None)
            ),
            "assignment_note": (payload.internal_note or "").strip() or None,
            "assigned_at": (None if is_draft else (now_iso if effective_store else None)),
            "assigned_by": (None if is_draft else (current_user.username if effective_store else None)),
            "created_by_user_id": current_user.id,
            "created_by_username": current_user.username,
            "created_by_name": actor_label,
            "internal_note": (payload.internal_note or "").strip() or None,
            "delivery_time": clean_delivery_time,
            "order_discount_type": payload.order_discount_type,
            "order_discount_value": float(payload.order_discount_value or 0.0),
            "price_overrides": price_override_notes,
            "discount_overrides": discount_override_notes,
            "history": history_entries,
            "sync_info": {
                "sync_time": now_iso,
                "sync_source": "UMP_QUICK_ORDER_DRAFT" if is_draft else "UMP_QUICK_ORDER",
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
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            if idem_order_id:
                existing_order = (
                    await db.execute(select(HaravanOrder).where(HaravanOrder.id == idem_order_id))
                ).scalar_one_or_none()
                if existing_order is not None:
                    return self._validate_and_serialize_idempotent_replay(
                        existing_order, perm, request_hash
                    )
            raise

        logger.info(
            "Đã %s nội bộ UMP %s (id=%s, source=%s, store=%s, total=%s) bởi %s",
            "lưu nháp đơn" if is_draft else "tạo đơn nhanh",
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
            "is_draft": is_draft,
            "source": payload.source,
            "assigned_store": effective_store,
            "order_processing_status": processing_status,
            "subtotal": subtotal,
            "total_discounts": total_discounts,
            "shipping_fee": shipping_fee,
            "total_price": total_price,
            "financial_status": financial_status,
            "customer_id": cust_id_out,
            "customer_name": cust_name_out,
            "customer_phone": cust_phone_out,
            "pushed_to_haravan": False,
            "idempotent_replay": False,
            "order": order_row.to_dict(),
        }

    async def update_quick_order(
        self,
        db: AsyncSession,
        order_id_or_number: str,
        payload: QuickOrderUpdateRequest,
        current_user: User,
    ) -> Dict[str, Any]:
        """
        Edit an existing UMP-local quick order (`#UMP...` / `id='ump-...'`) after creation.
        Preserves order_number, created_at, attachments, tracking, and full audit history.
        """
        perm = await self.require_quick_order_permission(db, current_user)
        key = str(order_id_or_number or "").strip()
        if not key:
            raise BadRequestError("Thiếu mã đơn hàng cần chỉnh sửa.")

        stmt = select(HaravanOrder).where(
            HaravanOrder.is_decoy.is_(False),
            or_(HaravanOrder.id == key, HaravanOrder.order_number == key),
        )
        try:
            bind = db.get_bind()
            if getattr(getattr(bind, "dialect", None), "name", "") == "postgresql":
                stmt = stmt.with_for_update()
        except Exception:
            pass

        order_row = (await db.execute(stmt)).scalar_one_or_none()
        if order_row is None:
            raise NotFoundError("HaravanOrder", key)

        existing_payload = copy.deepcopy(order_row.payload) if isinstance(order_row.payload, dict) else {}
        existing_internal = copy.deepcopy(order_row.internal) if isinstance(order_row.internal, dict) else {}

        is_ump_quick = bool(existing_internal.get("is_ump_quick_order")) or str(order_row.id).startswith("ump-")
        if not is_ump_quick:
            raise BadRequestError(
                "Chỉ hỗ trợ chỉnh sửa trực tiếp cho đơn tự tạo nội bộ trên UMP (#UMP). "
                "Đơn đồng bộ từ Haravan cần sửa trên Haravan để tránh bị ghi đè khi đồng bộ."
            )

        current_status = str(
            existing_internal.get("order_processing_status")
            or order_row.order_processing_status
            or "Đơn hàng mới"
        ).strip()
        was_draft = current_status == self.DRAFT_STATUS or bool(existing_internal.get("is_draft"))
        if current_status in ("Hoàn thành", "Đã hủy"):
            raise BadRequestError(
                f"Không thể chỉnh sửa đơn {order_row.order_number} vì đơn đang ở trạng thái '{current_status}'."
            )
        if not was_draft and payload.is_draft:
            raise BadRequestError(
                f"Không thể chuyển đơn chính thức {order_row.order_number} về trạng thái 'Đơn nháp'."
            )

        # Enforce branch isolation on existing order before allowing edits
        if not perm["has_global_access"]:
            allowed_codes = set(perm.get("allowed_store_codes") or [])
            if perm.get("locked_store_code"):
                allowed_codes.add(str(perm["locked_store_code"]))
            existing_store = str(order_row.assigned_store or existing_internal.get("assigned_store") or "").strip()
            if existing_store and existing_store not in allowed_codes:
                raise ForbiddenError(
                    f"Tài khoản không có quyền chỉnh sửa đơn thuộc chi nhánh {existing_store}."
                )

        computed = await self._validate_and_compute_order_fields(db, payload, perm)
        target_is_draft = bool(computed["is_draft"])
        promoting_draft = was_draft and not target_is_draft
        effective_store = computed["effective_store"]
        clean_name = computed["clean_name"]
        norm_phone = computed["norm_phone"]
        shipping_addr_dict = computed["shipping_addr_dict"]
        haravan_line_items = computed["haravan_line_items"]
        price_override_notes = computed["price_override_notes"]
        discount_override_notes = computed["discount_override_notes"]
        subtotal = computed["subtotal"]
        subtotal_after_disc = computed["subtotal_after_disc"]
        total_discounts = computed["total_discounts"]
        order_discount = computed["order_discount"]
        discount_label = computed["discount_label"]
        shipping_fee = computed["shipping_fee"]
        total_price = computed["total_price"]
        total_price_dec = computed["total_price_dec"]
        gateway_label = computed["gateway_label"]
        financial_status = computed["financial_status"]
        clean_delivery_time = computed["delivery_time"]

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        order_id = str(order_row.id)
        old_order_number = str(order_row.order_number or existing_payload.get("order_number") or order_id)
        order_number = old_order_number

        # When promoting a draft (#NHAP...) -> official order, allocate sequential #UMP000001
        if promoting_draft:
            next_seq = await self._next_ump_order_sequence(db, is_draft=False)
            _, order_number = self._generate_ump_order_identifiers(
                now_utc, sequence_number=next_seq, is_draft=False
            )
            for _ in range(10):
                dup_num = (
                    await db.execute(
                        select(HaravanOrder.id).where(HaravanOrder.order_number == order_number).limit(1)
                    )
                ).scalar_one_or_none()
                if dup_num is None:
                    break
                next_seq += 1
                _, order_number = self._generate_ump_order_identifiers(
                    now_utc, sequence_number=next_seq, is_draft=False
                )

        old_total = float(order_row.total_price or existing_payload.get("total_price") or 0.0)
        old_item_count = len(existing_payload.get("line_items") or [])
        old_store = str(order_row.assigned_store or existing_internal.get("assigned_store") or "").strip() or None
        old_payment = str(existing_payload.get("payment_method") or existing_payload.get("financial_status") or "").strip()

        existing_cust_id = payload.customer.customer_id or (
            (existing_payload.get("customer") or {}).get("id")
            if isinstance(existing_payload.get("customer"), dict)
            else None
        )
        cust_id_out: Optional[str] = str(existing_cust_id) if existing_cust_id else None
        cust_name_out = clean_name
        cust_phone_out = norm_phone
        if not target_is_draft:
            cust_row = await self.customer_service.upsert_local_customer_from_quick_order(
                db=db,
                customer_id=cust_id_out,
                full_name=clean_name,
                phone=norm_phone,
                email=payload.customer.email,
                shipping_address=shipping_addr_dict,
                order_id=order_id,
                order_number=order_number,
                total_price=total_price,
            )
            cust_id_out = cust_row.id
            cust_name_out = cust_row.full_name
            cust_phone_out = cust_row.phone

        customer_dict = {
            "id": cust_id_out,
            "first_name": clean_name,
            "last_name": "",
            "phone": norm_phone or None,
            "email": (payload.customer.email or "").strip().lower() or None,
        }

        base_tags = ["UMP_QUICK_ORDER"]
        if target_is_draft:
            base_tags.append("UMP_DRAFT")
        extra_tags = [
            t.strip()
            for t in str(payload.tags or "").split(",")
            if t.strip() and t.strip() not in ("UMP_QUICK_ORDER", "UMP_DRAFT")
        ]
        combined_tags = ", ".join([*base_tags, *extra_tags])

        # Preserve non-delivery note_attributes and upsert "Thời gian giao hàng"
        preserved_attrs = [
            a
            for a in (existing_payload.get("note_attributes") or [])
            if isinstance(a, dict)
            and str(a.get("name") or "").strip().lower()
            not in ("thời gian giao hàng", "thoi gian giao hang", "delivery_time")
        ]
        if clean_delivery_time:
            preserved_attrs.append({"name": "Thời gian giao hàng", "value": clean_delivery_time})

        existing_payload.update(
            {
                "id": order_id,
                "order_number": order_number,
                "name": order_number,
                "source_name": payload.source,
                "source": payload.source,
                "financial_status": financial_status,
                "gateway": gateway_label,
                "payment_method": payload.payment_method,
                "subtotal_price": subtotal_after_disc,
                "total_discounts": total_discounts,
                "total_line_items_price": subtotal,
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
                            "amount": order_discount,
                            "type": payload.order_discount_type,
                            "value": float(payload.order_discount_value or 0.0),
                        }
                    ]
                    if order_discount > 0
                    else []
                ),
                "note": (payload.delivery_note or "").strip() or None,
                "note_attributes": preserved_attrs,
                "tags": combined_tags,
                "customer": customer_dict,
                "billing_address": dict(shipping_addr_dict),
                "shipping_address": shipping_addr_dict,
                "line_items": haravan_line_items,
                "updated_at": now_iso,
            }
        )
        if promoting_draft:
            existing_payload["created_at"] = now_iso

        if target_is_draft:
            new_status = self.DRAFT_STATUS
        elif promoting_draft:
            new_status = "Đã phân tuyến" if effective_store else "Đơn hàng mới"
        else:
            new_status = current_status
            if current_status == "Đơn hàng mới" and effective_store:
                new_status = "Đã phân tuyến"

        actor_label = current_user.full_name or current_user.username
        diff_parts: List[str] = []
        if promoting_draft:
            diff_parts.append(f"Chuyển nháp {old_order_number} → đơn chính thức {order_number}")
        if int(round(old_total)) != int(_round_vnd(total_price_dec)):
            diff_parts.append(f"Tổng tiền: {int(round(old_total)):,}đ → {int(_round_vnd(total_price_dec)):,}đ")
        if old_item_count != len(haravan_line_items):
            diff_parts.append(f"Số dòng hàng: {old_item_count} → {len(haravan_line_items)}")
        if old_store != effective_store:
            diff_parts.append(f"Chi nhánh: {old_store or 'Chưa phân'} → {effective_store or 'Chưa phân'}")
        if old_payment != payload.payment_method:
            diff_parts.append(f"Thanh toán: {old_payment or '--'} → {payload.payment_method}")
        if price_override_notes:
            diff_parts.append(f"Điều chỉnh giá: {'; '.join(price_override_notes)}")
        if discount_override_notes:
            diff_parts.append(f"Giảm giá: {'; '.join(discount_override_notes)}")
        if payload.edit_reason and payload.edit_reason.strip():
            diff_parts.append(f"Lý do: {payload.edit_reason.strip()}")
        if not diff_parts:
            diff_parts.append(f"Cập nhật thông tin đơn ({len(haravan_line_items)} món · Tổng {int(_round_vnd(total_price_dec)):,}đ)")

        action_label = (
            "Xác nhận đơn nháp thành đơn chính thức"
            if promoting_draft
            else ("Cập nhật đơn nháp nội bộ UMP" if target_is_draft else "Chỉnh sửa đơn nhanh nội bộ UMP")
        )
        history_entries = list(existing_internal.get("history") or [])
        history_entries.append(
            {
                "timestamp": now_iso,
                "action": action_label,
                "user": current_user.username,
                "user_name": actor_label,
                "details": " · ".join(diff_parts),
            }
        )

        existing_internal["is_draft"] = target_is_draft
        existing_internal["order_processing_status"] = new_status
        existing_internal["assigned_store"] = effective_store
        if promoting_draft:
            existing_internal["promoted_from_draft_number"] = old_order_number
            existing_internal["promoted_at"] = now_iso
            existing_internal["promoted_by"] = current_user.username
            if effective_store:
                existing_internal["assigned_at"] = now_iso
                existing_internal["assigned_by"] = current_user.username
                existing_internal["assignment_reason"] = "Phân tuyến khi xác nhận đơn nháp"
        elif not target_is_draft and effective_store and effective_store != old_store:
            existing_internal["assigned_at"] = now_iso
            existing_internal["assigned_by"] = current_user.username
            if not existing_internal.get("assignment_reason"):
                existing_internal["assignment_reason"] = "Cập nhật chi nhánh khi sửa đơn nhanh"
        existing_internal["internal_note"] = (payload.internal_note or "").strip() or None
        existing_internal["assignment_note"] = (payload.internal_note or "").strip() or existing_internal.get("assignment_note")
        existing_internal["delivery_time"] = clean_delivery_time
        existing_internal["order_discount_type"] = payload.order_discount_type
        existing_internal["order_discount_value"] = float(payload.order_discount_value or 0.0)
        existing_internal["price_overrides"] = price_override_notes
        existing_internal["discount_overrides"] = discount_override_notes
        existing_internal["last_edited_at"] = now_iso
        existing_internal["last_edited_by"] = current_user.username
        existing_internal["last_edited_by_name"] = actor_label
        existing_internal["edit_count"] = int(existing_internal.get("edit_count") or 0) + 1
        existing_internal["history"] = history_entries

        mirrors = HaravanOrder.extract_mirror_fields(existing_payload, existing_internal)
        for col_name, col_val in mirrors.items():
            setattr(order_row, col_name, col_val)
        order_row.payload = existing_payload
        order_row.internal = existing_internal
        order_row.synced_at = now_utc
        try:
            flag_modified(order_row, "payload")
            flag_modified(order_row, "internal")
        except Exception:
            pass

        await db.commit()
        logger.info(
            "Đã %s %s (id=%s, store=%s, total=%s) bởi %s",
            "xác nhận đơn nháp thành đơn" if promoting_draft else ("cập nhật đơn nháp" if target_is_draft else "chỉnh sửa đơn nhanh"),
            order_number,
            order_id,
            effective_store,
            total_price,
            current_user.username,
        )
        return {
            "id": order_id,
            "order_number": order_number,
            "is_draft": target_is_draft,
            "promoted_from_draft": promoting_draft,
            "source": payload.source,
            "assigned_store": effective_store,
            "order_processing_status": new_status,
            "subtotal": subtotal,
            "total_discounts": total_discounts,
            "shipping_fee": shipping_fee,
            "total_price": total_price,
            "financial_status": financial_status,
            "customer_id": cust_id_out,
            "customer_name": cust_name_out,
            "customer_phone": cust_phone_out,
            "edit_count": existing_internal["edit_count"],
            "pushed_to_haravan": False,
            "order": order_row.to_dict(),
        }

    async def list_draft_orders(
        self,
        db: AsyncSession,
        current_user: User,
        *,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """List accessible UMP draft orders (`order_processing_status='Đơn nháp'`), newest first."""
        perm = await self.require_quick_order_permission(db, current_user)
        clauses = [
            HaravanOrder.is_decoy.is_(False),
            HaravanOrder.order_processing_status == self.DRAFT_STATUS,
        ]
        if not perm["has_global_access"]:
            allowed_codes = set(perm.get("allowed_store_codes") or [])
            if perm.get("locked_store_code"):
                allowed_codes.add(str(perm["locked_store_code"]))
            if not allowed_codes:
                return []
            clauses.append(
                or_(
                    HaravanOrder.assigned_store.in_(list(allowed_codes)),
                    HaravanOrder.assigned_store.is_(None),
                )
            )
        rows = (
            await db.execute(
                select(HaravanOrder)
                .where(*clauses)
                .order_by(HaravanOrder.synced_at.desc(), HaravanOrder.id.desc())
                .limit(max(1, min(100, int(limit or 50))))
            )
        ).scalars().all()
        return [r.to_dict() for r in rows]

    async def delete_draft_order(
        self,
        db: AsyncSession,
        order_id_or_number: str,
        current_user: User,
    ) -> Dict[str, Any]:
        """Permanently delete a draft order (`Đơn nháp`). Strictly refuses official/non-draft orders."""
        perm = await self.require_quick_order_permission(db, current_user)
        key = str(order_id_or_number or "").strip()
        if not key:
            raise BadRequestError("Thiếu mã đơn nháp cần xóa.")

        row = (
            await db.execute(
                select(HaravanOrder).where(
                    HaravanOrder.is_decoy.is_(False),
                    or_(HaravanOrder.id == key, HaravanOrder.order_number == key),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFoundError("HaravanOrder", key)

        internal = row.internal if isinstance(row.internal, dict) else {}
        cur_status = str(internal.get("order_processing_status") or row.order_processing_status or "").strip()
        if cur_status != self.DRAFT_STATUS:
            raise BadRequestError(
                f"Chỉ được xóa đơn ở trạng thái 'Đơn nháp'. Đơn {row.order_number} đang là '{cur_status}'."
            )

        if not perm["has_global_access"]:
            allowed_codes = set(perm.get("allowed_store_codes") or [])
            if perm.get("locked_store_code"):
                allowed_codes.add(str(perm["locked_store_code"]))
            existing_store = str(row.assigned_store or internal.get("assigned_store") or "").strip()
            if existing_store and existing_store not in allowed_codes:
                raise ForbiddenError(
                    f"Tài khoản không có quyền xóa đơn nháp của chi nhánh {existing_store}."
                )

        deleted_id = str(row.id)
        deleted_num = str(row.order_number or deleted_id)
        await db.delete(row)
        await db.commit()
        logger.info("Đã xóa đơn nháp %s (id=%s) bởi %s", deleted_num, deleted_id, current_user.username)
        return {"deleted": True, "id": deleted_id, "order_number": deleted_num}


quick_order_service = QuickOrderService()
