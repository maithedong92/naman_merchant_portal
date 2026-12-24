from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CONFIGURABLE_QUICK_ORDER_ROLES = (
    "SUPER_ADMIN",
    "CS",
    "STORE_MANAGER",
    "STAFF",
)


class QuickOrderLineItemCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)

    sku: str = Field(..., min_length=1, max_length=100, description="Mã SKU sản phẩm")
    product_id: Optional[str] = Field(None, max_length=64, description="ID sản phẩm nội bộ")
    title: str = Field(..., min_length=1, max_length=300, description="Tên sản phẩm hiển thị")
    quantity: float = Field(..., ge=0.01, le=10000, description="Số lượng đặt (hỗ trợ số thập phân cho hàng cân ký, tối thiểu 0.01)")
    unit_price: float = Field(..., ge=0, le=1_000_000_000, description="Đơn giá bán (VNĐ)")
    discount_amount: float = Field(0.0, ge=0, le=1_000_000_000, description="Giảm giá riêng trên dòng sản phẩm (VNĐ)")
    unit: Optional[str] = Field(None, max_length=64, description="Đơn vị tính")
    note: Optional[str] = Field(None, max_length=300, description="Ghi chú riêng cho món hàng")


class QuickOrderCustomerInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)

    customer_id: Optional[str] = Field(None, max_length=80, description="ID khách hàng trong danh bạ UMP (nếu chọn từ Quick Search)")
    full_name: str = Field("", max_length=255, description="Họ và tên khách hàng")
    phone: str = Field("", max_length=32, description="Số điện thoại khách hàng")
    email: Optional[str] = Field(None, max_length=255, description="Email khách hàng (tùy chọn)")


class QuickOrderAddressInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)

    recipient_name: Optional[str] = Field(None, max_length=255, description="Tên người nhận (mặc định theo khách hàng)")
    phone: Optional[str] = Field(None, max_length=32, description="SĐT người nhận (mặc định theo khách hàng)")
    address1: str = Field("", max_length=500, description="Số nhà, tên đường, tòa nhà / căn hộ")
    province: Optional[str] = Field(None, max_length=120)
    province_code: Optional[str] = Field(None, max_length=32)
    district: Optional[str] = Field(None, max_length=120)
    district_code: Optional[str] = Field(None, max_length=32)
    ward: Optional[str] = Field(None, max_length=120)
    ward_code: Optional[str] = Field(None, max_length=32)


class QuickOrderCreateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)

    is_draft: bool = Field(
        False,
        description="True để lưu dưới dạng Đơn nháp (#NHAP..., cho phép chưa đủ thông tin khách/sản phẩm)",
    )
    source: Literal["zalo", "phone", "fb", "web", "staff"] = Field(
        "zalo", description="Nguồn đơn hàng (zalo, phone, fb, web, staff)"
    )
    assigned_store: Optional[str] = Field(
        None, max_length=32, description="Mã chi nhánh phân tuyến ngay (10001/10004/10005/10006/10008 hoặc null)"
    )
    customer: QuickOrderCustomerInput = Field(default_factory=QuickOrderCustomerInput)
    shipping_address: QuickOrderAddressInput = Field(default_factory=QuickOrderAddressInput)
    line_items: List[QuickOrderLineItemCreate] = Field(default_factory=list, max_length=100)
    order_discount_type: Literal["amount", "percent"] = Field("amount")
    order_discount_value: float = Field(0.0, ge=0, le=1_000_000_000)
    shipping_fee: float = Field(0.0, ge=0, le=1_000_000_000)
    payment_method: Literal["COD", "BANK_TRANSFER", "PAID"] = Field("COD")
    delivery_time: Optional[str] = Field(None, max_length=120, description="Khung giờ giao hàng dự kiến (tùy chọn)")
    delivery_note: Optional[str] = Field(None, max_length=1000, description="Ghi chú giao hàng / khung giờ giao")
    internal_note: Optional[str] = Field(None, max_length=1000, description="Ghi chú nội bộ cho cửa hàng")
    tags: Optional[str] = Field(None, max_length=300)
    client_request_id: Optional[str] = Field(
        None, max_length=80, description="Khóa chống trùng đơn (tùy chọn, bổ trợ cho header Idempotency-Key)"
    )

    @model_validator(mode="after")
    def _validate_discount_and_completeness(self) -> "QuickOrderCreateRequest":
        if self.order_discount_type == "percent" and self.order_discount_value > 100.0:
            raise ValueError("Phần trăm giảm giá toàn đơn không được vượt quá 100%.")
        if self.is_draft:
            has_any_content = bool(
                self.line_items
                or (self.customer.full_name or "").strip()
                or (self.customer.phone or "").strip()
                or (self.shipping_address.address1 or "").strip()
                or (self.delivery_note or "").strip()
                or (self.internal_note or "").strip()
                or (self.delivery_time or "").strip()
            )
            if not has_any_content:
                raise ValueError(
                    "Đơn nháp cần có ít nhất 1 thông tin (sản phẩm, tên/SĐT khách, địa chỉ hoặc ghi chú)."
                )
        else:
            if not self.line_items:
                raise ValueError("Vui lòng thêm ít nhất 1 sản phẩm vào đơn hàng.")
            if not (self.customer.full_name or "").strip():
                raise ValueError("Vui lòng nhập họ tên khách hàng.")
            if len((self.customer.phone or "").strip()) < 8:
                raise ValueError("Số điện thoại khách hàng phải có ít nhất 8 ký tự.")
            if len((self.shipping_address.address1 or "").strip()) < 2:
                raise ValueError("Vui lòng nhập địa chỉ giao hàng chi tiết (tối thiểu 2 ký tự).")
        return self


class QuickOrderUpdateRequest(QuickOrderCreateRequest):
    """Payload chỉnh sửa đơn hàng nội bộ UMP sau khi tạo."""

    edit_reason: Optional[str] = Field(
        None, max_length=300, description="Lý do chỉnh sửa đơn hàng (tùy chọn)"
    )


class QuickOrderPermissionsUpdateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)

    allowed_roles: List[str] = Field(..., description="Danh sách role được phép dùng nút Tạo đơn nhanh")

    @field_validator("allowed_roles")
    @classmethod
    def _validate_allowed_roles(cls, value: List[str]) -> List[str]:
        normalized: List[str] = []
        invalid: List[str] = []
        for raw_role in value:
            role_val = str(raw_role or "").strip().upper()
            if role_val not in CONFIGURABLE_QUICK_ORDER_ROLES:
                invalid.append(str(raw_role))
                continue
            if role_val not in normalized:
                normalized.append(role_val)
        if invalid:
            raise ValueError(
                f"Vai trò không hợp lệ cho Tạo đơn nhanh: {', '.join(invalid)}. "
                f"Chỉ hỗ trợ: {', '.join(CONFIGURABLE_QUICK_ORDER_ROLES)}."
            )
        return normalized


class CustomerSyncTriggerRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)

    action: Literal["seed", "backfill", "incremental"] = Field(
        "incremental", description="Loại tác vụ đồng bộ cần chạy ngay"
    )
    max_pages: int = Field(8, ge=1, le=30, description="Số trang tối đa mỗi lần chạy tay (mỗi trang 50 khách)")
