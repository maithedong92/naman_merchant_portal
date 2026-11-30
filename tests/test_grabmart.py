import json
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient
import pytest

from app.api.deps import get_current_active_user, get_db
from app.main import app
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.order import OrderItem, OrderStatusHistory, UnifiedOrder, UnifiedOrderStatus
from app.models.product import Category, Product
from app.models.store import Store, StoreChannelMapping
from app.models.user import User, UserRole
from app.modules.grabmart.adapter import GrabMartChannelAdapter
from app.modules.grabmart.schemas import (
    GrabMartMenuPayload,
    GrabPushOrderStateWebhook,
    GrabSubmitOrderWebhook,
)
from app.modules.grabmart.service import GrabMartClient, grabmart_client


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def mock_admin_user():
    return User(
        id="admin-uuid-1",
        username="admin",
        email="admin@namanmarket.com",
        role=UserRole.SUPER_ADMIN.value,
        is_active=True,
        is_superuser=True,
    )


# ==============================================================================
# 1. OAuth & Authentication Tests
# ==============================================================================

@pytest.mark.asyncio
async def test_grabmart_client_token_simulation():
    """Client in sandbox/unconfigured mode safely returns a valid token."""
    client = GrabMartClient()
    token = await client.get_access_token()
    assert token is not None
    assert len(token) > 0


def test_grabmart_partner_oauth_webhook_endpoint(client):
    """GrabMart calls POST /grabmart/oauth/token and /api/v1/grabmart/oauth/token to authenticate."""
    payload = {
        "client_id": "naman_grabmart_pos",
        "client_secret": "grabmart_secret_123",
        "grant_type": "client_credentials",
        "scope": "grabmart.partner.pos"
    }
    # Test prefixed endpoint with JSON
    response = client.post("/api/v1/grabmart/oauth/token", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["token_type"] == "Bearer"
    assert "access_token" in data
    assert data["expires_in"] == 86400

    # Test root /grabmart/oauth/token with JSON
    res_root = client.post("/grabmart/oauth/token", json=payload)
    assert res_root.status_code == 200
    assert res_root.json()["token_type"] == "Bearer"

    # Test root /grabmart/oauth/token with Form Data (x-www-form-urlencoded)
    res_form = client.post("/grabmart/oauth/token", data=payload)
    assert res_form.status_code == 200
    assert res_form.json()["token_type"] == "Bearer"

    # Test root /oauth/token fallback
    res_fallback = client.post("/oauth/token", json=payload)
    assert res_fallback.status_code == 200
    assert res_fallback.json()["token_type"] == "Bearer"


# ==============================================================================
# 2. Menu Sync & Catalog Tests (GrabMart v1.1.3)
# ==============================================================================

@pytest.mark.asyncio
async def test_grabmart_catalog_menu_structure():
    """Verify built GrabMart menu conforms strictly to v1.1.3 specification."""
    adapter = GrabMartChannelAdapter()

    # Mock products and inventory
    cat = Category(id="cat-1", code="fresh_produce", name="Rau Củ Tươi", sequence=1)
    prod1 = Product(
        id="prod-1",
        sku="SKU-TOMATO",
        name="Cà Chua Beef Hữu Cơ",
        base_price=45000.0,
        category=cat,
        image_url="https://namanmarket.com/images/tomato.jpg",
        barcode="8931234567890",
        is_active=True,
    )
    inv1 = StoreInventory(
        store_id="store-1",
        product_id="prod-1",
        available_stock=25,
        is_out_of_stock=False,
    )

    prod2 = Product(
        id="prod-2",
        sku="SKU-AVOCADO",
        name="Bơ 034 Lâm Đồng",
        base_price=80000.0,
        category=cat,
        is_active=True,
    )
    inv2 = StoreInventory(
        store_id="store-1",
        product_id="prod-2",
        available_stock=0,
        is_out_of_stock=True,
    )

    mock_db = AsyncMock()
    mock_res = MagicMock()
    mock_res.all.return_value = [(prod1, inv1), (prod2, inv2)]
    mock_db.execute = AsyncMock(return_value=mock_res)

    menu = await adapter.build_catalog_menu(
        store_id="store-1",
        partner_store_id="GM-THAO-DIEN",
        db=mock_db,
    )

    # 1. Currency validation (Vietnam: code VND, symbol ₫, exponent 0)
    assert menu["currency"]["code"] == "VND"
    assert menu["currency"]["symbol"] == "₫"
    assert menu["currency"]["exponent"] == 0

    # 2. Selling Times validation (v1.1.3 requirement: 1..20 schedules)
    assert len(menu["sellingTimes"]) >= 1
    schedule = menu["sellingTimes"][0]
    assert schedule["id"] == "standard_schedule"
    assert "serviceHours" in schedule
    assert schedule["serviceHours"]["mon"]["openPeriodType"] == "OpenPeriod"

    # 3. Categories and Subcategories validation (Official Grab category IDs and subCategories casing)
    assert len(menu["categories"]) == 1
    category = menu["categories"][0]
    assert category["id"].startswith("VNITEDP")
    assert len(category["subCategories"]) == 1

    items = category["subCategories"][0]["items"]
    assert len(items) == 2

    # In-stock item
    tomato = next(i for i in items if i["id"] == "SKU-TOMATO")
    assert tomato["availableStatus"] == "AVAILABLE"
    assert tomato["price"] == 45000
    assert tomato["maxStock"] == 25
    assert tomato["barcodes"] == ["8931234567890"]

    # Out-of-stock item: maxStock MUST be 0 when UNAVAILABLE
    avocado = next(i for i in items if i["id"] == "SKU-AVOCADO")
    assert avocado["availableStatus"] == "UNAVAILABLE"
    assert avocado["maxStock"] == 0


def test_grabmart_get_menu_webhook_pull(client):
    """GrabMart pulls store menu via GET /api/v1/grabmart/menu."""
    from app.modules.grabmart.adapter import _store_menu_cache
    _store_menu_cache["GM-TEST-STORE"] = {
        "merchantID": "GM-TEST-STORE",
        "partnerMerchantID": "10001",
        "currency": {"code": "VND", "symbol": "₫", "exponent": 0},
        "sellingTimes": [],
        "categories": [],
    }

    # Missing Bearer token must fail closed with 401
    unauth_resp = client.get("/api/v1/grabmart/menu?merchantID=GM-TEST-STORE&partnerMerchantID=10001")
    assert unauth_resp.status_code == 401

    from app.core.security import create_partner_token
    token = create_partner_token("grabmart", "naman_grabmart_pos")
    response = client.get(
        "/api/v1/grabmart/menu?merchantID=GM-TEST-STORE&partnerMerchantID=10001",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["merchantID"] == "GM-TEST-STORE"
    assert data["partnerMerchantID"] == "10001"
    assert data["currency"]["code"] == "VND"


# ==============================================================================
# 3. Inbound Submit Order Webhook Tests
# ==============================================================================

@pytest.mark.asyncio
async def test_grabmart_handle_submit_order_webhook():
    """Verify parsing and storing of GrabMart Submit Order Webhook payload."""
    adapter = GrabMartChannelAdapter()

    grab_order_payload = {
        "orderID": "GM-ORD-998877",
        "shortOrderNumber": "GM-102",
        "merchantID": "1-CYNGRUNGSBCCC",
        "partnerMerchantID": "10001",
        "paymentType": "CASHLESS",
        "orderTime": "2026-09-04T10:00:00Z",
        "currency": {"code": "VND", "symbol": "₫", "exponent": 0},
        "featureFlags": {
            "orderAcceptedType": "AUTO",
            "orderType": "DeliveredByGrab",
            "isMexEditOrder": False,
        },
        "items": [
            {
                "id": "SKU-MILK-1L",
                "grabItemID": "GRAB-ITM-1",
                "name": "Sữa Tươi Thanh Trùng 1L",
                "quantity": 2,
                "price": 38000,
                "specifications": "Hạn sử dụng xa nhất",
            }
        ],
        "price": {
            "subtotal": 76000,
            "tax": 0,
            "deliveryFee": 15000,
            "merchantFundPromo": 5000,
            "grabFundPromo": 0,
            "total": 86000,
        },
        "receiver": {
            "name": "Nguyễn Văn A",
            "phones": "0901234567",
            "address": {
                "address": "21 Thảo Điền, P. Thảo Điền, TP. Thủ Đức",
                "deliveryInstruction": "Giao cổng bảo vệ",
            },
        },
    }

    raw_body = json.dumps(grab_order_payload).encode("utf-8")
    mock_db = AsyncMock()

    # Mock OrderService return
    mock_order = UnifiedOrder(
        id="ord-uuid-1",
        order_code="NAM-20260904-GM102",
        channel_order_id="GM-ORD-998877",
        display_order_id="GM-102",
        status=UnifiedOrderStatus.ACCEPTED,
    )

    with patch("app.services.order_service.OrderService.create_or_get_inbound_order", return_value=(mock_order, True)) as mock_create:
        resp = await adapter.handle_order_webhook(headers={}, raw_body=raw_body, db=mock_db)

        assert resp["status"] == "ACCEPTED"
        assert resp["orderID"] == "GM-ORD-998877"
        assert resp["shortOrderNumber"] == "GM-102"
        assert resp["internal_order_code"] == "NAM-20260904-GM102"
        assert resp["created"] is True

        # Verify args passed to OrderService
        mock_create.assert_called_once()
        call_kwargs = mock_create.call_args.kwargs
        assert call_kwargs["channel_code"] == "GRABMART"
        assert call_kwargs["partner_store_id"] == "10001"
        assert call_kwargs["channel_order_id"] == "GM-ORD-998877"
        assert call_kwargs["order_data"]["subtotal_amount"] == 76000.0
        assert call_kwargs["order_data"]["total_amount"] == 86000.0
        assert "Ghi chú giao: Giao cổng bảo vệ" in call_kwargs["order_data"]["delivery_address"]
        assert call_kwargs["items_data"][0]["sku"] == "SKU-MILK-1L"
        assert call_kwargs["items_data"][0]["quantity"] == 2


@pytest.mark.asyncio
async def test_grabmart_submit_order_with_null_modifiers():
    """Verify orders with modifiers=null (sent by Grab Sandbox Testing Tool) are parsed without errors."""
    adapter = GrabMartChannelAdapter()
    payload = {
        "orderID": "GM-ORD-NULL-MOD",
        "shortOrderNumber": "GM-999",
        "merchantID": "GFSBPOS-760-043",
        "partnerMerchantID": "10001",
        "orderTime": "2026-09-15T09:20:30Z",
        "items": [
            {
                "id": "SKU-WATER-01",
                "name": "Nước Khoáng Tự Nhiên 500ml",
                "quantity": 1,
                "price": 12000,
                "modifiers": None,
            }
        ],
        "price": {
            "subtotal": 12000,
            "total": 12000,
        },
    }
    raw_body = json.dumps(payload).encode("utf-8")
    mock_db = AsyncMock()

    mock_order = UnifiedOrder(
        id="ord-uuid-null-mod",
        order_code="NAM-20260915-GM999",
        channel_order_id="GM-ORD-NULL-MOD",
        display_order_id="GM-999",
        status=UnifiedOrderStatus.ACCEPTED,
    )

    with patch("app.services.order_service.OrderService.create_or_get_inbound_order", return_value=(mock_order, True)):
        resp = await adapter.handle_order_webhook(headers={}, raw_body=raw_body, db=mock_db)
        assert resp["status"] == "ACCEPTED"
        assert resp["orderID"] == "GM-ORD-NULL-MOD"


def test_static_placeholder_image_endpoint(client):
    """Verify /static/images/... returns HTTP 200 image/png for Grab photo validation."""
    resp = client.get("/static/images/water.jpg")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"


# ==============================================================================
# 4. Push Order State Webhook Tests
# ==============================================================================

@pytest.mark.asyncio
async def test_grabmart_push_order_state_transitions():
    """Verify Push Order State Webhook transitions order states correctly."""
    adapter = GrabMartChannelAdapter()

    mock_db = AsyncMock()

    # Mock Channel
    mock_channel = Channel(id="chan-gm-id", code="GRABMART", name="GrabMart VN")
    
    # Mock Order
    mock_order = UnifiedOrder(
        id="ord-uuid-2",
        order_code="NAM-GM-2",
        channel_id="chan-gm-id",
        channel_order_id="GM-ORD-555",
        status=UnifiedOrderStatus.ACCEPTED,
    )

    mock_db.execute.side_effect = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=mock_channel)),
        MagicMock(scalar_one_or_none=MagicMock(return_value=mock_order)),
    ]

    state_payload = {
        "merchantID": "1-CYNGRUNGSBCCC",
        "partnerMerchantID": "10001",
        "orderID": "GM-ORD-555",
        "state": "COLLECTED",
        "driverETA": None,
        "message": "Driver picked up package",
    }

    raw_body = json.dumps(state_payload).encode("utf-8")

    with patch("app.services.order_service.OrderService.update_order_status") as mock_update:
        resp = await adapter.handle_order_state_webhook(headers={}, raw_body=raw_body, db=mock_db)

        assert resp["status"] == "OK"
        assert resp["state"] == "COLLECTED"

        # Verify OrderService updated status to PICKED_UP
        mock_update.assert_called_once()
        call_kwargs = mock_update.call_args.kwargs
        assert call_kwargs["order_id"] == "ord-uuid-2"
        assert call_kwargs["payload"].new_status == UnifiedOrderStatus.PICKED_UP
        assert call_kwargs["payload"].changed_by == "GRABMART_WEBHOOK"


# ==============================================================================
# 5. Real-Time Stock Sync Tests
# ==============================================================================

@pytest.mark.asyncio
async def test_grabmart_inventory_sync():
    """Verify batch inventory sync formats correctly for GrabMart."""
    adapter = GrabMartChannelAdapter()

    stock_items = [
        {"sku": "SKU-001", "is_out_of_stock": False, "available_stock": 15, "price": 50000},
        {"sku": "SKU-002", "is_out_of_stock": True, "available_stock": 0, "price": 30000},
    ]

    mock_db = AsyncMock()

    with patch.object(grabmart_client, "batch_update_items", return_value={"total_updated": 2}) as mock_batch:
        result = await adapter.sync_inventory(
            store_id="store-1",
            partner_store_id="GM-THAO-DIEN",
            stock_items=stock_items,
            db=mock_db,
        )

        assert result.success is True
        assert result.total_synced == 2
        mock_batch.assert_called_once()
        
        call_items = mock_batch.call_args.kwargs["items"]
        assert len(call_items) == 2
        assert call_items[0]["availableStatus"] == "AVAILABLE"
        assert call_items[0]["maxStock"] == 15
        assert call_items[1]["availableStatus"] == "UNAVAILABLE"
        assert call_items[1]["maxStock"] == 0


# ==============================================================================
# 6. Outbound Order Lifecycle Operations
# ==============================================================================

@pytest.mark.asyncio
async def test_grabmart_outbound_order_status_transitions():
    """Verify outbound state updates call appropriate GrabMart APIs."""
    adapter = GrabMartChannelAdapter()
    mock_db = AsyncMock()

    with patch.object(grabmart_client, "accept_or_reject_order") as mock_accept, \
         patch.object(grabmart_client, "mark_order_ready") as mock_ready, \
         patch.object(grabmart_client, "cancel_order") as mock_cancel:

        # 1. ACCEPTED
        await adapter.update_order_status("GM-ORD-1", "GM-OUTLET", UnifiedOrderStatus.ACCEPTED, mock_db)
        mock_accept.assert_called_once_with("GM-ORD-1", to_state="Accepted")

        # 2. READY
        await adapter.update_order_status("GM-ORD-1", "GM-OUTLET", UnifiedOrderStatus.READY, mock_db)
        mock_ready.assert_called_once_with("GM-ORD-1")

        # 3. CANCELLED
        await adapter.update_order_status("GM-ORD-1", "GM-OUTLET", UnifiedOrderStatus.CANCELLED, mock_db, reason="Shop closed")
        mock_cancel.assert_called_once_with(order_id="GM-ORD-1", merchant_id="GM-OUTLET", cancel_code=1001)


@pytest.mark.asyncio
async def test_grabmart_resolves_real_merchant_ids_and_strips_barcodes():
    """Verify store codes 10001..10006 resolve to real Grab merchantIDs for outbound API calls."""
    from app.modules.grabmart.adapter import resolve_grab_outlet_ids

    assert resolve_grab_outlet_ids("10001") == ("5-C4AWPFN3T4AUSA", "10001")
    assert resolve_grab_outlet_ids("10004") == ("5-C4AWPFN3TNUTKE", "10004")
    assert resolve_grab_outlet_ids("5-C4CBEVB1TJLWRX") == ("5-C4CBEVB1TJLWRX", "10005")
    assert resolve_grab_outlet_ids("5-C4AWPFN3TKNKCJ") == ("5-C4AWPFN3TKNKCJ", "10006")

    adapter = GrabMartChannelAdapter()
    mock_db = AsyncMock()
    cat = Category(id="cat-d", code="FRESH_YOGURTPASTEURIZED_MILK", name="Sữa Tươi", sequence=1)
    prod = Product(
        id="p-dalat",
        sku="290000791000",
        name="Sữa tươi thanh trùng không đường Dalat Milk 950ml",
        base_price=54900.0,
        barcode="8938503131810       ",
        category=cat,
        is_active=True,
    )
    inv = StoreInventory(store_id="st-10001", product_id="p-dalat", available_stock=11, is_out_of_stock=False)
    mock_res = MagicMock()
    mock_res.all.return_value = [(prod, inv)]
    mock_db.execute = AsyncMock(return_value=mock_res)

    with patch("app.modules.grabmart.adapter.channel_service.is_feature_enabled", new_callable=AsyncMock, return_value=True), \
         patch.object(grabmart_client, "notify_menu_update", new_callable=AsyncMock, return_value={"status": "ok"}) as mock_notify, \
         patch.object(grabmart_client, "batch_update_items", new_callable=AsyncMock, return_value={"total_updated": 1}) as mock_batch:

        menu_sync = await adapter.sync_menu(store_id="st-10001", partner_store_id="10001", db=mock_db)
        assert menu_sync.success is True
        mock_notify.assert_awaited_once_with(merchant_id="5-C4AWPFN3T4AUSA")

        cached = adapter.get_cached_menu("5-C4AWPFN3T4AUSA")
        assert cached is not None
        assert cached["merchantID"] == "5-C4AWPFN3T4AUSA"
        assert cached["partnerMerchantID"] == "10001"
        dalat_item = cached["categories"][0]["subCategories"][0]["items"][0]
        assert dalat_item["price"] == 54900
        assert dalat_item["barcodes"] == ["8938503131810"]

        inv_sync = await adapter.sync_inventory(
            store_id="st-10001",
            partner_store_id="10001",
            stock_items=[{"sku": "290000791000", "available_stock": 11, "is_out_of_stock": False, "price": 54900}],
            db=mock_db,
        )
        assert inv_sync.success is True
        mock_batch.assert_awaited_once()
        assert mock_batch.call_args.kwargs["merchant_id"] == "5-C4AWPFN3T4AUSA"
        # Cache invalidated upon stock/price update
        assert adapter.get_cached_menu("5-C4AWPFN3T4AUSA") is None


@pytest.mark.asyncio
async def test_order_service_replaces_grabmart_placeholder_names():
    """GrabMart orders with placeholder names resolve real custom_name_vi / Product.name on create & edit."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.product import ChannelProductMapping
    from app.services.order_service import OrderService

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async with SessionLocal() as db:
        db.add(Store(id="st-gm-10006", code="10006", name="Nam An 10006", is_active=True))
        db.add(Channel(id="ch-gm", code="GRAB", name="GrabMart", is_active=True))
        db.add(
            StoreChannelMapping(
                id="scm-gm-1",
                store_id="st-gm-10006",
                channel_id="ch-gm",
                partner_store_id="5-C4AWPFN3TKNKCJ",
                is_active=True,
            )
        )
        db.add(
            Product(
                id="p-bragg",
                sku="290005423000",
                name="Giấm táo hữu cơ Bragg 473ml",
                base_price=244900.0,
                is_active=True,
            )
        )
        db.add(
            Product(
                id="p-chia",
                sku="290009007000",
                name="Hạt chia Nam Mỹ Epco Foods 200g",
                base_price=139900.0,
                is_active=True,
            )
        )
        db.add(
            ChannelProductMapping(
                id="cpm-gm-chia",
                product_id="p-chia",
                channel_id="ch-gm",
                custom_name_vi="Hạt chia Epco (GrabMart)",
                is_enabled=True,
            )
        )
        await db.commit()

        order, created = await OrderService.create_or_get_inbound_order(
            channel_code="GRAB",
            partner_store_id="5-C4AWPFN3TKNKCJ",
            channel_order_id="001924438656-C8MAGFN2N7TELT",
            order_data={
                "display_order_id": "N7TELT",
                "initial_status": UnifiedOrderStatus.ACCEPTED,
                "subtotal_amount": 384800.0,
                "total_amount": 384800.0,
            },
            items_data=[
                {
                    "sku": "290005423000",
                    "item_name": "GrabMart Product 290005423000",
                    "quantity": 1,
                    "unit_price": 244900.0,
                    "total_price": 244900.0,
                },
                {
                    "sku": "290009007000",
                    "item_name": "GrabMart Product 290009007000",
                    "quantity": 1,
                    "unit_price": 139900.0,
                    "total_price": 139900.0,
                },
            ],
            db=db,
        )
        assert created is True
        names_by_sku = {it.sku: it.item_name for it in order.items}
        assert names_by_sku["290005423000"] == "Giấm táo hữu cơ Bragg 473ml"
        assert names_by_sku["290009007000"] == "Hạt chia Epco (GrabMart)"

        edited = await OrderService.reconcile_edited_inbound_order(
            order_id=order.id,
            order_data={"subtotal_amount": 244900.0, "total_amount": 244900.0},
            items_data=[
                {
                    "sku": "290005423000",
                    "item_name": "GrabMart Product 290005423000",
                    "quantity": 1,
                    "unit_price": 244900.0,
                    "total_price": 244900.0,
                }
            ],
            db=db,
        )
        assert edited.items[0].item_name == "Giấm táo hữu cơ Bragg 473ml"

    await engine.dispose()
