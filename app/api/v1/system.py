import json
import logging
import re
import traceback
from typing import Any, Literal, Optional
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_permission, require_super_admin
from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.responses import APIResponse
from app.models.operational_error import ErrorSeverity, ErrorStatus
from app.models.user import User
from app.schemas.common import PaginatedResponse, PaginationMeta
from app.schemas.system import (
    DailyAuditListResponse,
    DailyAuditReportDetail,
    DailyAuditReportSummary,
    DailyAuditScheduleStatus,
    OperationalErrorBulkActionRequest,
    OperationalErrorIgnoreRequest,
    OperationalErrorResolveRequest,
    OperationalErrorResponse,
    SystemHealthResponse,
)
from app.services.authz_service import EffectiveAuthContext
from app.services.daily_audit_service import daily_audit_service
from app.services.daily_audit_worker import compute_next_run_time, daily_audit_worker
from app.services.error_service import error_service

router = APIRouter(prefix="/system", tags=["System Health & Operations"])
logger = logging.getLogger("naman_portal.system")
settings = get_settings()

_INFRA_IP_PORT_RE = re.compile(
    r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b|host\.docker\.internal(?::\d{1,5})?|postgresql(?:\+\w+)?://[^\s'\"]+|mssql(?:\+\w+)?://[^\s'\"]+",
    re.IGNORECASE,
)


def _redact_infra_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return _INFRA_IP_PORT_RE.sub("[REDACTED_INFRA]", str(value))


def _redact_infra_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_infra_text(obj)
    if isinstance(obj, list):
        return [_redact_infra_obj(x) for x in obj]
    if isinstance(obj, dict):
        redacted: dict = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in ("stack_trace", "request_payload", "host", "ip", "client_ip", "dsn", "database_url", "connection_string"):
                redacted[k] = "[REDACTED]"
            else:
                redacted[k] = _redact_infra_obj(v)
        return redacted
    return obj


def _redact_error_response(item: OperationalErrorResponse) -> OperationalErrorResponse:
    item.stack_trace = None
    item.request_payload = None
    item.client_ip = None
    item.message = _redact_infra_text(item.message) or ""
    if item.resolution_notes is not None:
        item.resolution_notes = _redact_infra_text(item.resolution_notes)
    return item


def _redact_health_response(health: SystemHealthResponse) -> SystemHealthResponse:
    for comp in (health.components or []):
        if comp.details:
            comp.details = _redact_infra_text(comp.details)
    return health


def _redact_audit_detail(detail: DailyAuditReportDetail) -> DailyAuditReportDetail:
    if detail.error_message:
        detail.error_message = _redact_infra_text(detail.error_message)
    if detail.summary_json is not None:
        detail.summary_json = _redact_infra_obj(detail.summary_json)
    if detail.findings_json is not None:
        detail.findings_json = _redact_infra_obj(detail.findings_json)
    return detail


@router.get(
    "/health",
    response_model=APIResponse[SystemHealthResponse],
    summary="Trạng thái sức khỏe hệ thống (Live System Status)",
    description="Kiểm tra kết nối PostgreSQL, trạng thái các kênh bán lẻ (ShopeeFood, GrabMart, ShopeeMart) và tổng kết lỗi vận hành.",
)
async def get_system_health(
    ctx: EffectiveAuthContext = Depends(require_permission("system.view_health")),
    db: AsyncSession = Depends(get_db),
):
    health = await error_service.get_system_health(db)
    if not ctx.can("system.admin"):
        health = _redact_health_response(health)
    return APIResponse.ok(
        data=health,
        message=f"Hệ thống đang ở trạng thái: {health.status}"
    )


@router.get(
    "/errors",
    response_model=APIResponse[PaginatedResponse[OperationalErrorResponse]],
    summary="Danh sách sự cố & lỗi vận hành (Operational Error Logs)",
    description="Truy vấn toàn bộ lỗi xảy ra trong quá trình vận hành với bộ lọc mức độ nghiêm trọng, phân hệ, trạng thái xử lý.",
)
async def list_operational_errors(
    severity: Optional[ErrorSeverity] = Query(None, description="Lọc theo mức độ nghiêm trọng"),
    module: Optional[str] = Query(None, description="Lọc theo phân hệ (CORE, SHOPEEFOOD, GRABMART, SHOPEEMART, DATABASE, AUTH)"),
    status: Optional[ErrorStatus] = Query(None, description="Lọc theo trạng thái xử lý (OPEN, INVESTIGATING, RESOLVED, IGNORED)"),
    search: Optional[str] = Query(None, description="Tìm kiếm theo mã lỗi, thông điệp hoặc endpoint"),
    page: int = Query(1, ge=1, description="Trang hiện tại"),
    page_size: int = Query(50, ge=1, le=100, description="Số bản ghi mỗi trang"),
    ctx: EffectiveAuthContext = Depends(require_permission("system.view_health")),
    db: AsyncSession = Depends(get_db),
):
    errors, total = await error_service.list_errors(
        db=db,
        severity=severity,
        module=module,
        status=status,
        search=search,
        page=page,
        page_size=page_size,
    )
    is_sys_admin = ctx.can("system.admin")
    items = [
        OperationalErrorResponse.model_validate(e)
        if is_sys_admin
        else _redact_error_response(OperationalErrorResponse.model_validate(e))
        for e in errors
    ]
    paginated = PaginatedResponse(
        items=items,
        meta=PaginationMeta.create(page=page, page_size=page_size, total_items=total),
    )
    return APIResponse.ok(
        data=paginated,
        message="Lấy danh sách lỗi vận hành thành công."
    )


@router.post(
    "/errors/bulk-resolve",
    response_model=APIResponse[dict],
    summary="Xử lý / Bỏ qua hàng loạt sự cố theo bộ lọc",
    description="Cập nhật trạng thái hàng loạt các sự cố đang mở sang RESOLVED hoặc IGNORED.",
)
async def bulk_resolve_errors(
    payload: OperationalErrorBulkActionRequest,
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    target_status = ErrorStatus.RESOLVED if payload.action == "RESOLVED" else ErrorStatus.IGNORED
    updated_count = await error_service.bulk_update_status(
        db=db,
        target_status=target_status,
        resolution_notes=payload.resolution_notes,
        resolved_by=current_user.username,
        error_ids=payload.error_ids,
        severity=payload.severity,
        module=payload.module,
        error_code=payload.error_code,
        current_status=payload.current_status,
    )
    return APIResponse.ok(
        data={"updated_count": updated_count, "action": payload.action},
        message=f"Đã cập nhật hàng loạt {updated_count} sự cố sang {payload.action}.",
    )


@router.get(
    "/errors/{error_id}",
    response_model=APIResponse[OperationalErrorResponse],
    summary="Chi tiết một sự cố vận hành",
    description="Xem toàn bộ thông tin lỗi gồm Python stack trace, endpoint, payload gửi lên và lịch sử xử lý.",
)
async def get_error_detail(
    error_id: str,
    ctx: EffectiveAuthContext = Depends(require_permission("system.view_health")),
    db: AsyncSession = Depends(get_db),
):
    error_log = await error_service.get_error_by_id(db, error_id)
    resp = OperationalErrorResponse.model_validate(error_log)
    if not ctx.can("system.admin"):
        resp = _redact_error_response(resp)
    return APIResponse.ok(
        data=resp,
        message="Lấy chi tiết sự cố thành công."
    )


@router.post(
    "/errors/{error_id}/resolve",
    response_model=APIResponse[OperationalErrorResponse],
    summary="Đánh dấu đã xử lý sự cố (Resolve Incident)",
    description="Cập nhật trạng thái sự cố sang RESOLVED kèm theo ghi chú giải pháp khắc phục.",
)
async def resolve_error_incident(
    error_id: str,
    payload: OperationalErrorResolveRequest,
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    resolved_by = current_user.username
    updated_log = await error_service.resolve_error(
        db=db,
        error_id=error_id,
        resolution_notes=payload.resolution_notes,
        resolved_by=resolved_by,
    )
    return APIResponse.ok(
        data=OperationalErrorResponse.model_validate(updated_log),
        message=f"Đã đánh dấu sự cố #{error_id} là ĐÃ XỬ LÝ (RESOLVED)."
    )


@router.post(
    "/errors/{error_id}/ignore",
    response_model=APIResponse[OperationalErrorResponse],
    summary="Bỏ qua cảnh báo (Ignore Incident)",
    description="Đánh dấu sự cố là IGNORED khi đã xác nhận không ảnh hưởng vận hành.",
)
async def ignore_error_incident(
    error_id: str,
    payload: Optional[OperationalErrorIgnoreRequest] = None,
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    notes = payload.resolution_notes if payload else "Đã xác nhận bỏ qua cảnh báo."
    updated_log = await error_service.ignore_error(
        db=db,
        error_id=error_id,
        resolution_notes=notes,
        resolved_by=current_user.username,
    )
    return APIResponse.ok(
        data=OperationalErrorResponse.model_validate(updated_log),
        message=f"Đã đánh dấu sự cố #{error_id} là BỎ QUA (IGNORED).",
    )


@router.post(
    "/errors/{error_id}/reopen",
    response_model=APIResponse[OperationalErrorResponse],
    summary="Mở lại sự cố để tiếp tục kiểm tra (Reopen Incident)",
    description="Chuyển trạng thái sự cố về INVESTIGATING.",
)
async def reopen_error_incident(
    error_id: str,
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    updated_log = await error_service.reopen_error(db=db, error_id=error_id)
    return APIResponse.ok(
        data=OperationalErrorResponse.model_validate(updated_log),
        message=f"Đã mở lại sự cố #{error_id} (INVESTIGATING)."
    )


@router.post(
    "/test-error",
    response_model=APIResponse[OperationalErrorResponse],
    summary="Kích hoạt lỗi thử nghiệm (Trigger Test Error)",
    description="Endpoint mô phỏng phát sinh lỗi vận hành ngẫu nhiên để kiểm tra cơ chế ghi log và hiển thị trên trang system-status.",
)
async def trigger_test_error(
    req: Request,
    severity: ErrorSeverity = Query(ErrorSeverity.ERROR, description="Mức độ nghiêm trọng của lỗi thử nghiệm"),
    module: str = Query("SHOPEEFOOD", description="Phân hệ phát sinh lỗi"),
    message: str = Query("Lỗi đồng bộ menu: Đối tác ShopeeFood phản hồi timeout sau 15 giây", description="Mô tả lỗi"),
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    if settings.ENVIRONMENT.lower() == "production" and not settings.DEBUG:
        raise ForbiddenError("Endpoint kích hoạt lỗi thử nghiệm bị vô hiệu hóa trong môi trường Production.")
    try:
        raise RuntimeError(f"Simulated operational error: {message}")
    except Exception as ex:
        stack = traceback.format_exc()
        client_ip = req.client.host if req.client else "127.0.0.1"
        error_log = await error_service.log_error(
            db=db,
            error_code="TEST_SIMULATED_INCIDENT",
            message=message,
            severity=severity,
            module=module,
            stack_trace=stack,
            endpoint=str(req.url.path),
            http_method=req.method,
            http_status_code=500,
            client_ip=client_ip,
            user_id=current_user.id,
            request_payload={"simulated": True, "triggered_by": current_user.username},
        )
        return APIResponse.ok(
            data=OperationalErrorResponse.model_validate(error_log),
            message="Đã kích hoạt và lưu vết lỗi thử nghiệm thành công."
        )


def _build_audit_schedule_status(active_running_id: Optional[str]) -> DailyAuditScheduleStatus:
    cur_settings = get_settings()
    hour = int(getattr(cur_settings, "DAILY_AUDIT_HOUR", 4))
    minute = int(getattr(cur_settings, "DAILY_AUDIT_MINUTE", 0))
    tz_name = str(
        getattr(cur_settings, "DAILY_AUDIT_TIMEZONE", "Asia/Ho_Chi_Minh")
        or "Asia/Ho_Chi_Minh"
    )
    enabled = bool(getattr(cur_settings, "DAILY_AUDIT_ENABLED", True))
    next_run = (
        daily_audit_worker.next_run_time
        or (compute_next_run_time(hour=hour, minute=minute, tz_name=tz_name) if enabled else None)
    )
    return DailyAuditScheduleStatus(
        enabled=enabled,
        hour=hour,
        minute=minute,
        timezone=tz_name,
        schedule_label=f"{hour:02d}:{minute:02d} hàng ngày ({tz_name})",
        worker_running=bool(getattr(daily_audit_worker, "_is_running", False)),
        next_run_at=next_run,
        active_running_report_id=active_running_id,
    )


@router.get(
    "/audits",
    response_model=APIResponse[DailyAuditListResponse],
    summary="Lịch sử các lần quét rà soát bất thường hàng ngày (04:00)",
    description="Lấy lịch chạy quét toàn hệ thống lúc 04:00 sáng và danh sách lịch sử báo cáo.",
)
async def list_daily_audits(
    page: int = Query(1, ge=1, description="Trang hiện tại"),
    page_size: int = Query(20, ge=1, le=100, description="Số bản ghi mỗi trang"),
    ctx: EffectiveAuthContext = Depends(require_permission("system.view_health")),
    db: AsyncSession = Depends(get_db),
):
    rows, total = await daily_audit_service.list_reports(db=db, page=page, page_size=page_size)
    active_running_id = await daily_audit_service.get_active_running_id(db)
    schedule = _build_audit_schedule_status(active_running_id)
    is_sys_admin = ctx.can("system.admin")
    items = []
    for r in rows:
        item = DailyAuditReportSummary.model_validate(r)
        if not is_sys_admin and item.error_message:
            item.error_message = _redact_infra_text(item.error_message)
        items.append(item)
    payload = DailyAuditListResponse(
        schedule=schedule,
        items=items,
        meta=PaginationMeta.create(page=page, page_size=page_size, total_items=total),
    )
    return APIResponse.ok(data=payload, message="Lấy danh sách báo cáo rà soát thành công.")


@router.get(
    "/audits/latest",
    response_model=APIResponse[Optional[DailyAuditReportDetail]],
    summary="Báo cáo rà soát bất thường gần nhất",
    description="Trả về chi tiết báo cáo rà soát toàn hệ thống mới nhất (nếu có).",
)
async def get_latest_daily_audit(
    ctx: EffectiveAuthContext = Depends(require_permission("system.view_health")),
    db: AsyncSession = Depends(get_db),
):
    report = await daily_audit_service.get_latest_report(db)
    detail = DailyAuditReportDetail.model_validate(report) if report is not None else None
    if detail is not None and not ctx.can("system.admin"):
        detail = _redact_audit_detail(detail)
    return APIResponse.ok(
        data=detail,
        message="Lấy báo cáo rà soát gần nhất thành công." if detail else "Chưa có báo cáo rà soát nào.",
    )


@router.post(
    "/audits/run",
    response_model=APIResponse[DailyAuditReportSummary],
    summary="Kích hoạt quét rà soát bất thường toàn hệ thống ngay",
    description="Khởi chạy bất đồng bộ tiến trình rà soát toàn bộ 20 điểm kiểm tra đa kênh (read-only).",
)
async def trigger_manual_daily_audit(
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    report, running_id = await daily_audit_service.create_manual_run_record(
        db=db, triggered_by=current_user.username
    )
    if report is None:
        return JSONResponse(
            status_code=409,
            content=APIResponse.fail(
                message="Đang có tiến trình rà soát khác chạy, vui lòng chờ hoàn tất.",
                error_code="AUDIT_ALREADY_RUNNING",
                data={"running_report_id": running_id},
            ).model_dump(),
        )
    daily_audit_worker.schedule_manual_run(
        report_id=str(report.id),
        triggered_by=current_user.username,
    )
    return APIResponse.ok(
        data=DailyAuditReportSummary.model_validate(report),
        message="Đã khởi chạy quét rà soát bất thường toàn hệ thống.",
    )


@router.get(
    "/audits/{report_id}",
    response_model=APIResponse[DailyAuditReportDetail],
    summary="Chi tiết một báo cáo rà soát bất thường",
    description="Lấy đầy đủ số liệu tổng hợp và danh sách mẫu bất thường từng mục kiểm tra.",
)
async def get_daily_audit_detail(
    report_id: str,
    ctx: EffectiveAuthContext = Depends(require_permission("system.view_health")),
    db: AsyncSession = Depends(get_db),
):
    report = await daily_audit_service.get_report_by_id(db, report_id)
    if report is None:
        raise NotFoundError("DailyAuditReport", report_id)
    detail = DailyAuditReportDetail.model_validate(report)
    if not ctx.can("system.admin"):
        detail = _redact_audit_detail(detail)
    return APIResponse.ok(
        data=detail,
        message="Lấy chi tiết báo cáo rà soát thành công.",
    )


@router.get(
    "/audits/{report_id}/export",
    summary="Xuất báo cáo rà soát bất thường ra CSV hoặc JSON",
    description="Tải xuống file CSV (UTF-8 BOM cho Excel) hoặc JSON chi tiết của lần rà soát.",
)
async def export_daily_audit_report(
    report_id: str,
    format: Literal["csv", "json"] = Query("csv", description="Định dạng xuất file (csv hoặc json)"),
    ctx: EffectiveAuthContext = Depends(require_permission("system.view_health")),
    db: AsyncSession = Depends(get_db),
):
    report = await daily_audit_service.get_report_by_id(db, report_id)
    if report is None:
        raise NotFoundError("DailyAuditReport", report_id)
    is_sys_admin = ctx.can("system.admin")
    filename_base = f"daily-audit-{report.audit_date}-{str(report.id)[:8]}"
    if format == "json":
        detail_obj = DailyAuditReportDetail.model_validate(report)
        if not is_sys_admin:
            detail_obj = _redact_audit_detail(detail_obj)
        detail = detail_obj.model_dump(mode="json")
        return Response(
            content=json.dumps(detail, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename_base}.json"'
            },
        )
    csv_text = daily_audit_service.export_report_to_csv(report)
    if not is_sys_admin:
        csv_text = _redact_infra_text(csv_text) or ""
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename_base}.csv"'
        },
    )
