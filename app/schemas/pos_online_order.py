from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


class NormalizedOnlineOrderItem(BaseModel):
    """Normalized line item returned to AI-POS F10 Online Order import flow."""

    sku: str = Field(..., description="Internal SKU (29xxxx, combo 28xxxx, or platform item ID fallback)")
    barcode: Optional[str] = Field(default=None, description="Clean non-empty product barcode")
    name: str = Field(..., description="Normalized product display name")
    title: str = Field(..., description="Alias of name for direct AI-POS mapping")
    variant_title: Optional[str] = Field(default=None, description="Haravan variant label (e.g. 300G, 500G)")
    quantity: float = Field(..., description="Quantity in kg when is_weight_item=True, else ordered pack/piece count")
    ordered_quantity: int = Field(..., description="Raw ordered pack/piece count from Haravan or marketplace")
    conversion_rate: float = Field(default=1.0, description="kg per ordered pack for weight items, else 1.0")
    unit: str = Field(default="Cái", description="'KG' for weight items, 'Combo' for 28xxxx, else master unit")
    is_weight_item: bool = Field(default=False, description="True if item is weighed/priced per KG in POS/ERP")
    is_combo_kit: bool = Field(default=False, description="True if SKU follows combo/kit 28xxxx convention")
    price: float = Field(..., description="Unit selling price in VND aligned with quantity (per KG or per unit)")
    original_price: float = Field(..., description="Pre-discount unit price in VND aligned with quantity")
    pack_price: float = Field(..., description="Raw per-pack selling price from Haravan or marketplace")
    line_discount: float = Field(default=0.0, description="Total discount applied to this line in VND")
    line_total: float = Field(..., description="Net line amount in VND after line discount")
    external_item_id: Optional[str] = Field(default=None, description="Platform or Haravan line/dish ID")
    notes: Optional[str] = Field(default=None, description="Item-level customer notes or specifications")
    properties: List[Dict[str, Any]] = Field(default_factory=list, description="Line properties or modifiers")
    sku_match_status: Literal["MATCHED", "COMBO_KIT", "UNMATCHED_EXTERNAL_ID"] = Field(
        default="MATCHED",
        description="Whether SKU matched UMP master catalog, is a combo/kit, or is an external platform ID",
    )


class NormalizedOnlineOrder(BaseModel):
    """Normalized online order header + items returned to AI-POS F10 workflow."""

    order_number: str
    order_code: str
    external_order_id: str
    display_order_id: Optional[str] = None
    origin_table: Literal["haravan_orders", "unified_orders"]
    matched_by: Literal[
        "order_number",
        "order_id",
        "order_code",
        "channel_order_id",
        "display_order_id",
        "tracking_code",
    ]
    source_name: str
    channel_code: str
    channel_name: Optional[str] = None
    arito_channel_code: Optional[str] = None
    has_partner_pricing: bool = False
    earn_enabled: bool = False
    branch_code: Optional[str] = None
    branch_name: Optional[str] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    raw_customer_phone: Optional[str] = None
    is_phone_masked: bool = False
    delivery_address: Optional[str] = None
    note: Optional[str] = None
    customer_note: Optional[str] = None
    admin_note: Optional[str] = None
    tracking_code: Optional[str] = None
    carrier: Optional[str] = None
    subtotal_price: float = 0.0
    discount_amount: float = 0.0
    delivery_fee: float = 0.0
    total_price: float = 0.0
    financial_status: str = "pending"
    fulfillment_status: str = "notfulfilled"
    status: Literal[
        "PENDING",
        "CONFIRMED",
        "PREPARING",
        "READY",
        "SHIPPING",
        "COMPLETED",
        "CANCELLED",
    ]
    processing_status: Optional[str] = None
    is_cancelled: bool = False
    cancel_reason: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    items: List[NormalizedOnlineOrderItem] = Field(default_factory=list)


class PosOnlineOrderSearchResult(BaseModel):
    """Search response containing matching normalized online orders."""

    total: int
    items: List[NormalizedOnlineOrder] = Field(default_factory=list)
