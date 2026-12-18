from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_super_admin
from app.core.database import get_db
from app.core.responses import APIResponse
from app.models.user import User
from app.modules.haravan.client import HaravanAPIError
from app.modules.haravan.decoy_service import haravan_decoy_service

router = APIRouter(
    prefix="/haravan/decoy",
    tags=["Haravan Anti-Leak Decoy (SuperAdmin)"],
)


class HaravanDecoySettingsUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    dry_run: Optional[bool] = None
    daily_target: Optional[int] = Field(None, ge=1, le=1000)
    cancel_delay_hours: Optional[int] = Field(None, ge=12, le=72)
    cancel_mode: Optional[str] = Field(None, description="ROLLING_24H hoặc NEXT_DAY_ICT")
    owned_phone_pool: Optional[List[str]] = Field(
        None, description="Ghi đè danh sách SĐT sở hữu dùng tạo đơn nhiễu"
    )
    append_phone_pool: Optional[List[str]] = Field(
        None, description="Bổ sung thêm SĐT vào danh sách hiện có"
    )
    reset_errors: bool = False


class HaravanDecoyTestOneRequest(BaseModel):
    dry_run: bool = True
    verify_inventory: bool = True


class HaravanDecoyCancelDueRequest(BaseModel):
    max_batch: int = Field(10, ge=1, le=50)
    force_haravan_order_id: Optional[str] = None


class HaravanDecoyEmergencyStopRequest(BaseModel):
    reason: str = "SuperAdmin emergency stop"


@router.get("/status")
async def get_haravan_decoy_status(
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Lấy cấu hình và thống kê tiến độ tạo/hủy đơn nhiễu Haravan."""
    data = await haravan_decoy_service.get_status_summary(db)
    return APIResponse.ok(data=data, message="Lấy trạng thái Haravan Anti-Leak Decoy thành công.")


@router.patch("/settings")
async def update_haravan_decoy_settings(
    payload: HaravanDecoySettingsUpdateRequest,
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Cập nhật pool SĐT sở hữu, mục tiêu 1.000 đơn/ngày, chế độ Dry-Run/Live và bật/tắt worker."""
    try:
        setting = await haravan_decoy_service.update_settings(
            db,
            enabled=payload.enabled,
            dry_run=payload.dry_run,
            daily_target=payload.daily_target,
            cancel_delay_hours=payload.cancel_delay_hours,
            cancel_mode=payload.cancel_mode,
            owned_phone_pool=payload.owned_phone_pool,
            append_phone_pool=payload.append_phone_pool,
            reset_errors=payload.reset_errors,
            updated_by=current_user.username,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return APIResponse.ok(
        data=haravan_decoy_service.serialize_settings(setting),
        message="Đã cập nhật cấu hình Haravan Anti-Leak Decoy.",
    )


@router.post("/emergency-stop")
async def emergency_stop_haravan_decoy(
    payload: HaravanDecoyEmergencyStopRequest = HaravanDecoyEmergencyStopRequest(),
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Tắt khẩn cấp luồng tạo đơn nhiễu ngay lập tức."""
    setting = await haravan_decoy_service.emergency_stop(
        db, reason=payload.reason, updated_by=current_user.username
    )
    return APIResponse.ok(
        data=haravan_decoy_service.serialize_settings(setting),
        message="Đã dừng khẩn cấp Haravan Anti-Leak Decoy.",
    )


@router.get("/audit-webhooks")
async def audit_haravan_webhooks(
    current_user: User = Depends(require_super_admin),
):
    """Kiểm toán toàn bộ Webhook đang đăng ký trên shop Haravan để rà soát nguồn leak & App thứ 3."""
    try:
        report = await haravan_decoy_service.audit_haravan_webhooks()
    except HaravanAPIError as exc:
        raise HTTPException(
            status_code=exc.status_code if 400 <= exc.status_code < 600 else 502,
            detail=f"Haravan API lỗi khi đọc webhooks: {exc.message}",
        ) from exc
    return APIResponse.ok(data=report, message="Hoàn tất kiểm toán danh sách Webhook Haravan.")


@router.post("/test-one")
async def test_one_haravan_decoy_order(
    payload: HaravanDecoyTestOneRequest = HaravanDecoyTestOneRequest(),
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Chạy thử 1 đơn (Dry-Run xem payload mẫu hoặc Canary live có xác minh 0-delta tồn kho Haravan)."""
    try:
        result = await haravan_decoy_service.create_one_decoy_order(
            db,
            dry_run=payload.dry_run,
            verify_inventory=payload.verify_inventory,
            actor=f"manual:{current_user.username}",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HaravanAPIError as exc:
        raise HTTPException(
            status_code=exc.status_code if 400 <= exc.status_code < 600 else 502,
            detail=f"Haravan API lỗi khi tạo đơn test: {exc.message}",
        ) from exc
    return APIResponse.ok(
        data=result,
        message=result.get("message") or "Đã chạy thử 1 đơn nhiễu Haravan.",
    )


@router.post("/cancel-due")
async def cancel_due_haravan_decoy_orders(
    payload: HaravanDecoyCancelDueRequest = HaravanDecoyCancelDueRequest(),
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Hủy trên Haravan các đơn nhiễu đã đến hạn +24h (hoặc hủy ngay 1 haravan_order_id chỉ định)."""
    result = await haravan_decoy_service.cancel_due_decoy_orders(
        db,
        max_batch=payload.max_batch,
        force_haravan_order_id=payload.force_haravan_order_id,
    )
    return APIResponse.ok(
        data=result,
        message=f"Đã xử lý hủy {result['cancelled']}/{result['checked']} đơn nhiễu trên Haravan.",
    )


@router.get("/orders")
async def list_haravan_decoy_orders(
    status: Optional[str] = Query(None, description="CREATED | CANCELLED_ON_HARAVAN | CANCEL_FAILED"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Xem danh sách nhật ký các đơn nhiễu đã tạo/hẹn hủy/đã hủy trên Haravan."""
    data = await haravan_decoy_service.list_decoy_orders(
        db, status=status, page=page, page_size=page_size
    )
    return APIResponse.ok(data=data, message="Lấy danh sách đơn nhiễu thành công.")
