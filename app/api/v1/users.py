import logging
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_client_ip_and_ua, require_super_admin
from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import ForbiddenError
from app.core.responses import APIResponse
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
from app.services.poppies_user_sync_service import poppies_user_sync_service

router = APIRouter(prefix="/users", tags=["Core - User Management & RBAC"])
logger = logging.getLogger("naman_portal.users")
settings = get_settings()


class PoppiesUserSyncRequest(BaseModel):
    full_sync: bool = False
    dry_run: bool = False
    username: Optional[str] = None
    include_inactive_new: bool = False


@router.get(
    "",
    response_model=APIResponse[PaginatedResponse[UserResponse]],
    summary="Danh sách người dùng hệ thống",
    description="Tra cứu danh sách nhân viên/quản trị viên với bộ lọc vai trò, chi nhánh (Chỉ SuperAdmin).",
)
async def list_users(
    role: Optional[UserRole] = Query(None, description="Lọc theo vai trò"),
    store_id: Optional[str] = Query(None, description="Lọc theo mã ID chi nhánh"),
    store_code: Optional[str] = Query(None, description="Lọc theo mã chi nhánh (10001, 10004...)"),
    search: Optional[str] = Query(None, description="Tìm theo tên, username, email, SĐT"),
    is_active: Optional[bool] = Query(None, description="Lọc theo trạng thái hoạt động"),
    page: int = Query(1, ge=1, description="Trang hiện tại"),
    page_size: int = Query(50, ge=1, le=100, description="Số lượng bản ghi mỗi trang"),
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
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
    user_responses = [UserResponse.model_validate(u) for u in users]
    paginated_data = PaginatedResponse(
        items=user_responses,
        meta=PaginationMeta.create(page=page, page_size=page_size, total_items=total),
    )

    return APIResponse.ok(
        data=paginated_data,
        message="Lấy danh sách người dùng thành công."
    )


@router.post(
    "",
    response_model=APIResponse[UserResponse],
    summary="Tạo người dùng mới",
    description="Tạo tài khoản người dùng hoặc nhân viên chi nhánh mới (Chỉ SuperAdmin).",
)
async def create_user(
    payload: UserCreate,
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    user = await auth_service.create_user(db=db, user_in=payload, actor_user=current_admin)
    return APIResponse.ok(
        data=UserResponse.model_validate(user),
        message=f"Đã tạo người dùng '{user.username}' thành công."
    )


@router.get(
    "/quick-order-permissions",
    response_model=APIResponse[Dict[str, Any]],
    summary="Cấu hình phân quyền theo Role cho tính năng Tạo đơn nhanh",
    description="Xem danh sách vai trò được phép hiển thị và dùng nút Tạo đơn nhanh tại /admin/orders (Chỉ SuperAdmin).",
)
async def get_quick_order_role_permissions(
    current_admin: User = Depends(require_super_admin),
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
    description="Cho phép SuperAdmin bật/tắt quyền dùng nút Tạo đơn nhanh cho từng Role (SUPER_ADMIN luôn bật).",
)
async def update_quick_order_role_permissions(
    payload: QuickOrderPermissionsUpdateRequest,
    request: Request,
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    from app.services.quick_order_service import ALL_CONFIGURABLE_ROLES, quick_order_service

    ip_address, user_agent = get_client_ip_and_ua(request)
    updated = await quick_order_service.update_allowed_roles(
        db,
        payload.allowed_roles,
        updated_by=current_admin.username,
        actor_user_id=current_admin.id,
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
    description="Tự động tạo các tài khoản Cửa hàng trưởng và Nhân viên cho 4 siêu thị Nam An Market nếu chưa tồn tại (Chỉ SuperAdmin).",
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
        message=f"Đã khởi tạo {len(created)} tài khoản nhân sự chi nhánh."
    )


@router.get(
    "/security-logs",
    response_model=APIResponse[List[AuditSecurityLogResponse]],
    summary="Nhật ký kiểm toán bảo mật (Security Audit Logs)",
    description="Xem các sự kiện đăng nhập, đăng xuất, khóa tài khoản, đổi mật khẩu và cảnh báo bảo mật (Chỉ SuperAdmin).",
)
async def list_security_logs(
    user_id: Optional[str] = Query(None, description="Lọc theo mã người dùng"),
    event_type: Optional[str] = Query(None, description="Lọc theo loại sự kiện"),
    limit: int = Query(100, ge=1, le=500, description="Số lượng nhật ký tối đa"),
    current_admin: User = Depends(require_super_admin),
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
        message="Lấy nhật ký kiểm toán bảo mật thành công."
    )


@router.get(
    "/sync-poppies/status",
    response_model=APIResponse[Dict[str, Any]],
    summary="Trạng thái đồng bộ người dùng từ Poppies ERP",
    description="Kiểm tra trạng thái cấu hình UMP_USER_SYNC_API_KEY, watermark và lần đồng bộ gần nhất từ Poppies.",
)
async def get_poppies_user_sync_status(
    current_admin: User = Depends(require_super_admin),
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
    description=(
        "Kéo danh sách tài khoản từ Poppies (`GET /api/v1/ump/users`) theo `LOWER(username)`, "
        "cập nhật mật khẩu bcrypt & trạng thái hoạt động, đồng thời giữ nguyên role và chi nhánh đã phân quyền trên UMP."
    ),
)
async def trigger_poppies_user_sync(
    payload: PoppiesUserSyncRequest = PoppiesUserSyncRequest(),
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await poppies_user_sync_service.sync_users(
        db,
        full_sync=payload.full_sync,
        dry_run=payload.dry_run,
        username=payload.username,
        include_inactive_new=payload.include_inactive_new,
        triggered_by=f"ADMIN:{current_admin.username}",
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


@router.get(
    "/{user_id}",
    response_model=APIResponse[UserResponse],
    summary="Chi tiết người dùng",
    description="Lấy thông tin chi tiết một tài khoản người dùng theo ID.",
)
async def get_user_detail(
    user_id: str,
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    user = await auth_service.get_user_by_id(db=db, user_id=user_id)
    return APIResponse.ok(
        data=UserResponse.model_validate(user),
        message="Lấy chi tiết người dùng thành công."
    )


@router.put(
    "/{user_id}",
    response_model=APIResponse[UserResponse],
    summary="Cập nhật người dùng",
    description="Cập nhật vai trò, chi nhánh, trạng thái hoạt động hoặc đặt lại mật khẩu cho người dùng.",
)
async def update_user(
    user_id: str,
    payload: UserUpdate,
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    if user_id == current_admin.id and (
        payload.is_active is False
        or (payload.role is not None and payload.role != UserRole.SUPER_ADMIN)
    ):
        raise ForbiddenError("Không thể tự vô hiệu hóa hoặc tự hạ quyền tài khoản của chính mình.")
    user = await auth_service.update_user(
        db=db,
        user_id=user_id,
        user_in=payload,
        actor_user=current_admin,
    )
    return APIResponse.ok(
        data=UserResponse.model_validate(user),
        message=f"Đã cập nhật tài khoản '{user.username}' thành công."
    )


@router.delete(
    "/{user_id}",
    response_model=APIResponse[dict],
    summary="Vô hiệu hóa người dùng",
    description="Đổi trạng thái tài khoản sang không hoạt động (is_active=False).",
)
async def deactivate_user(
    user_id: str,
    current_admin: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    if user_id == current_admin.id:
        raise ForbiddenError("Không thể tự vô hiệu hóa tài khoản của chính mình.")
    await auth_service.update_user(
        db=db,
        user_id=user_id,
        user_in=UserUpdate(is_active=False),
        actor_user=current_admin,
    )
    return APIResponse.ok(
        data={"deactivated": True},
        message="Đã vô hiệu hóa tài khoản người dùng thành công."
    )
