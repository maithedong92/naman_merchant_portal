import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient
import pytest

from app.api.deps import get_db
from app.core.database import Base
from app.core.security import generate_hmac_sha256
from app.main import app
from app.models.channel import Channel
from app.models.haravan_inventory import HaravanVariantMapping
from app.models.inventory import StoreInventory
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy import select
from app.models.product import Category, ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.modules.shopeefood.adapter import (
    ShopeeFoodChannelAdapter,
    _shopeefood_menu_cache,
    remap_shopeefood_partner_ids_to_sku,
)
from app.modules.shopeefood.service import ShopeeFoodClient, shopeefood_client
from app.services.channel_service import channel_service
from app.services.order_service import OrderService


@pytest.fixture
def client():
    return TestClient(app)


# ==============================================================================
# 1. HMAC-SHA256 & Foody Header Tests
# ==============================================================================

def test_shopeefood_hmac_signature_vector():
    """Verify HMAC-SHA256 matches Foody External API Integration v7.0.2 specification test vector."""
    # From Page 6 of the official document:
    key = "5feceb66ffc86f38d952786c6d696c79"
    base_string = "GET|http://testexternalapi.deliverynow.vn/s2s/order/get_list?from_item_id=0&request_count=30&sort=1&status=1&from_date=2018-08-17&last_request=2017-08-22+11%3A00%3A33|"
    expected = "c514bd078e8ff4f1c9e2c0c296f99f98ce20aaa1e1dc37e2f82415758fe0affb"

    calculated = generate_hmac_sha256(key, base_string, is_hex_key=True)
    assert calculated == expected


def test_shopeefood_client_build_headers():
    """ShopeeFoodClient builds valid Authorization and X-Foody headers."""
    spf = ShopeeFoodClient()
    headers = spf.build_headers("POST", "https://gstageexternalapi.deliverynow.vn/s2s/menu/sync", '{"test":1}')
    assert "Authorization" in headers
    assert headers["Authorization"].startswith("Signature ")
    assert headers["X-Foody-App-Id"] == "10045"
    assert headers["X-Foody-Country"] == "VN"
    assert headers["Content-Type"] == "application/json"


# ==============================================================================
# 2. Public Store Menu Basic Auth Endpoint Tests
# ==============================================================================

def test_shopeefood_store_menu_basic_auth(client):
    """GET /shopeefoodapi/{store_code}.json enforces Basic Auth: namanmarket / shopeefoodapi."""
    mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db

    try:
        # 1. Without credentials -> 401
        res_no_auth = client.get("/shopeefoodapi/10001.json")
        assert res_no_auth.status_code == 401

        # 2. Invalid credentials -> 401
        bad_auth = base64.b64encode(b"wrong:pass").decode("ascii")
        res_bad_auth = client.get(
            "/shopeefoodapi/10001.json",
            headers={"Authorization": f"Basic {bad_auth}"}
        )
        assert res_bad_auth.status_code == 401

        # 3. Valid credentials -> 200 JSON catalog
        good_auth = base64.b64encode(b"namanmarket:shopeefoodapi").decode("ascii")

        mock_store = Store(id="store-1", code="10001", name="Nam An Thảo Điền")
        mock_res = MagicMock()
        mock_res.scalar_one_or_none.return_value = mock_store
        mock_res.all.return_value = []
        mock_db.execute.return_value = mock_res

        res_ok = client.get(
            "/shopeefoodapi/10001.json",
            headers={"Authorization": f"Basic {good_auth}"}
        )
        assert res_ok.status_code == 200
        catalog = res_ok.json()
        assert "sections" in catalog
        assert catalog["partnerMerchantID"] == "10001"
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# 3. Inbound Order Webhook & Feature Toggle Tests
# ==============================================================================

@pytest.mark.asyncio
async def test_shopeefood_order_webhook_ingest():
    """Inbound webhook parses ShopeeFood order and stores in UnifiedOrder."""
    adapter = ShopeeFoodChannelAdapter()
    mock_db = AsyncMock()

    payload = {
        "partner_restaurant_id": "10001",
        "order_id": "SPF-889900",
        "display_order_id": "889900",
        "subtotal": 150000.0,
        "discount": 15000.0,
        "shipping_fee": 20000.0,
        "total_amount": 155000.0,
        "customer": {
            "name": "Nguyễn Văn A",
            "phone": "0901234567",
            "address": "21 Thảo Điền, Q2, TP.HCM"
        },
        "items": [
            {
                "partner_dish_id": "SKU-SALAD-01",
                "name": "Salad Rau Mầm Hữu Cơ",
                "quantity": 2,
                "price": 75000.0,
                "notes": "Ít sốt"
            }
        ]
    }
    raw_body = json.dumps(payload).encode("utf-8")

    fake_order = UnifiedOrder(
        id="order-spf-1",
        order_code="NA-202609-001",
        channel_order_id="SPF-889900",
        status=UnifiedOrderStatus.PENDING,
    )

    with patch.object(channel_service, "is_feature_enabled", AsyncMock(side_effect=lambda ch, feat, db: feat == "order_webhook_enabled")):
        with patch.object(OrderService, "create_or_get_inbound_order", AsyncMock(return_value=(fake_order, True))):
            result = await adapter.handle_order_webhook({}, raw_body, mock_db)

            assert result["result"] == "success"
            assert result["reply"]["order_id"] == "SPF-889900"
            assert result["reply"]["auto_confirmed"] is False


@pytest.mark.asyncio
async def test_shopeefood_order_webhook_disabled_flag():
    """When order_webhook_enabled is False, webhook is rejected gracefully."""
    adapter = ShopeeFoodChannelAdapter()
    mock_db = AsyncMock()

    raw_body = json.dumps({"order_id": "SPF-1122"}).encode("utf-8")

    with patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=False)):
        result = await adapter.handle_order_webhook({}, raw_body, mock_db)

        assert result["result"] == "failed"
        assert "tạm dừng" in result["error"]


@pytest.mark.asyncio
async def test_shopeefood_auto_confirm_feature():
    """When auto_confirm_enabled is True, order status is ACCEPTED and Foody update is triggered."""
    adapter = ShopeeFoodChannelAdapter()
    mock_db = AsyncMock()

    payload = {
        "partner_restaurant_id": "10001",
        "order_id": "SPF-AUTO-01",
        "subtotal": 100000.0,
        "total_amount": 100000.0,
        "items": []
    }
    raw_body = json.dumps(payload).encode("utf-8")

    fake_order = UnifiedOrder(
        id="order-auto-1",
        order_code="NA-AUTO-001",
        channel_order_id="SPF-AUTO-01",
        status=UnifiedOrderStatus.ACCEPTED,
    )

    with patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=True)):
        with patch.object(OrderService, "create_or_get_inbound_order", AsyncMock(return_value=(fake_order, True))):
            with patch.object(shopeefood_client, "update_order_status", AsyncMock(return_value={"result": "success"})) as mock_confirm:
                result = await adapter.handle_order_webhook({}, raw_body, mock_db)

                assert result["result"] == "success"
                assert result["reply"]["auto_confirmed"] is True
                mock_confirm.assert_called_once_with(
                    order_code="SPF-AUTO-01",
                    status=0,
                    partner_restaurant_id="10001"
                )


# ==============================================================================
# 4. Menu & Inventory Sync Feature Toggles Tests
# ==============================================================================

@pytest.mark.asyncio
async def test_shopeefood_menu_sync_feature_toggle():
    """sync_menu skips when menu_sync_enabled is False."""
    adapter = ShopeeFoodChannelAdapter()
    mock_db = AsyncMock()

    with patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=False)):
        result = await adapter.sync_menu("store-1", "10001", mock_db)
        assert result.success is False
        assert "TẮT" in result.message


@pytest.mark.asyncio
async def test_shopeefood_stock_sync_feature_toggle():
    """sync_inventory skips when stock_sync_enabled is False."""
    adapter = ShopeeFoodChannelAdapter()
    mock_db = AsyncMock()

    with patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=False)):
        result = await adapter.sync_inventory("store-1", "10001", [{"sku": "SKU-1", "available_stock": 5}], mock_db)
        assert result.success is False
        assert "TẮT" in result.message


@pytest.mark.asyncio
async def test_shopeefood_outbound_status_update():
    """Adapter calls update_order_status for ACCEPTED and CANCELLED."""
    adapter = ShopeeFoodChannelAdapter()
    mock_db = AsyncMock()

    with patch.object(shopeefood_client, "update_order_status", AsyncMock(return_value={"result": "success"})) as mock_upd:
        # ACCEPTED -> status 0
        ok = await adapter.update_order_status("SPF-123", "10001", UnifiedOrderStatus.ACCEPTED, mock_db)
        assert ok is True
        mock_upd.assert_called_with(order_code="SPF-123", status=0, partner_restaurant_id="10001")

        # CANCELLED -> status 2 (OUT_OF_SERVICE)
        ok_cancel = await adapter.update_order_status("SPF-123", "10001", UnifiedOrderStatus.CANCELLED, mock_db, reason="Hết hàng")
        assert ok_cancel is True
        mock_upd.assert_called_with(
            order_code="SPF-123",
            status=2,
            partner_restaurant_id="10001",
            reason_ids=[79],
            merchant_note="Hết hàng"
        )


@pytest.mark.asyncio
async def test_shopeefood_sync_inventory_pushes_prices_via_bulk_update_and_menu_fallback():
    """
    Case 1: stock_items with explicit 'price' pushes status + bulk_update_dishes and clears menu cache.
    Case 2a: Default SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK=False skips notify_menu_sync when bulk_update returns error_dish_not_found.
    Case 2b: Explicit SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK=True calls notify_menu_sync when menu_sync_enabled=True.
    Case 3: Pure stock sync without 'price' does NOT call bulk_update_dishes or notify_menu_sync.
    """
    adapter = ShopeeFoodChannelAdapter()
    mock_db = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalars.return_value.all.return_value = []
    mock_db.execute.return_value = mock_res

    # Case 1: explicit price triggers bulk_update_dishes and cache invalidation
    _shopeefood_menu_cache["10001"] = {"stale": True}
    with patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=True)), \
         patch.object(shopeefood_client, "update_dish_status", AsyncMock(return_value={"result": "success"})) as mock_status, \
         patch.object(shopeefood_client, "bulk_update_dishes", AsyncMock(return_value={"result": "success"})) as mock_bulk, \
         patch.object(shopeefood_client, "notify_menu_sync", AsyncMock(return_value={"result": "success"})) as mock_menu:
        res1 = await adapter.sync_inventory(
            "store-1",
            "10001",
            [{"sku": "290011724000", "available_stock": 5, "is_out_of_stock": False, "price": 929907.4}],
            mock_db,
        )
    assert res1.success is True
    assert "10001" not in _shopeefood_menu_cache
    mock_status.assert_awaited_once()
    mock_bulk.assert_awaited_once_with(
        partner_restaurant_id="10001",
        dishes=[{"partner_dish_id": "290011724000", "price": 929907}],
    )
    mock_menu.assert_not_awaited()

    # Case 2a: default SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK=False does NOT call notify_menu_sync
    with patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=True)), \
         patch("app.modules.shopeefood.adapter.get_settings", return_value=SimpleNamespace(SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK=False)), \
         patch.object(shopeefood_client, "update_dish_status", AsyncMock(return_value={"result": "error_dish_not_found"})), \
         patch.object(shopeefood_client, "bulk_update_dishes", AsyncMock(return_value={"result": "error_dish_not_found"})), \
         patch.object(shopeefood_client, "notify_menu_sync", AsyncMock(return_value={"result": "success"})) as mock_menu2:
        res2 = await adapter.sync_inventory(
            "store-1",
            "10001",
            [{"sku": "290011724000", "available_stock": 5, "is_out_of_stock": False, "price": 929907}],
            mock_db,
        )
    assert res2.success is False
    assert res2.details.get("menu_sync_fallback_skipped") == "disabled_by_config"
    mock_menu2.assert_not_awaited()

    # Case 2b: explicit SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK=True falls back to notify_menu_sync
    with patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=True)), \
         patch("app.modules.shopeefood.adapter.get_settings", return_value=SimpleNamespace(SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK=True)), \
         patch.object(shopeefood_client, "update_dish_status", AsyncMock(return_value={"result": "error_dish_not_found"})), \
         patch.object(shopeefood_client, "bulk_update_dishes", AsyncMock(return_value={"result": "error_dish_not_found"})), \
         patch.object(shopeefood_client, "notify_menu_sync", AsyncMock(return_value={"result": "success"})) as mock_menu2b:
        res2b = await adapter.sync_inventory(
            "store-1",
            "10001",
            [{"sku": "290011724000", "available_stock": 5, "is_out_of_stock": False, "price": 929907}],
            mock_db,
        )
    assert res2b.success is True
    mock_menu2b.assert_awaited_once_with(partner_restaurant_id="10001")

    # Case 3: pure stock sync without 'price' skips bulk_update_dishes and notify_menu_sync
    with patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=True)), \
         patch.object(shopeefood_client, "update_dish_status", AsyncMock(return_value={"result": "success"})), \
         patch.object(shopeefood_client, "bulk_update_dishes", AsyncMock(return_value={"result": "success"})) as mock_bulk3, \
         patch.object(shopeefood_client, "notify_menu_sync", AsyncMock(return_value={"result": "success"})) as mock_menu3:
        res3 = await adapter.sync_inventory(
            "store-1",
            "10001",
            [{"sku": "290011724000", "available_stock": 0, "is_out_of_stock": True}],
            mock_db,
        )
    assert res3.success is True
    mock_bulk3.assert_not_awaited()
    mock_menu3.assert_not_awaited()


def test_shopeefood_official_numeric_status_mapping():
    """Foody v7.0.2 OrderMerchantStatus numeric codes map cleanly to UnifiedOrderStatus."""
    assert ShopeeFoodChannelAdapter._map_webhook_status(5) == UnifiedOrderStatus.PENDING    # M_ASSIGNED
    assert ShopeeFoodChannelAdapter._map_webhook_status(6) == UnifiedOrderStatus.PENDING    # M_RECEIVED
    assert ShopeeFoodChannelAdapter._map_webhook_status(3) == UnifiedOrderStatus.ACCEPTED   # CONFIRMED
    assert ShopeeFoodChannelAdapter._map_webhook_status(0) == UnifiedOrderStatus.ACCEPTED   # CONFIRM
    assert ShopeeFoodChannelAdapter._map_webhook_status(1) == UnifiedOrderStatus.PICKED_UP  # PICKED
    assert ShopeeFoodChannelAdapter._map_webhook_status(2) == UnifiedOrderStatus.DELIVERED  # DELIVERED
    assert ShopeeFoodChannelAdapter._map_webhook_status(7) == UnifiedOrderStatus.CANCELLED  # M_OUT_OF_SERVICE
    assert ShopeeFoodChannelAdapter._map_webhook_status(8) == UnifiedOrderStatus.CANCELLED  # CANCELLED
    assert ShopeeFoodChannelAdapter._map_webhook_status(9) == UnifiedOrderStatus.PENDING    # M_TIMEOUT (fallback to App)
    assert ShopeeFoodChannelAdapter._map_webhook_status("CANCELLED") == UnifiedOrderStatus.CANCELLED
    assert ShopeeFoodChannelAdapter._map_webhook_status("DELIVERED") == UnifiedOrderStatus.DELIVERED


def test_shopeefood_webhook_s2s_proof_of_order_when_no_auth_header(client):
    """
    When Authorization header is omitted by Foody webhook caller and S2S verification is enabled:
    - Valid get_order_details matching order_code and active store -> 200 OK & hydrates items/totals.
    - Failed get_order_details or mismatched code or unmapped store -> 401 Unauthorized.
    - Explicit forged Authorization signature NEVER falls back to S2S verification -> 401 Unauthorized.
    """
    mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db

    fake_settings = SimpleNamespace(
        SHOPEEFOOD_WEBHOOK_S2S_VERIFY_FALLBACK=True,
        SHOPEEFOOD_APP_KEY="test_app_key_123",
    )

    s2s_reply = {
        "result": "success",
        "reply": {
            "code": "20116-422986729",
            "serial": "0x01",
            "status": 5,
            "restaurant": {"id": 632674, "partner_restaurant_id": "10001", "name": "Nam An Thảo Điền"},
            "order_value": {"value": 259900.0},
            "total_merchant_discount": {"value": 20000.0},
            "total_value": {"value": 239900.0},
            "customer_bill": {"shipping_fee": {"value": 15000.0}, "total_amount": {"value": 254900.0}},
            "customer": {"name": "Chị Lan", "phone": "0909000111"},
            "deliver_address": {"address": "21 Thảo Điền", "name": "Chị Lan", "phone": "0909000111"},
            "assignee": {"name": "Tài xế Minh", "phone": "0908000222"},
            "dish_groups": [
                {
                    "group_name": "CÀ PHÊ",
                    "dishes": [
                        {
                            "dish_id": 279582287,
                            "partner_dish_id": "1016035751",
                            "dish_name": "Cafe Davidoff 90G",
                            "quantity": 1,
                            "price": {"value": 259900.0},
                            "total": {"value": 259900.0},
                        }
                    ],
                }
            ],
        },
    }

    fake_mapping = StoreChannelMapping(
        store_id="st-10001",
        channel_id="ch-sf",
        partner_store_id="10001",
        is_active=True,
    )
    fake_order = UnifiedOrder(
        id="ord-sf-live-1",
        order_code="NA-SF-001",
        channel_order_id="20116-422986729",
        status=UnifiedOrderStatus.PENDING,
    )

    try:
        # 1. Valid S2S verification -> 200 OK and hydrates items/totals from dish_groups
        scm_res = MagicMock()
        scm_res.scalars.return_value.first.return_value = fake_mapping
        mock_db.execute.return_value = scm_res

        with patch("app.modules.shopeefood.router.get_settings", return_value=fake_settings), \
             patch.object(shopeefood_client, "get_order_details", AsyncMock(return_value=s2s_reply)) as mock_det, \
             patch("app.modules.shopeefood.adapter.channel_service.is_feature_enabled", AsyncMock(side_effect=lambda ch, feat, db: feat == "order_webhook_enabled")), \
             patch("app.modules.shopeefood.adapter.OrderService.create_or_get_inbound_order", AsyncMock(return_value=(fake_order, True))) as mock_create:
            resp_ok = client.post(
                "/shopeefoodapi/order/",
                json={"order_code": "20116-422986729", "partner_restaurant_id": "10001", "update_type": 1},
            )
            assert resp_ok.status_code == 200
            assert resp_ok.json()["result"] == "success"
            mock_det.assert_awaited_once_with("20116-422986729", mark_as_received=0)
            kwargs = mock_create.await_args.kwargs
            assert kwargs["order_data"]["subtotal_amount"] == 259900.0
            assert kwargs["order_data"]["total_amount"] == 239900.0
            assert kwargs["order_data"]["customer_name"] == "Chị Lan"
            assert kwargs["order_data"]["driver_name"] == "Tài xế Minh"
            assert len(kwargs["items_data"]) == 1
            assert kwargs["items_data"][0]["sku"] == "1016035751"

        # 2. Failed get_order_details -> 401 Fail-Closed
        with patch("app.modules.shopeefood.router.get_settings", return_value=fake_settings), \
             patch.object(shopeefood_client, "get_order_details", AsyncMock(return_value={"result": "error_params"})):
            resp_fail = client.post(
                "/shopeefoodapi/order/",
                json={"order_code": "FAKE-999", "partner_restaurant_id": "10001"},
            )
            assert resp_fail.status_code == 401

        # 3. Unknown store (not mapped and not in Store table) -> 401 Fail-Closed
        none_res = MagicMock()
        none_res.scalars.return_value.first.return_value = None
        mock_db.execute.return_value = none_res
        with patch("app.modules.shopeefood.router.get_settings", return_value=fake_settings), \
             patch.object(shopeefood_client, "get_order_details", AsyncMock(return_value=s2s_reply)):
            resp_nostore = client.post(
                "/shopeefoodapi/order/",
                json={"order_code": "20116-422986729", "partner_restaurant_id": "10001"},
            )
            assert resp_nostore.status_code == 401

        # 4. Bad explicit signature NEVER falls back to S2S verification -> 401 immediately
        with patch("app.modules.shopeefood.router.get_settings", return_value=fake_settings), \
             patch.object(shopeefood_client, "get_order_details", AsyncMock(return_value=s2s_reply)) as mock_det_never:
            resp_forged = client.post(
                "/shopeefoodapi/order/",
                json={"order_code": "20116-422986729", "partner_restaurant_id": "10001"},
                headers={"Authorization": "Signature deadbeef"},
            )
            assert resp_forged.status_code == 401
            mock_det_never.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_shopeefood_uses_channel_item_id_and_retries_partial_batch_on_not_found():
    """
    1. `sync_inventory` resolves mapped `ChannelProductMapping.channel_item_id` (Haravan product ID)
       as ShopeeFood `partner_dish_id`.
    2. When a multi-dish batch returns `error_dish_not_found`, retries per-dish so valid dishes
       succeed without unnecessarily triggering `notify_menu_sync`.
    3. `build_catalog_menu` outputs mapped `channel_item_id` as dish `id` when present.
    """
    from app.models.inventory import StoreInventory

    adapter = ShopeeFoodChannelAdapter()
    sf_ch = Channel(
        id="ch-sf",
        code="SHOPEEFOOD",
        name="ShopeeFood",
        is_active=True,
        config={"has_partner_pricing": True},
    )
    prod_barilla = Product(
        id="p-barilla",
        sku="290000129000",
        name="Mì sợi Spaghettini số 5 Barilla 500g",
        base_price=79900.0,
        is_active=True,
    )
    prod_egg = Product(
        id="p-egg",
        sku="290015576000",
        name="Trứng Gà Hữu Cơ Kata Farm",
        base_price=144900.0,
        is_active=True,
    )
    map_barilla = ChannelProductMapping(
        id="cpm-barilla",
        product_id="p-barilla",
        channel_id="ch-sf",
        channel_item_id="1016036118",
        custom_price=79900.0,
        is_enabled=True,
    )

    def _scalar_list_res(rows):
        m = MagicMock()
        s = MagicMock()
        s.all.return_value = rows
        m.scalars.return_value = s
        return m

    mock_db = AsyncMock()
    mock_db.execute.side_effect = [
        _scalar_list_res([prod_barilla, prod_egg]),
        _scalar_list_res([sf_ch]),
        _scalar_list_res([map_barilla]),
    ]

    async def fake_status(*, partner_restaurant_id, dishes):
        if len(dishes) > 1:
            return {"result": "error_dish_not_found"}
        if dishes[0]["partner_dish_id"] == "1016036118":
            return {"result": "success"}
        return {"result": "error_dish_not_found"}

    async def fake_bulk(*, partner_restaurant_id, dishes):
        if len(dishes) > 1:
            return {"result": "error_dish_not_found"}
        if dishes[0]["partner_dish_id"] == "1016036118":
            return {"result": "success"}
        return {"result": "error_dish_not_found"}

    with (
        patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=True)),
        patch.object(shopeefood_client, "update_dish_status", side_effect=fake_status) as mock_status,
        patch.object(shopeefood_client, "bulk_update_dishes", side_effect=fake_bulk) as mock_bulk,
        patch.object(shopeefood_client, "notify_menu_sync", AsyncMock(return_value={"result": "success"})) as mock_menu,
    ):
        res = await adapter.sync_inventory(
            "st-10006",
            "10006",
            [
                {"sku": "290000129000", "available_stock": 16, "is_out_of_stock": False, "price": 79900},
                {"sku": "290015576000", "available_stock": 5, "is_out_of_stock": False, "price": 144900},
            ],
            mock_db,
        )

    assert res.success is True
    assert mock_status.await_count == 3
    assert mock_bulk.await_count == 3
    first_bulk_ids = [d["partner_dish_id"] for d in mock_bulk.await_args_list[0].kwargs["dishes"]]
    assert first_bulk_ids == ["1016036118", "290015576000"]
    assert res.details["partial_price_sync"] == {"succeeded": 1, "failed_ids": ["290015576000"]}
    mock_menu.assert_not_awaited()

    # build_catalog_menu uses mapped channel_item_id when present, falling back to SKU
    cat = Category(id="cat-1", code="PASTA", name="Pasta", sequence=1)
    prod_barilla.category = cat
    prod_egg.category = cat
    inv1 = StoreInventory(store_id="st-10006", product_id="p-barilla", available_stock=16, is_out_of_stock=False)
    inv2 = StoreInventory(store_id="st-10006", product_id="p-egg", available_stock=5, is_out_of_stock=False)
    menu_rows_res = MagicMock()
    menu_rows_res.all.return_value = [(prod_barilla, inv1), (prod_egg, inv2)]

    menu_db = AsyncMock()
    menu_db.execute.side_effect = [
        menu_rows_res,
        _scalar_list_res([sf_ch]),
        _scalar_list_res([map_barilla]),
    ]
    menu = await adapter.build_catalog_menu("st-10006", "10006", menu_db)
    dish_ids = [d["id"] for d in menu["sections"][0]["categories"][0]["items"]]
    assert dish_ids == ["1016036118", "290015576000"]


@pytest.mark.asyncio
async def test_shopeefood_reconciles_amount_change_on_update_type_2():
    """Merchant edits done in ShopeeFood App arrive via update_type=2; S2S delta must reconcile items & totals."""
    adapter = ShopeeFoodChannelAdapter()
    existing_order = UnifiedOrder(
        id="ord-sf-edit-1",
        order_code="NAM-SF-20261130-101242-AFE1",
        channel_order_id="30116-602101242",
        status=UnifiedOrderStatus.PENDING,
        subtotal_amount=785100.0,
        total_amount=675286.0,
    )
    verified_details = {
        "code": "30116-602101242",
        "status": 2,  # DELIVERED
        "order_value": {"value": 760100.0},
        "total_merchant_discount": {"value": 60000.0},
        "total_value": {"value": 652003.0},
        "customer_bill": {"shipping_fee": {"value": 15000.0}},
        "restaurant": {"partner_restaurant_id": "10006", "id": 632669},
        "dish_groups": [
            {
                "dishes": [
                    {
                        "partner_dish_id": "1016036118",
                        "dish_name": "Mì Sợi Spaghettini Số 5 Barilla 500G",
                        "quantity": 1,
                        "price": {"value": 54900.0},
                        "total": {"value": 54900.0},
                    }
                ]
            }
        ],
    }

    with (
        patch("app.modules.shopeefood.adapter.channel_service.is_feature_enabled", AsyncMock(side_effect=lambda ch, feat, db: feat == "order_webhook_enabled")),
        patch("app.modules.shopeefood.adapter.OrderService.create_or_get_inbound_order", AsyncMock(return_value=(existing_order, False))),
        patch("app.modules.shopeefood.adapter.OrderService.reconcile_edited_inbound_order", AsyncMock(return_value=existing_order)) as mock_reconcile,
        patch("app.modules.shopeefood.adapter.OrderService.update_order_status", AsyncMock(return_value=existing_order)) as mock_status,
    ):
        res = await adapter.handle_order_webhook(
            {},
            json.dumps({"order_code": "30116-602101242", "update_type": 2, "status": 2}).encode("utf-8"),
            AsyncMock(),
            verified_order_details=verified_details,
        )

    assert res["result"] == "success"
    mock_reconcile.assert_awaited_once()
    assert mock_reconcile.await_args.kwargs["order_data"]["subtotal_amount"] == 760100.0
    assert mock_reconcile.await_args.kwargs["items_data"][0]["unit_price"] == 54900.0
    mock_status.assert_awaited_once()
    assert mock_status.await_args.kwargs["payload"].new_status == UnifiedOrderStatus.DELIVERED


@pytest.mark.asyncio
async def test_shopeefood_client_dish_mapping_endpoints():
    """Verify S2S v7.0.2 dish listing and partner_dish_id mapping endpoints & payloads."""
    sf = ShopeeFoodClient()
    sf.base_url = "https://partner-api.shopeefood.example"
    sf.app_id = "10045"
    sf.app_key = "5feceb66ffc86f38d952786c6d696c79"

    calls = []

    async def fake_request(method, url, headers=None, content=None, timeout=15.0):
        calls.append({
            "method": method,
            "url": url,
            "headers": dict(headers or {}),
            "content": content.decode("utf-8") if isinstance(content, (bytes, bytearray)) else content,
        })
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"result": "success", "reply": {"dishes": []}},
        )

    fake_http = SimpleNamespace(is_closed=False, request=fake_request)
    with patch.object(sf, "_get_http_client", return_value=fake_http):
        await sf.get_dishes(partner_restaurant_id="10001")
        await sf.get_partner_id_mappings(restaurant_id=632674)
        await sf.update_partner_id_mappings(
            restaurant_id=632674,
            dishes=[{"dish_id": "279581896", "partner_dish_id": " 290015100000 "}],
        )

    assert len(calls) == 3
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == "https://partner-api.shopeefood.example/s2s/dish/get?partner_restaurant_id=10001"
    assert calls[0]["headers"]["Authorization"].startswith("Signature ")

    assert calls[1]["method"] == "GET"
    assert calls[1]["url"] == "https://partner-api.shopeefood.example/s2s/dish/get_partner_id_mappings?restaurant_id=632674"

    assert calls[2]["method"] == "POST"
    assert calls[2]["url"] == "https://partner-api.shopeefood.example/s2s/dish/update_partner_id_mappings"
    assert json.loads(calls[2]["content"]) == {
        "restaurant_id": 632674,
        "dishes": [{"dish_id": 279581896, "partner_dish_id": "290015100000"}],
    }


@pytest.mark.asyncio
async def test_remap_shopeefood_partner_ids_to_sku_deduplicates_and_clears_legacy_item_ids():
    """remap_shopeefood_partner_ids_to_sku maps unique dishes to SKU and clears legacy Haravan IDs."""
    p_made = Product(
        id="p-made",
        sku="290015100000",
        name="Vỏ hạt mã đề hữu cơ Dragon Superfoods 150g",
        base_price=299900,
        is_active=True,
    )
    p_caird = Product(
        id="p-caidun",
        sku="290020510000",
        name="Cải Dún Hữu Cơ Danny 300G",
        base_price=49000,
        is_active=True,
    )
    p_already = Product(
        id="p-already",
        sku="290000129000",
        name="Mì sợi Barilla 500g",
        base_price=79900,
        is_active=True,
    )

    sf_ch = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood")
    m1 = ChannelProductMapping(
        id="m-1", product_id="p-made", channel_id="ch-sf", channel_item_id="1038616366", is_enabled=True
    )
    m2 = ChannelProductMapping(
        id="m-2", product_id="p-caidun", channel_id="ch-sf", channel_item_id="1066815041", is_enabled=True
    )

    prod_res = MagicMock()
    prod_scalars = MagicMock()
    prod_scalars.all.return_value = [p_made, p_caird, p_already]
    prod_res.scalars.return_value = prod_scalars

    ch_res = MagicMock()
    ch_scalars = MagicMock()
    ch_scalars.all.return_value = [sf_ch]
    ch_res.scalars.return_value = ch_scalars

    cpm_res = MagicMock()
    cpm_scalars = MagicMock()
    cpm_scalars.all.return_value = [m1, m2]
    cpm_res.scalars.return_value = cpm_scalars

    mock_db = AsyncMock()
    mock_db.execute.side_effect = [prod_res, ch_res, cpm_res]

    fake_dishes = [
        # Already mapped to SKU
        {"dish_id": 1001, "partner_dish_id": "290000129000", "name": "Mì sợi Barilla 500g", "is_active": True},
        # Matched via legacy_id_to_sku
        {"dish_id": 279581896, "partner_dish_id": "1038616365", "name": "Vỏ Hạt Mã Đề Hữu Cơ Dragon Superfoods 150G", "is_active": True},
        # Duplicate pair for 290020510000: Vietnamese title must beat English "Org ..." even with slightly higher dish_id
        {"dish_id": 178856880, "partner_dish_id": "1066815016", "name": "Org Brassica Junca Danny 300G", "is_active": False},
        {"dish_id": 178857142, "partner_dish_id": "1066815041", "name": "Cải Dún Hữu Cơ Danny 300G", "is_active": False},
        # Unmatched combo not in Poppies
        {"dish_id": 291898588, "partner_dish_id": "1075636297", "name": "Combo Bánh Mì", "is_active": False},
    ]

    with (
        patch.object(
            shopeefood_client,
            "get_dishes",
            new=AsyncMock(return_value={"result": "success", "reply": {"dishes": fake_dishes}}),
        ),
        patch.object(
            shopeefood_client,
            "update_partner_id_mappings",
            new=AsyncMock(return_value={"result": "success", "reply": None}),
        ) as mock_upd,
    ):
        res = await remap_shopeefood_partner_ids_to_sku(
            mock_db,
            legacy_id_to_sku={
                "1038616365": "290015100000",
                "1066815016": "290020510000",
                "1066815041": "290020510000",
            },
            store_codes=["10001"],
            batch_size=50,
            dry_run=False,
        )

    assert res["success"] is True
    assert res["remapped_total"] == 2
    assert res["cleared_legacy_mappings"] == 2
    st = res["per_store"]["10001"]
    assert st["already_sku"] == 1
    assert st["remapped"] == 2
    assert st["skipped_duplicates_count"] == 1
    assert st["skipped_duplicates"][0]["dish_id"] == 178856880
    assert st["unmatched_count"] == 1
    mock_upd.assert_awaited_once_with(
        restaurant_id=632674,
        dishes=[
            {"dish_id": 279581896, "partner_dish_id": "290015100000"},
            {"dish_id": 178857142, "partner_dish_id": "290020510000"},
        ],
    )
    assert m1.channel_item_id is None
    assert m2.channel_item_id is None
    mock_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_inbound_order_and_edit_resolve_haravan_10digit_id_to_canonical_sku():
    """ShopeeFood inbound 10-digit Haravan product_id resolves to ERP product & canonical SKU on create & edit."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with factory() as db:
            st = Store(id="st-10001", code="10001", name="Nam An Thảo Điền", is_active=True)
            ch = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood", is_active=True)
            cat = Category(id="cat-meat", code="MEAT", name="Meat", sequence=1)
            prod = Product(
                id="p-guanciale",
                sku="290001616000",
                name="Ba Chỉ Heo Muối Guanciale 100G",
                unit="Gói",
                base_price=145000.0,
                conversion_rate=1.0,
                category_id=cat.id,
                is_active=True,
            )
            scm = StoreChannelMapping(
                id="scm-sf-1",
                store_id=st.id,
                channel_id=ch.id,
                partner_store_id="10001",
                is_active=True,
            )
            inv = StoreInventory(
                id="inv-guanciale",
                store_id=st.id,
                product_id=prod.id,
                sku=prod.sku,
                total_stock=10.0,
                reserved_stock=0.0,
                available_stock=10.0,
                safety_stock=0.0,
                is_out_of_stock=False,
            )
            hvm = HaravanVariantMapping(
                haravan_variant_id=1030423100,
                haravan_product_id=1016037365,
                sku="290001616000",
                product_id=prod.id,
                is_published=True,
                sync_eligible=True,
            )
            db.add_all([st, ch, cat, prod, scm, inv, hvm])
            await db.commit()

            order, created = await OrderService.create_or_get_inbound_order(
                channel_code="SHOPEEFOOD",
                partner_store_id="10001",
                channel_order_id="07126-SF-HARAVAN-ID",
                order_data={"subtotal_amount": 145000.0, "total_amount": 145000.0},
                items_data=[
                    {
                        "sku": "1016037365",
                        "item_name": "Ba Chỉ Heo Muối Guanciale 100G",
                        "quantity": 1,
                        "unit_price": 145000.0,
                        "total_price": 145000.0,
                    }
                ],
                db=db,
            )
            assert created is True
            assert len(order.items) == 1
            assert order.items[0].product_id == prod.id
            assert order.items[0].sku == "290001616000"

            inv_after_create = (
                await db.execute(select(StoreInventory).where(StoreInventory.id == inv.id))
            ).scalar_one()
            assert float(inv_after_create.reserved_stock) == 1.0

            edited = await OrderService.reconcile_edited_inbound_order(
                order_id=order.id,
                order_data={"subtotal_amount": 435000.0, "total_amount": 435000.0},
                items_data=[
                    {
                        "sku": "1016037365",
                        "item_name": "Ba Chỉ Heo Muối Guanciale 100G",
                        "quantity": 3,
                        "unit_price": 145000.0,
                        "total_price": 435000.0,
                    }
                ],
                db=db,
            )
            assert edited.items[0].product_id == prod.id
            assert edited.items[0].sku == "290001616000"
            assert edited.items[0].quantity == 3

            inv_after_edit = (
                await db.execute(select(StoreInventory).where(StoreInventory.id == inv.id))
            ).scalar_one()
            assert float(inv_after_edit.reserved_stock) == 3.0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_remap_shopeefood_auto_loads_haravan_mappings_and_preserves_unmatched_db_mappings():
    """remap_shopeefood_partner_ids_to_sku auto-resolves via HaravanVariantMapping and never wipes unmatched/failed CPMs."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with factory() as db:
            sf_ch = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood", is_active=True)
            p_ok = Product(
                id="p-ok", sku="290001616000", name="Món Remap OK", base_price=50000.0, is_active=True
            )
            p_unmatched = Product(
                id="p-unm", sku="290099999999", name="Món Không Có Trên SF", base_price=60000.0, is_active=True
            )
            p_failed = Product(
                id="p-fail", sku="290001876000", name="Món Remap Lỗi", base_price=70000.0, is_active=True
            )
            m_ok = ChannelProductMapping(
                id="cpm-ok", product_id=p_ok.id, channel_id=sf_ch.id, channel_item_id="1016037365", is_enabled=True
            )
            m_unm = ChannelProductMapping(
                id="cpm-unm", product_id=p_unmatched.id, channel_id=sf_ch.id, channel_item_id="9999999999", is_enabled=True
            )
            m_fail = ChannelProductMapping(
                id="cpm-fail", product_id=p_failed.id, channel_id=sf_ch.id, channel_item_id="1016038961", is_enabled=True
            )
            hvm_ok = HaravanVariantMapping(
                haravan_variant_id=2001001,
                haravan_product_id=1016037365,
                sku="290001616000",
                product_id=p_ok.id,
                is_published=True,
                sync_eligible=True,
            )
            hvm_fail = HaravanVariantMapping(
                haravan_variant_id=2001002,
                haravan_product_id=1016038961,
                sku="290001876000",
                product_id=p_failed.id,
                is_published=True,
                sync_eligible=True,
            )
            db.add_all([sf_ch, p_ok, p_unmatched, p_failed, m_ok, m_unm, m_fail, hvm_ok, hvm_fail])
            await db.commit()

            async def _fake_get_dishes(partner_restaurant_id: str):
                if partner_restaurant_id == "10001":
                    return {
                        "result": "success",
                        "reply": {
                            "dishes": [
                                {"dish_id": 111, "partner_dish_id": "1016037365", "name": "Different Title OK", "is_active": True},
                                {"dish_id": 222, "partner_dish_id": "1016038961", "name": "Different Title Fail", "is_active": True},
                                {"dish_id": 333, "partner_dish_id": "8888888888", "name": "Unmatched Dish", "is_active": True},
                            ]
                        },
                    }
                return {"result": "success", "reply": {"dishes": []}}

            async def _fake_update_partner_ids(restaurant_id: int, dishes):
                # Force chunk failure so per-item retry runs and dish 222 fails while 111 succeeds
                if len(dishes) > 1 or dishes[0]["dish_id"] == 222:
                    return {"result": "error", "error": "duplicate_or_locked"}
                return {"result": "success", "reply": None}

            with (
                patch.object(shopeefood_client, "get_dishes", new=AsyncMock(side_effect=_fake_get_dishes)),
                patch.object(
                    shopeefood_client,
                    "update_partner_id_mappings",
                    new=AsyncMock(side_effect=_fake_update_partner_ids),
                ),
            ):
                res = await remap_shopeefood_partner_ids_to_sku(
                    db,
                    store_codes=None,  # Full multi-store run
                    batch_size=50,
                    dry_run=False,
                )

            assert res["success"] is True
            assert res["remapped_total"] == 1
            assert res["cleared_legacy_mappings"] == 1

            await db.refresh(m_ok)
            await db.refresh(m_unm)
            await db.refresh(m_fail)
            assert m_ok.channel_item_id is None
            assert m_unm.channel_item_id == "9999999999"
            assert m_fail.channel_item_id == "1016038961"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_shopeefood_sync_inventory_uses_status_3_inactive_for_oos_and_filters_large_batches():
    """
    1. Out-of-stock pushes DishStatus.INACTIVE (3), NOT bare status=2 (which requires from_time/to_time).
    2. Batches > 25 SKUs pre-filter against live ShopeeFood partner_dish_ids and chunk cleanly.
    """
    from app.modules.shopeefood.adapter import (
        SHOPEEFOOD_DISH_STATUS_AVAILABLE,
        SHOPEEFOOD_DISH_STATUS_INACTIVE,
        invalidate_shopeefood_live_pids_cache,
    )

    invalidate_shopeefood_live_pids_cache()
    adapter = ShopeeFoodChannelAdapter()
    mock_db = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalars.return_value.all.return_value = []
    mock_db.execute.return_value = mock_res

    # 1. Single OOS item -> status=3 (INACTIVE)
    with patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=True)), \
         patch.object(shopeefood_client, "update_dish_status", AsyncMock(return_value={"result": "success"})) as mock_st:
        res_oos = await adapter.sync_inventory(
            "st-10001",
            "10001",
            [
                {"sku": "290009739000", "available_stock": 0, "is_out_of_stock": True},
                {"sku": "290000129000", "available_stock": 5, "is_out_of_stock": False},
            ],
            mock_db,
        )
    assert res_oos.success is True
    sent_dishes = mock_st.await_args.kwargs["dishes"]
    assert sent_dishes == [
        {"partner_dish_id": "290009739000", "status": SHOPEEFOOD_DISH_STATUS_INACTIVE},
        {"partner_dish_id": "290000129000", "status": SHOPEEFOOD_DISH_STATUS_AVAILABLE},
    ]

    # 2. Large batch (40 SKUs, only 3 live on ShopeeFood) -> pre-filters via get_dishes & pushes only 3
    invalidate_shopeefood_live_pids_cache()
    big_items = [
        {"sku": f"290000{i:06d}", "available_stock": 0 if i % 2 == 0 else 4, "is_out_of_stock": (i % 2 == 0)}
        for i in range(40)
    ]
    live_subset = [
        {"dish_id": 100 + i, "partner_dish_id": f"290000{i:06d}", "is_active": True}
        for i in (1, 10, 35)
    ]
    with patch.object(channel_service, "is_feature_enabled", AsyncMock(return_value=True)), \
         patch.object(shopeefood_client, "get_dishes", AsyncMock(return_value={"result": "success", "reply": {"dishes": live_subset}})) as mock_get, \
         patch.object(shopeefood_client, "update_dish_status", AsyncMock(return_value={"result": "success"})) as mock_st2:
        res_big = await adapter.sync_inventory("st-10001", "10001", big_items, mock_db)

    assert res_big.success is True
    assert res_big.total_synced == 3
    mock_get.assert_awaited_once_with(partner_restaurant_id="10001")
    pushed = mock_st2.await_args.kwargs["dishes"]
    assert [d["partner_dish_id"] for d in pushed] == ["290000000001", "290000000010", "290000000035"]
    assert pushed[0]["status"] == SHOPEEFOOD_DISH_STATUS_AVAILABLE
    assert pushed[1]["status"] == SHOPEEFOOD_DISH_STATUS_INACTIVE
    assert pushed[2]["status"] == SHOPEEFOOD_DISH_STATUS_AVAILABLE


@pytest.mark.asyncio
async def test_shopeefood_sync_menu_defaults_to_safe_s2s_reconcile_without_crawler_wipe():
    """
    With default SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK=False:
    - sync_menu NEVER calls notify_menu_sync (which would trigger legacy Haravan crawl).
    - Instead it reconciles live SKU dishes' status (1/3) and price via direct S2S APIs.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with factory() as db:
            st = Store(id="st-10001", code="10001", name="Nam An Thảo Điền", is_active=True)
            ch = Channel(
                id="ch-sf",
                code="SHOPEEFOOD",
                name="ShopeeFood",
                is_active=True,
                config={"stock_sync_enabled": True, "menu_sync_enabled": True, "has_partner_pricing": True},
            )
            cat = Category(id="cat-1", code="GROCERY", name="Grocery", sequence=1)
            p_oos = Product(
                id="p-oos", sku="290009739000", name="Bột Cacao Marou 250G",
                base_price=290900.0, conversion_rate=1.0, category_id=cat.id, is_active=True,
            )
            p_in = Product(
                id="p-in", sku="290000129000", name="Mì sợi Barilla 500g",
                base_price=82000.0, conversion_rate=1.0, category_id=cat.id, is_active=True,
            )
            inv_oos = StoreInventory(
                id="inv-1", store_id=st.id, product_id=p_oos.id, sku=p_oos.sku,
                total_stock=0.0, reserved_stock=0.0, available_stock=0.0, is_out_of_stock=True,
            )
            inv_in = StoreInventory(
                id="inv-2", store_id=st.id, product_id=p_in.id, sku=p_in.sku,
                total_stock=12.0, reserved_stock=0.0, available_stock=12.0, is_out_of_stock=False,
            )
            db.add_all([st, ch, cat, p_oos, p_in, inv_oos, inv_in])
            await db.commit()

            live_dishes = [
                # Currently wrongly active on ShopeeFood -> must turn OFF (status=3), price already matches
                {"dish_id": 1, "partner_dish_id": "290009739000", "name": "Bột Cacao Marou 250G", "price": 290900, "is_active": True},
                # Currently inactive & stale price -> must turn ON (status=1) & update price to 82000
                {"dish_id": 2, "partner_dish_id": "290000129000", "name": "Mì sợi Barilla 500g", "price": 75000, "is_active": False},
                # Unmatched legacy item -> untouched
                {"dish_id": 3, "partner_dish_id": "1099999999", "name": "Old Combo", "price": 50000, "is_active": True},
            ]

            adapter = ShopeeFoodChannelAdapter()
            with patch("app.modules.shopeefood.adapter.get_settings", return_value=SimpleNamespace(SHOPEEFOOD_ALLOW_MENU_SYNC_FALLBACK=False)), \
                 patch.object(shopeefood_client, "get_dishes", AsyncMock(return_value={"result": "success", "reply": {"dishes": live_dishes}})), \
                 patch.object(shopeefood_client, "update_dish_status", AsyncMock(return_value={"result": "success"})) as mock_st, \
                 patch.object(shopeefood_client, "bulk_update_dishes", AsyncMock(return_value={"result": "success"})) as mock_bulk, \
                 patch.object(shopeefood_client, "notify_menu_sync", AsyncMock(return_value={"result": "success"})) as mock_notify:
                res = await adapter.sync_menu(store_id=st.id, partner_store_id="10001", db=db)

            assert res.success is True
            assert res.details["mode"] == "s2s_live_reconcile"
            mock_notify.assert_not_awaited()
            mock_st.assert_awaited_once_with(
                partner_restaurant_id="10001",
                dishes=[
                    {"partner_dish_id": "290009739000", "status": 3},
                    {"partner_dish_id": "290000129000", "status": 1},
                ],
            )
            mock_bulk.assert_awaited_once_with(
                partner_restaurant_id="10001",
                dishes=[{"partner_dish_id": "290000129000", "price": 82000}],
            )
            rec = res.details["reconcile"]
            assert rec["status_turned_off"] == 1
            assert rec["status_turned_on"] == 1
            assert rec["price_synced"] == 1
            assert rec["unmatched_active_count"] == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_remap_shopeefood_matches_loose_punctuation_titles():
    """remap_shopeefood_partner_ids_to_sku resolves trailing-dot/hyphen titles unambiguously."""
    p_mint = Product(
        id="p-mint", sku="290030101000", name="Bạc hà tây Only Natural 50g..", base_price=35000, is_active=True
    )
    prod_res = MagicMock()
    prod_res.scalars.return_value.all.return_value = [p_mint]
    mock_db = AsyncMock()
    mock_db.execute.return_value = prod_res

    fake_dishes = [
        {"dish_id": 298331971, "partner_dish_id": "1051456523", "name": "Bạc Hà Tây Only Natural 50G", "is_active": False},
    ]
    with patch.object(shopeefood_client, "get_dishes", AsyncMock(return_value={"result": "success", "reply": {"dishes": fake_dishes}})):
        res = await remap_shopeefood_partner_ids_to_sku(
            mock_db, store_codes=["10001"], dry_run=True
        )

    assert res["success"] is True
    assert res["remapped_total"] == 1
    assert res["per_store"]["10001"]["unmatched_count"] == 0


