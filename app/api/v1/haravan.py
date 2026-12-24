import asyncio
import logging
from typing import Any, Dict, List, Literal, Optional
import io
import os
import re
import urllib.parse
from fastapi import APIRouter, Body, Depends, Header, Query, UploadFile, File, Form, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_auth_ctx,
    get_current_user,
    require_permission,
)
from app.core.database import get_db, pg_advisory_lock
from app.core.exceptions import ConflictError
from app.core.responses import APIResponse
from app.models.user import User
from app.modules.haravan.sync_worker import haravan_sync_worker
from app.schemas.quick_order import (
    CustomerSyncTriggerRequest,
    QuickOrderCreateRequest,
    QuickOrderUpdateRequest,
)
from app.services.arito_service import arito_service
from app.services.authz_service import EffectiveAuthContext
from app.services.file_service import file_service

router = APIRouter(prefix="/haravan", tags=["Haravan Omnichannel & Arito ERP"])
logger = logging.getLogger("naman_portal.haravan.api")


class RecommendStoreRequest(BaseModel):
    items: List[Dict[str, Any]] = Field(
        ...,
        description="Danh sách sản phẩm trong đơn hàng, ví dụ: [{'sku': '001020', 'quantity': 2}]",
    )


@router.get(
    "/status",
    response_model=APIResponse[Dict[str, Any]],
    summary="Trạng thái hệ thống đồng bộ Haravan",
    description="Xem tình trạng kết nối tới Haravan Omnichannel API và trạng thái background sync worker.",
)
async def get_haravan_status(
    ctx: EffectiveAuthContext = Depends(require_permission("channels.view", "orders.view")),
):
    conn_info = await haravan_sync_worker.client.check_connection()
    worker_info = haravan_sync_worker.get_status()
    data = {
        "connection": conn_info,
        "worker": worker_info,
    }
    return APIResponse.ok(
        data=data,
        message="Lấy trạng thái Haravan Omnichannel thành công.",
    )


@router.post(
    "/sync",
    response_model=APIResponse[Dict[str, Any]],
    summary="Kích hoạt đồng bộ đơn hàng Haravan thủ công",
    description="Kích hoạt lấy ngay các đơn hàng mới nhất (updated_at & created_at) hoặc kéo trực tiếp theo mã đơn từ Haravan API về PostgreSQL.",
)
async def trigger_haravan_sync(
    limit: Optional[int] = Query(50, ge=1, le=200, description="Số lượng đơn hàng cần đồng bộ"),
    order_code: Optional[str] = Query(None, max_length=100, description="Tùy chọn mã đơn cần kéo trực tiếp từ Haravan"),
    lookback_hours: int = Query(48, ge=1, le=168, description="Số giờ quét đơn mới theo created_at"),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.dispatch")),
    db: AsyncSession = Depends(get_db),
):
    if order_code and order_code.strip():
        result = await haravan_sync_worker.sync_order_by_code(order_code.strip(), db=db)
    else:
        result = await haravan_sync_worker.sync_once(
            limit=limit,
            include_created_sweep=True,
            created_lookback_hours=lookback_hours,
            bypass_fingerprint=True,
            db=db,
        )
    if not result.get("success"):
        return APIResponse.fail(
            message=result.get("error", "Lỗi trong quá trình đồng bộ đơn hàng."),
            error_code="HARAVAN_SYNC_ERROR",
        )
    return APIResponse.ok(
        data=result,
        message=f"Đồng bộ thành công {result.get('processed', 0)} đơn hàng từ Haravan.",
    )


@router.get(
    "/inventory-check",
    response_model=APIResponse[Dict[str, Any]],
    summary="Tra cứu tồn kho thực tế ERP (PostgreSQL CTTK)",
    description="Tra cứu số lượng tồn kho của danh sách SKU trên 5 kho/chi nhánh Nam An Market (10001, 10004, 10005, 10006, 10008).",
)
async def check_arito_inventory(
    skus: str = Query(..., max_length=5000, description="Danh sách SKU cách nhau bởi dấu phẩy, ví dụ: '001020,001021'"),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.dispatch")),
    db: AsyncSession = Depends(get_db),
):
    sku_list = [s.strip() for s in skus.split(",") if s.strip()][:200]
    stock_data = await arito_service.get_inventory_by_skus(sku_list, db=db)
    return APIResponse.ok(
        data=stock_data,
        message=f"Tra cứu tồn kho thành công cho {len(stock_data)} SKU.",
    )


@router.post(
    "/recommend-store",
    response_model=APIResponse[Dict[str, Any]],
    summary="Gợi ý chi nhánh tối ưu để phân tuyến đơn hàng",
    description="Phân tích tồn kho CTTK của các món trong đơn hàng và đề xuất chi nhánh có đủ hàng nhất để phân tuyến.",
)
async def recommend_store_for_order(
    payload: RecommendStoreRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("orders.dispatch")),
    db: AsyncSession = Depends(get_db),
):
    recommendation = await arito_service.recommend_best_store_for_order(payload.items, db=db)
    return APIResponse.ok(
        data=recommendation,
        message="Đề xuất chi nhánh phân tuyến thành công dựa trên tồn kho ERP.",
    )


@router.get(
    "/arito-status",
    response_model=APIResponse[Dict[str, Any]],
    summary="Kiểm tra trạng thái kho CTTK ERP (PostgreSQL)",
    description="Kiểm tra trạng thái bảng tồn kho store_inventories trong PostgreSQL và tổng số bản ghi.",
)
async def get_arito_status(
    ctx: EffectiveAuthContext = Depends(require_permission("system.view_health")),
    db: AsyncSession = Depends(get_db),
):
    status_info = await arito_service.check_connection(db=db)
    return APIResponse.ok(
        data=status_info,
        message=status_info.get("message", "Kiểm tra tồn kho ERP hoàn tất."),
    )


# ==============================================================================
# QUY TRÌNH PHÂN TUYẾN & XỬ LÝ ĐƠN HÀNG HARAVAN (FOLLOW 100% PMDONHANG)
# ==============================================================================

class AssignOrderRequest(BaseModel):
    store_code: str = Field(..., description="Mã chi nhánh: 10001, 10004, 10005, 10006, 10008")
    reason: str = Field(..., description="Lý do: Gần cửa hàng, Cửa hàng có sẵn hàng, Shipper gần nhất, Khách yêu cầu, Khác")
    note: str = Field("", description="Ghi chú phân tuyến bổ sung")


class ReassignOrderRequest(BaseModel):
    reason: str = Field(..., description="Lý do: Cửa hàng không có hàng, Cửa hàng quá tải, Địa chỉ quá xa, Khách yêu cầu, Khác")
    note: str = Field("", description="Ghi chú bổ sung")


class ShipOrderRequest(BaseModel):
    tracking_code: str = Field(..., description="Mã vận đơn giao hàng")
    carrier: str = Field("Nam An Market", description="Đơn vị vận chuyển: Nam An Market, Ahamove, GHN, Grab Express, Khác")
    note: Optional[str] = Field(None, description="Ghi chú vận đơn")


class CompleteOrderRequest(BaseModel):
    actual_total: float = Field(..., ge=0, description="Tổng tiền hàng thực tế sau cân/soạn")
    actual_shipping: float = Field(0.0, ge=0, description="Phí ship thực tế")
    actual_carrier: str = Field("Nam An Market", description="Đơn vị vận chuyển thực tế")
    tracking_code: str = Field("", description="Mã vận đơn thực tế")
    note: str = Field("", description="Ghi chú hoàn thành đơn")


class CancelOrderRequest(BaseModel):
    reason: str = Field(..., description="Lý do hủy đơn")
    note: str = Field("", description="Ghi chú hủy đơn")


from app.services.haravan_order_service import haravan_order_service


@router.get(
    "/orders",
    response_model=APIResponse[Dict[str, Any]],
    summary="Danh sách đơn hàng Haravan Omnichannel",
    description="Tra cứu danh sách đơn hàng Haravan từ PostgreSQL. Áp dụng Store Isolation RBAC: Staff chỉ thấy đơn đã phân tuyến về chi nhánh mình. SuperAdmin thấy tất cả và có thể lọc đơn chưa phân tuyến.",
)
async def list_haravan_orders(
    status: Optional[str] = Query(None, description="Lọc trạng thái xử lý nội bộ (hỗ trợ nhiều giá trị cách nhau dấu phẩy)"),
    store_code: Optional[str] = Query(None, description="Lọc theo mã chi nhánh (hỗ trợ nhiều chi nhánh cách nhau dấu phẩy)"),
    source: Optional[str] = Query(None, description="Lọc theo nguồn: web, zalo, shopee, lazada, tiktokshop... (hỗ trợ nhiều nguồn cách nhau dấu phẩy)"),
    search: Optional[str] = Query(None, description="Tìm theo mã đơn (#NA...), SĐT, tên khách hàng"),
    unassigned_only: bool = Query(False, description="Chỉ lấy các đơn CHƯA PHÂN TUYẾN (Cần tổng đài điều phối)"),
    incomplete_only: bool = Query(False, description="Chỉ lấy các đơn CHƯA HOÀN THÀNH (khác Hoàn thành và Đã hủy)"),
    page: int = Query(1, ge=1, le=1000, description="Trang hiện tại"),
    page_size: int = Query(25, ge=1, le=100, description="Số đơn mỗi trang"),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view")),
    db: AsyncSession = Depends(get_db),
):
    items, total = await haravan_order_service.list_orders(
        current_user=current_user,
        status=status,
        store_code=store_code,
        source=source,
        search=search,
        unassigned_only=unassigned_only,
        incomplete_only=incomplete_only,
        page=page,
        page_size=page_size,
        db=db,
    )
    return APIResponse.ok(
        data={
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": (total + page_size - 1) // page_size if total > 0 else 1,
        },
        message=f"Lấy {len(items)} đơn hàng Haravan thành công.",
    )


@router.get(
    "/incomplete-count",
    response_model=APIResponse[Dict[str, Any]],
    summary="Đếm số lượng đơn Haravan chưa hoàn thành",
    description="Đếm các đơn hàng Haravan có trạng thái chưa hoàn thành (ngoại trừ Hoàn thành và Đã hủy) theo phân quyền chi nhánh.",
)
async def get_incomplete_count(
    store_code: Optional[str] = Query(None, description="Lọc theo mã chi nhánh (hỗ trợ nhiều chi nhánh cách nhau dấu phẩy)"),
    source: Optional[str] = Query(None, description="Lọc theo nguồn đơn (hỗ trợ nhiều nguồn cách nhau dấu phẩy)"),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view")),
    db: AsyncSession = Depends(get_db),
):
    count = await haravan_order_service.count_incomplete_orders(
        current_user=current_user,
        store_code=store_code,
        source=source,
        db=db,
    )
    return APIResponse.ok(
        data={"count": count},
        message=f"Có {count} đơn hàng Haravan chưa hoàn thành.",
    )


@router.get(
    "/summary",
    response_model=APIResponse[Dict[str, Any]],
    summary="Thống kê KPI theo từng giai đoạn đơn Haravan",
    description="Đếm chính xác số lượng đơn hàng Haravan trên toàn bộ dữ liệu thuộc phân quyền (không bị giới hạn theo trang hoặc tab lọc hiện tại).",
)
async def get_haravan_orders_summary(
    store_code: Optional[str] = Query(None, description="Lọc theo mã chi nhánh (hỗ trợ nhiều chi nhánh cách nhau dấu phẩy)"),
    source: Optional[str] = Query(None, description="Lọc theo nguồn đơn (hỗ trợ nhiều nguồn cách nhau dấu phẩy)"),
    search: Optional[str] = Query(None, description="Tìm kiếm từ khóa"),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view")),
    db: AsyncSession = Depends(get_db),
):
    summary = dict(
        await haravan_order_service.get_orders_summary(
            current_user=current_user,
            store_code=store_code,
            source=source,
            search=search,
            db=db,
        )
    )
    if not ctx.can("reports.view_financial"):
        summary["revenue_today"] = None
    return APIResponse.ok(
        data=summary,
        message="Thống kê KPI đơn hàng Haravan thành công.",
    )


@router.get(
    "/orders/{order_id}",
    response_model=APIResponse[Dict[str, Any]],
    summary="Chi tiết đơn hàng Haravan & Tồn kho ERP",
    description="Lấy chi tiết 1 đơn hàng Haravan kèm theo số lượng tồn kho ERP thời gian thực của các SKU tại các chi nhánh.",
)
async def get_haravan_order_detail(
    order_id: str,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view")),
    db: AsyncSession = Depends(get_db),
):
    order = await haravan_order_service.get_order_detail(order_id, current_user, db=db)
    return APIResponse.ok(
        data=order,
        message="Lấy chi tiết đơn hàng Haravan thành công.",
    )


@router.post(
    "/orders/{order_id}/assign",
    response_model=APIResponse[Dict[str, Any]],
    summary="Phân tuyến đơn hàng cho chi nhánh",
    description="Điều phối viên gán đơn hàng cho 1 trong 5 kho/siêu thị Nam An (10001, 10004, 10005, 10006, 10008). Tự động chụp snapshot tồn kho.",
)
async def assign_haravan_order(
    order_id: str,
    payload: AssignOrderRequest,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.dispatch")),
    db: AsyncSession = Depends(get_db),
):
    updated = await haravan_order_service.assign_order(
        order_id_or_sn=order_id,
        store_code=payload.store_code,
        reason=payload.reason,
        note=payload.note,
        current_user=current_user,
        db=db,
    )
    return APIResponse.ok(
        data=updated,
        message=f"Đã phân tuyến đơn hàng cho chi nhánh {payload.store_code} thành công.",
    )


@router.post(
    "/orders/{order_id}/reassign",
    response_model=APIResponse[Dict[str, Any]],
    summary="Yêu cầu phân tuyến lại đơn hàng",
    description="Nhân viên chi nhánh báo thiếu hàng/quá tải. Gỡ bỏ assigned_store = null, trả đơn về hàng đợi tổng đài để đổi chi nhánh khác.",
)
async def reassign_haravan_order(
    order_id: str,
    payload: ReassignOrderRequest,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.dispatch", "orders.process")),
    db: AsyncSession = Depends(get_db),
):
    updated = await haravan_order_service.request_reassignment(
        order_id_or_sn=order_id,
        reason=payload.reason,
        note=payload.note,
        current_user=current_user,
        db=db,
    )
    return APIResponse.ok(
        data=updated,
        message="Đã gửi yêu cầu phân tuyến lại. Đơn hàng đã được trả về tổng đài điều phối.",
    )


@router.post(
    "/orders/{order_id}/pack",
    response_model=APIResponse[Dict[str, Any]],
    summary="Xác nhận đã đóng gói hàng",
    description="Nhân viên siêu thị hoàn tất gom hàng và đóng gói, chuyển trạng thái 'Đã đóng gói'.",
)
async def pack_haravan_order(
    order_id: str,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.process")),
    db: AsyncSession = Depends(get_db),
):
    updated = await haravan_order_service.pack_order(
        order_id_or_sn=order_id,
        current_user=current_user,
        db=db,
    )
    return APIResponse.ok(
        data=updated,
        message="Đã cập nhật trạng thái đơn hàng sang 'Đã đóng gói'.",
    )


@router.post(
    "/orders/{order_id}/ship",
    response_model=APIResponse[Dict[str, Any]],
    summary="Xác nhận đã gửi vận đơn",
    description="Đã bàn giao đơn hàng cho đơn vị vận chuyển, lưu mã vận đơn và chuyển trạng thái 'Đã gửi vận đơn'.",
)
async def ship_haravan_order(
    order_id: str,
    payload: ShipOrderRequest,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.process", "orders.dispatch")),
    db: AsyncSession = Depends(get_db),
):
    updated = await haravan_order_service.ship_order(
        order_id_or_sn=order_id,
        tracking_code=payload.tracking_code,
        carrier=payload.carrier,
        current_user=current_user,
        note=payload.note,
        db=db,
    )
    return APIResponse.ok(
        data=updated,
        message="Đã cập nhật trạng thái đơn hàng sang 'Đã gửi vận đơn'.",
    )


@router.post(
    "/orders/{order_id}/complete",
    response_model=APIResponse[Dict[str, Any]],
    summary="Xác nhận hoàn thành đơn hàng",
    description="Chốt tổng tiền thực tế, cước ship thực tế, đơn vị vận chuyển và hoàn tất đơn hàng.",
)
async def complete_haravan_order(
    order_id: str,
    payload: CompleteOrderRequest,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.process")),
    db: AsyncSession = Depends(get_db),
):
    updated = await haravan_order_service.complete_order(
        order_id_or_sn=order_id,
        actual_total=payload.actual_total,
        actual_shipping=payload.actual_shipping,
        actual_carrier=payload.actual_carrier,
        tracking_code=payload.tracking_code,
        note=payload.note,
        current_user=current_user,
        db=db,
    )
    return APIResponse.ok(
        data=updated,
        message="Đã cập nhật trạng thái đơn hàng sang 'Hoàn thành'.",
    )


@router.post(
    "/orders/{order_id}/cancel",
    response_model=APIResponse[Dict[str, Any]],
    summary="Hủy đơn hàng",
    description="Ghi nhận lý do hủy đơn và chuyển trạng thái 'Đã hủy'.",
)
async def cancel_haravan_order(
    order_id: str,
    payload: CancelOrderRequest,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.cancel")),
    db: AsyncSession = Depends(get_db),
):
    updated = await haravan_order_service.cancel_order(
        order_id_or_sn=order_id,
        reason=payload.reason,
        note=payload.note,
        current_user=current_user,
        db=db,
    )
    return APIResponse.ok(
        data=updated,
        message="Đã hủy đơn hàng thành công.",
    )


class AdminNoteRequest(BaseModel):
    note: str = Field(..., description="Ghi chú nội bộ admin")


@router.post(
    "/orders/{order_id}/admin-note",
    response_model=APIResponse[Dict[str, Any]],
    summary="Cập nhật ghi chú nội bộ admin cho đơn hàng",
    description="Lưu ghi chú nội bộ (admin_notes) và tự động ghi lịch sử thay đổi.",
)
async def update_haravan_admin_note(
    order_id: str,
    payload: AdminNoteRequest,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.dispatch", "orders.process")),
    db: AsyncSession = Depends(get_db),
):
    updated = await haravan_order_service.update_admin_note(
        order_id_or_sn=order_id,
        note=payload.note,
        current_user=current_user,
        db=db,
    )
    return APIResponse.ok(
        data=updated,
        message="Đã lưu ghi chú nội bộ thành công.",
    )


# ==============================================================================
# QUẢN LÝ TỆP ĐÍNH KÈM ĐƠN HÀNG & VẬN ĐƠN
# ==============================================================================

@router.post(
    "/orders/{order_id}/files/upload",
    response_model=APIResponse[Dict[str, Any]],
    summary="Tải lên tệp đính kèm đơn hàng hoặc vận đơn",
    description="Tải lên tệp (PDF/Ảnh) lên máy chủ lưu trữ (namanapi.namanmarket.com) và gắn vào đơn hàng.",
)
async def upload_order_file(
    order_id: str,
    file: UploadFile = File(..., description="Tệp tin cần tải lên (PDF, PNG, JPG, WEBP)"),
    file_type: str = Form("order", description="Loại tệp: 'order' (Hóa đơn/Đơn gốc) hoặc 'tracking' (Vận đơn/Phiếu gửi)"),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.dispatch", "orders.process")),
    db: AsyncSession = Depends(get_db),
):
    if file_type not in ("order", "tracking"):
        return APIResponse.fail(
            message="Loại tệp không hợp lệ. Chỉ chấp nhận 'order' hoặc 'tracking'.",
            error_code="INVALID_FILE_TYPE",
        )

    await haravan_order_service.get_order_detail(order_id, current_user, skip_live_stock=True, db=db)

    file_bytes = await file.read(file_service.MAX_FILE_SIZE + 1)
    if not file_bytes:
        return APIResponse.fail(
            message="Tệp tin tải lên rỗng (0 bytes).",
            error_code="EMPTY_FILE",
        )

    if len(file_bytes) > file_service.MAX_FILE_SIZE:
        max_mb = file_service.MAX_FILE_SIZE // (1024 * 1024)
        return APIResponse.fail(
            message=f"Dung lượng tệp vượt quá giới hạn cho phép ({max_mb}MB).",
            error_code="FILE_TOO_LARGE",
        )

    filename = os.path.basename(str(file.filename or "attachment.pdf").replace("\\", "/")) or "attachment.pdf"
    success, file_url, err = await file_service.upload_file(
        file_bytes=file_bytes,
        filename=filename,
        file_type=file_type,
    )
    if not success:
        return APIResponse.fail(
            message=f"Tải lên tệp thất bại: {err}",
            error_code="FILE_UPLOAD_FAILED",
        )

    updated_order = await haravan_order_service.attach_order_file(
        order_id_or_sn=order_id,
        file_type=file_type,
        file_url=file_url,
        file_name=filename,
        current_user=current_user,
        db=db,
    )

    file_info = {
        "url": file_url,
        "name": filename,
        "uploaded_by": current_user.username,
        "file_type": file_type,
    }

    return APIResponse.ok(
        data={"order": updated_order, "file_info": file_info},
        message=f"Đã tải lên và đính kèm tệp {file_type} thành công.",
    )


@router.delete(
    "/orders/{order_id}/files/{file_type}",
    response_model=APIResponse[Dict[str, Any]],
    summary="Gỡ bỏ tệp đính kèm đơn hàng hoặc vận đơn",
    description="Gỡ bỏ liên kết tệp đơn hàng hoặc vận đơn và lưu lịch sử thao tác.",
)
async def delete_order_file(
    order_id: str,
    file_type: str,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.dispatch", "orders.process")),
    db: AsyncSession = Depends(get_db),
):
    if file_type not in ("order", "tracking"):
        return APIResponse.fail(
            message="Loại tệp không hợp lệ. Chỉ chấp nhận 'order' hoặc 'tracking'.",
            error_code="INVALID_FILE_TYPE",
        )

    updated_order = await haravan_order_service.remove_order_file(
        order_id_or_sn=order_id,
        file_type=file_type,
        current_user=current_user,
        db=db,
    )
    return APIResponse.ok(
        data=updated_order,
        message=f"Đã gỡ bỏ tệp {file_type} thành công.",
    )


@router.get(
    "/orders/{order_id}/files/{file_type}/download",
    summary="Tải về tệp đính kèm (Proxy Download)",
    description="Tải xuống tệp đơn hàng hoặc vận đơn từ máy chủ lưu trữ an toàn, tránh lỗi CORS và SSL.",
)
async def download_order_file_proxy(
    order_id: str,
    file_type: str,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.view")),
    db: AsyncSession = Depends(get_db),
):
    if file_type not in ("order", "tracking"):
        return Response(content="Loại tệp không hợp lệ. Chỉ chấp nhận 'order' hoặc 'tracking'.", status_code=400)

    order = await haravan_order_service.get_order_detail(order_id, current_user, skip_live_stock=True, db=db)
    prefix = f"{file_type}_file"
    file_url = order.get("internal", {}).get(prefix)
    if not file_url:
        return Response(content="Đơn hàng chưa có tệp đính kèm này.", status_code=404)

    success, content, content_type, filename = await file_service.download_file_bytes(file_url)
    if not success:
        return Response(content=f"Không thể tải file: {filename}", status_code=502)

    safe_filename = os.path.basename(str(filename or "attachment").replace("\\", "/")).strip() or "attachment"
    encoded_filename = urllib.parse.quote(safe_filename)
    ascii_filename = re.sub(r'[^\x20-\x7E]|[";\\/\r\n]', '_', safe_filename)
    headers = {
        "Content-Disposition": f'inline; filename="{ascii_filename}"; filename*=UTF-8\'\'{encoded_filename}',
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
    }

    return StreamingResponse(
        io.BytesIO(content),
        media_type=content_type,
        headers=headers,
    )


# ==============================================================================
# ĐỒNG BỘ TỒN KHO HARAVAN WEBSITE (ARITO DIRECT / UMP -> HARAVAN LOCATION)
# ==============================================================================


class HaravanInventorySettingsUpdate(BaseModel):
    auto_sync_enabled: Optional[bool] = None
    stock_source: Optional[Literal["ARITO_DIRECT", "UMP_POSTGRES"]] = None
    location_id: Optional[int] = Field(None, ge=1)
    location_name: Optional[str] = Field(None, min_length=1, max_length=120)
    source_store_codes: Optional[List[str]] = None
    batch_size: Optional[int] = Field(None, ge=1, le=200)
    interval_seconds: Optional[int] = Field(None, ge=300, le=86400)
    full_reconcile_hours: Optional[int] = Field(None, ge=1, le=168)


class HaravanInventoryPreviewRequest(BaseModel):
    skus: Optional[List[str]] = Field(None, max_length=200)
    limit: int = Field(50, ge=1, le=200)
    only_changed: bool = False
    fetch_live_haravan: bool = True


class HaravanInventorySyncRequest(BaseModel):
    skus: Optional[List[str]] = Field(None, max_length=200)
    dry_run: bool = True
    force_all: bool = False
    fetch_live_haravan: bool = False


def _clean_sku_list(skus: Optional[List[str]]) -> Optional[List[str]]:
    """Trim whitespace from SKU entries and drop blanks (capped at 200 items)."""
    if skus is None:
        return None
    cleaned = [s.strip() for s in skus if isinstance(s, str) and s.strip()]
    return cleaned[:200] if cleaned else None


def _isoformat_or_raw(val: Any) -> Any:
    return val.isoformat() if hasattr(val, "isoformat") else val


def _serialize_inventory_sync_setting(setting: Any) -> Dict[str, Any]:
    """Serialize HaravanInventorySyncSetting ORM row (or dict) into a JSON-safe dictionary."""
    if isinstance(setting, dict):
        return setting
    return {
        "id": getattr(setting, "id", "default"),
        "auto_sync_enabled": bool(getattr(setting, "auto_sync_enabled", False)),
        "stock_source": getattr(setting, "stock_source", "ARITO_DIRECT"),
        "location_id": getattr(setting, "location_id", None),
        "location_name": getattr(setting, "location_name", None),
        "source_store_codes": list(getattr(setting, "source_store_codes", None) or []),
        "batch_size": getattr(setting, "batch_size", 100),
        "interval_seconds": getattr(setting, "interval_seconds", 1800),
        "full_reconcile_hours": getattr(setting, "full_reconcile_hours", 24),
        "last_catalog_sync_at": _isoformat_or_raw(getattr(setting, "last_catalog_sync_at", None)),
        "last_stock_sync_at": _isoformat_or_raw(getattr(setting, "last_stock_sync_at", None)),
        "last_full_reconcile_at": _isoformat_or_raw(getattr(setting, "last_full_reconcile_at", None)),
        "last_error": getattr(setting, "last_error", None),
        "updated_by": getattr(setting, "updated_by", None),
        "created_at": _isoformat_or_raw(getattr(setting, "created_at", None)),
        "updated_at": _isoformat_or_raw(getattr(setting, "updated_at", None)),
    }


@router.get(
    "/inventory/status",
    response_model=APIResponse[Dict[str, Any]],
    summary="Trạng thái đồng bộ tồn kho Haravan Website",
    description="Xem cấu hình đồng bộ tồn kho Haravan, trạng thái kết nối Arito SQL, thống kê mapping biến thể và lịch sử chạy gần nhất.",
)
async def get_haravan_inventory_status(
    include_arito_check: bool = Query(True, description="Kiểm tra kết nối trực tiếp Arito SQL Server"),
    ctx: EffectiveAuthContext = Depends(require_permission("channels.view", "catalog.manage")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

    status_data = await haravan_inventory_sync_service.get_status(
        db,
        include_arito_check=include_arito_check,
    )
    return APIResponse.ok(
        data=status_data,
        message="Lấy trạng thái đồng bộ tồn kho Haravan thành công.",
    )


@router.patch(
    "/inventory/settings",
    response_model=APIResponse[Dict[str, Any]],
    summary="Cập nhật cấu hình đồng bộ tồn kho Haravan",
    description="Chỉ quản trị danh mục/ERP mới có quyền bật/tắt chế độ Tự Động Đồng Bộ LIVE hoặc thay đổi tham số nguồn kho, location và chu kỳ đồng bộ.",
)
async def update_haravan_inventory_settings(
    payload: HaravanInventorySettingsUpdate,
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.manage", "inventory.poppies_sync")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

    cleaned_store_codes: Optional[List[str]] = None
    if payload.source_store_codes is not None:
        cleaned_store_codes = [
            c.strip() for c in payload.source_store_codes if isinstance(c, str) and c.strip()
        ]

    cleaned_location_name = (
        payload.location_name.strip() if payload.location_name is not None else None
    )
    if payload.location_name is not None and not cleaned_location_name:
        return APIResponse.fail(
            message="Tên Location Haravan không được để trống.",
            error_code="HARAVAN_INVENTORY_INVALID_SETTINGS",
        )

    setting = await haravan_inventory_sync_service.update_settings(
        db,
        auto_sync_enabled=payload.auto_sync_enabled,
        stock_source=payload.stock_source,
        location_id=payload.location_id,
        location_name=cleaned_location_name,
        source_store_codes=cleaned_store_codes,
        batch_size=payload.batch_size,
        interval_seconds=payload.interval_seconds,
        full_reconcile_hours=payload.full_reconcile_hours,
        updated_by=ctx.username,
    )
    return APIResponse.ok(
        data=_serialize_inventory_sync_setting(setting),
        message="Cập nhật cấu hình đồng bộ tồn kho Haravan thành công.",
    )


@router.post(
    "/inventory/catalog/sync",
    response_model=APIResponse[Dict[str, Any]],
    summary="Đồng bộ catalog & mapping biến thể Haravan",
    description="Quét danh sách sản phẩm/biến thể từ Haravan Website và cập nhật bảng mapping SKU nội bộ.",
)
async def sync_haravan_inventory_catalog(
    full_sync: bool = Query(False, description="Quét toàn bộ catalog thay vì chỉ phần cập nhật"),
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.manage", "inventory.poppies_sync")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.client import HaravanAPIError
    from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

    try:
        result = await haravan_inventory_sync_service.sync_catalog_mappings(
            db,
            full_sync=full_sync,
        )
    except HaravanAPIError as exc:
        return APIResponse.fail(
            message=str(exc) or "Lỗi kết nối Haravan API khi đồng bộ catalog.",
            error_code="HARAVAN_CATALOG_SYNC_ERROR",
        )
    if not result.get("success"):
        return APIResponse.fail(
            message=result.get("error") or "Lỗi trong quá trình đồng bộ catalog Haravan.",
            error_code="HARAVAN_CATALOG_SYNC_ERROR",
            data=result,
        )
    return APIResponse.ok(
        data=result,
        message="Đồng bộ catalog & mapping biến thể Haravan thành công.",
    )


@router.post(
    "/inventory/preview",
    response_model=APIResponse[Dict[str, Any]],
    summary="Xem trước đối chiếu tồn kho Haravan (Dry-Run)",
    description="Tính toán tồn kho mục tiêu từ Arito/UMP và đối chiếu với số lượng hiện tại trên Haravan mà không ghi thay đổi.",
)
async def preview_haravan_inventory(
    payload: HaravanInventoryPreviewRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("channels.view", "catalog.manage")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

    cleaned_skus = _clean_sku_list(payload.skus)
    result = await haravan_inventory_sync_service.preview_inventory(
        db,
        skus=cleaned_skus,
        limit=payload.limit,
        only_changed=payload.only_changed,
        fetch_live_haravan=payload.fetch_live_haravan,
    )
    if not result.get("success"):
        return APIResponse.fail(
            message=result.get("error") or "Lỗi khi xem trước đối chiếu tồn kho Haravan.",
            error_code="HARAVAN_INVENTORY_PREVIEW_ERROR",
            data=result,
        )
    return APIResponse.ok(
        data=result,
        message="Xem trước đối chiếu tồn kho Haravan thành công.",
    )


@router.post(
    "/inventory/sync",
    response_model=APIResponse[Dict[str, Any]],
    summary="Đồng bộ tồn kho lên Haravan Website",
    description="Đẩy tồn kho từ Arito/UMP lên Haravan (hỗ trợ dry_run hoặc đẩy thử canary theo danh sách SKU).",
)
async def sync_haravan_inventory(
    payload: HaravanInventorySyncRequest,
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.manage", "inventory.poppies_sync")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

    cleaned_skus = _clean_sku_list(payload.skus)
    if payload.skus and not cleaned_skus:
        return APIResponse.fail(
            message="Danh sách SKU không hợp lệ (chỉ chứa khoảng trắng).",
            error_code="HARAVAN_INVENTORY_SYNC_ERROR",
        )
    reason = "canary" if cleaned_skus else "manual"

    result = await haravan_inventory_sync_service.sync_inventory(
        db,
        skus=cleaned_skus,
        dry_run=payload.dry_run,
        force_all=payload.force_all,
        fetch_live_haravan=payload.fetch_live_haravan,
        triggered_by=ctx.username,
        reason=reason,
    )
    if not result.get("success"):
        return APIResponse.fail(
            message=result.get("error") or "Lỗi trong quá trình đồng bộ tồn kho lên Haravan.",
            error_code="HARAVAN_INVENTORY_SYNC_ERROR",
            data=result,
        )
    return APIResponse.ok(
        data=result,
        message="Đồng bộ tồn kho Haravan hoàn tất.",
    )


@router.get(
    "/inventory/mappings",
    response_model=APIResponse[Dict[str, Any]],
    summary="Danh sách mapping biến thể Haravan",
    description="Tra cứu phân trang danh sách biến thể Haravan đã map với SKU nội bộ và trạng thái đủ điều kiện đồng bộ.",
)
async def list_haravan_inventory_mappings(
    search: Optional[str] = Query(None, max_length=100, description="Tìm theo SKU hoặc tên sản phẩm"),
    eligible_only: Optional[bool] = Query(None, description="Lọc theo trạng thái đủ điều kiện đồng bộ"),
    status: Optional[str] = Query(None, max_length=30, description="Lọc theo trạng thái đồng bộ gần nhất"),
    page: int = Query(1, ge=1, le=1000, description="Trang hiện tại"),
    page_size: int = Query(50, ge=1, le=200, description="Số dòng mỗi trang"),
    ctx: EffectiveAuthContext = Depends(require_permission("channels.view", "catalog.manage")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

    mappings_res = await haravan_inventory_sync_service.list_mappings(
        db,
        search=search,
        eligible_only=eligible_only,
        status=status,
        page=page,
        page_size=page_size,
    )
    return APIResponse.ok(
        data=mappings_res,
        message="Lấy danh sách mapping biến thể Haravan thành công.",
    )


# ==============================================================================
# Haravan Customer Directory (Read-Only Sync) & UMP Quick Order Endpoints
# ==============================================================================

@router.get(
    "/customers/search",
    response_model=APIResponse[List[Dict[str, Any]]],
    summary="Tìm nhanh khách hàng từ danh bạ Haravan & UMP",
    description="Tra cứu nhanh khách hàng thật (đã lọc bỏ decoy) theo SĐT, họ tên (không phân biệt dấu), email hoặc địa chỉ.",
)
async def search_haravan_customers(
    q: str = Query("", max_length=120, description="Từ khóa tìm kiếm (SĐT, tên, email, địa chỉ)"),
    limit: int = Query(15, ge=1, le=30, description="Số kết quả tối đa"),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.quick_create", "orders.dispatch")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.customer_service import haravan_customer_service
    from app.services.quick_order_service import quick_order_service

    if not ctx.can("orders.dispatch"):
        await quick_order_service.require_quick_order_permission(db, current_user)
    items = await haravan_customer_service.search_customers(db=db, q=q, limit=limit)
    return APIResponse.ok(
        data=items,
        message=f"Tìm thấy {len(items)} khách hàng phù hợp.",
    )


@router.get(
    "/customers/sync-status",
    response_model=APIResponse[Dict[str, Any]],
    summary="Trạng thái đồng bộ khách hàng từ Haravan",
    description="Theo dõi tiến độ Seed, Background Backfill và Incremental Sync khách hàng Haravan.",
)
async def get_haravan_customer_sync_status(
    ctx: EffectiveAuthContext = Depends(require_permission("orders.quick_create", "catalog.view")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.customer_service import haravan_customer_service

    status = await haravan_customer_service.get_sync_status(db)
    return APIResponse.ok(data=status, message="Lấy trạng thái đồng bộ khách hàng Haravan thành công.")


@router.post(
    "/customers/sync-trigger",
    response_model=APIResponse[Dict[str, Any]],
    summary="Kích hoạt đồng bộ khách hàng Haravan thủ công",
    description="Chạy ngay tác vụ seed từ đơn hàng thật, backfill 1 lô từ Haravan API hoặc đồng bộ incremental.",
)
async def trigger_haravan_customer_sync(
    payload: CustomerSyncTriggerRequest = Body(default_factory=CustomerSyncTriggerRequest),
    ctx: EffectiveAuthContext = Depends(require_permission("catalog.manage")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.customer_service import haravan_customer_service
    from app.modules.haravan.customer_worker import (
        HARAVAN_CUSTOMER_SYNC_LOCK_KEY,
        haravan_customer_worker,
    )

    async with pg_advisory_lock(HARAVAN_CUSTOMER_SYNC_LOCK_KEY, db=db) as locked:
        if not locked:
            raise ConflictError(
                "Đang có tiến trình đồng bộ danh bạ khách hàng Haravan khác chạy nền. Vui lòng thử lại sau ít phút."
            )
        if payload.action == "seed":
            res = await haravan_customer_service.seed_customers_from_local_orders(db)
        elif payload.action == "backfill":
            res = await haravan_customer_service.backfill_batch_from_haravan(db, max_pages=payload.max_pages)
        else:
            res = await haravan_customer_service.sync_incremental_from_haravan(db, max_pages=payload.max_pages)
            haravan_customer_worker.reset_incremental_catchup_state()
        status = await haravan_customer_service.get_sync_status(db)
    return APIResponse.ok(
        data={"result": res, "status": status},
        message=f"Đã hoàn tất đồng bộ khách hàng Haravan ({payload.action}).",
    )


@router.get(
    "/quick-orders/permissions",
    response_model=APIResponse[Dict[str, Any]],
    summary="Kiểm tra quyền sử dụng tính năng Tạo đơn nhanh của user hiện tại",
)
async def get_my_quick_order_permissions(
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(get_auth_ctx),
    db: AsyncSession = Depends(get_db),
):
    from app.services.quick_order_service import quick_order_service

    perm = await quick_order_service.get_user_quick_order_permission(db, current_user)
    return APIResponse.ok(data=perm, message="Lấy quyền tạo đơn nhanh thành công.")


@router.get(
    "/quick-orders/products",
    response_model=APIResponse[List[Dict[str, Any]]],
    summary="Tìm nhanh sản phẩm Poppies kèm tồn kho thực tế để tạo đơn nhanh",
)
async def search_quick_order_products(
    q: str = Query("", max_length=120, description="Tên sản phẩm, mã SKU hoặc barcode"),
    store_code: Optional[str] = Query(None, max_length=32, description="Mã chi nhánh cần xem tồn kho"),
    limit: int = Query(20, ge=1, le=40),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.quick_create", "orders.view")),
    db: AsyncSession = Depends(get_db),
):
    from app.services.quick_order_service import quick_order_service

    perm = await quick_order_service.require_quick_order_permission(db, current_user)
    locked_store = perm["locked_store_code"]
    effective_store = locked_store or store_code
    items = await quick_order_service.search_products_for_quick_order(
        db=db,
        q=q,
        store_code=effective_store,
        restrict_to_store=locked_store,
        limit=limit,
    )
    return APIResponse.ok(data=items, message=f"Tìm thấy {len(items)} sản phẩm.")


@router.post(
    "/quick-orders",
    response_model=APIResponse[Dict[str, Any]],
    summary="Tạo đơn hàng nhanh nội bộ trên UMP (không đẩy ra Haravan)",
)
async def create_ump_quick_order(
    payload: QuickOrderCreateRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", max_length=80),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.quick_create")),
    db: AsyncSession = Depends(get_db),
):
    from app.services.quick_order_service import quick_order_service

    created = await quick_order_service.create_quick_order(
        db=db,
        payload=payload,
        current_user=current_user,
        idempotency_key=idempotency_key,
    )
    return APIResponse.ok(
        data=created,
        message=(
            f"Đã lưu nháp đơn {created['order_number']} thành công."
            if created.get("is_draft")
            else f"Đã tạo đơn nhanh {created['order_number']} thành công (lưu nội bộ UMP)."
        ),
    )


@router.get(
    "/quick-orders/drafts",
    response_model=APIResponse[List[Dict[str, Any]]],
    summary="Danh sách đơn nháp nội bộ UMP đang lưu",
)
async def list_ump_quick_order_drafts(
    limit: int = Query(50, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.quick_create")),
    db: AsyncSession = Depends(get_db),
):
    from app.services.quick_order_service import quick_order_service

    drafts = await quick_order_service.list_draft_orders(db=db, current_user=current_user, limit=limit)
    return APIResponse.ok(data=drafts, message=f"Tìm thấy {len(drafts)} đơn nháp.")


@router.delete(
    "/quick-orders/drafts/{order_id}",
    response_model=APIResponse[Dict[str, Any]],
    summary="Xóa một đơn nháp nội bộ UMP",
)
async def delete_ump_quick_order_draft(
    order_id: str,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.quick_create")),
    db: AsyncSession = Depends(get_db),
):
    from app.services.quick_order_service import quick_order_service

    res = await quick_order_service.delete_draft_order(
        db=db, order_id_or_number=order_id, current_user=current_user
    )
    return APIResponse.ok(data=res, message=f"Đã xóa đơn nháp {res['order_number']}.")


@router.put(
    "/quick-orders/{order_id}",
    response_model=APIResponse[Dict[str, Any]],
    summary="Chỉnh sửa đơn hàng nhanh nội bộ UMP hoặc xác nhận đơn nháp thành đơn chính thức",
)
async def update_ump_quick_order(
    order_id: str,
    payload: QuickOrderUpdateRequest,
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.quick_create")),
    db: AsyncSession = Depends(get_db),
):
    from app.services.quick_order_service import quick_order_service

    updated = await quick_order_service.update_quick_order(
        db=db,
        order_id_or_number=order_id,
        payload=payload,
        current_user=current_user,
    )
    if updated.get("promoted_from_draft"):
        msg = f"Đã xác nhận đơn nháp thành đơn chính thức {updated['order_number']}!"
    elif updated.get("is_draft"):
        msg = f"Đã lưu thay đổi đơn nháp {updated['order_number']}."
    else:
        msg = f"Đã cập nhật đơn {updated['order_number']} thành công."
    return APIResponse.ok(data=updated, message=msg)


@router.get(
    "/geo/provinces",
    response_model=APIResponse[List[Dict[str, Any]]],
    summary="Danh sách Tỉnh/Thành phố chuẩn Haravan (cache 24h)",
)
async def get_haravan_geo_provinces(
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.quick_create", "orders.view")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.customer_service import haravan_customer_service
    from app.services.quick_order_service import quick_order_service

    await quick_order_service.require_quick_order_permission(db, current_user)
    rows = await haravan_customer_service.get_provinces()
    return APIResponse.ok(data=rows, message="Lấy danh sách Tỉnh/Thành phố thành công.")


@router.get(
    "/geo/districts",
    response_model=APIResponse[List[Dict[str, Any]]],
    summary="Danh sách Quận/Huyện theo Tỉnh/Thành phố (cache 24h)",
)
async def get_haravan_geo_districts(
    province_id: int = Query(..., ge=1),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.quick_create", "orders.view")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.customer_service import haravan_customer_service
    from app.services.quick_order_service import quick_order_service

    await quick_order_service.require_quick_order_permission(db, current_user)
    rows = await haravan_customer_service.get_districts(province_id)
    return APIResponse.ok(data=rows, message="Lấy danh sách Quận/Huyện thành công.")


@router.get(
    "/geo/wards",
    response_model=APIResponse[List[Dict[str, Any]]],
    summary="Danh sách Phường/Xã theo Quận/Huyện (cache 24h)",
)
async def get_haravan_geo_wards(
    district_id: int = Query(..., ge=1),
    current_user: User = Depends(get_current_user),
    ctx: EffectiveAuthContext = Depends(require_permission("orders.quick_create", "orders.view")),
    db: AsyncSession = Depends(get_db),
):
    from app.modules.haravan.customer_service import haravan_customer_service
    from app.services.quick_order_service import quick_order_service

    await quick_order_service.require_quick_order_permission(db, current_user)
    rows = await haravan_customer_service.get_wards(district_id)
    return APIResponse.ok(data=rows, message="Lấy danh sách Phường/Xã thành công.")



