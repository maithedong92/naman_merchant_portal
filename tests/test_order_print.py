import json
from pathlib import Path
import re
import subprocess

ROOT_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = ROOT_DIR / "app" / "templates"
STATIC_DIR = ROOT_DIR / "app" / "static"


def _read_template(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


def _extract_js_block(source: str, anchor: str, terminator_anchor: str) -> str:
    start = source.find(anchor)
    assert start != -1, f"Could not find start anchor: {anchor}"
    end = source.find(terminator_anchor, start)
    assert end != -1, f"Could not find terminator anchor: {terminator_anchor}"
    return source[start:end]


def _extract_js_function(source: str, func_name: str) -> str:
    match = re.search(
        rf"(?:window\.{func_name}\s*=\s*(?:async\s+)?function|(?:async\s+)?function\s+{func_name})\s*\(",
        source,
    )
    assert match, f"Could not locate JS function {func_name}"
    paren_depth = 0
    param_end = -1
    for idx in range(match.end() - 1, len(source)):
        ch = source[idx]
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth == 0:
                param_end = idx
                break
    assert param_end != -1, f"Unbalanced parameter list in {func_name}"
    brace_start = source.find("{", param_end)
    assert brace_start != -1
    depth = 0
    for idx in range(brace_start, len(source)):
        ch = source[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[match.start() : idx + 1]
    raise AssertionError(f"Unbalanced braces while extracting {func_name}")


def _run_node_json(script: str):
    proc = subprocess.run(
        ["node", "-"],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=15,
    )
    return json.loads(proc.stdout.strip())


def test_order_print_modal_markup_and_css_contracts():
    orders_html = _read_template("orders.html")
    tailwind_css = (STATIC_DIR / "css" / "tailwind.css").read_text(encoding="utf-8")

    # Header Print Trigger inside #order-details-modal
    details_modal = _extract_js_block(orders_html, 'id="order-details-modal"', 'id="shopee-awb-modal"')
    assert 'id="detail-modal-print-btn"' in details_modal
    assert 'onclick="openOrderPrintModal()"' in details_modal
    assert "In đơn hàng" in details_modal

    # Dedicated Print Preview Modal #order-print-modal
    print_modal = _extract_js_block(orders_html, 'id="order-print-modal"', '{% endblock %}')
    for required_id in (
        'id="order-print-dialog"',
        'id="order-print-modal-subtitle"',
        'id="btn-print-format-a4"',
        'id="btn-print-format-k80"',
        'id="opt-print-show-prices"',
        'id="opt-print-show-internal"',
        'id="opt-print-show-checklist"',
        'id="opt-print-show-codes"',
        'id="order-print-preview-viewport"',
        'id="order-print-sheet"',
        'id="btn-execute-order-print"',
    ):
        assert required_id in print_modal, f"Missing {required_id} in #order-print-modal"
    assert "z-[10000]" in print_modal
    assert "purple-" not in print_modal

    # Shopee AWB Modal must isolate print target via printShopeeAwb()
    awb_modal = _extract_js_block(orders_html, 'id="shopee-awb-modal"', 'id="haravan-assign-modal"')
    assert 'onclick="printShopeeAwb()"' in awb_modal
    assert 'onclick="window.print()"' not in awb_modal

    # Dual-target @media print CSS & dynamic @page container
    style_block = _extract_js_block(orders_html, "<style>", "</head>" if "</head>" in orders_html else "{% endblock %}")
    assert 'body:not([data-print-target="order"]) #shopee-awb-modal' in style_block
    assert 'body[data-print-target="order"] > :not(#order-print-modal)' in style_block
    assert 'body[data-print-target="order"] #order-print-modal' in style_block
    assert 'body[data-print-target="order"][data-print-paper="k80"] #order-print-sheet' in style_block
    assert '<style id="order-print-page-style"></style>' in orders_html

    # Security invariants preserved
    assert "function escapeHtml(" not in orders_html
    assert orders_html.count('accept=".pdf,image/png,image/jpeg,image/webp"') == 4
    inline_onclick_template_vars = re.findall(r'on(?:click|change)="[^"]*\$\{[^"]*\}[^"]*"', orders_html)
    assert not inline_onclick_template_vars, f"Unsafe template interpolation inside inline handler: {inline_onclick_template_vars}"

    # Rebuilt Tailwind CSS includes all newly introduced classes
    for cls in ("max-w-\\[794px\\]", "w-\\[304px\\]", "max-h-\\[94vh\\]", "rounded-xs", "z-\\[10000\\]"):
        assert cls in tailwind_css, f"Missing rebuilt Tailwind class: {cls}"


def test_order_print_haravan_and_platform_rendering_in_node():
    base_html = _read_template("base.html")
    orders_html = _read_template("orders.html")

    escape_fn = _extract_js_function(base_html, "escapeHtml")
    format_vnd_fn = _extract_js_function(orders_html, "formatVND")
    eff_status_fn = _extract_js_function(orders_html, "getEffectiveHaravanStatus")
    format_addr_fn = _extract_js_function(orders_html, "formatHaravanAddress")
    barcode_block = _extract_js_block(orders_html, "const CODE128_PATTERNS = [", "async function openShopeeAwbModal(")
    print_engine_block = _extract_js_block(
        orders_html,
        "// =========================================================================\n    // PROFESSIONAL ORDER PRINT ENGINE",
        "// Register all Modal Functions globally",
    )

    node_script = f"""
const window = {{}};
{escape_fn}
const escapeHtml = window.escapeHtml;
const TokenManager = {{
  getUser: () => ({{ username: 'staff_10001', full_name: 'Nguyen Van A', role: 'STAFF' }})
}};
const availableStores = [
  {{ code: '10001', name: 'Nam An Market - 21 Thảo Điền', address: '21 Thảo Điền, Thủ Đức, TP.HCM', phone: '028 3519 2200' }}
];
{format_vnd_fn}
{eff_status_fn}
{format_addr_fn}
{barcode_block}
{print_engine_block}

// 1. Haravan COD Order with full address, variant, properties, item note, notes & discount
const haravanCodOrder = {{
  id: 1872521690,
  order_number: '#NA245663',
  source: 'zalo',
  created_at: '2026-11-23T07:26:00Z',
  financial_status: 'pending',
  gateway: 'COD',
  note: 'Giao gio hanh chinh, goi truoc 15 phut',
  total_line_items_price: 559800,
  total_discounts: 20000,
  total_price: 554800,
  shipping_lines: [{{ title: 'Giao nhanh', price: 15000 }}],
  customer: {{ first_name: 'Sin', last_name: '', phone: '0326255662' }},
  shipping_address: {{
    address1: '14 Bà Huyện Thanh Quan',
    ward: 'Phường Xuân Hòa',
    district: 'Quận 3',
    city: 'Hồ Chí Minh',
    phone: '0326255662'
  }},
  line_items: [
    {{
      sku: '8930001122',
      title: 'Bơ sáp Đắk Lắk hữu cơ',
      variant_title: 'Hộp 1kg',
      quantity: 2,
      price: 150000,
      note: 'Chọn quả vừa chín tới',
      properties: [{{ name: 'Đóng gói', value: 'Túi giấy' }}]
    }},
    {{
      sku: '8930009988',
      title: 'Sữa tươi thanh trùng Dalatmilk',
      variant_title: 'Default Title',
      quantity: 3,
      price: 86600
    }}
  ],
  internal: {{
    assigned_store: '10001',
    order_processing_status: 'Đã gửi vận đơn',
    shipping_carrier: 'Ahamove',
    tracking_code: 'AHA-998877',
    admin_notes: 'Uu tien chon hang date moi nhat'
  }}
}};

const dataHrv = buildPrintableOrderData(haravanCodOrder);
const htmlHrvA4Default = renderOrderPrintSheet(dataHrv, {{ format: 'a4', showPrices: true, showInternalNotes: false, showChecklist: true, showCodes: true }});
const htmlHrvA4InternalNoPrice = renderOrderPrintSheet(dataHrv, {{ format: 'a4', showPrices: false, showInternalNotes: true, showChecklist: false, showCodes: false }});
const htmlHrvK80 = renderOrderPrintSheet(dataHrv, {{ format: 'k80', showPrices: true, showInternalNotes: true, showChecklist: true, showCodes: true }});

// 2. Haravan Paid + Cancelled Order
const haravanCancelledOrder = {{
  id: 1872281749,
  order_number: '#NA245643',
  source: 'web',
  created_at: '2026-11-23T06:34:00Z',
  financial_status: 'paid',
  cancelled_status: 'cancelled',
  total_price: 250000,
  customer: {{ first_name: 'Anh', last_name: 'Bình', phone: '0909111222' }},
  shipping_address: {{ address1: '303 Nguyễn Văn Trỗi', district: 'Phú Nhuận', city: 'TP.HCM' }},
  line_items: [{{ sku: 'SKU01', title: 'Táo Envy', quantity: 1, price: 250000 }}],
  internal: {{
    assigned_store: '10006',
    order_processing_status: 'Đã hủy',
    cancel_info: {{ reason: 'Khách hàng yêu cầu hủy', note: 'Khách đặt nhầm địa chỉ chi nhánh', cancelled_at: '2026-11-23T07:10:00Z', cancelled_by: 'cs_user' }}
  }}
}};
const dataCancelled = buildPrintableOrderData(haravanCancelledOrder);
const htmlCancelled = renderOrderPrintSheet(dataCancelled, {{ format: 'a4', showPrices: true, showInternalNotes: false, showChecklist: true, showCodes: true }});

// 3. Platform GrabMart Order (virtual contact + driver + weighted/OOS + modifiers)
const grabOrder = {{
  id: 'ord-grab-1',
  order_code: 'NAM-GM-104',
  channel_code: 'GRABMART',
  channel_order_id: 'GM-99012-XYZ',
  status: 'PREPARING',
  store_code: '10005',
  store_name: 'Nam An Market - 17 Mai Chí Thọ',
  customer_name: 'Chị Thảo',
  customer_phone: '0901234567',
  delivery_address: 'Diamond Island, Tòa Brilliant, Thủ Đức, TP.HCM',
  driver_name: 'Tài xế Minh',
  driver_phone: '0911223344',
  subtotal_amount: 320000,
  discount_amount: 30000,
  delivery_fee: 18000,
  total_amount: 308000,
  is_edited: true,
  virtual_contact: {{ phoneNumber: '19002345', PIN: '849201', expiredAt: '2026-11-23T12:00:00Z' }},
  order_time: '2026-11-23T08:00:00Z',
  estimated_ready_time: '2026-11-23T08:25:00Z',
  items: [
    {{
      sku: '200145',
      item_name: 'Cá hồi Na Uy fillet tươi',
      quantity: 1,
      unit_price: 320000,
      total_price: 320000,
      notes: 'Cắt làm 2 phần',
      modifiers: [{{ name: 'Không ướp gia vị' }}]
    }}
  ],
  grab_edit_context: {{
    items: [
      {{
        sku: '200145',
        soldByWeight: true,
        weight: 0.5,
        outOfStockInstruction: {{ replacementItems: [{{ replacementItemID: '200146', quantity: 1 }}] }}
      }}
    ]
  }}
}};
const dataGrab = buildPrintableOrderData(grabOrder);
const htmlGrab = renderOrderPrintSheet(dataGrab, {{ format: 'a4', showPrices: true, showInternalNotes: false, showChecklist: true, showCodes: true }});

// 4. Platform ShopeeMart Order + XSS Stress Test
const xssOrder = {{
  id: 'ord-sm-xss',
  order_code: 'NAM-SM-777',
  channel_code: 'SHOPEEMART',
  channel_order_id: '261123XSS<script>alert(1)<\\/script>',
  status: 'READY',
  store_code: '10004',
  customer_name: '<img src=x onerror="window.__xss=1">Khách XSS',
  customer_phone: '0900000000',
  delivery_address: '46 Hưng Phúc <script>alert(2)<\\/script>',
  driver_name: '<img src=x onerror=alert(3)>',
  note: '<script>evil()<\\/script>Khong bam chuong',
  subtotal_amount: 100000,
  total_amount: 100000,
  items: [
    {{ sku: 'SKU<img src=x>', item_name: 'Bánh <script>x()<\\/script>', quantity: 2, unit_price: 50000, total_price: 100000, notes: '<img src=y>' }}
  ]
}};
const dataXss = buildPrintableOrderData(xssOrder);
const htmlXssA4 = renderOrderPrintSheet(dataXss, {{ format: 'a4', showPrices: true, showInternalNotes: true, showChecklist: true, showCodes: true }});
const htmlXssK80 = renderOrderPrintSheet(dataXss, {{ format: 'k80', showPrices: true, showInternalNotes: true, showChecklist: true, showCodes: true }});

console.log(JSON.stringify({{
  dataHrv,
  htmlHrvA4Default,
  htmlHrvA4InternalNoPrice,
  htmlHrvK80,
  dataCancelled,
  htmlCancelled,
  dataGrab,
  htmlGrab,
  htmlXssA4,
  htmlXssK80
}}));
"""
    res = _run_node_json(node_script)

    # Assert Haravan COD normalization & A4/K80 rendering
    hrv = res["dataHrv"]
    assert hrv["isHaravan"] is True
    assert hrv["orderCode"] == "#NA245663"
    assert hrv["totalLines"] == 2
    assert hrv["totalQty"] == 5
    assert hrv["store"]["code"] == "10001"
    assert "21 Thảo Điền" in hrv["store"]["address"]
    assert hrv["payment"]["codAmount"] == 554800
    assert "14 Bà Huyện Thanh Quan, Phường Xuân Hòa, Quận 3, Hồ Chí Minh" in hrv["customer"]["address"]

    a4_def = res["htmlHrvA4Default"]
    assert "max-w-[794px]" in a4_def
    assert "PHIẾU ĐƠN HÀNG" in a4_def
    assert "#NA245663" in a4_def
    assert "8930001122" in a4_def
    assert "Hộp 1kg" in a4_def
    assert "Đóng gói: Túi giấy" in a4_def
    assert "Chọn quả vừa chín tới" in a4_def
    assert "Default Title" not in a4_def
    assert "AHA-998877" in a4_def
    assert "Giao gio hanh chinh" in a4_def
    assert "Uu tien chon hang date moi nhat" not in a4_def  # Hidden unless toggled ON
    assert "Người soạn hàng" in a4_def
    assert "<svg" in a4_def

    a4_no_price = res["htmlHrvA4InternalNoPrice"]
    assert "PHIẾU SOẠN HÀNG (KHÔNG HIỆN GIÁ)" in a4_no_price
    assert "Uu tien chon hang date moi nhat" in a4_no_price
    assert "Đơn giá" not in a4_no_price
    assert "Thành tiền" not in a4_no_price
    assert "Tiền cần thu khách" not in a4_no_price
    assert "Người soạn hàng" not in a4_no_price
    assert "<svg" not in a4_no_price

    k80 = res["htmlHrvK80"]
    assert "w-[304px]" in k80
    assert "#NA245663" in k80
    assert "THU KHÁCH (COD):" in k80
    assert "Uu tien chon hang date moi nhat" in k80

    # Assert Haravan Cancelled & Paid handling
    assert res["dataCancelled"]["isCancelled"] is True
    assert res["dataCancelled"]["payment"]["codAmount"] == 0
    assert "303 Nguyễn Văn Trỗi" in res["dataCancelled"]["store"]["address"]
    assert "ĐƠN HÀNG ĐÃ BỊ HỦY" in res["htmlCancelled"]
    assert "Khách đặt nhầm địa chỉ chi nhánh" in res["htmlCancelled"]

    # Assert GrabMart Platform normalization & rendering
    grab = res["dataGrab"]
    assert grab["isHaravan"] is False
    assert grab["channelLabel"] == "GrabMart"
    assert grab["payment"]["codAmount"] == 0
    assert "17 Mai Chí Thọ" in grab["store"]["address"]
    assert "19002345" in res["htmlGrab"]
    assert "849201" in res["htmlGrab"]
    assert "Tài xế Minh" in res["htmlGrab"]
    assert "Bán theo ký (0.5)" in res["htmlGrab"]
    assert "Khi hết hàng đổi sang: 200146 x1" in res["htmlGrab"]
    assert "Không ướp gia vị" in res["htmlGrab"]

    # Assert XSS Payloads strictly escaped in both A4 and K80
    for rendered_xss in (res["htmlXssA4"], res["htmlXssK80"]):
        assert "<script" not in rendered_xss.lower()
        assert "<img" not in rendered_xss.lower()
        assert "&lt;img src=x onerror=" in rendered_xss
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered_xss
