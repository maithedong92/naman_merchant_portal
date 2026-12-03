import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import Base
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.operational_error import OperationalErrorLog
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.product import Category, Product
from app.models.store import Store, StoreChannelMapping
from app.modules.grabmart.adapter import GrabMartChannelAdapter
from app.modules.grabmart.schemas import GrabSubmitOrderWebhook
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.modules.shopeemart.service import ShopeeMartClient
from app.schemas.order import OrderStatusUpdateSchema
from app.services.channel_service import channel_service
from app.services.inventory_service import InventoryService
from app.services.order_service import OrderService
from app.services.poppies_service import PoppiesMasterDataSyncService
from app.services.shopeemart_sync_worker import ShopeeMartSyncWorker


@pytest_asyncio.fixture
async def db_session():
    """Isolated in-memory SQLite async session per test."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await engine.dispose()


@pytest.mark.asyncio
async def test_grabmart_edited_webhook_accepts_zero_quantity_and_removes_item(db_session: AsyncSession):
    store = Store(id="st-gm-1", code="10004", name="Nguyễn Văn Trỗi", is_active=True)
    ch = Channel(id="ch-gm-1", code="GRAB", name="GrabMart", is_active=True, config={"order_webhook_enabled": True})
    cat = Category(id="cat-gm-1", code="FRESH", name="Fresh", sequence=1)
    p1 = Product(id="p-gm-1", sku="290010424000", name="Món A bị hủy", unit="Gói", base_price=19900.0, category_id=cat.id, is_active=True)
    p2 = Product(id="p-gm-2", sku="290008051000", name="Món B giữ lại", unit="Hộp", base_price=69900.0, category_id=cat.id, is_active=True)
    scm = StoreChannelMapping(id="scm-gm-1", store_id=store.id, channel_id=ch.id, partner_store_id="5-C4AWPFN3TNUTKE", is_active=True)
    inv1 = StoreInventory(id="i-gm-1", store_id=store.id, product_id=p1.id, sku=p1.sku, total_stock=10.0, reserved_stock=0.0, available_stock=8.0, safety_stock=2.0, is_out_of_stock=False)
    inv2 = StoreInventory(id="i-gm-2", store_id=store.id, product_id=p2.id, sku=p2.sku, total_stock=10.0, reserved_stock=0.0, available_stock=8.0, safety_stock=2.0, is_out_of_stock=False)
    db_session.add_all([store, ch, cat, p1, p2, scm, inv1, inv2])
    await db_session.commit()

    adapter = GrabMartChannelAdapter()
    initial_payload = {
        "orderID": "001379651832-C8LZA66EN6KAJJ",
        "merchantID": "5-C4AWPFN3TNUTKE",
        "partnerMerchantID": "10004",
        "shortOrderNumber": "GM-305",
        "currency": {"code": "VND", "symbol": "₫", "exponent": 0},
        "featureFlags": {"orderAcceptedType": "AUTO", "orderType": "DeliveredByGrab", "isMexEditOrder": False},
        "items": [
            {"id": "290010424000", "name": "Món A bị hủy", "quantity": 1, "price": 19900},
            {"id": "290008051000", "name": "Món B giữ lại", "quantity": 1, "price": 69900},
        ],
        "price": {"subtotal": 89800, "total": 89800},
    }
    edited_payload = {
        **initial_payload,
        "featureFlags": {"orderAcceptedType": "AUTO", "orderType": "DeliveredByGrab", "isMexEditOrder": True},
        "items": [
            {"id": "290010424000", "name": "Món A bị hủy", "quantity": 0, "price": 19900},
            {"id": "290008051000", "name": "Món B giữ lại", "quantity": 1, "price": 69900},
        ],
        "price": {"subtotal": 69900, "total": 69900},
    }

    parsed_edit = GrabSubmitOrderWebhook(**edited_payload)
    assert parsed_edit.items[0].quantity == 0

    with patch.object(channel_service, "is_feature_enabled", new=AsyncMock(side_effect=lambda c, feat, db: feat == "order_webhook_enabled")), \
         patch.object(adapter, "sync_inventory", new=AsyncMock()):
        r1 = await adapter.handle_order_webhook({}, json.dumps(initial_payload).encode("utf-8"), db_session)
        assert r1["created"] is True

        r2 = await adapter.handle_order_webhook({}, json.dumps(edited_payload).encode("utf-8"), db_session)
        assert r2["created"] is False

    order = (
        await db_session.execute(select(UnifiedOrder).where(UnifiedOrder.channel_order_id == "001379651832-C8LZA66EN6KAJJ"))
    ).scalar_one()
    reloaded = await OrderService.get_order_by_id(order.id, db_session)
    assert float(reloaded.total_amount) == 69900.0
    assert [it.sku for it in reloaded.items] == ["290008051000"]

    inv1_after = (await db_session.execute(select(StoreInventory).where(StoreInventory.sku == "290010424000"))).scalar_one()
    assert float(inv1_after.reserved_stock) == 0.0
    assert float(inv1_after.available_stock) == 8.0


@pytest.mark.asyncio
async def test_shopeemart_call_api_retries_transient_get_and_poll_skips_double_http_error():
    sm = ShopeeMartClient()
    sm.partner_id = "20123"
    sm.partner_key = "secret"
    sm._token_cache = {"1925848521": {"access_token": "tok", "expires_at": 9999999999}}

    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"error": "", "response": {"order_list": []}}

    mock_http = MagicMock()
    mock_http.request = AsyncMock(
        side_effect=[httpx.ConnectError("[Errno -2] Name or service not known"), ok_resp]
    )
    sm._get_http_client = MagicMock(return_value=mock_http)

    with patch("app.modules.shopeemart.service.asyncio.sleep", new=AsyncMock()):
        res = await sm.call_api("GET", "/api/v2/order/get_order_list", shop_id="1925848521")

    assert res["response"]["order_list"] == []
    assert mock_http.request.await_count == 2


@pytest.mark.asyncio
async def test_shopeemart_poll_no_create_time_retry_on_http_exception_and_worker_auto_resolves(db_session: AsyncSession):
    adp = ShopeeMartChannelAdapter()
    orig_cache = dict(adp_cache := __import__("app.modules.shopeemart.service", fromlist=["shopeemart_client"]).shopeemart_client._token_cache)
    from app.modules.shopeemart.service import shopeemart_client

    shopeemart_client._token_cache = {"1925850293": {"access_token": "live_tok", "expires_at": 9999999999}}
    get_list_mock = AsyncMock(side_effect=RuntimeError("ShopeeMart HTTP Exception [/api/v2/order/get_order_list]: [Errno -2]"))
    try:
        with patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()), \
             patch.object(shopeemart_client, "get_order_list", new=get_list_mock), \
             patch.object(adp, "_record_operational_error", new=AsyncMock()):
            res = await adp.poll_recent_orders(db=db_session, shop_id="1925850293", hours_back=24)
        assert res["has_errors"] is True
        assert get_list_mock.await_count == 1
    finally:
        shopeemart_client._token_cache = orig_cache

    worker = ShopeeMartSyncWorker()
    shopeemart_client._token_cache = {"1925850293": {"access_token": "live_tok", "expires_at": 9999999999}}
    auto_resolve_mock = AsyncMock(return_value=2)
    try:
        with patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", new=True), \
             patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()), \
             patch("app.modules.shopeemart.adapter.ShopeeMartChannelAdapter.poll_recent_orders", new=AsyncMock(return_value={"total_checked": 0, "newly_created": 0, "status_synced": 0, "has_errors": False})), \
             patch("app.services.error_service.error_service.auto_resolve_by_code", new=auto_resolve_mock):
            summary = await worker.sync_once(hours_back=24)
        assert summary["success"] is True
        resolved_codes = [c.kwargs["error_code"] for c in auto_resolve_mock.await_args_list]
        assert "SHOPEEMART_ORDER_POLL_ERROR" in resolved_codes
        assert "SHOPEEMART_SYNC_FAILED" in resolved_codes
    finally:
        shopeemart_client._token_cache = orig_cache


@pytest.mark.asyncio
async def test_fractional_conversion_rate_virtual_stock_reserve_edit_release_and_safety(db_session: AsyncSession):
    store = Store(id="st-f-1", code="10006", name="Phú Mỹ Hưng", is_active=True)
    ch = Channel(id="ch-f-1", code="GRAB", name="GrabMart", is_active=True)
    cat = Category(id="cat-f-1", code="FRESH", name="Rau củ", sequence=1)
    # 0.1 KG per sellable pack (e.g. 100g Jalapeno)
    prod = Product(
        id="prod-f-1",
        sku="290001376000",
        name="Trái ớt Jalapeno",
        unit="KG",
        base_price=199000.0,
        conversion_rate=0.1,
        category_id=cat.id,
        is_active=True,
    )
    scm = StoreChannelMapping(id="scm-f-1", store_id=store.id, channel_id=ch.id, partner_store_id="GM-10006", is_active=True)
    safety = round(2.0 * 0.1, 4)
    total_kg = 1.03
    avail_kg = InventoryService.compute_available_stock(total_kg, 0.0, safety)
    inv = StoreInventory(
        id="inv-f-1",
        store_id=store.id,
        product_id=prod.id,
        sku=prod.sku,
        total_stock=total_kg,
        reserved_stock=0.0,
        available_stock=avail_kg,
        safety_stock=safety,
        is_out_of_stock=False,
    )
    db_session.add_all([store, ch, cat, prod, scm, inv])
    await db_session.commit()

    with patch("app.services.order_service.get_settings", return_value=Settings(VIRTUAL_STOCK_STRICT_MODE=False)):
        order, created = await OrderService.create_or_get_inbound_order(
            channel_code="GRAB",
            partner_store_id="GM-10006",
            channel_order_id="GM-FRAC-001",
            order_data={"total_amount": 39800.0},
            items_data=[{"sku": prod.sku, "item_name": prod.name, "quantity": 2, "unit_price": 19900.0, "total_price": 39800.0}],
            db=db_session,
        )

    assert created is True
    err_logs = (await db_session.execute(select(OperationalErrorLog))).scalars().all()
    assert err_logs == []

    inv_after_reserve = (await db_session.execute(select(StoreInventory).where(StoreInventory.id == inv.id))).scalar_one()
    # 2 packs * 0.1 conversion_rate = 0.2 KG reserved (NOT 2.0!)
    assert float(inv_after_reserve.reserved_stock) == pytest.approx(0.2, abs=1e-4)
    assert float(inv_after_reserve.available_stock) == pytest.approx(0.63, abs=1e-4)

    # Cancel releases 0.2 KG back cleanly to 0.0
    await OrderService.update_order_status(
        order_id=order.id,
        payload=OrderStatusUpdateSchema(new_status=UnifiedOrderStatus.CANCELLED, cancellation_reason="Khách đổi ý hủy đơn", changed_by="STAFF"),
        db=db_session,
        sync_to_channel=False,
    )
    inv_after_cancel = (await db_session.execute(select(StoreInventory).where(StoreInventory.id == inv.id))).scalar_one()
    assert float(inv_after_cancel.reserved_stock) == pytest.approx(0.0, abs=1e-4)
    assert float(inv_after_cancel.available_stock) == pytest.approx(0.83, abs=1e-4)

    # Poppies CTTK creates missing inventory with conversion_rate-scaled safety_stock
    prod2 = Product(
        id="prod-f-2",
        sku="290001361000",
        name="Củ cà rốt baby",
        unit="KG",
        base_price=120000.0,
        conversion_rate=0.25,
        category_id=cat.id,
        is_active=True,
    )
    db_session.add(prod2)
    await db_session.commit()

    svc = PoppiesMasterDataSyncService()
    svc.client = MagicMock()
    svc.client.get_cttk_records = AsyncMock(
        return_value={"items": [{"sku": "290001361000", "storeCode": "10006", "slTon": 1.64, "unitName": "KG"}]}
    )
    await svc.sync_stock_cttk_realtime(db=db_session, store_code="10006", create_missing_inventories=True)
    inv2 = (await db_session.execute(select(StoreInventory).where(StoreInventory.sku == "290001361000"))).scalar_one()
    assert float(inv2.safety_stock) == pytest.approx(0.5, abs=1e-4)
    assert float(inv2.available_stock) == pytest.approx(1.14, abs=1e-4)
    assert inv2.is_out_of_stock is False


@pytest.mark.asyncio
async def test_shopeefood_unmapped_legacy_dish_id_and_exact_name_fallback(db_session: AsyncSession):
    store = Store(id="st-sf-1", code="10006", name="Phú Mỹ Hưng", is_active=True)
    ch = Channel(id="ch-sf-1", code="SHOPEEFOOD", name="ShopeeFood", is_active=True)
    cat = Category(id="cat-sf-1", code="FRESH", name="Fresh", sequence=1)
    egg_prod = Product(
        id="prod-egg-1",
        sku="290012234000",
        name="Trứng gà hữu cơ Sunny Farm 6 quả/hộp",
        unit="Hộp",
        base_price=55000.0,
        conversion_rate=1.0,
        category_id=cat.id,
        is_active=True,
    )
    # ERP SKU exists WITHOUT StoreInventory row
    no_inv_prod = Product(
        id="prod-noinv-1",
        sku="290099999000",
        name="Sản phẩm ERP thiếu tồn kho",
        unit="Hộp",
        base_price=40000.0,
        conversion_rate=1.0,
        category_id=cat.id,
        is_active=True,
    )
    scm = StoreChannelMapping(id="scm-sf-1", store_id=store.id, channel_id=ch.id, partner_store_id="10006", is_active=True)
    inv_egg = StoreInventory(
        id="inv-egg-1",
        store_id=store.id,
        product_id=egg_prod.id,
        sku=egg_prod.sku,
        total_stock=10.0,
        reserved_stock=0.0,
        available_stock=8.0,
        safety_stock=2.0,
        is_out_of_stock=False,
    )
    db_session.add_all([store, ch, cat, egg_prod, no_inv_prod, scm, inv_egg])
    await db_session.commit()

    with patch("app.services.order_service.get_settings", return_value=Settings(VIRTUAL_STOCK_STRICT_MODE=False)):
        # 1. Exact case-insensitive name matches legacy dish ID + unmapped external dish ID skips cleanly
        ord_ok, _ = await OrderService.create_or_get_inbound_order(
            channel_code="SHOPEEFOOD",
            partner_store_id="10006",
            channel_order_id="SF-LEGACY-001",
            order_data={"total_amount": 110000.0},
            items_data=[
                {"sku": "1027473982", "item_name": "Trứng Gà Hữu Cơ Sunny Farm 6 Quả/Hộp", "quantity": 2, "unit_price": 55000.0, "total_price": 110000.0},
                {"sku": "1055328456", "item_name": "Rau Muống Hữu Cơ 250G", "quantity": 1, "unit_price": 25000.0, "total_price": 25000.0},
            ],
            db=db_session,
        )
        assert ord_ok.stock_reservation_status == "RESERVED"
        inv_after = (await db_session.execute(select(StoreInventory).where(StoreInventory.id == inv_egg.id))).scalar_one()
        assert float(inv_after.reserved_stock) == pytest.approx(2.0, abs=1e-4)

        logs_after_unmapped = (await db_session.execute(select(OperationalErrorLog))).scalars().all()
        assert logs_after_unmapped == []

        # Delivering releases the matched name-fallback item via product_id -> Product.sku
        await OrderService.update_order_status(
            order_id=ord_ok.id,
            payload=OrderStatusUpdateSchema(new_status=UnifiedOrderStatus.DELIVERED, changed_by="DRIVER"),
            db=db_session,
            sync_to_channel=False,
        )
        inv_final = (await db_session.execute(select(StoreInventory).where(StoreInventory.id == inv_egg.id))).scalar_one()
        assert float(inv_final.reserved_stock) == pytest.approx(0.0, abs=1e-4)

        # 2. Real matched ERP SKU missing StoreInventory still logs MISSING_STORE_INVENTORY
        await OrderService.create_or_get_inbound_order(
            channel_code="SHOPEEFOOD",
            partner_store_id="10006",
            channel_order_id="SF-NOINV-001",
            order_data={"total_amount": 40000.0},
            items_data=[{"sku": "290099999000", "item_name": "Sản phẩm ERP thiếu tồn kho", "quantity": 1, "unit_price": 40000.0, "total_price": 40000.0}],
            db=db_session,
        )
        logs_after_real_erp = (await db_session.execute(select(OperationalErrorLog))).scalars().all()
        assert len(logs_after_real_erp) == 1
        assert logs_after_real_erp[0].error_code == "MISSING_STORE_INVENTORY"
