from datetime import date
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_permission
from app.core.database import get_db
from app.core.responses import APIResponse
from app.schemas.common import PaginatedResponse, PaginationMeta
from app.schemas.report import FinancialSummary, FullAnalyticsReport, ReconciliationOrderItem
from app.services.authz_service import EffectiveAuthContext
from app.services.report_service import report_service

router = APIRouter(prefix="/reports", tags=["Reports & Reconciliation"])


def _resolve_report_store_scope(
    ctx: EffectiveAuthContext,
    requested_store_code: Optional[str],
) -> tuple[bool, Optional[str], Optional[List[str]]]:
    """
    Returns `(has_scope, effective_store_code, effective_store_codes)`.
    `has_scope=False` when UNASSIGNED / empty SELECTED_STORES.
    """
    if ctx.scope_filter.is_all_stores:
        return True, requested_store_code, None
    if ctx.scope_filter.is_empty or not ctx.allowed_store_codes:
        return False, None, []
    allowed = sorted(ctx.allowed_store_codes)
    if len(allowed) == 1:
        return True, allowed[0], None
    if requested_store_code and requested_store_code.strip():
        req_codes = [c.strip() for c in requested_store_code.split(",") if c.strip()]
        narrowed = ctx.scope_filter.narrow_store_codes(req_codes)
        if narrowed and len(narrowed) == 1:
            return True, narrowed[0], None
        return True, None, narrowed or allowed
    return True, None, allowed


@router.get(
    "/analytics",
    response_model=APIResponse[FullAnalyticsReport],
    summary="Báo cáo phân tích doanh thu & KPI đa kênh",
    description="Tổng hợp doanh thu gộp, doanh thu thực nhận, số lượng đơn, tỷ lệ hủy, phân bố theo sàn và theo từng chi nhánh Nam An.",
)
async def get_analytics_report(
    from_date: Optional[date] = Query(None, description="Từ ngày (YYYY-MM-DD)"),
    to_date: Optional[date] = Query(None, description="Đến ngày (YYYY-MM-DD)"),
    channel_code: Optional[str] = Query(None, description="Lọc theo kênh (SHOPEEFOOD, GRABMART, SHOPEEMART)"),
    store_code: Optional[str] = Query(None, description="Lọc theo chi nhánh (10001, 10004, 10005, 10006)"),
    ctx: EffectiveAuthContext = Depends(require_permission("reports.view_operational")),
    db: AsyncSession = Depends(get_db),
):
    can_view_financial = ctx.can("reports.view_financial")
    has_scope, effective_store_code, effective_store_codes = _resolve_report_store_scope(ctx, store_code)
    if not has_scope:
        empty_report = FullAnalyticsReport(
            filter_from=from_date.isoformat() if from_date else None,
            filter_to=to_date.isoformat() if to_date else None,
            summary=FinancialSummary(),
            channels=[],
            stores=[],
            daily_trends=[],
        )
        if not can_view_financial:
            empty_report = report_service.redact_analytics_financials(empty_report)
        return APIResponse.ok(
            data=empty_report,
            message="Người dùng chưa được phân công chi nhánh.",
        )

    kwargs: Dict[str, Any] = {
        "db": db,
        "from_date": from_date,
        "to_date": to_date,
        "channel_code": channel_code,
        "store_code": effective_store_code,
    }
    if effective_store_codes is not None:
        kwargs["store_codes"] = effective_store_codes

    analytics = await report_service.get_full_analytics(**kwargs)
    if not can_view_financial:
        analytics = report_service.redact_analytics_financials(analytics)
    return APIResponse.ok(
        data=analytics,
        message="Lấy dữ liệu phân tích doanh thu đa kênh thành công.",
    )


@router.get(
    "/reconciliation",
    response_model=APIResponse[PaginatedResponse[ReconciliationOrderItem]],
    summary="Danh sách đối soát chi tiết dòng tiền đơn hàng",
    description="Truy vấn danh sách đơn hàng có bóc tách tiền hàng, phí ship, chiết khấu và doanh thu ròng cho phòng kế toán.",
)
async def get_reconciliation_orders(
    from_date: Optional[date] = Query(None, description="Từ ngày (YYYY-MM-DD)"),
    to_date: Optional[date] = Query(None, description="Đến ngày (YYYY-MM-DD)"),
    channel_code: Optional[str] = Query(None, description="Lọc theo kênh bán hàng"),
    store_code: Optional[str] = Query(None, description="Lọc theo chi nhánh"),
    search: Optional[str] = Query(None, description="Tìm theo mã đơn hoặc tên khách hàng"),
    page: int = Query(1, ge=1, description="Số trang hiện tại"),
    page_size: int = Query(20, ge=1, le=100, description="Số bản ghi trên mỗi trang"),
    ctx: EffectiveAuthContext = Depends(require_permission("reports.view_financial")),
    db: AsyncSession = Depends(get_db),
):
    has_scope, effective_store_code, effective_store_codes = _resolve_report_store_scope(ctx, store_code)
    if not has_scope:
        return APIResponse.ok(
            data=PaginatedResponse(
                items=[],
                meta=PaginationMeta.create(page=page, page_size=page_size, total_items=0),
            ),
            message="Người dùng chưa được phân công chi nhánh.",
        )

    kwargs: Dict[str, Any] = {
        "db": db,
        "from_date": from_date,
        "to_date": to_date,
        "channel_code": channel_code,
        "store_code": effective_store_code,
        "search": search,
        "page": page,
        "page_size": page_size,
    }
    if effective_store_codes is not None:
        kwargs["store_codes"] = effective_store_codes

    items, total = await report_service.get_reconciliation_orders(**kwargs)
    paginated = PaginatedResponse(
        items=items,
        meta=PaginationMeta.create(page=page, page_size=page_size, total_items=total),
    )
    return APIResponse.ok(
        data=paginated,
        message="Lấy danh sách đối soát đơn hàng thành công.",
    )


@router.get(
    "/export",
    summary="Xuất báo cáo đối soát tài chính ra định dạng CSV/Excel",
    description="Tải xuống tệp CSV định dạng chuẩn UTF-8 BOM, tương thích hoàn toàn với Microsoft Excel.",
)
async def export_reconciliation_csv(
    from_date: Optional[date] = Query(None, description="Từ ngày (YYYY-MM-DD)"),
    to_date: Optional[date] = Query(None, description="Đến ngày (YYYY-MM-DD)"),
    channel_code: Optional[str] = Query(None, description="Lọc theo kênh bán hàng"),
    store_code: Optional[str] = Query(None, description="Lọc theo chi nhánh"),
    ctx: EffectiveAuthContext = Depends(require_permission("reports.export")),
    db: AsyncSession = Depends(get_db),
):
    can_view_financial = ctx.can("reports.view_financial")
    has_scope, effective_store_code, effective_store_codes = _resolve_report_store_scope(ctx, store_code)
    if not has_scope:
        hdr = (
            "\ufeffMã Đơn,Thời Gian,Kênh Bán,Chi Nhánh,Doanh Thu\n"
            if can_view_financial
            else "\ufeffMã Đơn,Thời Gian,Kênh Bán,Chi Nhánh,Trạng Thái\n"
        )
        return Response(content=hdr, media_type="text/csv")

    kwargs: Dict[str, Any] = {
        "db": db,
        "from_date": from_date,
        "to_date": to_date,
        "channel_code": channel_code,
        "store_code": effective_store_code,
    }
    if effective_store_codes is not None:
        kwargs["store_codes"] = effective_store_codes
    if not can_view_financial:
        kwargs["include_financial"] = False

    csv_content = await report_service.export_reconciliation_csv(**kwargs)

    filename_date = date.today().strftime("%Y%m%d")
    return Response(
        content=csv_content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename=naman_doi_soat_{filename_date}.csv"
        },
    )
