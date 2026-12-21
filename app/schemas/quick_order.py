from typing import List, Literal, Optional
from pydantic import BaseModel, Field


class QuickOrderLineItemCreate(BaseModel):
    sku: str = Field(..., min_length=1, max_length=100, description="Mã SKU sản phẩm")
    product_id: Optional[str] = Field(None, max_length=64, description="ID sản phẩm nội bộ")
    title: str = Field(..., min_length=1, max_length=300, description="Tên sản phẩm hiển thị")
    quantity: float = Field(..., gt=0, le=10000, description="Số lượng đặt (hỗ trợ số thập phân cho hàng cân ký)")
    unit_price: float = Field(..., ge=0, description="Đơn giá bán (VNĐ)")
    discount_amount: float = Field(0.0, ge=0, description="Giảm giá riêng trên dòng sản phẩm (VNĐ)")
    unit: Optional[str] = Field(None, max_length=64, description="Đơn vị tính")
    note: Optional[str] = Field(None, max_length=300, description="Ghi chú riêng cho món hàng")


class QuickOrderCustomerInput(BaseModel):
    customer_id: Optional[str] = Field(None, max_length=80, description="ID khách hàng trong danh bạ UMP (nếu chọn từ Quick Search)")
    full_name: str = Field(..., min_length=1, max_length=255, description="Họ và tên khách hàng")
    phone: str = Field(..., min_length=8, max_length=32, description="Số điện thoại khách hàng")
    email: Optional[str] = Field(None, max_length=255, description="Email khách hàng (tùy chọn)")


class QuickOrderAddressInput(BaseModel):
    recipient_name: Optional[str] = Field(None, max_length=255, description="Tên người nhận (mặc định theo khách hàng)")
    phone: Optional[str] = Field(None, max_length=32, description="SĐT người nhận (mặc định theo khách hàng)")
    address1: str = Field(..., min_length=2, max_length=500, description="Số nhà, tên đường, tòa nhà / căn hộ")
    province: Optional[str] = Field(None, max_length=120)
    province_code: Optional[str] = Field(None, max_length=32)
    district: Optional[str] = Field(None, max_length=120)
    district_code: Optional[str] = Field(None, max_length=32)
    ward: Optional[str] = Field(None, max_length=120)
    ward_code: Optional[str] = Field(None, max_length=32)


class QuickOrderCreateRequest(BaseModel):
    source: Literal["zalo", "phone", "fb", "web", "staff"] = Field(
        "zalo", description="Nguồn đơn hàng (zalo, phone, fb, web, staff)"
    )
    assigned_store: Optional[str] = Field(
        None, max_length=32, description="Mã chi nhánh phân tuyến ngay (10001/10004/10005/10006/10008 hoặc null)"
    )
    customer: QuickOrderCustomerInput
    shipping_address: QuickOrderAddressInput
    line_items: List[QuickOrderLineItemCreate] = Field(..., min_length=1, max_length=100)
    order_discount_type: Literal["amount", "percent"] = Field("amount")
    order_discount_value: float = Field(0.0, ge=0)
    shipping_fee: float = Field(0.0, ge=0)
    payment_method: Literal["COD", "BANK_TRANSFER", "PAID"] = Field("COD")
    delivery_note: Optional[str] = Field(None, max_length=1000, description="Ghi chú giao hàng / khung giờ giao")
    internal_note: Optional[str] = Field(None, max_length=1000, description="Ghi chú nội bộ cho cửa hàng")
    tags: Optional[str] = Field(None, max_length=300)


class QuickOrderPermissionsUpdateRequest(BaseModel):
    allowed_roles: List[str] = Field(..., description="Danh sách role được phép dùng nút Tạo đơn nhanh")


class CustomerSyncTriggerRequest(BaseModel):
    action: Literal["seed", "backfill", "incremental"] = Field(
        "incremental", description="Loại tác vụ đồng bộ cần chạy ngay"
    )
    max_pages: int = Field(8, ge=1, le=30, description="Số trang tối đa mỗi lần chạy tay (mỗi trang 50 khách)")
