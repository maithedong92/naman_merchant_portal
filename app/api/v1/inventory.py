from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Body, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    check_store_access,
    check_store_access_by_key,
    get_current_user,
    has_cross_store_read_access,
    is_head_office_manager_or_admin,
    require_head_office_manager,
    require_staff,
    require_store_manager,
    require_super_admin,
)
from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.responses import APIResponse
from app.models.inventory import StoreInventory
from app.models.store import Store
from app.models.user import User, UserRole
from app.schemas.common import PaginatedResponse, PaginationMeta
from app.schemas.inventory import (
    InventoryBatchUpdateRequest,
    InventoryItemOverview,
    InventoryOverviewSummary,
    InventoryQuickStockUpdateRequest,
    InventoryToggleStatusRequest,
    StoreInventoryResponse,
)
from app.services.cross_channel_stock_service import cross_channel_stock_service
from app.services.inventory_service import InventoryService
from app.services.poppies_service import poppies_service

router = APIRouter(prefix="/inventory", tags=["Multi-Store Inventory"])
settings = get_settings()


class CrossChannelResyncRequest(BaseModel):
    channels: Optional[List[str]] = Field(
        default=None,
        description="Danh sách kênh cần đồng bộ lại (HARAVAN, SHOPEEFOOD, SHOPEEMART, GRABMART, SHOPEE). Để trống để đồng bộ tất cả.",
    )
    store_codes: Optional[List[str]] = Field(
        default=None,
        description="Giới hạn danh sách mã chi nhánh (10001, 10004, 10005, 10006, 10008). Để trống cho toàn bộ chi nhánh được phép.",
    )
    refresh_from_arito: bool = Field(
        default=True,
        description="Kéo tồn kho thực tế mới nhất từ Arito SQL Server (dbo.cttk) cập nhật vào UMP trước khi đẩy sang các sàn.",
    )
    sync_price: bool = Field(
        default=False,
        description="Đồng bộ kèm giá bán hiệu lực từ Poppies/UMP (chỉ áp dụng các sàn hỗ trợ đẩy giá).",
    )
    verify_after: bool = Field(
        default=True,
        description="Tự động kiểm tra lại tồn kho live trên các sàn ngay sau khi đồng bộ xong.",
    )


@router.get(
    "/overview",
    summary="Tổng quan tồn kho & trạng thái thực đơn theo chi nhánh",
    description="Truy vấn toàn bộ mặt hàng kèm số lượng tồn kho khả dụng, trạng thái Còn hàng / Tạm hết hàng và phân loại danh mục.",
)
async def get_inventory_overview(
    store_code: str = Query("10001", description="Mã chi nhánh Nam An (10001, 10004, 10005, 10006)"),
    category_id: Optional[str] = Query(None, description="Lọc theo ID danh mục"),
    status: Optional[str] = Query(None, description="Lọc trạng thái: ALL, IN_STOCK, OUT_OF_STOCK, LOW_STOCK"),
    search: Optional[str] = Query(None, description="Tìm theo tên sản phẩm, mã SKU, mã vạch"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    effective_store_code = store_code
    has_global_access = has_cross_store_read_access(current_user)
    if not has_global_access:
        if not current_user.store_code:
            return APIResponse.ok(
                data={
                    "paginated": PaginatedResponse(items=[], meta=PaginationMeta.create(page=page, page_size=page_size, total_items=0)),
                    "summary": {
                        "store_code": "",
                        "store_name": "",
                        "total_skus": 0,
                        "in_stock_count": 0,
                        "out_of_stock_count": 0,
                        "low_stock_count": 0,
                        "in_stock_skus": 0,
                        "out_of_stock_skus": 0,
                        "low_stock_skus": 0,
                        "categories_count": 0,
                    }
                },
                message="Người dùng chưa được phân công chi nhánh."
            )
        effective_store_code = current_user.store_code

    items, total, summary = await InventoryService.get_store_inventory_overview(
        store_code=effective_store_code,
        category_id=category_id,
        status=status,
        search=search,
        page=page,
        page_size=page_size,
        db=db,
    )
    paginated = PaginatedResponse(
        items=items,
        meta=PaginationMeta.create(page=page, page_size=page_size, total_items=total),
    )
    return APIResponse.ok(
        data={"paginated": paginated, "summary": summary},
        message="Lấy tổng quan tồn kho chi nhánh thành công."
    )


@router.patch(
    "/toggle",
    summary="Bật / Tắt món tức thì (In-Stock / Out-of-Stock) 1-chạm",
    description="Cập nhật trạng thái tạm hết hàng hoặc còn hàng cho 1 SKU và tự động đẩy tín hiệu tồn kho sang GrabMart và ShopeeFood.",
)
async def toggle_item_status(
    payload: InventoryToggleStatusRequest,
    current_user: User = Depends(require_staff),
    db: AsyncSession = Depends(get_db),
):
    has_global_access = (
        current_user.is_superuser
        or current_user.role == UserRole.SUPER_ADMIN.value
        or (current_user.store_code is None and current_user.role == UserRole.STORE_MANAGER.value)
    )
    if not has_global_access:
        if not current_user.store_code or current_user.store_code != payload.store_code:
            raise ForbiddenError(f"Bạn không có quyền thao tác trên chi nhánh '{payload.store_code}'.")

    inv, sync_results = await InventoryService.toggle_item_status(payload, db)
    status_text = "HẾT HÀNG (Tạm ngưng nhận món)" if payload.is_out_of_stock else "CÒN HÀNG (Đang mở bán)"
    return APIResponse.ok(
        data={"inventory": StoreInventoryResponse.model_validate(inv), "sync_results": sync_results},
        message=f"Đã chuyển SKU {payload.sku} sang trạng thái '{status_text}' và đồng bộ lên các sàn."
    )


@router.patch(
    "/quick-update",
    summary="Cập nhật nhanh số lượng tồn kho khả dụng",
    description="Điều chỉnh số lượng tồn kho khả dụng của một SKU tại một chi nhánh cụ thể.",
)
async def quick_update_stock(
    payload: InventoryQuickStockUpdateRequest,
    current_user: User = Depends(require_staff),
    db: AsyncSession = Depends(get_db),
):
    has_global_access = (
        current_user.is_superuser
        or current_user.role == UserRole.SUPER_ADMIN.value
        or (current_user.store_code is None and current_user.role == UserRole.STORE_MANAGER.value)
    )
    if not has_global_access:
        if not current_user.store_code or current_user.store_code != payload.store_code:
            raise ForbiddenError(f"Bạn không có quyền thao tác trên chi nhánh '{payload.store_code}'.")

    inv, sync_results = await InventoryService.quick_update_stock(
        store_code=payload.store_code,
        sku=payload.sku,
        new_stock=payload.new_stock,
        sync_to_channels=payload.sync_to_channels,
        db=db,
    )
    return APIResponse.ok(
        data={"inventory": StoreInventoryResponse.model_validate(inv), "sync_results": sync_results},
        message=f"Đã cập nhật tồn kho SKU {payload.sku} thành {payload.new_stock}."
    )


@router.post(
    "/sync-all",
    summary="Đồng bộ toàn bộ tồn kho chi nhánh sang ShopeeFood & GrabMart",
    description="Kích hoạt lệnh đẩy toàn bộ tồn kho của tất cả SKU thuộc chi nhánh sang các sàn đối tác đang kết nối.",
)
async def sync_all_inventory(
    store_code: str = Query(..., description="Mã chi nhánh cần đồng bộ"),
    current_user: User = Depends(require_store_manager),
    db: AsyncSession = Depends(get_db),
):
    has_global_access = (
        current_user.is_superuser
        or current_user.role == UserRole.SUPER_ADMIN.value
        or (current_user.store_code is None and current_user.role == UserRole.STORE_MANAGER.value)
    )
    if not has_global_access:
        if not current_user.store_code or current_user.store_code != store_code:
            raise ForbiddenError(f"Bạn không có quyền thao tác trên chi nhánh '{store_code}'.")

    sync_results = await InventoryService.sync_all_store_inventory(store_code, db)
    return APIResponse.ok(
        data={"sync_results": sync_results},
        message=f"Đã kích hoạt đồng bộ toàn bộ tồn kho chi nhánh {store_code} sang các sàn."
    )


@router.post(
    "/seed",
    summary="Khởi tạo danh mục & sản phẩm mẫu Nam An Market",
    description="Khởi tạo 5 danh mục hàng hóa, 16 sản phẩm tươi sống cao cấp và tồn kho cho 4 chi nhánh.",
)
async def seed_inventory_catalog(
    current_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    if settings.ENVIRONMENT.lower() == "production" and not settings.DEBUG:
        raise ForbiddenError("Endpoint khởi tạo dữ liệu mẫu bị vô hiệu hóa trong môi trường Production.")
    result = await InventoryService.seed_sample_catalog(db)
    return APIResponse.ok(
        data=result,
        message="Đã khởi tạo danh mục sản phẩm và tồn kho mẫu cho Nam An Market thành công."
    )


@router.get("/stores/{store_id}", response_model=APIResponse[List[StoreInventoryResponse]])
async def get_store_inventory(
    store_id: str,
    page: int = Query(1, ge=1, description="Số trang hiện tại"),
    page_size: int = Query(100, ge=1, le=500, description="Số bản ghi trên mỗi trang"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Retrieve paginated SKU inventory records for a given store."""
    store_stmt = select(Store).where((Store.id == store_id) | (Store.code == store_id))
    store = (await db.execute(store_stmt)).scalar_one_or_none()
    if not store:
        raise NotFoundError("Store", store_id)

    if not has_cross_store_read_access(current_user):
        check_store_access(current_user, store.id)

    stmt = (
        select(StoreInventory)
        .where(StoreInventory.store_id == store.id)
        .order_by(StoreInventory.sku)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    res = await db.execute(stmt)
    inventories = res.scalars().all()
    return APIResponse.ok(data=inventories)


@router.post("/batch-update", response_model=APIResponse[List[StoreInventoryResponse]])
async def batch_update_inventory(
    payload: InventoryBatchUpdateRequest,
    current_user: User = Depends(require_store_manager),
    db: AsyncSession = Depends(get_db)
):
    """Batch update physical stock counts per store and optionally trigger real-time stock sync."""
    await check_store_access_by_key(db, current_user, payload.store_id)
    updated = await InventoryService.update_store_inventory(payload, db)
    return APIResponse.ok(
        data=updated,
        message=f"Đã cập nhật tồn kho cho {len(updated)} SKU và kích hoạt đồng bộ đa kênh."
    )


@router.get(
    "/poppies/health",
    summary="Kiểm tra kết nối Poppies ERP POS Master Data Gateway",
    description="Kiểm tra trạng thái sẵn sàng của Poppies ERP Master Data Gateway và tổng số SKU/CTTK tồn kho khả dụng.",
)
async def get_poppies_health(
    current_user: User = Depends(get_current_user),
):
    health_data = await poppies_service.check_health()
    return APIResponse.ok(
        data=health_data,
        message="Kiểm tra trạng thái Poppies ERP Gateway thành công."
    )


@router.post(
    "/poppies/sync",
    summary="Đồng bộ Master Data (Hàng hóa, Danh mục, Tồn kho) từ Poppies ERP",
    description="Kéo danh mục, sản phẩm, giá bán VAT và tồn kho đa chi nhánh (10001, 10004, 10005, 10006) từ Poppies ERP POS Gateway vào cơ sở dữ liệu NAM-UMP.",
)
async def sync_poppies_master_data(
    branch_code: str = Query("10001", description="Mã chi nhánh đối chiếu giá bán"),
    status_filter: str = Query("01", description="Trạng thái mặt hàng: 01 (Đang kinh doanh), 02 (Ngừng kinh doanh)"),
    limit: int = Query(250, ge=1, le=1000, description="Số lượng SKU mỗi trang"),
    offset: int = Query(0, ge=0, description="Vị trí bắt đầu"),
    fetch_all: bool = Query(True, description="Đồng bộ toàn bộ danh mục kinh doanh (tất cả các trang)"),
    current_user: User = Depends(require_head_office_manager),
    db: AsyncSession = Depends(get_db),
):
    result = await poppies_service.sync_master_data_from_poppies(
        db=db,
        branch_code=branch_code,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
        fetch_all=fetch_all,
    )
    return APIResponse.ok(
        data=result,
        message=f"Đã hoàn thành đồng bộ {result.get('total_fetched', 0)} SKU từ Poppies ERP."
    )


@router.post(
    "/poppies/sync-stock",
    summary="Đồng bộ nhanh tồn kho tức thời từ Arito SQL Server (dbo.cttk)",
    description="Truy vấn dữ liệu tồn kho trực tiếp từ Arito SQL Server (dbo.cttk WITH (NOLOCK), Fail-Closed) và cập nhật số lượng tồn cho các chi nhánh.",
)
async def sync_poppies_stock_realtime(
    store_code: Optional[str] = Query(None, description="Mã chi nhánh cần đồng bộ tồn kho (để trống nếu đồng bộ toàn bộ)"),
    current_user: User = Depends(require_store_manager),
    db: AsyncSession = Depends(get_db),
):
    effective_store_code = store_code
    if store_code:
        store = await check_store_access_by_key(db, current_user, store_code)
        if store is not None and isinstance(getattr(store, "code", None), str):
            effective_store_code = store.code
    elif not is_head_office_manager_or_admin(current_user):
        raise ForbiddenError("Chỉ quản trị viên toàn chuỗi mới được phép đồng bộ tồn kho toàn bộ chi nhánh.")
    result = await poppies_service.sync_stock_cttk_realtime(
        db=db,
        store_code=effective_store_code
    )
    if result.get("fail_closed"):
        return APIResponse.ok(
            data=result,
            message=f"Đồng bộ tồn kho từ Arito bị dừng an toàn (Fail-Closed): {result.get('error') or 'Không thể kết nối Arito SQL Server.'}",
        )
    return APIResponse.ok(
        data=result,
        message=f"Đã cập nhật tồn kho trực tiếp từ Arito cho {result.get('inventories_updated', 0)} bản ghi tồn kho."
    )


@router.post(
    "/poppies/sync-and-match",
    summary="Đồng bộ toàn diện & Matching chính xác Kênh, Hàng hóa, Giá & Cấm bán từ Poppies ERP",
    description=(
        "Thực thi pipeline 4 bước: (1) Đồng bộ & chuẩn hóa 14+ kênh Canonical Poppies + gộp alias cũ, "
        "(2) Khớp nối 100% Master SKU & Barcode, (3) Đồng bộ tồn kho CTTK 4 chi nhánh, "
        "(4) Kéo bảng giá riêng & danh sách cấm bán (exclusions) cho các sàn S2S."
    ),
)
async def sync_and_match_poppies_all(
    branch_code: str = Query("10001", description="Mã chi nhánh đối chiếu giá bán"),
    sync_master_skus: bool = Query(True, description="Đồng bộ danh mục SKU & giá gốc STORE"),
    sync_stock: bool = Query(True, description="Đồng bộ tồn kho CTTK đa chi nhánh"),
    current_user: User = Depends(require_head_office_manager),
    db: AsyncSession = Depends(get_db),
):
    result = await poppies_service.sync_and_match_all_from_poppies(
        db=db,
        branch_code=branch_code,
        sync_master_skus=sync_master_skus,
        sync_stock=sync_stock,
    )
    return APIResponse.ok(
        data=result,
        message="Đã đồng bộ & matching thành công toàn bộ Kênh bán, Hàng hóa, Giá & Tồn kho từ Poppies ERP!",
    )


@router.get(
    "/cross-channel/search",
    summary="Tìm kiếm nhanh sản phẩm theo SKU, mã vạch hoặc tên để đối soát tồn đa sàn",
)
async def search_cross_channel_products(
    q: str = Query(..., min_length=1, max_length=100, description="SKU, mã vạch hoặc tên sản phẩm"),
    limit: int = Query(15, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items = await cross_channel_stock_service.search_products(db=db, query=q, limit=limit)
    return APIResponse.ok(data={"items": items, "total": len(items)})


@router.get(
    "/cross-channel/{sku}",
    summary="Kiểm tra tồn kho live của 1 sản phẩm trên tất cả các sàn kết nối",
    description=(
        "Truy vấn đồng thời tồn kho thực tế của 1 SKU (hoặc mã vạch) tại Arito ERP, UMP DB, "
        "Haravan Website, ShopeeFood, ShopeeMart, GrabMart và Shopee Mall để phát hiện lệch tồn."
    ),
)
async def inspect_cross_channel_product_stock(
    sku: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    allowed_stores: Optional[set[str]] = None
    if not has_cross_store_read_access(current_user):
        if not current_user.store_code:
            raise ForbiddenError("Tài khoản chưa được phân công chi nhánh để kiểm tra tồn kho.")
        allowed_stores = {str(current_user.store_code)}

    data = await cross_channel_stock_service.inspect_product_stock(
        db=db,
        sku_or_barcode=sku,
        allowed_store_codes=allowed_stores,
    )
    return APIResponse.ok(
        data=data,
        message=f"Đã kiểm tra tồn kho đa sàn cho SKU {data['product']['sku']}.",
    )


@router.post(
    "/cross-channel/{sku}/resync",
    summary="Đồng bộ lại tồn kho của 1 sản phẩm từ Arito sang các sàn",
    description=(
        "Kéo tồn kho live mới nhất của SKU từ Arito SQL Server (Fail-Closed), cập nhật UMP DB "
        "và đẩy tồn ngay sang các sàn đã chọn (Haravan, ShopeeFood, ShopeeMart, GrabMart, Shopee Mall)."
    ),
)
async def resync_cross_channel_product_stock(
    sku: str,
    payload: Optional[CrossChannelResyncRequest] = Body(default=None),
    current_user: User = Depends(require_staff),
    db: AsyncSession = Depends(get_db),
):
    req = payload or CrossChannelResyncRequest()
    has_global_write = (
        current_user.is_superuser
        or current_user.role == UserRole.SUPER_ADMIN.value
        or (current_user.store_code is None and current_user.role == UserRole.STORE_MANAGER.value)
    )
    allowed_stores: Optional[set[str]] = None
    if not has_global_write:
        if not current_user.store_code:
            raise ForbiddenError("Tài khoản chưa được phân công chi nhánh để đồng bộ tồn kho.")
        allowed_stores = {str(current_user.store_code)}
        if req.store_codes:
            unauthorized = [sc for sc in req.store_codes if str(sc).strip() not in allowed_stores]
            if unauthorized:
                raise ForbiddenError(
                    f"Bạn không có quyền đồng bộ tồn kho cho chi nhánh: {', '.join(unauthorized)}."
                )

    result = await cross_channel_stock_service.resync_product_stock(
        db=db,
        sku_or_barcode=sku,
        channels=req.channels,
        store_codes=req.store_codes,
        allowed_store_codes=allowed_stores,
        refresh_from_arito=req.refresh_from_arito,
        sync_price=req.sync_price,
        verify_after=req.verify_after,
        triggered_by=str(current_user.username or current_user.id),
    )
    return APIResponse.ok(
        data=result,
        message=result.get("message") or f"Đã đồng bộ tồn kho đa sàn cho SKU {sku}.",
    )

