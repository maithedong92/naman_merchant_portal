from contextlib import asynccontextmanager
import copy
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.core.exceptions import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from app.models.haravan_order import HaravanOrder
from app.models.store import Store
from app.models.user import User
from app.services.arito_service import arito_service
from app.services.authz_service import EffectiveAuthContext, authz_service

logger = logging.getLogger("naman_portal.haravan_orders")


class _CompatFloat(float):
    """Numeric float that remains a genuine float for JSON/math while comparing equal to its string representation."""

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            try:
                return float(self) == float(other)
            except ValueError:
                return False
        return super().__eq__(other)

    __hash__ = float.__hash__


class HaravanOrderService:
    """
    Dịch vụ quản lý vòng đời đơn hàng Haravan Omnichannel và quy trình phân tuyến chi nhánh trên PostgreSQL (`haravan_orders`).
      - Trạng thái chuẩn: 'Đơn hàng mới', 'Đã phân tuyến', 'Yêu cầu phân tuyến lại',
                          'Đã đóng gói', 'Đã gửi vận đơn', 'Hoàn thành', 'Đã hủy'.
      - Các chi nhánh: 10001 (21TD), 10004 (46NLB), 10005 (17MCT), 10006 (303NVT), 10008 (Ecom).
      - Chụp snapshot tồn kho Arito ERP / CTTK khi phân tuyến.
      - Gỡ bỏ assigned_store = None khi yêu cầu phân tuyến lại.
    """

    VALID_PROCESSING_STATUSES = [
        "Đơn hàng mới",
        "Đã phân tuyến",
        "Yêu cầu phân tuyến lại",
        "Đã đóng gói",
        "Đã gửi vận đơn",
        "Hoàn thành",
        "Đã hủy",
    ]

    ASSIGNMENT_STORES = {
        "10001": "10001 - 21TD (21 Thảo Điền)",
        "10004": "10004 - 46NLB (46 Hưng Phúc Q.7)",
        "10005": "10005 - 17MCT (17 Mai Chí Thọ)",
        "10006": "10006 - 303NVT (303 Nguyễn Văn Trỗi)",
        "10008": "10008 - Ecom (Kho Online)",
    }

    ASSIGNMENT_REASONS = [
        "Gần cửa hàng",
        "Cửa hàng có sẵn hàng",
        "Shipper gần nhất",
        "Khách yêu cầu",
        "Khác",
    ]

    REASSIGNMENT_REASONS = [
        "Cửa hàng không có hàng",
        "Cửa hàng quá tải",
        "Địa chỉ giao hàng quá xa",
        "Khách hàng yêu cầu đổi cửa hàng",
        "Lỗi phân tuyến ban đầu",
        "Khác",
    ]

    SHIPPING_CARRIERS = [
        "Nam An Market",
        "Ahamove",
        "Giao Hang Nhanh (GHN)",
        "Grab Express",
        "Đối tác (sàn TMDT)",
        "Khác",
    ]

    def __init__(self, session_factory=None):
        self.settings = get_settings()
        self._session_factory = session_factory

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
    def _get_user_store(current_user: User) -> Optional[str]:
        ctx = authz_service.resolve_context_sync(current_user)
        if ctx.store_scope == "UNASSIGNED" or ctx.scope_filter.is_empty:
            return None
        if ctx.primary_store_code:
            return ctx.primary_store_code
        if ctx.allowed_store_codes:
            return sorted(ctx.allowed_store_codes)[0]
        return current_user.store_code or (
            current_user.store.code if getattr(current_user, "store", None) else None
        )

    @staticmethod
    def _get_user_store_codes(current_user: User, ctx: Optional[EffectiveAuthContext] = None) -> List[str]:
        eff = ctx or authz_service.resolve_context_sync(current_user)
        if eff.store_scope == "UNASSIGNED" or eff.scope_filter.is_empty:
            return []
        if eff.allowed_store_codes:
            return sorted(eff.allowed_store_codes)
        if eff.role_code in ("STORE_STAFF", "STORE_MANAGER", "CLUSTER_MANAGER"):
            fallback = current_user.store_code or (
                current_user.store.code if getattr(current_user, "store", None) else None
            )
            if fallback:
                return [str(fallback)]
        return []

    def _has_global_access(
        self,
        current_user: User,
        allow_read_only: bool = False,
        ctx: Optional[EffectiveAuthContext] = None,
    ) -> bool:
        """Check ALL_STORES scope via RBAC v2 EffectiveAuthContext (fail-closed for SELECTED_STORES/UNASSIGNED)."""
        eff = ctx or authz_service.resolve_context_sync(current_user)
        if not eff.is_active or eff.portal_disabled:
            return False
        if eff.store_scope != "ALL_STORES":
            return False
        if allow_read_only:
            return eff.can("orders.view") or eff.can("orders.dispatch")
        return eff.can("orders.dispatch") or eff.can("orders.process") or eff.can("orders.cancel") or eff.can("orders.quick_create")

    @staticmethod
    def _ensure_can_mutate(current_user: User, ctx: Optional[EffectiveAuthContext] = None) -> None:
        eff = ctx or authz_service.resolve_context_sync(current_user)
        if not (
            eff.can("orders.process")
            or eff.can("orders.cancel")
            or eff.can("orders.dispatch")
            or eff.can("orders.quick_create")
        ):
            raise ForbiddenError(
                f"Tài khoản {eff.role_code} không có quyền thay đổi dữ liệu đơn hàng."
            )

    @staticmethod
    def _unassigned_clause():
        return or_(
            HaravanOrder.assigned_store.is_(None),
            HaravanOrder.assigned_store == "",
        )

    @staticmethod
    def _not_externally_cancelled_clause():
        return or_(
            HaravanOrder.cancelled_status.is_(None),
            func.lower(HaravanOrder.cancelled_status) != "cancelled",
        )

    @staticmethod
    def _not_terminal_clause():
        return HaravanOrder.order_processing_status.notin_(["Hoàn thành", "Đã hủy", "Đơn nháp"])

    @staticmethod
    def _not_draft_clause():
        return HaravanOrder.order_processing_status != "Đơn nháp"

    @staticmethod
    def _split_csv(value: Optional[str]) -> List[str]:
        if not value:
            return []
        return [tok.strip() for tok in str(value).split(",") if tok and tok.strip()]

    async def _should_suppress_haravan_shopee_orders(
        self,
        session: AsyncSession,
        requested_source: Optional[str] = None,
    ) -> bool:
        """
        Suppress duplicate Haravan `source='shopee'` mirror orders when direct Shopee Mall
        order ingestion (`order_sync_enabled` + `dedupe_haravan_shopee_orders`) is active,
        unless the caller explicitly filters for Haravan `source=shopee`.
        """
        if requested_source and requested_source != "Tất cả nguồn":
            req_tokens = [s.lower() for s in self._split_csv(requested_source)]
            if "shopee" in req_tokens:
                return False
        try:
            from app.models.shopee_mapping import ShopeeSyncSetting

            row = (
                await session.execute(
                    select(
                        ShopeeSyncSetting.order_sync_enabled,
                        ShopeeSyncSetting.dedupe_haravan_shopee_orders,
                    ).where(ShopeeSyncSetting.id == "default")
                )
            ).first()
            if row and bool(row[0]) and bool(row[1]):
                return True
        except Exception:
            return False
        return False

    @staticmethod
    def _not_haravan_shopee_source_clause():
        """
        Suppress ONLY Haravan `source='shopee'` orders whose `order_number` already exists
        in `unified_orders` under Shopee Mall (`SHOPEE` / `SHOPEE_MALL`).
        In-flight legacy Haravan Shopee orders created before cutover remain visible to CS.
        """
        from app.models.channel import Channel
        from app.models.order import UnifiedOrder

        mirrored_shopee_sns = (
            select(UnifiedOrder.channel_order_id)
            .join(Channel, Channel.id == UnifiedOrder.channel_id)
            .where(func.upper(Channel.code).in_(["SHOPEE", "SHOPEE_MALL"]))
        )
        return or_(
            HaravanOrder.source.is_(None),
            func.lower(HaravanOrder.source) != "shopee",
            HaravanOrder.order_number.is_(None),
            func.ltrim(HaravanOrder.order_number, "#").notin_(mirrored_shopee_sns),
        )

    def _build_common_clauses(
        self,
        current_user: User,
        store_code: Optional[str] = None,
        source: Optional[str] = None,
        search: Optional[str] = None,
        allow_read_only: bool = True,
        ctx: Optional[EffectiveAuthContext] = None,
    ) -> Tuple[bool, bool, Optional[str], List[Any]]:
        """Build base RBAC, store, source, and keyword clauses."""
        eff = ctx or authz_service.resolve_context_sync(current_user)
        user_store = eff.primary_store_code or self._get_user_store(current_user)
        user_stores = self._get_user_store_codes(current_user, ctx=eff)
        has_global_access = self._has_global_access(current_user, allow_read_only=allow_read_only, ctx=eff)
        clauses: List[Any] = [HaravanOrder.is_decoy.is_(False)]

        if not has_global_access:
            if not user_stores:
                return False, False, user_store, []
            if store_code:
                req_codes = [c for c in self._split_csv(str(store_code)) if c in user_stores]
                if not req_codes:
                    return False, False, user_store, []
                clauses.append(
                    HaravanOrder.assigned_store == req_codes[0]
                    if len(req_codes) == 1
                    else HaravanOrder.assigned_store.in_(req_codes)
                )
            else:
                clauses.append(
                    HaravanOrder.assigned_store == user_stores[0]
                    if len(user_stores) == 1
                    else HaravanOrder.assigned_store.in_(user_stores)
                )
        elif store_code:
            codes = self._split_csv(str(store_code))
            if len(codes) == 1:
                clauses.append(HaravanOrder.assigned_store == codes[0])
            elif len(codes) > 1:
                clauses.append(HaravanOrder.assigned_store.in_(codes))

        if source and source != "Tất cả nguồn":
            sources = [s.lower() for s in self._split_csv(source) if s.lower() != "tất cả nguồn"]
            if len(sources) == 1:
                clauses.append(func.lower(HaravanOrder.source) == sources[0])
            elif len(sources) > 1:
                clauses.append(func.lower(HaravanOrder.source).in_(sources))

        if search and search.strip():
            escaped = (
                search.strip()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            pattern = f"%{escaped}%"
            clauses.append(
                or_(
                    HaravanOrder.order_number.ilike(pattern, escape="\\"),
                    HaravanOrder.customer_phone.ilike(pattern, escape="\\"),
                    HaravanOrder.customer_name.ilike(pattern, escape="\\"),
                    HaravanOrder.id.ilike(pattern, escape="\\"),
                )
            )

        return True, has_global_access, user_store, clauses

    async def list_orders(
        self,
        current_user: User,
        status: Optional[str] = None,
        store_code: Optional[str] = None,
        source: Optional[str] = None,
        search: Optional[str] = None,
        unassigned_only: bool = False,
        incomplete_only: bool = False,
        page: int = 1,
        page_size: int = 50,
        db: Optional[AsyncSession] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Lấy danh sách đơn hàng Haravan từ PostgreSQL kèm Store-Level Isolation RBAC."""
        skip = max(0, (page - 1) * page_size)
        async with self._session_scope(db) as (session, _owns):
            ctx = await authz_service.resolve_context(current_user, session)
            allowed, has_global_access, _user_store, clauses = self._build_common_clauses(
                current_user,
                store_code=None if unassigned_only else store_code,
                source=source,
                search=search,
                allow_read_only=True,
                ctx=ctx,
            )
            if not allowed:
                return [], 0
            if unassigned_only:
                if not has_global_access or bool(self._split_csv(store_code)):
                    return [], 0
                clauses.append(self._unassigned_clause())
                clauses.append(self._not_externally_cancelled_clause())
                if not status or status == "Tất cả trạng thái":
                    clauses.append(self._not_terminal_clause())

            status_tokens = [s for s in self._split_csv(status) if s != "Tất cả trạng thái"]
            include_drafts = "Đơn nháp" in status_tokens
            if not include_drafts:
                clauses.append(self._not_draft_clause())
            if incomplete_only or (
                len(status_tokens) == 1
                and status_tokens[0] in ("Chưa hoàn thành", "INCOMPLETE", "CHUA_HOAN_THANH")
            ):
                clauses.append(self._not_terminal_clause())
                clauses.append(self._not_externally_cancelled_clause())
            elif len(status_tokens) == 1:
                clauses.append(HaravanOrder.order_processing_status == status_tokens[0])
            elif len(status_tokens) > 1:
                clauses.append(HaravanOrder.order_processing_status.in_(status_tokens))

            if await self._should_suppress_haravan_shopee_orders(session, source):
                clauses.append(self._not_haravan_shopee_source_clause())
            count_stmt = select(func.count(HaravanOrder.id))
            data_stmt = select(HaravanOrder)
            if clauses:
                count_stmt = count_stmt.where(*clauses)
                data_stmt = data_stmt.where(*clauses)

            total = int((await session.execute(count_stmt)).scalar() or 0)
            rows = (
                await session.execute(
                    data_stmt.order_by(
                        HaravanOrder.haravan_created_at.desc().nullslast(),
                        HaravanOrder.id.desc(),
                    )
                    .offset(skip)
                    .limit(page_size)
                )
            ).scalars().all()

        return [row.to_dict() for row in rows], total

    async def count_incomplete_orders(
        self,
        current_user: User,
        store_code: Optional[str] = None,
        source: Optional[str] = None,
        db: Optional[AsyncSession] = None,
    ) -> int:
        """Đếm tổng số đơn hàng Haravan chưa hoàn thành theo phân quyền chi nhánh."""
        async with self._session_scope(db) as (session, _owns):
            ctx = await authz_service.resolve_context(current_user, session)
            allowed, _has_global, _user_store, clauses = self._build_common_clauses(
                current_user,
                store_code=store_code,
                source=source,
                allow_read_only=True,
                ctx=ctx,
            )
            if not allowed:
                return 0
            clauses.append(self._not_terminal_clause())
            clauses.append(self._not_externally_cancelled_clause())
            if await self._should_suppress_haravan_shopee_orders(session, source):
                clauses.append(self._not_haravan_shopee_source_clause())
            total = (
                await session.execute(select(func.count(HaravanOrder.id)).where(*clauses))
            ).scalar()
        return int(total or 0)

    @staticmethod
    def _parse_vn_datetime(val: Any, assume_vn_if_naive: bool = True) -> Optional[datetime]:
        """Parse ISO string or naive/aware datetime into Vietnam UTC+7 aware datetime."""
        dt_utc = HaravanOrder.parse_iso_datetime(val, assume_vn_if_naive=assume_vn_if_naive)
        if dt_utc is None:
            return None
        return dt_utc.astimezone(timezone(timedelta(hours=7)))

    @staticmethod
    def _parse_money(val: Any) -> Optional[float]:
        return HaravanOrder.parse_money(val)

    @staticmethod
    def _is_externally_cancelled(order: Dict[str, Any]) -> bool:
        """True when Haravan cancelled_status is cancelled and order is not already completed."""
        cur_status = (order.get("internal") or {}).get("order_processing_status")
        return cur_status != "Hoàn thành" and str(order.get("cancelled_status") or "").strip().lower() == "cancelled"

    def _ensure_mutable_status(self, order: Dict[str, Any], action_label: str) -> Optional[str]:
        """Raise BadRequestError if order is internally terminal or externally cancelled on Haravan."""
        cur_status = (order.get("internal") or {}).get("order_processing_status")
        if cur_status == "Đơn nháp":
            raise BadRequestError(
                f"Không thể {action_label} đơn đang ở trạng thái 'Đơn nháp'. Vui lòng mở sửa nháp để xác nhận tạo đơn chính thức hoặc xóa nháp."
            )
        if cur_status in ("Hoàn thành", "Đã hủy"):
            raise BadRequestError(f"Không thể {action_label} đơn hàng đã ở trạng thái '{cur_status}'.")
        if self._is_externally_cancelled(order):
            raise BadRequestError(
                f"Không thể {action_label} đơn hàng đã bị hủy trên Haravan (cancelled_status=cancelled)."
            )
        return cur_status

    async def get_orders_summary(
        self,
        current_user: User,
        store_code: Optional[str] = None,
        source: Optional[str] = None,
        search: Optional[str] = None,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Compute live KPI summary counts across all Haravan orders in user scope."""
        async with self._session_scope(db) as (session, _owns):
            ctx = await authz_service.resolve_context(current_user, session)
            allowed, has_global_access, _user_store, base_clauses = self._build_common_clauses(
                current_user,
                store_code=store_code,
                source=source,
                search=search,
                allow_read_only=True,
                ctx=ctx,
            )
            if not allowed:
                return {
                    "total_orders": 0,
                    "unassigned_count": 0,
                    "assigned_count": 0,
                    "packed_count": 0,
                    "shipped_count": 0,
                    "completed_count": 0,
                    "completed_today_count": 0,
                    "revenue_today": 0.0,
                }
            if await self._should_suppress_haravan_shopee_orders(session, source):
                base_clauses.append(self._not_haravan_shopee_source_clause())
            async def _count_with(*extra: Any) -> int:
                clauses = [*base_clauses, *extra]
                stmt = select(func.count(HaravanOrder.id))
                if clauses:
                    stmt = stmt.where(*clauses)
                return int((await session.execute(stmt)).scalar() or 0)

            total_orders = await _count_with(self._not_draft_clause())
            draft_count = await _count_with(HaravanOrder.order_processing_status == "Đơn nháp")
            if has_global_access and not store_code:
                unassigned_count = await _count_with(
                    self._unassigned_clause(),
                    self._not_externally_cancelled_clause(),
                    self._not_terminal_clause(),
                )
            else:
                unassigned_count = 0

            assigned_count = await _count_with(HaravanOrder.order_processing_status == "Đã phân tuyến")
            packed_count = await _count_with(HaravanOrder.order_processing_status == "Đã đóng gói")
            shipped_count = await _count_with(HaravanOrder.order_processing_status == "Đã gửi vận đơn")
            completed_count = await _count_with(HaravanOrder.order_processing_status == "Hoàn thành")

            vn_tz = timezone(timedelta(hours=7))
            start_of_day_vn = datetime.now(vn_tz).replace(hour=0, minute=0, second=0, microsecond=0)
            cutoff_utc = (start_of_day_vn - timedelta(days=1)).astimezone(timezone.utc)

            completed_stmt = select(
                HaravanOrder.completed_at,
                HaravanOrder.haravan_created_at,
                HaravanOrder.actual_total,
                HaravanOrder.total_price,
            ).where(
                *base_clauses,
                HaravanOrder.order_processing_status == "Hoàn thành",
                or_(
                    HaravanOrder.completed_at >= cutoff_utc,
                    and_(
                        HaravanOrder.completed_at.is_(None),
                        HaravanOrder.haravan_created_at >= cutoff_utc,
                    ),
                ),
            )
            completed_rows = (await session.execute(completed_stmt)).all()

        completed_today_count = 0
        revenue_today = 0.0
        for completed_at_col, created_at_col, actual_total_col, total_price_col in completed_rows:
            comp_dt = (
                self._parse_vn_datetime(completed_at_col, assume_vn_if_naive=False)
                or self._parse_vn_datetime(created_at_col, assume_vn_if_naive=False)
            )
            if comp_dt and comp_dt >= start_of_day_vn:
                completed_today_count += 1
                revenue_today += float(actual_total_col) if actual_total_col is not None else float(total_price_col or 0.0)

        return {
            "total_orders": total_orders,
            "draft_count": draft_count,
            "unassigned_count": unassigned_count,
            "assigned_count": assigned_count,
            "packed_count": packed_count,
            "shipped_count": shipped_count,
            "completed_count": completed_count,
            "completed_today_count": completed_today_count,
            "revenue_today": round(revenue_today, 2),
        }

    async def _fetch_order_row(
        self, session: AsyncSession, order_id_or_sn: str, for_update: bool = False
    ) -> Optional[HaravanOrder]:
        key = str(order_id_or_sn)
        stmt = select(HaravanOrder).where(
            or_(HaravanOrder.id == key, HaravanOrder.order_number == key)
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await session.execute(stmt)).scalar_one_or_none()

    def _ensure_order_access(
        self,
        order: Dict[str, Any],
        current_user: User,
        allow_read_only: bool,
        ctx: Optional[EffectiveAuthContext] = None,
    ) -> None:
        eff = ctx or authz_service.resolve_context_sync(current_user)
        user_stores = self._get_user_store_codes(current_user, ctx=eff)
        has_global_access = self._has_global_access(current_user, allow_read_only=allow_read_only, ctx=eff)
        assigned_store = (order.get("internal") or {}).get("assigned_store")
        if not has_global_access and (not user_stores or not assigned_store or str(assigned_store) not in user_stores):
            raise ForbiddenError(f"Bạn không có quyền truy cập đơn hàng của chi nhánh '{assigned_store}'.")

    async def get_order_detail(
        self,
        order_id_or_sn: str,
        current_user: User,
        skip_live_stock: bool = False,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        async with self._session_scope(db) as (session, _owns):
            ctx = await authz_service.resolve_context(current_user, session)
            row = await self._fetch_order_row(session, order_id_or_sn, for_update=False)
            if not row or row.is_decoy:
                raise NotFoundError("HaravanOrder", order_id_or_sn)

            order = row.to_dict()
            self._ensure_order_access(order, current_user, allow_read_only=True, ctx=ctx)

            if not skip_live_stock:
                skus = [it.get("sku") for it in order.get("line_items", []) if it.get("sku")]
                order["arito_live_stock"] = await arito_service.get_inventory_by_skus(skus, db=session)

            return order

    def _append_history(self, order: Dict[str, Any], action: str, user: str, details: str = ""):
        if "internal" not in order or not isinstance(order["internal"], dict):
            order["internal"] = {}
        if "history" not in order["internal"] or not isinstance(order["internal"]["history"], list):
            order["internal"]["history"] = []

        order["internal"]["history"].append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "user": user,
            "details": details,
        })

    async def _run_order_mutation(
        self,
        order_id_or_sn: str,
        current_user: User,
        action_label: Optional[str],
        updater: Callable[[Dict[str, Any], AsyncSession], Any],
        include_live_stock: bool = True,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Lock, verify RBAC & status, apply internal state mutation, sync mirror columns, and persist."""
        async with self._session_scope(db) as (session, owns_session):
            ctx = await authz_service.resolve_context(current_user, session)
            self._ensure_can_mutate(current_user, ctx=ctx)
            row = await self._fetch_order_row(session, order_id_or_sn, for_update=True)
            if not row:
                raise NotFoundError("HaravanOrder", order_id_or_sn)

            order_dict = row.to_dict()
            self._ensure_order_access(order_dict, current_user, allow_read_only=False, ctx=ctx)
            if action_label is not None:
                self._ensure_mutable_status(order_dict, action_label)

            updated_internal = await updater(order_dict, session)
            row.internal = copy.deepcopy(updated_internal)

            mirrors = HaravanOrder.extract_mirror_fields(row.payload or {}, row.internal)
            row.assigned_store = mirrors["assigned_store"]
            row.order_processing_status = mirrors["order_processing_status"]
            row.completed_at = mirrors["completed_at"]
            row.actual_total = mirrors["actual_total"]
            row.synced_at = datetime.now(timezone.utc)

            await session.flush()
            if owns_session:
                await session.commit()

            res = row.to_dict()
            res["internal"] = updated_internal
            if include_live_stock:
                skus = [it.get("sku") for it in res.get("line_items", []) if it.get("sku")]
                res["arito_live_stock"] = await arito_service.get_inventory_by_skus(skus, db=session)
            return res

    async def assign_order(
        self,
        order_id_or_sn: str,
        store_code: str,
        reason: str,
        note: str,
        current_user: User,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Phân tuyến đơn hàng cho chi nhánh, chụp snapshot tồn kho và lưu lịch sử."""
        self._ensure_can_mutate(current_user)
        if store_code not in self.ASSIGNMENT_STORES:
            raise BadRequestError(
                f"Mã cửa hàng '{store_code}' không hợp lệ. Chọn 1 trong: {list(self.ASSIGNMENT_STORES.keys())}"
            )

        user_store = self._get_user_store(current_user)
        if not self._has_global_access(current_user, allow_read_only=False):
            if not user_store or store_code != user_store:
                raise ForbiddenError(
                    f"Tài khoản chi nhánh '{user_store}' không có quyền phân tuyến đơn hàng sang chi nhánh '{store_code}'."
                )

        async def _updater(order_dict: Dict[str, Any], session: AsyncSession) -> Dict[str, Any]:
            skus = [it.get("sku") for it in order_dict.get("line_items", []) if it.get("sku")]
            stock_snapshot = await arito_service.get_inventory_by_skus(skus, db=session)
            now_str = datetime.now(timezone.utc).isoformat()
            username = current_user.username

            internal = copy.deepcopy(order_dict.get("internal") or {})
            internal.update({
                "order_processing_status": "Đã phân tuyến",
                "assigned_store": store_code,
                "assignment_reason": reason,
                "assignment_note": note,
                "assigned_by": username,
                "assigned_at": now_str,
                "assignment_stock": stock_snapshot,
                "snapshot_stock": stock_snapshot,
            })
            history_note = f"Phân tuyến cho cửa hàng {store_code} ({self.ASSIGNMENT_STORES.get(store_code)}) - Lý do: {reason}"
            if note:
                history_note += f" - Ghi chú: {note}"
            history = list(internal.get("history") or [])
            history.append({
                "timestamp": now_str,
                "action": "Phân tuyến đơn hàng",
                "user": username,
                "details": history_note,
            })
            internal["history"] = history
            logger.info(f"✅ Đã phân tuyến đơn {order_dict.get('order_number')} cho chi nhánh {store_code} bởi {username}.")
            return internal

        return await self._run_order_mutation(
            order_id_or_sn, current_user, "phân tuyến", _updater, include_live_stock=True, db=db
        )

    async def request_reassignment(
        self,
        order_id_or_sn: str,
        reason: str,
        note: str,
        current_user: User,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Yêu cầu phân tuyến lại: gỡ assigned_store = None và trả đơn về tổng đài."""
        async def _updater(order_dict: Dict[str, Any], _session: AsyncSession) -> Dict[str, Any]:
            old_store = (order_dict.get("internal") or {}).get("assigned_store", "Chưa gán")
            now_str = datetime.now(timezone.utc).isoformat()
            username = current_user.username

            internal = copy.deepcopy(order_dict.get("internal") or {})
            internal.update({
                "order_processing_status": "Yêu cầu phân tuyến lại",
                "assigned_store": None,
                "assignment_reason": None,
                "assignment_note": None,
                "assigned_by": None,
                "assigned_at": None,
                "reassignment_reason": reason,
                "reassignment_note": note,
                "reassignment_requested_by": username,
                "reassignment_requested_at": now_str,
                "reassigned_by": username,
                "reassigned_at": now_str,
            })
            history_note = f"Yêu cầu phân tuyến lại từ chi nhánh {old_store} - Lý do: {reason}"
            if note:
                history_note += f" - Ghi chú: {note}"
            history_note += " (Đã gỡ chi nhánh, trả đơn về tổng đài)"
            history = list(internal.get("history") or [])
            history.append({
                "timestamp": now_str,
                "action": "Yêu cầu phân tuyến lại",
                "user": username,
                "details": history_note,
            })
            internal["history"] = history
            logger.info(f"⚠️ Chi nhánh {old_store} đã yêu cầu phân tuyến lại đơn {order_dict.get('order_number')}.")
            return internal

        return await self._run_order_mutation(
            order_id_or_sn, current_user, "yêu cầu phân tuyến lại", _updater, include_live_stock=False, db=db
        )

    async def pack_order(
        self,
        order_id_or_sn: str,
        current_user: User,
        note: Optional[str] = None,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Chuyển trạng thái 'Đã đóng gói'."""
        async def _updater(order_dict: Dict[str, Any], _session: AsyncSession) -> Dict[str, Any]:
            now_str = datetime.now(timezone.utc).isoformat()
            username = current_user.username
            history_note = "Chi nhánh đã hoàn tất soạn hàng và đóng gói"
            if note:
                history_note += f" - Ghi chú: {note}"

            internal = copy.deepcopy(order_dict.get("internal") or {})
            internal.update({
                "order_processing_status": "Đã đóng gói",
                "packed_at": now_str,
                "packed_by": username,
            })
            history = list(internal.get("history") or [])
            history.append({
                "timestamp": now_str,
                "action": "Đã đóng gói",
                "user": username,
                "details": history_note,
            })
            internal["history"] = history
            return internal

        return await self._run_order_mutation(
            order_id_or_sn, current_user, "đóng gói", _updater, include_live_stock=True, db=db
        )

    async def ship_order(
        self,
        order_id_or_sn: str,
        tracking_code: str,
        carrier: str,
        current_user: User,
        note: Optional[str] = None,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Chuyển trạng thái 'Đã gửi vận đơn' kèm mã vận đơn và đơn vị ship."""
        async def _updater(order_dict: Dict[str, Any], _session: AsyncSession) -> Dict[str, Any]:
            now_str = datetime.now(timezone.utc).isoformat()
            username = current_user.username
            history_note = f"Đã gửi vận đơn - Đơn vị: {carrier}, Mã vận đơn: {tracking_code}"
            if note:
                history_note += f" - Ghi chú: {note}"

            internal = copy.deepcopy(order_dict.get("internal") or {})
            internal.update({
                "order_processing_status": "Đã gửi vận đơn",
                "tracking_code": tracking_code,
                "shipping_carrier": carrier,
                "carrier": carrier,
                "shipped_at": now_str,
                "shipped_by": username,
            })
            history = list(internal.get("history") or [])
            history.append({
                "timestamp": now_str,
                "action": "Đã gửi vận đơn",
                "user": username,
                "details": history_note,
            })
            internal["history"] = history
            return internal

        return await self._run_order_mutation(
            order_id_or_sn, current_user, "gửi vận đơn cho", _updater, include_live_stock=True, db=db
        )

    async def complete_order(
        self,
        order_id_or_sn: str,
        actual_total: float,
        actual_shipping: float,
        actual_carrier: str,
        tracking_code: str,
        note: str,
        current_user: User,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Hoàn thành đơn hàng với completion_info đầy đủ."""
        async def _updater(order_dict: Dict[str, Any], _session: AsyncSession) -> Dict[str, Any]:
            now_str = datetime.now(timezone.utc).isoformat()
            username = current_user.username
            num_total = _CompatFloat(actual_total)
            num_shipping = _CompatFloat(actual_shipping)
            cur_internal = order_dict.get("internal") or {}
            effective_carrier = actual_carrier or cur_internal.get("shipping_carrier") or "Nam An Market"
            effective_tracking = tracking_code or cur_internal.get("tracking_code") or ""

            completion_info = {
                "actual_total": num_total,
                "actual_shipping": num_shipping,
                "actual_carrier": effective_carrier,
                "tracking_code": effective_tracking,
                "note": note,
                "completed_by": username,
                "completed_at": now_str,
            }
            history_note = (
                f"Hoàn thành đơn hàng - Tổng tiền thực tế: {float(actual_total):,.0f} VNĐ, "
                f"Phí ship: {float(actual_shipping):,.0f} VNĐ, Đơn vị: {effective_carrier}"
            )
            if effective_tracking:
                history_note += f", Vận đơn: {effective_tracking}"
            if note:
                history_note += f" - Ghi chú: {note}"

            internal = copy.deepcopy(cur_internal)
            internal.update({
                "order_processing_status": "Hoàn thành",
                "completion_info": completion_info,
                "actual_total": float(actual_total),
                "actual_shipping": float(actual_shipping),
                "actual_carrier": effective_carrier,
                "actual_tracking_code": effective_tracking,
                "carrier": effective_carrier,
                "completed_at": now_str,
                "completed_by": username,
                "completion_note": note,
            })
            history = list(internal.get("history") or [])
            history.append({
                "timestamp": now_str,
                "action": "Hoàn thành đơn hàng",
                "user": username,
                "details": history_note,
            })
            internal["history"] = history
            logger.info(f"🎉 Hoàn thành đơn {order_dict.get('order_number')} thành công bởi {username}.")
            return internal

        return await self._run_order_mutation(
            order_id_or_sn, current_user, "hoàn thành", _updater, include_live_stock=True, db=db
        )

    async def cancel_order(
        self,
        order_id_or_sn: str,
        reason: str,
        note: str,
        current_user: User,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Hủy đơn hàng kèm lý do và nội dung chi tiết tối thiểu 5 ký tự."""
        self._ensure_can_mutate(current_user)
        clean_note = (note or "").strip()
        if len(clean_note) < 5:
            raise BadRequestError("Vui lòng nhập nội dung chi tiết lý do hủy đơn (tối thiểu 5 ký tự).")

        async def _updater(order_dict: Dict[str, Any], _session: AsyncSession) -> Dict[str, Any]:
            now_str = datetime.now(timezone.utc).isoformat()
            username = current_user.username
            cancel_info = {
                "reason": reason,
                "note": clean_note,
                "cancelled_by": username,
                "cancelled_at": now_str,
            }
            history_note = f"Hủy đơn hàng - Lý do: {reason} - Ghi chú: {clean_note}"

            internal = copy.deepcopy(order_dict.get("internal") or {})
            internal.update({
                "order_processing_status": "Đã hủy",
                "cancel_info": cancel_info,
                "cancel_reason": reason,
                "cancel_note": clean_note,
                "cancelled_by": username,
                "cancelled_at": now_str,
            })
            history = list(internal.get("history") or [])
            history.append({
                "timestamp": now_str,
                "action": "Hủy đơn hàng",
                "user": username,
                "details": history_note,
            })
            internal["history"] = history
            logger.info(f"❌ Đã hủy đơn {order_dict.get('order_number')} - Lý do: {reason}.")
            return internal

        return await self._run_order_mutation(
            order_id_or_sn, current_user, "hủy", _updater, include_live_stock=True, db=db
        )

    async def update_admin_note(
        self,
        order_id_or_sn: str,
        note: str,
        current_user: User,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Cập nhật ghi chú nội bộ (admin_notes)."""
        async def _updater(order_dict: Dict[str, Any], _session: AsyncSession) -> Dict[str, Any]:
            now_str = datetime.now(timezone.utc).isoformat()
            username = current_user.username

            internal = copy.deepcopy(order_dict.get("internal") or {})
            internal["admin_notes"] = note
            history = list(internal.get("history") or [])
            history.append({
                "timestamp": now_str,
                "action": "Chỉnh sửa ghi chú admin",
                "user": username,
                "details": f"Cập nhật ghi chú nội bộ: {note}",
            })
            internal["history"] = history
            logger.info(f"📝 Đã cập nhật ghi chú admin cho đơn {order_dict.get('order_number')} bởi {username}.")
            return internal

        return await self._run_order_mutation(
            order_id_or_sn, current_user, None, _updater, include_live_stock=True, db=db
        )

    async def attach_order_file(
        self,
        order_id_or_sn: str,
        file_type: str,
        file_url: str,
        file_name: str,
        current_user: User,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Đính kèm tệp đơn hàng ('order') hoặc vận đơn ('tracking')."""
        self._ensure_can_mutate(current_user)
        if file_type not in ["order", "tracking"]:
            raise BadRequestError(f"Loại tệp '{file_type}' không hợp lệ. Chỉ chấp nhận 'order' hoặc 'tracking'.")

        async def _updater(order_dict: Dict[str, Any], _session: AsyncSession) -> Dict[str, Any]:
            now_str = datetime.now(timezone.utc).isoformat()
            username = current_user.username
            prefix = f"{file_type}_file"
            file_label = "đơn hàng" if file_type == "order" else "vận đơn"

            internal = copy.deepcopy(order_dict.get("internal") or {})
            internal.update({
                prefix: file_url,
                f"{prefix}_name": file_name,
                f"{prefix}_uploaded_by": username,
                f"{prefix}_uploaded_at": now_str,
            })
            history = list(internal.get("history") or [])
            history.append({
                "timestamp": now_str,
                "action": f"Upload file {file_label}",
                "user": username,
                "details": f"File: {file_name} - URL: {file_url}",
            })
            internal["history"] = history
            logger.info(f"📎 Đã đính kèm file {file_label} '{file_name}' cho đơn {order_dict.get('order_number')} bởi {username}.")
            return internal

        return await self._run_order_mutation(
            order_id_or_sn, current_user, None, _updater, include_live_stock=True, db=db
        )

    async def remove_order_file(
        self,
        order_id_or_sn: str,
        file_type: str,
        current_user: User,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Gỡ bỏ tệp đính kèm đơn hàng hoặc vận đơn."""
        self._ensure_can_mutate(current_user)
        if file_type not in ["order", "tracking"]:
            raise BadRequestError(f"Loại tệp '{file_type}' không hợp lệ. Chỉ chấp nhận 'order' hoặc 'tracking'.")

        async def _updater(order_dict: Dict[str, Any], _session: AsyncSession) -> Dict[str, Any]:
            now_str = datetime.now(timezone.utc).isoformat()
            username = current_user.username
            prefix = f"{file_type}_file"
            file_label = "đơn hàng" if file_type == "order" else "vận đơn"

            internal = copy.deepcopy(order_dict.get("internal") or {})
            for key in (prefix, f"{prefix}_name", f"{prefix}_uploaded_by", f"{prefix}_uploaded_at"):
                internal.pop(key, None)
            history = list(internal.get("history") or [])
            history.append({
                "timestamp": now_str,
                "action": f"Xóa file {file_label}",
                "user": username,
                "details": f"Đã gỡ bỏ file {file_label}",
            })
            internal["history"] = history
            logger.info(f"🗑️ Đã gỡ bỏ file {file_label} cho đơn {order_dict.get('order_number')} bởi {username}.")
            return internal

        return await self._run_order_mutation(
            order_id_or_sn, current_user, None, _updater, include_live_stock=True, db=db
        )


# Singleton instance
haravan_order_service = HaravanOrderService()
