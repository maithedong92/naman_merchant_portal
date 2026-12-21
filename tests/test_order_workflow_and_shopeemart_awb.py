from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import subprocess
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import (
    get_current_active_user,
    get_current_user,
    get_db,
)
from app.core.database import Base
from app.core.exceptions import BadRequestError, ValidationError
from app.main import app
from app.models.channel import Channel
from app.models.order import OrderItem, UnifiedOrder, UnifiedOrderStatus
from app.models.store import Store
from app.models.user import User, UserRole
from app.modules.haravan.sync_worker import HaravanSyncWorker
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.modules.shopeemart.service import ShopeeMartAPIError, ShopeeMartClient, shopeemart_client
from app.schemas.order import OrderFilterParams, OrderStatusUpdateSchema
from app.services.file_service import file_service
from app.services.haravan_order_service import HaravanOrderService, haravan_order_service
from app.services.order_service import OrderService

ROOT_DIR = Path(__file__).resolve().parent.parent
BASE_HTML_PATH = ROOT_DIR / "app" / "templates" / "base.html"
ORDERS_HTML_PATH = ROOT_DIR / "app" / "templates" / "orders.html"
QR_VENDOR_PATH = ROOT_DIR / "app" / "static" / "vendor" / "qrcode.min.js"


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def cs_user():
    return User(
        id="cs-wf-1",
        username="cs_operator",
        email="cs@namanmarket.com",
        role=UserRole.CS.value,
        store_id=None,
        is_active=True,
        is_superuser=False,
    )


@pytest.fixture
def staff_10001():
    u = User(
        id="staff-wf-1",
        username="staff_10001",
        email="s10001@namanmarket.com",
        role=UserRole.STAFF.value,
        store_id="st-10001",
        is_active=True,
        is_superuser=False,
    )
    u.store = Store(id="st-10001", code="10001A", name="Nguyễn Văn Trỗi", is_active=True)
    return u


@pytest.fixture
def super_admin():
    return User(
        id="admin-wf-1",
        username="admin",
        email="admin@namanmarket.com",
        role=UserRole.SUPER_ADMIN.value,
        store_id=None,
        is_active=True,
        is_superuser=True,
    )


@pytest.fixture
def read_only_user():
    return User(
        id="ro-wf-1",
        username="auditor",
        email="auditor@namanmarket.com",
        role=UserRole.READ_ONLY.value,
        store_id=None,
        is_active=True,
        is_superuser=False,
    )


async def _make_haravan_sqlite_svc(docs):
    """Build an in-memory SQLite session factory seeded with HaravanOrder docs."""
    from app.models.haravan_order import HaravanOrder

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with session_local() as db:
        for d in docs:
            payload = {k: v for k, v in d.items() if k != "internal"}
            internal = d.get("internal") or {}
            mirrors = HaravanOrder.extract_mirror_fields(payload, internal)
            db.add(
                HaravanOrder(
                    id=str(d["id"]),
                    **mirrors,
                    payload=payload,
                    internal=internal,
                )
            )
        await db.commit()

    return engine, HaravanOrderService(session_factory=session_local)


def _extract_js_function(source: str, func_name: str) -> str:
    match = re.search(rf"(?:async\s+)?function\s+{func_name}\s*\(", source)
    assert match, f"Could not find {func_name}"
    paren_depth = 0
    param_end = -1
    for idx in range(match.end() - 1, len(source)):
        if source[idx] == "(":
            paren_depth += 1
        elif source[idx] == ")":
            paren_depth -= 1
            if paren_depth == 0:
                param_end = idx
                break
    brace_start = source.find("{", param_end)
    depth = 0
    for idx in range(brace_start, len(source)):
        if source[idx] == "{":
            depth += 1
        elif source[idx] == "}":
            depth -= 1
            if depth == 0:
                return source[match.start() : idx + 1]
    raise AssertionError(f"Unbalanced braces in {func_name}")


# ==============================================================================
# 1. Haravan Ship Flow (CS + Waybill File Upload + UI Popup/List Buttons)
# ==============================================================================

def test_haravan_ship_allows_cs_blocks_readonly_and_upload_uses_tracking(client, cs_user, read_only_user):
    app.dependency_overrides[get_current_user] = lambda: cs_user
    try:
        fake_updated = {"id": "1001", "internal": {"order_processing_status": "Đã gửi vận đơn"}}
        with patch.object(haravan_order_service, "ship_order", AsyncMock(return_value=fake_updated)) as mock_ship:
            res = client.post(
                "/api/v1/haravan/orders/1001/ship",
                json={"tracking_code": "AHA-999", "carrier": "Ahamove", "note": "Giao nhanh"},
            )
        assert res.status_code == 200
        assert res.json()["data"]["internal"]["order_processing_status"] == "Đã gửi vận đơn"
        mock_ship.assert_awaited_once()

        # CS can also upload tracking file
        with (
            patch.object(haravan_order_service, "get_order_detail", AsyncMock(return_value={"id": "1001"})),
            patch.object(file_service, "upload_file", AsyncMock(return_value=(True, "https://cdn.example/wb.pdf", None))) as mock_up,
            patch.object(haravan_order_service, "attach_order_file", AsyncMock(return_value=fake_updated)) as mock_att,
        ):
            up_res = client.post(
                "/api/v1/haravan/orders/1001/files/upload",
                data={"file_type": "tracking"},
                files={"file": ("waybill.pdf", io.BytesIO(b"%PDF-1.4 mock"), "application/pdf")},
            )
        assert up_res.status_code == 200
        mock_up.assert_awaited_once()
        mock_att.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()

    # READ_ONLY blocked with 403 on ship
    app.dependency_overrides[get_current_user] = lambda: read_only_user
    try:
        res_ro = client.post(
            "/api/v1/haravan/orders/1001/ship",
            json={"tracking_code": "AHA-999", "carrier": "Ahamove"},
        )
        assert res_ro.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_orders_html_has_haravan_ship_in_popup_list_and_upload_modal():
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")

    # Detail modal & card & table all show Ship for BOTH 'Đã phân tuyến' and 'Đã đóng gói'
    assert html.count("(procStatus === 'Đã phân tuyến' || procStatus === 'Đã đóng gói')") == 3
    assert "const canShipOrder = canFulfillOrder;" in html
    assert "const canFulfillOrder = caps.canProcess;" in html
    assert "canProcess: window.can('orders.process')" in html

    # Ship modal has optional file upload & z-[10000] stacking above detail modal
    assert 'id="ship-input-file"' in html
    assert 'id="ship-existing-file-info"' in html
    assert 'id="haravan-ship-modal" class="hidden fixed inset-0 z-[10000]' in html

    ship_fn = _extract_js_function(html, "executeHaravanShip")
    assert "formData.append('file_type', 'tracking')" in ship_fn
    assert "/api/v1/haravan/orders/${encodeURIComponent(currentHaravanOrderId)}/files/upload" in ship_fn
    assert "/api/v1/haravan/orders/${encodeURIComponent(currentHaravanOrderId)}/ship" in ship_fn


# ==============================================================================
# 2. Accurate Full-Scope KPI Summary (Haravan & Unified Channels)
# ==============================================================================

@pytest.mark.asyncio
async def test_haravan_summary_counts_full_scope_independently_of_pagination(client, super_admin, staff_10001):
    vn_tz = timezone(timedelta(hours=7))
    now_vn = datetime.now(vn_tz)
    yesterday_vn = now_vn - timedelta(days=2)

    docs = [
        {"id": "1", "order_number": "#NA1", "cancelled_status": "uncancelled", "total_price": 100000, "internal": {"order_processing_status": "Đơn hàng mới", "assigned_store": None}},
        {"id": "2", "order_number": "#NA2", "cancelled_status": "uncancelled", "total_price": 200000, "internal": {"order_processing_status": "Đã phân tuyến", "assigned_store": "10001A"}},
        {"id": "3", "order_number": "#NA3", "cancelled_status": "uncancelled", "total_price": 300000, "internal": {"order_processing_status": "Đã đóng gói", "assigned_store": "10002A"}},
        {"id": "4", "order_number": "#NA4", "cancelled_status": "uncancelled", "total_price": 400000, "internal": {"order_processing_status": "Đã gửi vận đơn", "assigned_store": "10001A"}},
        {
            "id": "5",
            "order_number": "#NA5",
            "cancelled_status": "uncancelled",
            "total_price": 500000,
            "created_at": now_vn.isoformat(),
            "internal": {
                "order_processing_status": "Hoàn thành",
                "assigned_store": "10001A",
                "completed_at": now_vn.isoformat(),
                "completion_info": {"actual_total": 520000, "completed_at": now_vn.isoformat()},
            },
        },
        {
            "id": "6",
            "order_number": "#NA6",
            "cancelled_status": "uncancelled",
            "total_price": 700000,
            "created_at": yesterday_vn.isoformat(),
            "internal": {
                "order_processing_status": "Hoàn thành",
                "assigned_store": "10001A",
                "completed_at": yesterday_vn.isoformat(),
                "completion_info": {"actual_total": 700000, "completed_at": yesterday_vn.isoformat()},
            },
        },
        {"id": "7", "order_number": "#NA7", "cancelled_status": "cancelled", "total_price": 150000, "internal": {"order_processing_status": "Đã hủy", "assigned_store": None}},
    ]

    engine, svc = await _make_haravan_sqlite_svc(docs)
    try:
        summary_admin = await svc.get_orders_summary(super_admin)
        assert summary_admin["total_orders"] == 7
        assert summary_admin["unassigned_count"] == 1
        assert summary_admin["assigned_count"] == 1
        assert summary_admin["packed_count"] == 1
        assert summary_admin["shipped_count"] == 1
        assert summary_admin["completed_count"] == 2
        assert summary_admin["completed_today_count"] == 1
        assert summary_admin["revenue_today"] == 520000.0

        # Branch user only counts store 10001A
        summary_branch = await svc.get_orders_summary(staff_10001)
        assert summary_branch["total_orders"] == 4
        assert summary_branch["unassigned_count"] == 0
        assert summary_branch["assigned_count"] == 1
        assert summary_branch["packed_count"] == 0
        assert summary_branch["shipped_count"] == 1
        assert summary_branch["completed_today_count"] == 1
        assert summary_branch["revenue_today"] == 520000.0
    finally:
        await engine.dispose()

    # API endpoint wiring check
    app.dependency_overrides[get_current_user] = lambda: super_admin
    try:
        with patch.object(haravan_order_service, "get_orders_summary", AsyncMock(return_value=summary_admin)):
            res = client.get("/api/v1/haravan/summary")
        assert res.status_code == 200
        assert res.json()["data"]["packed_count"] == 1
        assert res.json()["data"]["total_orders"] == 7
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_unified_order_summary_respects_channel_code_and_total_orders(client, super_admin):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_local() as db:
        ch_grab = Channel(id="ch-grab", code="GRABMART", name="GrabMart")
        ch_shop = Channel(id="ch-shop", code="SHOPEEMART", name="ShopeeMart")
        st = Store(id="st-1", code="10001", name="Nguyen Van Troi")
        db.add_all([ch_grab, ch_shop, st])

        now_utc = datetime.now(timezone.utc)
        db.add_all([
            UnifiedOrder(
                id="o-g1", order_code="GM-1", channel_order_id="GM-1", channel_id="ch-grab", store_id="st-1",
                status=UnifiedOrderStatus.PENDING, total_amount=100000, subtotal_amount=100000, created_at=now_utc
            ),
            UnifiedOrder(
                id="o-g2", order_code="GM-2", channel_order_id="GM-2", channel_id="ch-grab", store_id="st-1",
                status=UnifiedOrderStatus.DELIVERED, total_amount=250000, subtotal_amount=250000, created_at=now_utc
            ),
            UnifiedOrder(
                id="o-s1", order_code="SM-1", channel_order_id="SM-1", channel_id="ch-shop", store_id="st-1",
                status=UnifiedOrderStatus.PENDING, total_amount=900000, subtotal_amount=900000, created_at=now_utc
            ),
        ])
        await db.commit()

        grab_summary = await OrderService.get_order_summary(None, db, channel_code="GRABMART")
        assert grab_summary["total_orders"] == 2
        assert grab_summary["pending_count"] == 1
        assert grab_summary["delivered_today_count"] == 1
        assert grab_summary["revenue_today"] == 250000.0

        all_summary = await OrderService.get_order_summary(None, db)
        assert all_summary["total_orders"] == 3
        assert all_summary["pending_count"] == 2

    await engine.dispose()

    # Frontend wiring checks
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    load_fn = _extract_js_function(html, "loadOrdersFeed")
    assert "/api/v1/haravan/summary" in load_fn
    assert "summaryParams.append('channel_code', currentFilter.channel_code)" in load_fn
    summary_fn = _extract_js_function(html, "renderSummary")
    assert "kpi-pending-count" in summary_fn
    assert "kpi-preparing-count" in summary_fn
    assert "kpi-ready-count" in summary_fn
    assert "kpi-delivering-count" in summary_fn
    assert "kpi-revenue-today" in summary_fn
    assert "kpi-all-count" not in summary_fn


# ==============================================================================
# 3. Mandatory Cancellation Details & Hide Assign Button on Cancelled Orders
# ==============================================================================

@pytest.mark.asyncio
async def test_cancel_requires_clear_detail_haravan_and_manual_platform(super_admin):
    engine_hrv, svc = await _make_haravan_sqlite_svc([
        {"id": "1000", "order_number": "#NA1000", "internal": {"order_processing_status": "Đơn hàng mới"}},
    ])
    try:
        for bad_note in ("", "   ", "Hủy", "1234"):
            with pytest.raises(BadRequestError):
                await svc.cancel_order("1000", "Khách hàng yêu cầu hủy", bad_note, super_admin)

        with patch("app.services.haravan_order_service.arito_service.get_inventory_by_skus", new_callable=AsyncMock, return_value={}):
            cancelled = await svc.cancel_order("1000", "Khách hàng yêu cầu hủy", "Khách gọi đổi địa chỉ khác", super_admin)
            assert cancelled["internal"]["order_processing_status"] == "Đã hủy"
            assert cancelled["internal"]["cancel_note"] == "Khách gọi đổi địa chỉ khác"
    finally:
        await engine_hrv.dispose()

    # Platform OrderService: manual CANCELLED without >= 5 char detail raises ValidationError; webhook exempt
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_local() as db:
        ch = Channel(id="ch-1", code="GRABMART", name="GrabMart")
        st = Store(id="st-1", code="10001", name="Store 1")
        db.add_all([ch, st])
        o_manual = UnifiedOrder(
            id="om-1", order_code="GM-M1", channel_order_id="GM-M1", channel_id="ch-1", store_id="st-1",
            status=UnifiedOrderStatus.PENDING, total_amount=100000, subtotal_amount=100000
        )
        o_webhook = UnifiedOrder(
            id="ow-1", order_code="GM-W1", channel_order_id="GM-W1", channel_id="ch-1", store_id="st-1",
            status=UnifiedOrderStatus.PENDING, total_amount=100000, subtotal_amount=100000
        )
        db.add_all([o_manual, o_webhook])
        await db.commit()

        with pytest.raises(ValidationError):
            await OrderService.update_order_status(
                "om-1",
                OrderStatusUpdateSchema(new_status=UnifiedOrderStatus.CANCELLED, cancellation_reason="Hủy", changed_by="OPERATOR_PORTAL"),
                db,
                sync_to_channel=False,
            )

        # Webhook update allowed even without long operator text
        updated_w = await OrderService.update_order_status(
            "ow-1",
            OrderStatusUpdateSchema(new_status=UnifiedOrderStatus.CANCELLED, cancellation_reason="", changed_by="SHOPEEMART_WEBHOOK"),
            db,
            sync_to_channel=False,
        )
        assert updated_w.status == UnifiedOrderStatus.CANCELLED

    await engine.dispose()


def test_orders_html_cancel_modal_requires_note_and_hides_assign_on_cancelled():
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    assert '<textarea id="cancel-modal-note" rows="3" required' in html
    assert 'id="cancel-order-modal" class="hidden fixed inset-0 z-[10000]' in html

    cancel_fn = _extract_js_function(html, "executeCancelOrder")
    assert "reasonNote.length < 5" in cancel_fn
    assert "noteEl.focus()" in cancel_fn

    # All 3 Assign buttons must guard against Hoàn thành and Đã hủy
    assign_guards = html.count(
        "canDispatch && procStatus !== 'Hoàn thành' && procStatus !== 'Đã hủy' && (isUnassigned || procStatus === 'Đơn hàng mới' || procStatus === 'Yêu cầu phân tuyến lại')"
    )
    assert assign_guards == 3


# ==============================================================================
# 4. ShopeeMart Real AWB PDF + Thermal Replica + Code128/QR + Status Poll Fix
# ==============================================================================

@pytest.mark.asyncio
async def test_shopeemart_logistics_post_and_fetch_or_create_pdf():
    sc = ShopeeMartClient()
    sc.partner_id = "123456"
    sc.partner_key = "secret"
    sc.shop_id = "1925850296"
    sc.access_token = "tok"

    # Parameter & result endpoints must use POST with order_list body
    with patch.object(sc, "call_api", AsyncMock(return_value={"response": {"result_list": []}})) as mock_call:
        await sc.get_shipping_document_parameter("261122VQDT1H36", shop_id="1925850296", package_number="PKG1")
        mock_call.assert_awaited_once_with(
            method="POST",
            path="/api/v2/logistics/get_shipping_document_parameter",
            shop_id="1925850296",
            body={"order_list": [{"order_sn": "261122VQDT1H36", "package_number": "PKG1"}]},
        )

    with patch.object(sc, "call_api", AsyncMock(return_value={"response": {"result_list": []}})) as mock_call:
        await sc.get_shipping_document_result("261122VQDT1H36", document_type="NORMAL_AIR_WAYBILL", shop_id="1925850296", package_number="PKG1")
        mock_call.assert_awaited_once_with(
            method="POST",
            path="/api/v2/logistics/get_shipping_document_result",
            shop_id="1925850296",
            body={"order_list": [{"order_sn": "261122VQDT1H36", "shipping_document_type": "NORMAL_AIR_WAYBILL", "package_number": "PKG1"}]},
        )

    # Full fetch_or_create fallback: initial download raises -> create -> poll READY -> download PDF
    with (
        patch.object(sc, "get_order_detail", AsyncMock(return_value={"response": {"order_list": [{"package_list": [{"package_number": "PKG1"}]}]}})),
        patch.object(sc, "get_tracking_number", AsyncMock(return_value={"response": {"tracking_number": "VN-BE-123"}})),
        patch.object(sc, "get_shipping_document_parameter", AsyncMock(return_value={"response": {"result_list": [{"selectable_shipping_document_type": ["NORMAL_AIR_WAYBILL"], "suggest_shipping_document_type": "NORMAL_AIR_WAYBILL"}]}})),
        patch.object(sc, "download_shipping_document_bytes", AsyncMock(side_effect=[ValueError("print first"), b"%PDF-1.4\n..."])) as mock_dl,
        patch.object(sc, "create_shipping_document", AsyncMock(return_value={"response": {"result_list": [{"order_sn": "261122VQDT1H36"}]}})) as mock_create,
        patch.object(sc, "get_shipping_document_result", AsyncMock(return_value={"response": {"result_list": [{"status": "READY"}]}})),
    ):
        pdf_bytes, used_type = await sc.fetch_or_create_shipping_document_pdf("261122VQDT1H36", shop_id="1925850296")
    assert pdf_bytes.startswith(b"%PDF")
    assert used_type == "NORMAL_AIR_WAYBILL"
    assert mock_dl.await_count == 2
    mock_create.assert_awaited_once()


def test_shopeemart_download_awb_and_awb_data_endpoints(client, staff_10001):
    engine_order = UnifiedOrder(
        id="sm-ord-1",
        order_code="NAM-SM-01",
        channel_order_id="261122VQDT1H36",
        display_order_id="22VQDT1H36",
        channel_id="ch-sm",
        store_id="st-10001",
        status=UnifiedOrderStatus.DELIVERED,
        customer_name="Phạm Thị Bích",
        delivery_address="41/34/10, Nguyễn Oanh, Gò Vấp, TP.HCM",
        total_amount=150000.0,
        subtotal_amount=150000.0,
        raw_payload={"shop_id": "1925850296"},
        store=Store(id="st-10001", code="10001", name="Nam An Market Nguyễn Văn Trỗi", address="Số 303 Nguyễn Văn Trỗi"),
        items=[OrderItem(id="it-1", item_name="Bánh Quy Chessmen", sku="SKU-1", quantity=1, unit_price=150000.0, total_price=150000.0)],
    )

    mock_db = AsyncMock()
    mock_res = MagicMock()
    mock_scalars = MagicMock()
    mock_scalars.first.return_value = engine_order
    mock_res.scalars.return_value = mock_scalars
    mock_db.execute = AsyncMock(return_value=mock_res)

    app.dependency_overrides[get_current_active_user] = lambda: staff_10001
    app.dependency_overrides[get_db] = lambda: mock_db
    try:
        # 1. PDF unavailable -> 422 JSON fallback payload (never broken binary download)
        with (
            patch("app.modules.shopeemart.router._authorize_shopeemart_access", AsyncMock(return_value=engine_order)),
            patch("app.modules.shopeemart.router._resolve_shop_id_for_order", AsyncMock(return_value="1925850296")),
            patch.object(shopeemart_client, "fetch_or_create_shipping_document_pdf", AsyncMock(side_effect=ValueError("Instant order not printable"))),
        ):
            res_422 = client.get("/api/v1/shopeemart/orders/261122VQDT1H36/download-awb")
        assert res_422.status_code == 422
        assert res_422.json()["error_code"] == "SHOPEE_AWB_UNAVAILABLE"
        assert res_422.json()["data"]["fallback_template_available"] is True

        # 2. PDF available -> 200 application/pdf
        with (
            patch("app.modules.shopeemart.router._authorize_shopeemart_access", AsyncMock(return_value=engine_order)),
            patch("app.modules.shopeemart.router._resolve_shop_id_for_order", AsyncMock(return_value="1925850296")),
            patch.object(shopeemart_client, "fetch_or_create_shipping_document_pdf", AsyncMock(return_value=(b"%PDF-1.4\nOK", "THERMAL_AIR_WAYBILL"))),
        ):
            res_pdf = client.get("/api/v1/shopeemart/orders/261122VQDT1H36/download-awb")
        assert res_pdf.status_code == 200
        assert res_pdf.headers["content-type"] == "application/pdf"
        assert res_pdf.content.startswith(b"%PDF")

        # 3. STAFF can call /awb-data cleanly and receive thermal template data
        with (
            patch("app.modules.shopeemart.router._authorize_shopeemart_access", AsyncMock(return_value=engine_order)),
            patch("app.modules.shopeemart.router._resolve_shop_id_for_order", AsyncMock(return_value="1925850296")),
            patch.object(ShopeeMartClient, "is_configured", new_callable=PropertyMock, return_value=True),
            patch.object(shopeemart_client, "get_order_detail", AsyncMock(return_value={
                "response": {"order_list": [{
                    "order_sn": "261122VQDT1H36",
                    "order_status": "COMPLETED",
                    "shipping_carrier": "beDelivery - Hỏa Tốc - Ưu Tiên",
                    "cod": False,
                    "package_list": [{"package_number": "PKG-99", "parcel_chargeable_weight_gram": 1200}],
                }]}
            })),
            patch.object(shopeemart_client, "get_tracking_number", AsyncMock(return_value={"response": {"tracking_number": "BE-261122"}})),
            patch.object(shopeemart_client, "get_shipping_document_parameter", AsyncMock(return_value={"response": {"result_list": [{"selectable_shipping_document_type": ["NORMAL_AIR_WAYBILL"]}]}})),
        ):
            awb_res = client.get("/api/v1/shopeemart/orders/261122VQDT1H36/awb-data")
        assert awb_res.status_code == 200
        d = awb_res.json()["data"]
        assert d["order_sn"] == "261122VQDT1H36"
        assert d["shipping_carrier"] == "beDelivery - Hỏa Tốc - Ưu Tiên"
        assert d["tracking_number"] == "BE-261122"
        assert d["cod"] is False
        assert d["cod_amount"] == 0.0
        assert d["max_weight_gram"] == 1200
        assert d["delivery_instruction"] == "Không đồng kiểm."
        assert d["total_quantity"] == 1
        assert d["selectable_document_types"] == ["NORMAL_AIR_WAYBILL"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_shopeemart_poll_preserves_order_status():
    adapter = ShopeeMartChannelAdapter()
    captured = []

    async def fake_webhook(headers, raw_body, db):
        captured.append(json.loads(raw_body.decode("utf-8")))
        return {"code": 0}

    adapter.handle_order_webhook = fake_webhook
    with (
        patch.object(ShopeeMartClient, "is_configured", new_callable=PropertyMock, return_value=True),
        patch.object(shopeemart_client, "hydrate_from_db", AsyncMock(return_value=None)),
        patch.object(shopeemart_client, "get_order_list", AsyncMock(return_value={
            "response": {"order_list": [
                {"order_sn": "261122VQDT1H36", "order_status": "COMPLETED"},
                {"order_sn": "2611232XXMTJG2", "order_status": "CANCELLED"},
            ]}
        })),
        patch.object(shopeemart_client, "get_order_detail", AsyncMock(return_value={"response": {"order_list": []}})),
    ):
        await adapter.poll_recent_orders(hours_back=24, db=AsyncMock(), shop_id="1925850296")

    assert len(captured) == 2
    statuses = {c["data"]["order_sn"]: c["data"]["status"] for c in captured}
    assert statuses["261122VQDT1H36"] == "COMPLETED"
    assert statuses["2611232XXMTJG2"] == "CANCELLED"


def test_orders_html_awb_code128_and_qrcode_svg_in_node():
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    assert '<script src="/static/vendor/qrcode.min.js"></script>' in html
    assert "Không đồng kiểm." in html
    assert "Chữ ký người nhận" in html
    assert "Nội dung hàng" in html

    # Verify openShopeeAwbModal never calls /create-awb so STAFF works too
    modal_fn = _extract_js_function(html, "openShopeeAwbModal")
    assert "/create-awb" not in modal_fn
    assert "/awb-data" in modal_fn

    patterns_match = re.search(r"const CODE128_PATTERNS = \[(.*?)\];", html, re.S)
    assert patterns_match, "CODE128_PATTERNS missing"
    code128_fn = _extract_js_function(html, "renderCode128Svg")
    qr_fn = _extract_js_function(html, "renderQrCodeSvg")

    node_script = f"""
const fs = require('fs');
const vm = require('vm');
const window = {{
  escapeHtml(v) {{
    if (v === null || v === undefined) return '';
    return String(v).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
  }}
}};
const escapeHtml = window.escapeHtml;
vm.runInThisContext(fs.readFileSync({json.dumps(str(QR_VENDOR_PATH))}, 'utf8') + '\\n;window.qrcode = qrcode;');
const CODE128_PATTERNS = [{patterns_match.group(1)}];
{code128_fn}
{qr_fn}

const patternIssues = [];
CODE128_PATTERNS.forEach((pat, idx) => {{
  const digits = pat.split('').map(Number);
  const sum = digits.reduce((a, b) => a + b, 0);
  const expectedSum = idx === 106 ? 13 : 11;
  const barSum = digits.filter((_, i) => i % 2 === 0).reduce((a, b) => a + b, 0);
  const spaceSum = digits.filter((_, i) => i % 2 === 1).reduce((a, b) => a + b, 0);
  if (sum !== expectedSum || barSum % 2 !== 0 || spaceSum % 2 !== 1) {{
    patternIssues.push({{ idx, pat, sum, barSum, spaceSum }});
  }}
}});

const barcodeSvg = renderCode128Svg('261122VQDT1H36');
const xssBarcodeSvg = renderCode128Svg('<script>');
const qrSvg = renderQrCodeSvg('261122VQDT1H36');
console.log(JSON.stringify({{
  patternCount: CODE128_PATTERNS.length,
  patternIssues,
  hasBarcodeSvg: barcodeSvg.startsWith('<svg') && barcodeSvg.includes('<rect '),
  xssEscaped: !xssBarcodeSvg.includes('<script>'),
  hasQrSvg: qrSvg.includes('<svg') && qrSvg.includes('viewBox')
}}));
"""
    proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True, timeout=15)
    res = json.loads(proc.stdout.strip())
    assert res["patternCount"] == 107
    assert res["patternIssues"] == [], f"Invalid Code128 patterns: {res['patternIssues']}"
    assert res["hasBarcodeSvg"] is True
    assert res["xssEscaped"] is True
    assert res["hasQrSvg"] is True


# ==============================================================================
# 5. Deep QA Regression Fixes (CS Parity, Sync Cancel, TZ+7, Status Mapping, Z-Index)
# ==============================================================================

def test_cs_rbac_parity_and_toast_zindex_and_race_guards_in_templates():
    base_html = BASE_HTML_PATH.read_text(encoding="utf-8")
    orders_html = ORDERS_HTML_PATH.read_text(encoding="utf-8")

    # Toast container must paint ABOVE z-[10000] modals
    assert 'id="toast-container" class="fixed bottom-6 right-6 z-[11000]' in base_html

    # CS (without orders.process) excluded from Pack/Complete across ALL 3 views (Table, Card, Detail Modal)
    assert orders_html.count("const canFulfillOrder = caps.canProcess;") == 3
    assert orders_html.count("canFulfillOrder && !isUnassigned && procStatus === 'Đã phân tuyến'") >= 2
    assert orders_html.count("canFulfillOrder && !isUnassigned && (procStatus === 'Đã gửi vận đơn' || procStatus === 'Đã đóng gói')") >= 2

    # AbortController & sequence guard in loadOrdersFeed
    load_fn = _extract_js_function(orders_html, "loadOrdersFeed")
    assert "_feedAbortController" in load_fn
    assert "new AbortController()" in load_fn
    assert "reqSeq !== _feedRequestSeq" in load_fn
    assert "if (isAutoRefresh && _isLoadingFeed) return;" in load_fn

    # ShopeeMart alias helper supports SHOPEE_MART and SHOPEEMART
    sm_fn = _extract_js_function(orders_html, "isShopeeMartChannel")
    assert "SHOPEE_MART" in sm_fn and "SHOPEEMART" in sm_fn


@pytest.mark.asyncio
async def test_haravan_sync_worker_and_service_blocks_externally_cancelled(super_admin):
    from sqlalchemy import select
    from app.models.haravan_order import HaravanOrder

    # 1. HaravanSyncWorker flips externally cancelled docs to 'Đã hủy' (while keeping 'Hoàn thành')
    worker_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    worker_session_local = async_sessionmaker(worker_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with worker_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        worker = HaravanSyncWorker()
        async with worker_session_local() as db:
            await worker.upsert_order(
                db,
                {"id": 9991, "order_number": "#NA9991", "cancelled_status": "cancelled"},
            )
            row_9991 = (await db.execute(select(HaravanOrder).where(HaravanOrder.id == "9991"))).scalar_one()
            assert row_9991.order_processing_status == "Đã hủy"
            assert row_9991.internal["order_processing_status"] == "Đã hủy"

            await worker.upsert_order(
                db,
                {"id": 9993, "order_number": "#NA9993", "cancelled_status": "uncancelled"},
            )
            await worker.upsert_order(
                db,
                {"id": 9993, "order_number": "#NA9993", "cancelled_status": "cancelled"},
            )
            row_9993 = (await db.execute(select(HaravanOrder).where(HaravanOrder.id == "9993"))).scalar_one()
            assert row_9993.order_processing_status == "Đã hủy"
            assert row_9993.internal["order_processing_status"] == "Đã hủy"

            done_row = HaravanOrder(
                id="9994",
                order_number="#NA9994",
                order_processing_status="Hoàn thành",
                cancelled_status="uncancelled",
                total_price=1000.0,
                payload={"id": "9994", "order_number": "#NA9994", "cancelled_status": "uncancelled"},
                internal={"order_processing_status": "Hoàn thành", "assigned_store": "10001"},
            )
            db.add(done_row)
            await db.flush()
            await worker.upsert_order(
                db,
                {"id": 9994, "order_number": "#NA9994", "cancelled_status": "cancelled"},
            )
            row_9994 = (await db.execute(select(HaravanOrder).where(HaravanOrder.id == "9994"))).scalar_one()
            assert row_9994.order_processing_status == "Hoàn thành"
            assert row_9994.internal["order_processing_status"] == "Hoàn thành"
    finally:
        await worker_engine.dispose()

    # 2. HaravanOrderService blocks mutations on externally cancelled orders even with stale status
    ext_cancelled = {
        "id": "9992",
        "order_number": "#NA9992",
        "cancelled_status": "cancelled",
        "line_items": [],
        "internal": {"order_processing_status": "Đơn hàng mới", "assigned_store": None},
    }
    svc_engine, svc = await _make_haravan_sqlite_svc([ext_cancelled])
    try:
        with pytest.raises(BadRequestError):
            await svc.assign_order("9992", "10001", "Test", "", super_admin)
        with pytest.raises(BadRequestError):
            await svc.pack_order("9992", super_admin)
        with pytest.raises(BadRequestError):
            await svc.ship_order("9992", "TRK1", "Grab", super_admin)
        with pytest.raises(BadRequestError):
            await svc.complete_order("9992", 1000.0, 0.0, "Grab", "TRK1", "Done", super_admin)
        with pytest.raises(BadRequestError):
            await svc.cancel_order("9992", "Khách hủy", "Khách báo hủy từ trước", super_admin)
    finally:
        await svc_engine.dispose()


@pytest.mark.asyncio
async def test_haravan_parse_vn_datetime_naive_and_money_and_unassigned_scope(super_admin, staff_10001):
    vn_tz = timezone(timedelta(hours=7))
    now_vn = datetime.now(vn_tz)
    yesterday_vn = now_vn - timedelta(days=2)
    # Naive timestamp written at 20:08 VN 2 days ago MUST NOT shift +7h into next day
    yesterday_naive_vn = yesterday_vn.replace(hour=20, minute=8, second=3, tzinfo=None).isoformat()
    today_aware_utc = now_vn.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    docs = [
        {"id": "1", "order_number": "#1", "cancelled_status": "uncancelled", "internal": {"order_processing_status": "Đơn hàng mới", "assigned_store": None}},
        {"id": "2", "order_number": "#2", "cancelled_status": "uncancelled", "internal": {"order_processing_status": "Đã phân tuyến", "assigned_store": "10001A"}},
        {
            "id": "3",
            "order_number": "#3",
            "cancelled_status": "uncancelled",
            "total_price": "300,000",
            "internal": {
                "order_processing_status": "Hoàn thành",
                "assigned_store": "10001A",
                "completed_at": yesterday_naive_vn,
                "completion_info": {"actual_total": "999,000"},
            },
        },
        {
            "id": "4",
            "order_number": "#4",
            "cancelled_status": "uncancelled",
            "total_price": "450000",
            "internal": {
                "order_processing_status": "Hoàn thành",
                "assigned_store": "10001A",
                "completed_at": today_aware_utc,
                "completion_info": {"actual_total": "   "},
                "actual_total": "1,250,000",
            },
        },
    ]

    engine, svc = await _make_haravan_sqlite_svc(docs)
    try:
        sum_admin = await svc.get_orders_summary(super_admin)
        assert sum_admin["completed_today_count"] == 1
        assert sum_admin["revenue_today"] == 1250000.0

        # Branch user & store-filtered admin must BOTH get 0 items for unassigned_only=True
        items_staff, total_staff = await svc.list_orders(current_user=staff_10001, unassigned_only=True)
        assert (items_staff, total_staff) == ([], 0)
        items_adm_store, total_adm_store = await svc.list_orders(current_user=super_admin, store_code="10001A", unassigned_only=True)
        assert (items_adm_store, total_adm_store) == ([], 0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_platform_accepted_preparing_filter_unknown_store_and_delivered_at(client, super_admin):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_local() as db:
        ch = Channel(id="ch-gm", code="GRABMART", name="GrabMart")
        st = Store(id="st-10001", code="10001", name="NVT")
        db.add_all([ch, st])
        now_utc = datetime.now(timezone.utc)
        yesterday_utc = now_utc - timedelta(days=3)
        db.add_all([
            UnifiedOrder(id="u1", order_code="GM-1", channel_order_id="1", channel_id="ch-gm", store_id="st-10001", status=UnifiedOrderStatus.ACCEPTED, total_amount=100000, subtotal_amount=100000, created_at=now_utc),
            UnifiedOrder(id="u2", order_code="GM-2", channel_order_id="2", channel_id="ch-gm", store_id="st-10001", status=UnifiedOrderStatus.PREPARING, total_amount=120000, subtotal_amount=120000, created_at=now_utc),
            UnifiedOrder(id="u3", order_code="GM-3", channel_order_id="3", channel_id="ch-gm", store_id="st-10001", status=UnifiedOrderStatus.DELIVERED, total_amount=200000, subtotal_amount=200000, created_at=yesterday_utc, completed_at=now_utc),
        ])
        await db.commit()

        s = await OrderService.get_order_summary("st-10001", db, channel_code="GRABMART")
        assert s["preparing_count"] == 2
        assert s["delivered_today_count"] == 1

        items_prep, total_prep = await OrderService.list_orders(OrderFilterParams(channel_code="GRABMART", status="ACCEPTED,PREPARING"), db)
        assert total_prep == 2
        assert {o.id for o in items_prep} == {"u1", "u2"}

        # Unknown store_code on /api/v1/orders/summary must return all zeros instead of leaking all stores
        app.dependency_overrides[get_current_user] = lambda: super_admin
        app.dependency_overrides[get_db] = lambda: db
        try:
            res_unknown = client.get("/api/v1/orders/summary?store_code=NONEXISTENT_999")
            assert res_unknown.status_code == 200
            d_unk = res_unknown.json()["data"]
            assert d_unk["total_orders"] == 0 and d_unk["pending_count"] == 0
        finally:
            app.dependency_overrides.clear()

    await engine.dispose()


@pytest.mark.asyncio
async def test_shopeemart_status_mapping_awb_pii_read_only_and_retry(client, staff_10001, read_only_user):
    # 1. TO_CONFIRM_RECEIVE -> PICKED_UP and TO_RETURN -> DELIVERED even with auto_confirm=True
    adapter = ShopeeMartChannelAdapter()
    captured_statuses = []

    async def fake_create_or_get(*, channel_code, partner_store_id, channel_order_id, order_data, items_data, db):
        captured_statuses.append((channel_order_id, order_data["initial_status"]))
        return MagicMock(id="ord-1", status=order_data["initial_status"], raw_payload={}, customer_name="X", customer_phone="09", delivery_address="A"), True

    with (
        patch("app.services.channel_service.channel_service.is_feature_enabled", AsyncMock(return_value=True)),
        patch("app.modules.shopeemart.adapter.shopeemart_client.get_order_detail", AsyncMock(side_effect=RuntimeError("skip"))),
        patch("app.services.order_service.OrderService.create_or_get_inbound_order", side_effect=fake_create_or_get),
    ):
        for sn, raw_st in [("SN-1", "TO_CONFIRM_RECEIVE"), ("SN-2", "TO_RETURN"), ("SN-3", "UNPAID")]:
            body = json.dumps({"shop_id": "1925850296", "data": {"order_sn": sn, "status": raw_st}}).encode()
            await adapter.handle_order_webhook({}, body, AsyncMock())

    assert captured_statuses == [
        ("SN-1", UnifiedOrderStatus.PICKED_UP),
        ("SN-2", UnifiedOrderStatus.DELIVERED),
        ("SN-3", UnifiedOrderStatus.PENDING),
    ]

    # 2. Branch-scoped READ_ONLY blocked 403 on /download-awb
    branch_ro = User(
        id="ro-branch-1",
        username="ro_10001",
        email="ro10001@namanmarket.com",
        role=UserRole.READ_ONLY.value,
        store_id="st-10001",
        is_active=True,
        is_superuser=False,
    )
    app.dependency_overrides[get_current_active_user] = lambda: branch_ro
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    try:
        res_ro = client.get("/api/v1/shopeemart/orders/261122VQDT1H36/download-awb")
        assert res_ro.status_code == 403
    finally:
        app.dependency_overrides.clear()

    # 3. Masked PII "****" from live detail must NOT overwrite unmasked DB PII
    unmasked_order = UnifiedOrder(
        id="sm-pii",
        order_code="NAM-SM-PII",
        channel_order_id="261122VQDT1H36",
        channel_id="ch-sm",
        store_id="st-10001",
        status=UnifiedOrderStatus.DELIVERED,
        customer_name="Phạm Thị Bích",
        customer_phone="0901234567",
        delivery_address="41/34/10 Nguyễn Oanh, Gò Vấp",
        total_amount=150000.0,
        subtotal_amount=150000.0,
        raw_payload={"shop_id": "1925850296"},
        store=Store(id="st-10001", code="10001", name="Nam An Market NVT", address="303 NVT"),
        items=[OrderItem(id="it1", item_name="Bánh Quy", sku="SKU1", quantity=1, unit_price=150000.0, total_price=150000.0)],
    )
    mock_db = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalars.return_value.first.return_value = unmasked_order
    mock_db.execute = AsyncMock(return_value=mock_res)

    app.dependency_overrides[get_current_active_user] = lambda: staff_10001
    app.dependency_overrides[get_db] = lambda: mock_db
    try:
        with (
            patch("app.modules.shopeemart.router._authorize_shopeemart_access", AsyncMock(return_value=unmasked_order)),
            patch("app.modules.shopeemart.router._resolve_shop_id_for_order", AsyncMock(return_value="1925850296")),
            patch.object(ShopeeMartClient, "is_configured", new_callable=PropertyMock, return_value=True),
            patch.object(shopeemart_client, "get_order_detail", AsyncMock(return_value={"response": {"order_list": [{
                "order_sn": "261122VQDT1H36",
                "recipient_address": {"name": "****", "phone": "****", "full_address": "******"},
            }]}})),
            patch.object(shopeemart_client, "get_tracking_number", AsyncMock(return_value={"response": {"tracking_number": "TRK-1"}})),
            patch.object(shopeemart_client, "get_shipping_document_parameter", AsyncMock(return_value={"response": {"result_list": []}})),
        ):
            awb_res = client.get("/api/v1/shopeemart/orders/261122VQDT1H36/awb-data")
        assert awb_res.status_code == 200
        d = awb_res.json()["data"]
        assert d["receiver_name"] == "Phạm Thị Bích"
        assert d["receiver_phone"] == "0901234567"
        assert d["receiver_address"] == "41/34/10 Nguyễn Oanh, Gò Vấp"
    finally:
        app.dependency_overrides.clear()

    # 4. download_shipping_document_bytes retries once after 401/403 auth error
    sc = ShopeeMartClient()
    sc.partner_id = "123"
    sc.partner_key = "sec"
    sc.shop_id = "1925850296"
    sc.access_token = "expired_tok"

    resp_401 = MagicMock(status_code=401, content=b'{"error":"invalid_access_token","message":"expired"}')
    resp_401.json.return_value = {"error": "invalid_access_token", "message": "expired"}
    resp_ok = MagicMock(status_code=200, content=b"%PDF-1.4\nVALID")
    fake_http = MagicMock()
    fake_http.post = AsyncMock(side_effect=[resp_401, resp_ok])
    refreshed_token = MagicMock(access_token="fresh_tok")

    with (
        patch.object(sc, "resolve_shop_and_token", AsyncMock(return_value=("1925850296", "expired_tok"))),
        patch.object(sc, "_get_http_client", return_value=fake_http),
        patch.object(sc, "hydrate_from_db", AsyncMock()),
        patch.object(sc, "refresh_access_token", AsyncMock(return_value=refreshed_token)) as mock_ref,
    ):
        pdf = await sc.download_shipping_document_bytes("261122VQDT1H36", shop_id="1925850296")
    assert pdf.startswith(b"%PDF")
    mock_ref.assert_awaited_once_with("1925850296")
    assert fake_http.post.await_count == 2


def test_node_qr_overflow_guard_and_format_haravan_address_dedup():
    orders_html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    qr_fn = _extract_js_function(orders_html, "renderQrCodeSvg")
    addr_fn = _extract_js_function(orders_html, "formatHaravanAddress")

    node_script = f"""
const fs = require('fs');
const vm = require('vm');
const window = {{}};
vm.runInThisContext(fs.readFileSync({json.dumps(str(QR_VENDOR_PATH))}, 'utf8') + '\\n;window.qrcode = qrcode;');
{qr_fn}
{addr_fn}

const qrOverflow = renderQrCodeSvg('X'.repeat(3500));
const addrDedup = formatHaravanAddress({{
  shipping_address: {{
    address1: '123 Lê Lợi, Phường Bến Nghé, Quận 1',
    address2: 'Phường Bến Nghé, Quận 1',
    province: 'TP. Hồ Chí Minh'
  }}
}});
const addrSuffix = formatHaravanAddress({{
  shipping_address: {{
    address1: '123 Lê Lợi Quận 1',
    district: 'Quận 1',
    city: 'Hồ Chí Minh'
  }}
}});
console.log(JSON.stringify({{ qrOverflow, addrDedup, addrSuffix }}));
"""
    proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True, timeout=15)
    out = json.loads(proc.stdout.strip())
    assert out["qrOverflow"] == ""
    assert out["addrDedup"] == "123 Lê Lợi, Phường Bến Nghé, Quận 1, TP. Hồ Chí Minh"
    assert out["addrSuffix"] == "123 Lê Lợi Quận 1, Hồ Chí Minh"


@pytest.mark.asyncio
async def test_shopeemart_call_api_preserves_batch_result_list_details():
    sc = ShopeeMartClient()
    sc.partner_id = "123"
    sc.partner_key = "sec"
    sc.shop_id = "1925850293"
    sc.access_token = "tok"

    batch_result_payload = {
        "error": "common.batch_api_all_failed",
        "message": "All failed, please check result_list for detail",
        "response": {
            "result_list": [
                {
                    "order_sn": "261130MW8W5670",
                    "package_number": "OFG249718632225019",
                    "fail_error": "logistics.package_can_not_print",
                    "fail_message": "The package can not print now. Detail: Failed to print the shipping document because the parcel has been shipped.",
                }
            ]
        },
    }
    resp_result_list = MagicMock(status_code=200, text=json.dumps(batch_result_payload))
    resp_result_list.json.return_value = batch_result_payload

    failure_list_payload = {
        "error": "common.batch_api_all_failed",
        "message": "All failed, please check failure_list for detail",
        "response": {
            "failure_list": [
                {
                    "item_id": 12345,
                    "failed_reason": "SKU quantity invalid",
                }
            ]
        },
    }
    resp_failure_list = MagicMock(status_code=200, text=json.dumps(failure_list_payload))
    resp_failure_list.json.return_value = failure_list_payload

    fake_http = MagicMock()
    fake_http.request = AsyncMock(side_effect=[resp_result_list, resp_failure_list])

    with (
        patch.object(sc, "resolve_shop_and_token", AsyncMock(return_value=("1925850293", "tok"))),
        patch.object(sc, "_get_http_client", return_value=fake_http),
    ):
        with pytest.raises(ShopeeMartAPIError) as exc_rl:
            await sc.call_api("POST", "/api/v2/logistics/create_shipping_document", shop_id="1925850293", body={})
        assert isinstance(exc_rl.value, RuntimeError)
        assert exc_rl.value.error_code == "common.batch_api_all_failed"
        assert exc_rl.value.fail_error == "logistics.package_can_not_print"
        assert "parcel has been shipped" in (exc_rl.value.fail_message or "")
        assert "logistics.package_can_not_print" in str(exc_rl.value)

        with pytest.raises(ShopeeMartAPIError) as exc_fl:
            await sc.call_api("POST", "/api/v2/product/update_stock", shop_id="1925850293", body={})
        assert exc_fl.value.error_code == "common.batch_api_all_failed"
        assert exc_fl.value.fail_error is None
        assert exc_fl.value.fail_message == "SKU quantity invalid"
        assert "SKU quantity invalid" in str(exc_fl.value)


@pytest.mark.asyncio
async def test_fetch_or_create_awb_surfaces_vietnamese_batch_failure_reason():
    sc = ShopeeMartClient()
    sc.partner_id = "123"
    sc.partner_key = "sec"
    sc.shop_id = "1925850293"
    sc.access_token = "tok"

    shipped_err = ShopeeMartAPIError(
        "ShopeeMart Error [logistics.package_can_not_print]: The package can not print now.",
        error_code="common.batch_api_all_failed",
        api_message="All failed, please check result_list for detail",
        fail_error="logistics.package_can_not_print",
        fail_message="The package can not print now. Detail: Failed to print the shipping document because the parcel has been shipped.",
    )
    unknown_err = ShopeeMartAPIError(
        "ShopeeMart Error [logistics.custom_reason]: Carrier maintenance.",
        error_code="common.batch_api_all_failed",
        api_message="All failed, please check result_list for detail",
        fail_error="logistics.custom_reason",
        fail_message="Carrier maintenance.",
    )

    with (
        patch.object(sc, "get_order_detail", AsyncMock(return_value={"response": {"order_list": [{"package_list": [{"package_number": "OFG1"}]}]}})),
        patch.object(sc, "get_tracking_number", AsyncMock(return_value={"response": {"tracking_number": "223809131"}})),
        patch.object(sc, "get_shipping_document_parameter", AsyncMock(return_value={"response": {"result_list": [{"selectable_shipping_document_type": ["THERMAL_AIR_WAYBILL"]}]}})),
        patch.object(sc, "download_shipping_document_bytes", AsyncMock(side_effect=ValueError("print first"))),
        patch.object(sc, "create_shipping_document", AsyncMock(side_effect=[shipped_err, unknown_err])),
    ):
        with pytest.raises(ValueError) as exc_shipped:
            await sc.fetch_or_create_shipping_document_pdf("261130MW8W5670", shop_id="1925850293")
        assert "đã bàn giao tài xế" in str(exc_shipped.value)
        assert "common.batch_api_all_failed" not in str(exc_shipped.value)

        with pytest.raises(ValueError) as exc_unknown:
            await sc.fetch_or_create_shipping_document_pdf("261130MW8W5670", shop_id="1925850293")
        assert "logistics.custom_reason" in str(exc_unknown.value)
        assert "Carrier maintenance" in str(exc_unknown.value)
        assert "common.batch_api_all_failed" not in str(exc_unknown.value)
        assert not str(exc_unknown.value).endswith(".")


def test_download_shopee_awb_rbac_allows_cs_and_blocks_auditor(client, cs_user):
    engine_order = UnifiedOrder(
        id="sm-ord-cs-1",
        order_code="NAM-SM-261130MW8W5670",
        channel_order_id="261130MW8W5670",
        display_order_id="30MW8W5670",
        channel_id="ch-sm",
        store_id="st-10001",
        status=UnifiedOrderStatus.PICKED_UP,
        customer_name="****",
        delivery_address="****",
        total_amount=220000.0,
        subtotal_amount=220000.0,
        raw_payload={"shop_id": "1925850293"},
    )
    mock_db = AsyncMock()
    auditor = User(
        id="aud-1",
        username="auditor_hq",
        email="auditor@namanmarket.com",
        role=UserRole.HQ_AUDITOR.value,
        store_id=None,
        is_active=True,
        is_superuser=False,
    )

    app.dependency_overrides[get_db] = lambda: mock_db
    try:
        # 1. CS can download Shopee AWB PDF across stores
        app.dependency_overrides[get_current_user] = lambda: cs_user
        app.dependency_overrides[get_current_active_user] = lambda: cs_user
        with (
            patch("app.modules.shopeemart.router._authorize_shopeemart_access", AsyncMock(return_value=engine_order)),
            patch("app.modules.shopeemart.router._resolve_shop_id_for_order", AsyncMock(return_value="1925850293")),
            patch.object(shopeemart_client, "fetch_or_create_shipping_document_pdf", AsyncMock(return_value=(b"%PDF-1.4\nCS_OK", "THERMAL_AIR_WAYBILL"))),
        ):
            res_ok = client.get("/api/v1/shopeemart/orders/261130MW8W5670/download-awb")
        assert res_ok.status_code == 200
        assert res_ok.headers["content-type"] == "application/pdf"
        assert res_ok.content.startswith(b"%PDF")

        # 2. CS receives clear 422 JSON fallback reason when Shopee rejects shipped AWB
        reason_text = "Đơn hàng đã bàn giao tài xế nên Shopee không cho tạo mới PDF vận đơn gốc"
        with (
            patch("app.modules.shopeemart.router._authorize_shopeemart_access", AsyncMock(return_value=engine_order)),
            patch("app.modules.shopeemart.router._resolve_shop_id_for_order", AsyncMock(return_value="1925850293")),
            patch.object(shopeemart_client, "fetch_or_create_shipping_document_pdf", AsyncMock(side_effect=ValueError(reason_text))),
        ):
            res_422 = client.get("/api/v1/shopeemart/orders/261130MW8W5670/download-awb")
        assert res_422.status_code == 422
        payload_422 = res_422.json()
        assert payload_422["error_code"] == "SHOPEE_AWB_UNAVAILABLE"
        assert "đã bàn giao tài xế" in payload_422["message"]
        assert payload_422["data"]["reason"] == reason_text
        assert payload_422["data"]["fallback_template_available"] is True

        # 3. HQ_AUDITOR remains blocked 403
        app.dependency_overrides[get_current_user] = lambda: auditor
        app.dependency_overrides[get_current_active_user] = lambda: auditor
        res_aud = client.get("/api/v1/shopeemart/orders/261130MW8W5670/download-awb")
        assert res_aud.status_code == 403
    finally:
        app.dependency_overrides.clear()
