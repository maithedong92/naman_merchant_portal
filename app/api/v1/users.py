import inspect
import logging
from typing import Any, Dict, List, Optional, Tuple
from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import (
    get_client_ip_and_ua,
    get_current_user,
    require_permission,
    require_super_admin,
)
from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import BadRequestError, ForbiddenError, NotFoundError
from app.core.rbac import ROLE_PRESET_MAP, ensure_rbac_seeded, map_legacy_role_to_v2_code
from app.core.responses import APIResponse
from app.models.rbac import Role, UserStore
from app.models.store import Store
from app.models.user import User, UserRole
from app.schemas.common import PaginatedResponse, PaginationMeta
from app.schemas.quick_order import QuickOrderPermissionsUpdateRequest
from app.schemas.user import (
    AuditSecurityLogResponse,
    UserCreate,
    UserResponse,
    UserUpdate,
)
from app.services.auth_service import auth_service
from app.services.authz_service import EffectiveAuthContext, authz_service
from app.services.poppies_user_sync_service import poppies_user_sync_service

router = APIRouter(prefix="/users", tags=["Core - User Management & RBAC"])
logger = logging.getLogger("naman_portal.users")
settings = get_settings()


class PoppiesUserSyncRequest(BaseModel):
    full_sync: bool = False
    dry_run: bool = False
    username: Optional[str] = None
    include_inactive_new: bool = False


class UserStoresAssignRequest(BaseModel):
    store_scope: str = Field(..., description="ALL_STORES | SELECTED_STORES | UNASSIGNED")
    store_ids: List[str] = Field(default_factory=list, description="Danh sách store ID hoặc store code")
    primary_store_id: Optional[str] = Field(None, description="ID hoặc code chi nhánh chính")
    role_code: Optional[str] = Field(None, description="Tùy chọn cập nhật mã vai trò RBAC v2")
    needs_scope_review: Optional[bool] = Field(None, description="Đánh dấu/gỡ cờ rà soát scope")
    assignment_note: Optional[str] = Field(None, max_length=255)
    reason: Optional[str] = Field(None, max_length=500)


class BulkAssignStoresRequest(BaseModel):
    user_ids: List[str] = Field(..., min_length=1, description="Danh sách user_id cần gán chi nhánh")
    store_scope: str = Field(default="SELECTED_STORES", description="Chỉ cho phép SELECTED_STORES")
    store_ids: List[str] = Field(..., min_length=1, description="Danh sách store ID hoặc store code")
    primary_store_id: Optional[str] = Field(None, description="ID hoặc code chi nhánh chính")
    clear_scope_review: bool = Field(default=True, description="Tự động bỏ cờ needs_scope_review sau khi gán")
    reason: Optional[str] = Field(None, max_length=500)


class RolePermissionsUpdateRequest(BaseModel):
    permissions: List[str] = Field(..., description="Danh sách 22 capability keys được gán cho vai trò")
    routes: Optional[Dict[str, bool]] = Field(
        None,
        description="Tùy chọn map phân quyền route (route_key -> true/false) cập nhật đồng thời",
    )
    reason: Optional[str] = Field(None, max_length=500)


class RoleRoutesUpdateRequest(BaseModel):
    routes: Dict[str, bool] = Field(..., description="Map route_key -> cho phép truy cập (true/false)")
    reason: Optional[str] = Field(None, max_length=500)


class UserRouteOverridesUpdateRequest(BaseModel):
    overrides: Dict[str, Optional[str]] = Field(
        default_factory=dict,
        description="Map route_key -> 'ALLOW' | 'DENY' | 'INHERIT'/null",
    )
    reason: Optional[str] = Field(None, max_length=500)


@router.get(
    "/summary",
    response_model=APIResponse[Dict[str, int]],
    summary="Thống kê KPI nhân sự & phân quyền RBAC v2",
)
async def get_users_summary(
    ctx: EffectiveAuthContext = Depends(require_permission("users.view")),
    db: AsyncSession = Depends(get_db),
):
    summary = await authz_service.get_users_summary(db)
    return APIResponse.ok(data=summary, message="Lấy thống kê nhân sự thành công.")


@router.get(
    "/roles",
    response_model=APIResponse[Dict[str, Any]],
    summary="Danh sách vai trò RBAC v2 và ma trận 22 capability",
)
async def list_rbac_roles(
    ctx: EffectiveAuthContext = Depends(require_permission("users.view")),
    db: AsyncSession = Depends(get_db),
):
    data = await authz_service.list_roles_with_permissions(db)
    return APIResponse.ok(data=data, message="Lấy danh sách vai trò và ma trận quyền thành công.")


@router.put(
    "/roles/{role_code}/permissions",
    response_model=APIResponse[Dict[str, Any]],
    summary="Cập nhật quyền hạn vận hành cho Vai trò (Chỉ SUPER_ADMIN)",
)
async def update_role_permissions(
    role_code: str,
    payload: RolePermissionsUpdateRequest,
    request: Request,
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    ctx = await authz_service.resolve_context(current_admin, db)
    ip_addr, ua = get_client_ip_and_ua(request)
    res = await authz_service.update_role_permissions(
        db,
        actor_ctx=ctx,
        role_code=role_code,
        permissions=payload.permissions,
        routes=payload.routes,
        reason=payload.reason,
        ip_address=ip_addr,
        user_agent=ua,
    )
    return APIResponse.ok(
        data=res,
        message=f"Đã cập nhật ma trận quyền cho vai trò {res['role_code']}.",
    )


@router.put(
    "/roles/{role_code}/routes",
    response_model=APIResponse[Dict[str, Any]],
    summary="Cập nhật phân quyền các trang/route cho Vai trò (Chỉ SUPER_ADMIN)",
)
async def update_role_routes(
    role_code: str,
    payload: RoleRoutesUpdateRequest,
    request: Request,
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    ctx = await authz_service.resolve_context(current_admin, db)
    ip_addr, ua = get_client_ip_and_ua(request)
    res = await authz_service.update_role_routes(
        db,
        actor_ctx=ctx,
        role_code=role_code,
        routes=payload.routes,
        reason=payload.reason,
        ip_address=ip_addr,
        user_agent=ua,
    )
    return APIResponse.ok(
        data=res,
        message=f"Đã cập nhật phân quyền route cho vai trò {res['role_code']}.",
    )


@router.get(
    "/rbac-audit-logs",
    response_model=APIResponse[Dict[str, Any]],
    summary="Nhật ký kiểm toán phân quyền RBAC v2",
)
async def list_rbac_audit_logs(
    target_type: Optional[str] = Query(None, description="USER | ROLE | BULK"),
    action: Optional[str] = Query(None, description="Mã hành động"),
    search: Optional[str] = Query(None, description="Tìm theo actor, target, action, lý do"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    ctx: EffectiveAuthContext = Depends(require_permission("users.view")),
    db: AsyncSession = Depends(get_db),
):
    rows, total = await authz_service.list_rbac_audit_logs(
        db,
        target_type=target_type,
        action=action,
        search=search,
        page=page,
        page_size=page_size,
    )
    items = [
        {
            "id": str(r.id),
            "actor_user_id": r.actor_user_id,
            "actor_username": r.actor_username,
            "target_type": r.target_type,
            "target_id": r.target_id,
            "target_label": r.target_label,
            "action": r.action,
            "before_json": r.before_json,
            "after_json": r.after_json,
            "reason": r.reason,
            "ip_address": r.ip_address,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    return APIResponse.ok(
        data={
            "items": items,
            "meta": PaginationMeta.create(page=page, page_size=min(page_size, 100), total_items=total).model_dump(),
            "total": total,
        },
        message="Lấy nhật ký phân quyền RBAC thành công.",
    )


@router.get(
    "/rbac-audit-logs/export",
    summary="Xuất CSV nhật ký kiểm toán phân quyền RBAC v2",
)
async def export_rbac_audit_logs(
    target_type: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    ctx: EffectiveAuthContext = Depends(require_permission("users.view")),
    db: AsyncSession = Depends(get_db),
):
    csv_text = await authz_service.export_rbac_audit_logs_csv(
        db,
        target_type=target_type,
        action=action,
        search=search,
    )
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": "attachment; filename=naman_rbac_audit_logs.csv",
        },
    )


@router.get(
    "",
    response_model=APIResponse[PaginatedResponse[UserResponse]],
    summary="Danh sách người dùng hệ thống",
    description="Tra cứu danh sách nhân viên/quản trị viên với bộ lọc vai trò, phạm vi chi nhánh, nguồn xác thực.",
)
async def list_users(
    role: Optional[str] = Query(None, description="Lọc theo vai trò legacy"),
    role_code: Optional[str] = Query(None, description="Lọc theo mã vai trò RBAC v2"),
    store_id: Optional[str] = Query(None, description="Lọc theo mã ID chi nhánh"),
    store_code: Optional[str] = Query(None, description="Lọc theo mã chi nhánh (10001, 10004...)"),
    store_scope: Optional[str] = Query(None, description="ALL_STORES | SELECTED_STORES | UNASSIGNED"),
    auth_source: Optional[str] = Query(None, description="POPPIES_SYNCED | LOCAL"),
    needs_scope_review: Optional[bool] = Query(None, description="Lọc tài khoản cần rà soát scope"),
    portal_disabled: Optional[bool] = Query(None, description="Lọc tài khoản bị chặn Portal"),
    search: Optional[str] = Query(None, description="Tìm theo tên, username, email, SĐT"),
    is_active: Optional[bool] = Query(None, description="Lọc theo trạng thái hoạt động"),
    page: int = Query(1, ge=1, description="Trang hiện tại"),
    page_size: int = Query(50, ge=1, le=100, description="Số lượng bản ghi mỗi trang"),
    ctx: EffectiveAuthContext = Depends(require_permission("users.view")),
    db: AsyncSession = Depends(get_db),
):
    has_v2_filters = any(
        v is not None
        for v in (role_code, store_scope, auth_source, needs_scope_review, portal_disabled)
    )
    if not has_v2_filters and (role is None or role in {r.value for r in UserRole}):
        users, total = await auth_service.list_users(
            db=db,
            role=role,
            store_id=store_id,
            store_code=store_code,
            search=search,
            is_active=is_active,
            page=page,
            page_size=page_size,
        )
    else:
        stmt = select(User).options(
            selectinload(User.store),
            selectinload(User.rbac_role),
            selectinload(User.assigned_stores),
        )
        filters = []
        if role_code:
            rc = role_code.strip().upper()
            filters.append(
                or_(
                    User.rbac_role.has(Role.code == rc),
                    User.role == rc,
                )
            )
        elif role:
            filters.append(User.role == role.strip().upper())
        if store_id:
            filters.append(
                or_(
                    User.store_id == store_id,
                    User.assigned_stores.any(UserStore.store_id == store_id),
                )
            )
        if store_code:
            filters.append(
                or_(
                    User.store.has(Store.code == store_code),
                    User.assigned_stores.any(UserStore.store.has(Store.code == store_code)),
                )
            )
        if store_scope:
            filters.append(User.store_scope == store_scope.strip().upper())
        if auth_source:
            filters.append(User.auth_source == auth_source.strip().upper())
        if needs_scope_review is not None:
            filters.append(User.needs_scope_review.is_(bool(needs_scope_review)))
        if portal_disabled is not None:
            filters.append(User.portal_disabled.is_(bool(portal_disabled)))
        if is_active is not None:
            filters.append(User.is_active.is_(bool(is_active)))
        if search and search.strip():
            kw = f"%{search.strip()}%"
            filters.append(
                or_(
                    User.username.ilike(kw),
                    User.full_name.ilike(kw),
                    User.email.ilike(kw),
                    User.phone_number.ilike(kw),
                )
            )
        if filters:
            stmt = stmt.where(*filters)
        total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0)
        rows = (
            await db.execute(
                stmt.order_by(desc(User.created_at)).offset((page - 1) * page_size).limit(page_size)
            )
        ).scalars().all()
        users = list(rows)

    user_responses = [UserResponse.model_validate(u) for u in users]
    paginated_data = PaginatedResponse(
        items=user_responses,
        meta=PaginationMeta.create(page=page, page_size=page_size, total_items=total),
    )

    return APIResponse.ok(
        data=paginated_data,
        message="Lấy danh sách người dùng thành công.",
    )


async def _call_auth_service(fn, **kwargs):
    """Pass commit=False when supported by auth_service so caller owns the atomic transaction."""
    try:
        if "commit" in inspect.signature(fn).parameters:
            kwargs["commit"] = False
    except (TypeError, ValueError):
        pass
    return await fn(**kwargs)


@router.post(
    "",
    response_model=APIResponse[UserResponse],
    summary="Tạo người dùng mới (LOCAL)",
    description="Tạo tài khoản LOCAL mới (Chỉ SUPER_ADMIN).",
)
async def create_user(
    payload: UserCreate,
    request: Request,
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    resolved_store_ids: List[str] = []
    resolved_primary_id: Optional[str] = None
    resolved_scope: Optional[str] = None

    if isinstance(db, AsyncSession):
        await ensure_rbac_seeded(db)
        requested_role_code = getattr(payload, "role_code", None)
        if requested_role_code:
            target_role_code = str(requested_role_code).strip().upper()
        else:
            role_val = payload.role.value if hasattr(payload.role, "value") else str(payload.role)
            target_role_code = (
                map_legacy_role_to_v2_code(
                    role_val,
                    store_id=payload.store_id,
                    is_superuser=(role_val.upper() == UserRole.SUPER_ADMIN.value),
                )
                or "STORE_STAFF"
            )
        new_role, _ = await authz_service._load_role_and_perms(db, target_role_code)
        if not new_role.is_active:
            raise BadRequestError(
                f"Vai trò '{new_role.code}' hiện chưa được kích hoạt trong giai đoạn này."
            )

        if payload.store_ids is not None:
            raw_keys = [str(k).strip() for k in payload.store_ids if str(k or "").strip()]
        elif payload.store_id:
            raw_keys = [str(payload.store_id).strip()]
        else:
            raw_keys = []

        if raw_keys:
            store_map = await authz_service._resolve_valid_stores(db, raw_keys)
            resolved_store_ids = list(dict.fromkeys(str(store_map[k].id) for k in raw_keys))

        max_stores = int(getattr(settings, "RBAC_MAX_STORES_PER_USER", 1) or 1)
        if len(resolved_store_ids) > max_stores:
            raise BadRequestError(
                f"Ở giai đoạn hiện tại, mỗi tài khoản chỉ được gán tối đa {max_stores} chi nhánh."
            )

        if payload.primary_store_id:
            p_key = str(payload.primary_store_id).strip()
            p_map = await authz_service._resolve_valid_stores(db, [p_key])
            resolved_primary_id = str(p_map[p_key].id)
            if resolved_primary_id not in resolved_store_ids:
                raise BadRequestError("primary_store_id phải nằm trong danh sách store_ids được gán.")
        elif resolved_store_ids:
            resolved_primary_id = resolved_store_ids[0]

        if payload.store_scope is not None:
            resolved_scope = payload.store_scope.strip().upper()
        elif "ALL_STORES" in (new_role.allowed_scopes or []):
            resolved_scope = "ALL_STORES"
        elif resolved_store_ids:
            resolved_scope = "SELECTED_STORES"
        else:
            resolved_scope = "UNASSIGNED"

        authz_service._validate_scope_role_compatibility(new_role, resolved_scope, resolved_store_ids)

        payload.role_code = new_role.code
        payload.store_scope = resolved_scope
        if resolved_scope == "SELECTED_STORES" and resolved_primary_id:
            payload.store_id = resolved_primary_id
            payload.store_ids = resolved_store_ids
            payload.primary_store_id = resolved_primary_id
        else:
            payload.store_id = None
            payload.store_ids = []
            payload.primary_store_id = None
    elif payload.store_ids is not None:
        max_stores = int(getattr(settings, "RBAC_MAX_STORES_PER_USER", 1) or 1)
        if len(payload.store_ids) > max_stores:
            raise BadRequestError(
                f"Ở giai đoạn hiện tại, mỗi tài khoản chỉ được gán tối đa {max_stores} chi nhánh."
            )
        if not payload.store_id and payload.store_ids:
            payload.store_id = payload.primary_store_id or payload.store_ids[0]

    user = await _call_auth_service(
        auth_service.create_user,
        db=db,
        user_in=payload,
        actor_user=current_admin,
    )
    if isinstance(db, AsyncSession):
        if resolved_scope != "SELECTED_STORES":
            user.store_id = None
            user.store_scope = resolved_scope or getattr(user, "store_scope", "UNASSIGNED")
            await db.execute(delete(UserStore).where(UserStore.user_id == user.id))
        elif len(resolved_store_ids) > 1 or (
            resolved_primary_id and str(getattr(user, "store_id", "")) != resolved_primary_id
        ):
            user.store_id = resolved_primary_id
            user.store_scope = "SELECTED_STORES"
            await db.execute(delete(UserStore).where(UserStore.user_id == user.id))
            await db.flush()
            for sid in resolved_store_ids:
                db.add(
                    UserStore(
                        user_id=user.id,
                        store_id=sid,
                        is_primary=(sid == resolved_primary_id),
                        created_by=current_admin.id,
                    )
                )

        ip_addr, ua = get_client_ip_and_ua(request)
        actor_ctx = await authz_service.resolve_context(current_admin, db)
        await authz_service.record_rbac_audit(
            db,
            actor_ctx=actor_ctx,
            target_type="USER",
            target_id=str(user.id),
            target_label=user.username,
            action="USER_CREATED",
            after_json={
                "role": user.role,
                "role_code": payload.role_code,
                "store_scope": getattr(user, "store_scope", "UNASSIGNED"),
                "store_id": user.store_id,
                "store_ids": resolved_store_ids,
                "auth_source": getattr(user, "auth_source", "LOCAL"),
            },
            ip_address=ip_addr,
            user_agent=ua,
        )
        await db.commit()
        user = (
            await db.execute(
                select(User)
                .options(selectinload(User.store), selectinload(User.rbac_role), selectinload(User.assigned_stores))
                .where(User.id == user.id)
            )
        ).scalar_one()
    return APIResponse.ok(
        data=UserResponse.model_validate(user),
        message=f"Đã tạo người dùng '{user.username}' thành công.",
    )


@router.get(
    "/quick-order-permissions",
    response_model=APIResponse[Dict[str, Any]],
    summary="Cấu hình phân quyền theo Role cho tính năng Tạo đơn nhanh",
)
async def get_quick_order_role_permissions(
    ctx: EffectiveAuthContext = Depends(require_permission("users.view")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.customer_service import haravan_customer_service
    from app.services.quick_order_service import ALL_CONFIGURABLE_ROLES, quick_order_service

    allowed = await quick_order_service.get_allowed_roles(db)
    sync_status = await haravan_customer_service.get_sync_status(db)
    return APIResponse.ok(
        data={
            "allowed_roles": allowed,
            "all_roles": list(ALL_CONFIGURABLE_ROLES),
            "customer_sync": sync_status,
        },
        message="Lấy cấu hình phân quyền Tạo đơn nhanh thành công.",
    )


@router.patch(
    "/quick-order-permissions",
    response_model=APIResponse[Dict[str, Any]],
    summary="Cập nhật danh sách Role được phép Tạo đơn nhanh",
)
async def update_quick_order_role_permissions(
    payload: QuickOrderPermissionsUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("users.manage")),
    db: AsyncSession = Depends(get_db),
):
    from app.services.quick_order_service import ALL_CONFIGURABLE_ROLES, quick_order_service

    ip_address, user_agent = get_client_ip_and_ua(request)
    updated = await quick_order_service.update_allowed_roles(
        db,
        payload.allowed_roles,
        updated_by=current_user.username,
        actor_user_id=current_user.id,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return APIResponse.ok(
        data={
            "allowed_roles": updated,
            "all_roles": list(ALL_CONFIGURABLE_ROLES),
        },
        message="Đã cập nhật phân quyền Tạo đơn nhanh theo vai trò thành công.",
    )


@router.post(
    "/seed-sample-staff",
    response_model=APIResponse[dict],
    summary="Khởi tạo tài khoản nhân sự mẫu cho 4 chi nhánh",
)
async def seed_sample_staff(
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    if settings.ENVIRONMENT.lower() == "production" and not settings.DEBUG:
        raise ForbiddenError("Endpoint khởi tạo tài khoản mẫu bị vô hiệu hóa trong môi trường Production.")
    created = await auth_service.seed_branch_staff_users(db=db)
    return APIResponse.ok(
        data={"created_accounts": created, "count": len(created)},
        message=f"Đã khởi tạo {len(created)} tài khoản nhân sự chi nhánh.",
    )


@router.get(
    "/security-logs",
    response_model=APIResponse[List[AuditSecurityLogResponse]],
    summary="Nhật ký kiểm toán bảo mật (Security Audit Logs)",
)
async def list_security_logs(
    user_id: Optional[str] = Query(None, description="Lọc theo mã người dùng"),
    event_type: Optional[str] = Query(None, description="Lọc theo loại sự kiện"),
    limit: int = Query(100, ge=1, le=500, description="Số lượng nhật ký tối đa"),
    ctx: EffectiveAuthContext = Depends(require_permission("users.view")),
    db: AsyncSession = Depends(get_db),
):
    logs = await auth_service.list_security_logs(
        db=db,
        user_id=user_id,
        event_type=event_type,
        limit=limit,
    )
    log_responses = [AuditSecurityLogResponse.model_validate(l) for l in logs]
    return APIResponse.ok(
        data=log_responses,
        message="Lấy nhật ký kiểm toán bảo mật thành công.",
    )


@router.get(
    "/sync-poppies/status",
    response_model=APIResponse[Dict[str, Any]],
    summary="Trạng thái đồng bộ người dùng từ Poppies ERP",
)
async def get_poppies_user_sync_status(
    ctx: EffectiveAuthContext = Depends(require_permission("users.view")),
    db: AsyncSession = Depends(get_db),
):
    status_data = await poppies_user_sync_service.get_status(db)
    return APIResponse.ok(
        data=status_data,
        message="Lấy trạng thái đồng bộ người dùng từ Poppies thành công.",
    )


@router.post(
    "/sync-poppies",
    response_model=APIResponse[Dict[str, Any]],
    summary="Đồng bộ người dùng & mật khẩu (bcrypt) 1 chiều từ Poppies sang UMP",
)
async def trigger_poppies_user_sync(
    payload: PoppiesUserSyncRequest = PoppiesUserSyncRequest(),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("users.manage")),
    db: AsyncSession = Depends(get_db),
):
    if (payload.full_sync or payload.include_inactive_new) and not ctx.can("system.admin"):
        raise ForbiddenError(
            "Chỉ Quản trị viên hệ thống (system.admin) mới được phép chạy full_sync hoặc include_inactive_new."
        )
    result = await poppies_user_sync_service.sync_users(
        db,
        full_sync=payload.full_sync,
        dry_run=payload.dry_run,
        username=payload.username,
        include_inactive_new=payload.include_inactive_new,
        triggered_by=f"ADMIN:{current_user.username}",
    )
    if not result.get("success", True):
        return APIResponse.fail(
            message=str(result.get("reason") or "Chưa thể đồng bộ user từ Poppies."),
            error_code="POPPIES_USER_SYNC_NOT_CONFIGURED",
            data=result,
        )
    mode_tag = "Dry-Run" if result.get("dry_run") else "Live"
    return APIResponse.ok(
        data=result,
        message=(
            f"Đồng bộ User từ Poppies ({mode_tag}) hoàn tất: "
            f"tạo mới {result.get('created', 0)}, cập nhật {result.get('updated', 0)}, "
            f"đồng bộ mật khẩu {result.get('password_synced', 0)}, khóa {result.get('deactivated', 0)}."
        ),
    )


@router.post(
    "/bulk-assign-stores",
    response_model=APIResponse[Dict[str, Any]],
    summary="Gán chi nhánh hàng loạt cho nhân sự cấp chi nhánh",
)
async def bulk_assign_user_stores(
    payload: BulkAssignStoresRequest,
    request: Request,
    ctx: EffectiveAuthContext = Depends(require_permission("users.manage")),
    db: AsyncSession = Depends(get_db),
):
    ip_addr, ua = get_client_ip_and_ua(request)
    result = await authz_service.bulk_assign_stores(
        db,
        actor_ctx=ctx,
        user_ids=payload.user_ids,
        store_scope=payload.store_scope,
        store_ids=payload.store_ids,
        primary_store_id=payload.primary_store_id,
        clear_scope_review=payload.clear_scope_review,
        reason=payload.reason,
        ip_address=ip_addr,
        user_agent=ua,
    )
    return APIResponse.ok(
        data=result,
        message=f"Đã gán chi nhánh hàng loạt cho {result['updated_count']} tài khoản.",
    )


@router.get(
    "/{user_id}",
    response_model=APIResponse[UserResponse],
    summary="Chi tiết người dùng",
)
async def get_user_detail(
    user_id: str,
    ctx: EffectiveAuthContext = Depends(require_permission("users.view")),
    db: AsyncSession = Depends(get_db),
):
    user = await auth_service.get_user_by_id(db=db, user_id=user_id)
    return APIResponse.ok(
        data=UserResponse.model_validate(user),
        message="Lấy chi tiết người dùng thành công.",
    )


@router.put(
    "/{user_id}/stores",
    response_model=APIResponse[UserResponse],
    summary="Phân công phạm vi chi nhánh & vai trò cho người dùng",
)
async def assign_user_stores_endpoint(
    user_id: str,
    payload: UserStoresAssignRequest,
    request: Request,
    ctx: EffectiveAuthContext = Depends(require_permission("users.manage")),
    db: AsyncSession = Depends(get_db),
):
    ip_addr, ua = get_client_ip_and_ua(request)
    updated_user = await authz_service.assign_user_stores(
        db,
        actor_ctx=ctx,
        target_user_id=user_id,
        store_scope=payload.store_scope,
        store_ids=payload.store_ids,
        primary_store_id=payload.primary_store_id,
        role_code=payload.role_code,
        needs_scope_review=payload.needs_scope_review,
        assignment_note=payload.assignment_note,
        reason=payload.reason,
        ip_address=ip_addr,
        user_agent=ua,
    )
    return APIResponse.ok(
        data=UserResponse.model_validate(updated_user),
        message=f"Đã cập nhật phạm vi chi nhánh cho tài khoản '{updated_user.username}'.",
    )


@router.get(
    "/{user_id}/route-overrides",
    response_model=APIResponse[Dict[str, Any]],
    summary="Xem cấu hình ghi đè phân quyền route riêng của một tài khoản",
)
async def get_user_route_overrides_endpoint(
    user_id: str,
    ctx: EffectiveAuthContext = Depends(require_permission("users.view")),
    db: AsyncSession = Depends(get_db),
):
    data = await authz_service.get_user_route_overrides(db, target_user_id=user_id)
    return APIResponse.ok(data=data, message="Lấy phân quyền route riêng của tài khoản thành công.")


@router.put(
    "/{user_id}/route-overrides",
    response_model=APIResponse[Dict[str, Any]],
    summary="Cập nhật ghi đè phân quyền route riêng (ALLOW/DENY/INHERIT) cho một tài khoản",
)
async def update_user_route_overrides_endpoint(
    user_id: str,
    payload: UserRouteOverridesUpdateRequest,
    request: Request,
    ctx: EffectiveAuthContext = Depends(require_permission("users.manage")),
    db: AsyncSession = Depends(get_db),
):
    ip_addr, ua = get_client_ip_and_ua(request)
    res = await authz_service.update_user_route_overrides(
        db,
        actor_ctx=ctx,
        target_user_id=user_id,
        overrides=payload.overrides,
        reason=payload.reason,
        ip_address=ip_addr,
        user_agent=ua,
    )
    return APIResponse.ok(
        data=res,
        message=f"Đã cập nhật phân quyền route riêng cho tài khoản '{res['username']}'.",
    )


async def _enforce_user_mutation_invariants(
    db: AsyncSession,
    actor_ctx: EffectiveAuthContext,
    target_user_id: str,
    payload: UserUpdate,
) -> Tuple[User, EffectiveAuthContext, Dict[str, Any]]:
    """Pre-flight RBAC v2 checks (Strict Rank Dominance, Last-SUPER_ADMIN, Scope-Role compatibility)."""
    await ensure_rbac_seeded(db)
    target_user = (
        await db.execute(
            select(User)
            .options(
                selectinload(User.store),
                selectinload(User.rbac_role),
                selectinload(User.assigned_stores),
            )
            .where(User.id == target_user_id)
        )
    ).scalar_one_or_none()
    if target_user is None:
        raise NotFoundError("User", target_user_id)

    target_ctx = await authz_service.resolve_context(target_user, db)

    # Read persisted scope & UserStore assignments from DB (do NOT rely on runtime-masked target_ctx when portal_disabled=True)
    persisted_us_rows = (
        await db.execute(select(UserStore).where(UserStore.user_id == target_user.id))
    ).scalars().all()
    persisted_store_ids = [
        str(us.store_id) for us in persisted_us_rows if getattr(us, "store_id", None)
    ]
    if not persisted_store_ids and target_user.role_id is None and target_user.store_id:
        persisted_store_ids = [str(target_user.store_id)]
    persisted_primary_id = next(
        (
            str(us.store_id)
            for us in persisted_us_rows
            if getattr(us, "is_primary", False) and getattr(us, "store_id", None)
        ),
        persisted_store_ids[0]
        if persisted_store_ids
        else (str(target_user.store_id) if target_user.store_id else None),
    )
    persisted_scope = str(
        getattr(target_user, "store_scope", None)
        or ("SELECTED_STORES" if persisted_store_ids else "UNASSIGNED")
    ).upper()
    if persisted_scope not in ("ALL_STORES", "SELECTED_STORES", "UNASSIGNED"):
        persisted_scope = "SELECTED_STORES" if persisted_store_ids else "UNASSIGNED"

    # Resolve target new role
    incoming_role_code = payload.role_code
    if not incoming_role_code and payload.role:
        incoming_role_code = map_legacy_role_to_v2_code(
            str(payload.role),
            store_id=payload.store_id if "store_id" in payload.model_fields_set else target_user.store_id,
            is_superuser=(str(payload.role).upper() == "SUPER_ADMIN"),
        )
    effective_role_code = (incoming_role_code or target_ctx.role_code or "STORE_STAFF").strip().upper()
    if effective_role_code in ("READ_ONLY", "UNASSIGNED"):
        effective_role_code = "FINANCE_AUDITOR" if effective_role_code == "READ_ONLY" else "STORE_STAFF"

    new_role, new_role_perms = await authz_service._load_role_and_perms(db, effective_role_code)

    # Determine effective store_scope & store_ids
    if payload.store_ids is not None:
        raw_keys = [str(k).strip() for k in payload.store_ids if str(k or "").strip()]
        store_map = await authz_service._resolve_valid_stores(db, raw_keys)
        new_store_ids = list(dict.fromkeys(str(store_map[k].id) for k in raw_keys))
    elif "store_id" in payload.model_fields_set:
        if payload.store_id:
            s_key = str(payload.store_id).strip()
            store_map = await authz_service._resolve_valid_stores(db, [s_key])
            new_store_ids = [str(store_map[s_key].id)]
        else:
            new_store_ids = []
    else:
        new_store_ids = list(persisted_store_ids)

    resolved_primary_id: Optional[str] = None
    if payload.primary_store_id:
        p_key = str(payload.primary_store_id).strip()
        p_map = await authz_service._resolve_valid_stores(db, [p_key])
        resolved_primary_id = str(p_map[p_key].id)
        if resolved_primary_id not in new_store_ids:
            raise BadRequestError("primary_store_id phải nằm trong danh sách store_ids được gán.")
    elif new_store_ids:
        resolved_primary_id = (
            persisted_primary_id if persisted_primary_id in new_store_ids else new_store_ids[0]
        )

    if payload.store_scope is not None:
        new_store_scope = payload.store_scope.strip().upper()
        if (
            new_store_scope in ("ALL_STORES", "UNASSIGNED")
            and payload.store_ids is None
            and "store_id" not in payload.model_fields_set
        ):
            new_store_ids = []
            resolved_primary_id = None
    elif payload.store_ids is not None or "store_id" in payload.model_fields_set:
        if new_store_ids:
            new_store_scope = "SELECTED_STORES"
        elif "ALL_STORES" in (new_role.allowed_scopes or []):
            new_store_scope = "ALL_STORES"
        else:
            new_store_scope = "UNASSIGNED"
    elif incoming_role_code is not None and new_role.code != target_ctx.role_code:
        if "ALL_STORES" in (new_role.allowed_scopes or []):
            new_store_scope = "ALL_STORES"
            new_store_ids = []
            resolved_primary_id = None
        elif new_store_ids:
            new_store_scope = "SELECTED_STORES"
        else:
            new_store_scope = "UNASSIGNED"
    else:
        new_store_scope = persisted_scope
        if new_store_scope in ("ALL_STORES", "UNASSIGNED"):
            new_store_ids = []
            resolved_primary_id = None

    await authz_service.assert_actor_can_mutate_user(
        db,
        actor_ctx,
        target_ctx,
        new_role=new_role,
        new_role_perms=new_role_perms,
        new_store_scope=new_store_scope,
        new_store_ids=new_store_ids,
        new_is_active=payload.is_active,
        new_portal_disabled=payload.portal_disabled,
    )

    will_be_active = bool(target_user.is_active if payload.is_active is None else payload.is_active)
    will_be_portal_disabled = bool(
        getattr(target_user, "portal_disabled", False)
        if payload.portal_disabled is None
        else payload.portal_disabled
    )
    await authz_service.assert_not_last_super_admin(
        db,
        target_user=target_user,
        target_ctx=target_ctx,
        will_be_active=will_be_active,
        will_be_portal_disabled=will_be_portal_disabled,
        new_role_code=new_role.code,
    )

    before_snapshot = {
        "role_code": target_ctx.role_code,
        "store_scope": persisted_scope,
        "store_ids": sorted(persisted_store_ids),
        "is_active": target_ctx.is_active,
        "portal_disabled": target_ctx.portal_disabled,
    }
    meta = {
        "new_role": new_role,
        "new_store_scope": new_store_scope,
        "new_store_ids": new_store_ids,
        "resolved_primary_id": resolved_primary_id,
        "persisted_scope": persisted_scope,
        "persisted_store_ids": persisted_store_ids,
        "before_snapshot": before_snapshot,
    }
    return target_user, target_ctx, meta


@router.put(
    "/{user_id}",
    response_model=APIResponse[UserResponse],
    summary="Cập nhật người dùng",
)
async def update_user(
    user_id: str,
    payload: UserUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("users.manage")),
    db: AsyncSession = Depends(get_db),
):
    if user_id == current_user.id and (
        payload.is_active is False
        or payload.portal_disabled is True
        or (payload.role is not None and payload.role != UserRole.SUPER_ADMIN.value)
        or (payload.role_code is not None and payload.role_code != "SUPER_ADMIN")
    ):
        raise ForbiddenError("Không thể tự vô hiệu hóa hoặc tự hạ quyền tài khoản của chính mình.")

    pre_meta: Optional[Dict[str, Any]] = None
    target_ctx: Optional[EffectiveAuthContext] = None
    if isinstance(db, AsyncSession):
        _, target_ctx, pre_meta = await _enforce_user_mutation_invariants(db, ctx, user_id, payload)
        new_scope_pre = pre_meta["new_store_scope"]
        new_ids_pre = pre_meta["new_store_ids"]
        primary_pre = pre_meta["resolved_primary_id"]
        if new_scope_pre == "SELECTED_STORES" and new_ids_pre:
            payload.store_id = primary_pre or new_ids_pre[0]
            payload.store_scope = "SELECTED_STORES"
        elif new_scope_pre in ("ALL_STORES", "UNASSIGNED"):
            payload.store_id = None
            payload.store_scope = new_scope_pre
        elif payload.store_scope is None:
            payload.store_scope = new_scope_pre
        if payload.role_code is None:
            payload.role_code = pre_meta["new_role"].code

    user = await _call_auth_service(
        auth_service.update_user,
        db=db,
        user_id=user_id,
        user_in=payload,
        actor_user=current_user,
    )

    if isinstance(db, AsyncSession) and pre_meta is not None and target_ctx is not None:
        new_role: Role = pre_meta["new_role"]
        new_scope: str = pre_meta["new_store_scope"]
        new_store_ids: List[str] = pre_meta["new_store_ids"]
        resolved_primary_id: Optional[str] = pre_meta["resolved_primary_id"]
        persisted_scope: str = pre_meta["persisted_scope"]
        persisted_store_ids: List[str] = pre_meta["persisted_store_ids"]

        if new_scope == "UNASSIGNED" or new_scope == "ALL_STORES":
            user.store_id = None
            user.store_scope = new_scope
            await db.execute(delete(UserStore).where(UserStore.user_id == user.id))
        elif new_scope == "SELECTED_STORES":
            user.store_id = resolved_primary_id
            user.store_scope = "SELECTED_STORES"
            await db.execute(delete(UserStore).where(UserStore.user_id == user.id))
            await db.flush()
            for sid in new_store_ids:
                db.add(
                    UserStore(
                        user_id=user.id,
                        store_id=sid,
                        is_primary=(sid == resolved_primary_id),
                        created_by=current_user.id,
                    )
                )

        is_demotion = int(new_role.role_rank) < int(target_ctx.role_rank)
        is_scope_shrink = (
            (persisted_scope == "ALL_STORES" and new_scope != "ALL_STORES")
            or (new_scope == "UNASSIGNED" and persisted_scope != "UNASSIGNED")
            or bool(set(persisted_store_ids) - set(new_store_ids))
        )
        if is_demotion or is_scope_shrink or payload.portal_disabled is True or payload.is_active is False:
            await authz_service.kill_user_sessions(db, user)
        else:
            user.authz_version = int(getattr(user, "authz_version", 1) or 1) + 1

        ip_addr, ua = get_client_ip_and_ua(request)
        await authz_service.record_rbac_audit(
            db,
            actor_ctx=ctx,
            target_type="USER",
            target_id=str(user.id),
            target_label=user.username,
            action="USER_UPDATED",
            before_json=pre_meta["before_snapshot"],
            after_json={
                "role_code": new_role.code,
                "store_scope": new_scope,
                "store_ids": new_store_ids,
                "is_active": bool(user.is_active),
                "portal_disabled": bool(getattr(user, "portal_disabled", False)),
            },
            reason=payload.reason,
            ip_address=ip_addr,
            user_agent=ua,
        )
        await db.commit()
        user = (
            await db.execute(
                select(User)
                .options(selectinload(User.store), selectinload(User.rbac_role), selectinload(User.assigned_stores))
                .where(User.id == user.id)
            )
        ).scalar_one()

    return APIResponse.ok(
        data=UserResponse.model_validate(user),
        message=f"Đã cập nhật tài khoản '{user.username}' thành công.",
    )


@router.delete(
    "/{user_id}",
    response_model=APIResponse[dict],
    summary="Vô hiệu hóa người dùng",
    description="Đổi trạng thái tài khoản sang không hoạt động (is_active=False cho LOCAL; 409 POPPIES_LIFECYCLE_MANAGED cho POPPIES_SYNCED).",
)
async def deactivate_user(
    user_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("users.manage")),
    db: AsyncSession = Depends(get_db),
):
    if user_id == current_user.id:
        raise ForbiddenError("Không thể tự vô hiệu hóa tài khoản của chính mình.")

    before_snapshot: Optional[Dict[str, Any]] = None
    if isinstance(db, AsyncSession):
        await ensure_rbac_seeded(db)
        target_user = (
            await db.execute(
                select(User)
                .options(selectinload(User.store), selectinload(User.rbac_role), selectinload(User.assigned_stores))
                .where(User.id == user_id)
            )
        ).scalar_one_or_none()
        if target_user is not None:
            target_ctx = await authz_service.resolve_context(target_user, db)
            if not ctx.can("system.admin") and ctx.role_rank <= target_ctx.role_rank:
                raise ForbiddenError(
                    f"Không đủ thứ bậc để vô hiệu hóa tài khoản '{target_user.username}' ({target_ctx.role_code})."
                )
            await authz_service.assert_not_last_super_admin(
                db,
                target_user=target_user,
                target_ctx=target_ctx,
                will_be_active=False,
                will_be_portal_disabled=True,
                new_role_code=target_ctx.role_code,
            )
            before_snapshot = {
                "role_code": target_ctx.role_code,
                "is_active": target_ctx.is_active,
                "portal_disabled": target_ctx.portal_disabled,
            }

    deactivated = await _call_auth_service(
        auth_service.update_user,
        db=db,
        user_id=user_id,
        user_in=UserUpdate(is_active=False),
        actor_user=current_user,
    )

    if isinstance(db, AsyncSession) and before_snapshot is not None:
        ip_addr, ua = get_client_ip_and_ua(request)
        await authz_service.record_rbac_audit(
            db,
            actor_ctx=ctx,
            target_type="USER",
            target_id=str(deactivated.id),
            target_label=deactivated.username,
            action="USER_DEACTIVATED",
            before_json=before_snapshot,
            after_json={"is_active": False, "portal_disabled": bool(getattr(deactivated, "portal_disabled", False))},
            ip_address=ip_addr,
            user_agent=ua,
        )
        await db.commit()

    return APIResponse.ok(
        data={"deactivated": True},
        message="Đã vô hiệu hóa tài khoản người dùng thành công.",
    )
