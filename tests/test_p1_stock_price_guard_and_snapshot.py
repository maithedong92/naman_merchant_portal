"""Regression tests for P1 correctness fixes:
- Pack stock conversion (`available_stock / conversion_rate`) across channels without double-division
- Outbound Price Floor Guard (`< 1,000 VND`) blocking & `PRICE_ANOMALY_BLOCKED` incident logging
- Snapshotted `_ump_reserved_qty_map` surviving mid-order `Product.conversion_rate` changes
- Fractional `available_stock` preservation in restocked / edit delta channel sync payloads
- ShopeeMart `ensure_sku_listed_on_shopee` row-level concurrency lock (`FOR UPDATE`)
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.product import Category, ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.modules.grabmart.adapter import GrabMartChannelAdapter
from app.modules.shopeefood.adapter import ShopeeFoodChannelAdapter
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.modules.shopeemart.service import shopeemart_client
from app.schemas.order import OrderStatusUpdateSchema
from app.models.order import UnifiedOrderStatus
from app.services.channel_registry import channel_registry
from app.services.channel_service import channel_service
from app.services.order_service import OrderService
from app.services.poppies_channel_push import (
    MIN_SAFE_CHANNEL_PRICE_VND,
    apply_channel_governance_to_stock_items,
    compute_channel_sellable_stock,
    is_anomalous_channel_price,
    propagate_skus_to_external_channel,
)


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


def _scalars_result(items):
    scalars = MagicMock()
    scalars.all = MagicMock(return_value=items)
    scalars.first = MagicMock(return_value=items[0] if items else None)
    res = MagicMock()
    res.scalars = MagicMock(return_value=scalars)
    res.scalar_one_or_none = MagicMock(return_value=items[0] if items else None)
    return res


def _rows_result(rows):
    res = MagicMock()
    res.all = MagicMock(return_value=rows)
    return res


def test_compute_channel_sellable_stock_and_price_floor():
    assert compute_channel_sellable_stock(0.85, 0.05) == 17
    assert compute_channel_sellable_stock(0.3, 0.1) == 3
    assert compute_channel_sellable_stock(0.04, 0.05) == 0
    assert compute_channel_sellable_stock(None, 0.05) == 0
    assert compute_channel_sellable_stock(-1.0, 0.05) == 0
    assert compute_channel_sellable_stock(True, 0.05) == 0
    assert compute_channel_sellable_stock(float("nan"), 0.05) == 0
    assert compute_channel_sellable_stock(5.0, 1.0) == 5

    assert is_anomalous_channel_price(719, 119900.0, 0.006) == (True, "conversion_rate_price_floor")
    assert is_anomalous_channel_price(1.0, 1.0, 1.0) == (True, "below_min_channel_price")
    assert is_anomalous_channel_price(999.0, 50000.0, 0.02) == (True, "conversion_rate_price_floor")
    assert is_anomalous_channel_price(MIN_SAFE_CHANNEL_PRICE_VND, 1000.0, 1.0) == (False, None)
    assert is_anomalous_channel_price(2950.0, 2950.0, 1.0) == (False, None)
    assert is_anomalous_channel_price(0, 10000.0, 1.0) == (False, None)


@pytest.mark.asyncio
async def test_grabmart_menu_converts_pack_stock_and_blocks_sub_1000_prices():
    db = MagicMock()
    cat = Category(id="cat-1", code="FRESH", name="Rau củ", sequence=1)
    p_herbs = Product(
        id="p-herbs",
        sku="290008862000",
        name="Ớt đỏ 50g",
        base_price=149900.0,
        conversion_rate=0.05,
        is_active=True,
        category=cat,
    )
    inv_herbs = StoreInventory(
        store_id="s-1",
        product_id="p-herbs",
        available_stock=0.85,
        is_out_of_stock=False,
    )
    p_corrupt = Product(
        id="p-corrupt",
        sku="290023377000",
        name="Bí đỏ lỗi conversion",
        base_price=119900.0,
        conversion_rate=0.006,
        is_active=True,
        category=cat,
    )
    inv_corrupt = StoreInventory(
        store_id="s-1",
        product_id="p-corrupt",
        available_stock=10.0,
        is_out_of_stock=False,
    )
    p_carton = Product(
        id="p-carton",
        sku="290031910000",
        name="Thùng Carton 1đ",
        base_price=1.0,
        conversion_rate=1.0,
        is_active=True,
        category=cat,
    )
    inv_carton = StoreInventory(
        store_id="s-1",
        product_id="p-carton",
        available_stock=50.0,
        is_out_of_stock=False,
    )

    db.execute = AsyncMock(return_value=_rows_result([
        (p_herbs, inv_herbs),
        (p_corrupt, inv_corrupt),
        (p_carton, inv_carton),
    ]))

    adapter = GrabMartChannelAdapter()
    with (
        patch("app.modules.grabmart.adapter.load_channel_governance_for_products", new=AsyncMock(return_value=(True, True, {}))),
        patch("app.modules.grabmart.adapter.error_service.log_error", new=AsyncMock()) as mock_err_log,
    ):
        menu = await adapter.build_catalog_menu(store_id="s-1", partner_store_id="5-TEST", db=db)

    items = menu["categories"][0]["subCategories"][0]["items"]
    assert [it["id"] for it in items] == ["290008862000"]
    assert items[0]["price"] == 7495
    assert items[0]["availableStatus"] == "AVAILABLE"
    assert items[0]["maxStock"] == 17  # 0.85 kg / 0.05 = 17 packs (was 0 UNAVAILABLE!)

    mock_err_log.assert_awaited_once()
    assert mock_err_log.await_args.kwargs["error_code"] == "PRICE_ANOMALY_BLOCKED"
    assert mock_err_log.await_args.kwargs["module"] == "GRABMART"
    assert len(mock_err_log.await_args.kwargs["request_payload"]["samples"]) == 2


@pytest.mark.asyncio
async def test_shopeefood_menu_and_sync_convert_pack_stock_and_block_sub_1000_prices():
    db = MagicMock()
    cat = Category(id="cat-1", code="FRESH", name="Rau củ", sequence=1)
    p_herbs = Product(
        id="p-herbs",
        sku="290008862000",
        name="Ớt đỏ 50g",
        base_price=149900.0,
        conversion_rate=0.05,
        is_active=True,
        category=cat,
    )
    inv_herbs = StoreInventory(
        store_id="s-1",
        product_id="p-herbs",
        available_stock=0.85,
        is_out_of_stock=False,
    )
    p_bad = Product(
        id="p-bad",
        sku="290018096000",
        name="Đậu que lỗi",
        base_price=99900.0,
        conversion_rate=0.009,
        is_active=True,
        category=cat,
    )
    inv_bad = StoreInventory(
        store_id="s-1",
        product_id="p-bad",
        available_stock=5.0,
        is_out_of_stock=False,
    )

    db.execute = AsyncMock(return_value=_rows_result([(p_herbs, inv_herbs), (p_bad, inv_bad)]))
    sf = ShopeeFoodChannelAdapter()
    with (
        patch("app.modules.shopeefood.adapter.load_channel_governance_for_products", new=AsyncMock(return_value=(True, True, {}))),
        patch("app.modules.shopeefood.adapter.error_service.log_error", new=AsyncMock()) as mock_err_log,
    ):
        menu = await sf.build_catalog_menu(store_id="s-1", partner_store_id="10001", db=db)

    sf_items = menu["sections"][0]["categories"][0]["items"]
    assert [it["id"] for it in sf_items] == ["290008862000"]
    assert sf_items[0]["availableStatus"] == "AVAILABLE"
    assert sf_items[0]["price"] == 7495.0
    mock_err_log.assert_awaited_once()
    assert mock_err_log.await_args.kwargs["error_code"] == "PRICE_ANOMALY_BLOCKED"

    # Now test ShopeeFood sync_inventory omits < 1000 VND from bulk_update_dishes
    db_sync = MagicMock()
    db_sync.execute = AsyncMock(return_value=_scalars_result([p_bad]))
    with (
        patch("app.modules.shopeefood.adapter.channel_service.is_feature_enabled", new=AsyncMock(return_value=True)),
        patch("app.services.poppies_channel_push.load_channel_governance_for_products", new=AsyncMock(return_value=(True, False, {}))),
        patch("app.modules.shopeefood.adapter.shopeefood_client.update_dish_status", new=AsyncMock(return_value={"result": "success"})) as mock_status,
        patch("app.modules.shopeefood.adapter.shopeefood_client.bulk_update_dishes", new=AsyncMock(return_value={"result": "success"})) as mock_bulk,
        patch("app.modules.shopeefood.adapter.error_service.log_error", new=AsyncMock()) as mock_err_sync,
    ):
        res = await sf.sync_inventory(
            store_id="s-1",
            partner_store_id="10001",
            stock_items=[{"sku": "290018096000", "available_stock": 5, "price": 899.0, "_price_conversion_applied": True}],
            db=db_sync,
        )
    assert res.success is True
    mock_status.assert_awaited_once()
    mock_bulk.assert_not_awaited()
    mock_err_sync.assert_awaited_once()
    assert mock_err_sync.await_args.kwargs["error_code"] == "PRICE_ANOMALY_BLOCKED"


@pytest.mark.asyncio
async def test_propagate_skus_converts_pack_stock_no_double_division_and_blocks_bad_prices(db_session: AsyncSession):
    grab = GrabMartChannelAdapter()
    sm = ShopeeMartChannelAdapter()
    channel_registry.register(grab)
    channel_registry.register(sm)

    st = Store(id="st-p1", code="10004", name="NVT", is_active=True)
    ch_grab = Channel(id="ch-g", code="GRAB", name="GrabMart", is_active=True, config={"has_partner_pricing": True})
    ch_sm = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True, config={"has_partner_pricing": True})
    scm_g = StoreChannelMapping(id="scm-g", store_id=st.id, channel_id=ch_grab.id, partner_store_id="5-C4AWPFN3TNUTKE", is_active=True)
    scm_sm = StoreChannelMapping(id="scm-sm", store_id=st.id, channel_id=ch_sm.id, partner_store_id="1925850293", is_active=True)
    cat = Category(id="cat-p1", code="FRESH", name="Rau", sequence=1)

    p_herb = Product(
        id="p-herb",
        sku="290008862000",
        name="Ớt đỏ 50g",
        base_price=149900.0,
        conversion_rate=0.05,
        category_id=cat.id,
        is_active=True,
        metadata_json={"shopee_items_by_shop": {"1925850293": 55501}},
    )
    p_corrupt = Product(
        id="p-corrupt",
        sku="290023377000",
        name="Bí đỏ 719đ",
        base_price=119900.0,
        conversion_rate=0.006,
        category_id=cat.id,
        is_active=True,
        metadata_json={"shopee_items_by_shop": {"1925850293": 55502}},
    )
    p_carton = Product(
        id="p-carton",
        sku="290031910000",
        name="Thùng Carton 1đ",
        base_price=1.0,
        conversion_rate=1.0,
        category_id=cat.id,
        is_active=True,
        metadata_json={"shopee_items_by_shop": {"1925850293": 55503}},
    )
    inv1 = StoreInventory(id="inv-1", store_id=st.id, product_id=p_herb.id, sku=p_herb.sku, total_stock=0.95, reserved_stock=0.0, available_stock=0.85, safety_stock=0.1, is_out_of_stock=False)
    inv2 = StoreInventory(id="inv-2", store_id=st.id, product_id=p_corrupt.id, sku=p_corrupt.sku, total_stock=5.0, reserved_stock=0.0, available_stock=3.0, safety_stock=0.012, is_out_of_stock=False)
    inv3 = StoreInventory(id="inv-3", store_id=st.id, product_id=p_carton.id, sku=p_carton.sku, total_stock=20.0, reserved_stock=0.0, available_stock=20.0, safety_stock=0.0, is_out_of_stock=False)
    db_session.add_all([st, ch_grab, ch_sm, scm_g, scm_sm, cat, p_herb, p_corrupt, p_carton, inv1, inv2, inv3])
    await db_session.commit()

    skus = ["290008862000", "290023377000", "290031910000"]
    with (
        patch("app.modules.grabmart.adapter.channel_service.is_feature_enabled", new=AsyncMock(return_value=True)),
        patch("app.modules.shopeemart.adapter.channel_service.is_feature_enabled", new=AsyncMock(return_value=True)),
        patch("app.modules.grabmart.adapter.grabmart_client.batch_update_items", new=AsyncMock(return_value={"ok": True})) as mock_grab_batch,
        patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
        patch.object(shopeemart_client, "get_mart_shop_id", return_value="1925848521"),
        patch.object(shopeemart_client, "update_stock", new=AsyncMock(return_value={"response": {}})) as mock_sm_stock,
        patch.object(shopeemart_client, "update_price", new=AsyncMock(return_value={"response": {}})) as mock_sm_price,
        patch("app.services.error_service.error_service.log_error", new=AsyncMock()) as mock_err_log,
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", new=True),
    ):
        await propagate_skus_to_external_channel(db_session, "GRAB", skus)
        await propagate_skus_to_external_channel(db_session, "SHOPEEMART", skus)

    grab_items = {it["id"]: it for it in mock_grab_batch.await_args.kwargs["items"]}
    # Healthy 0.85 kg / 0.05 = 17 packs (not double-divided to 340 and not floored to 0!)
    assert grab_items["290008862000"]["availableStatus"] == "AVAILABLE"
    assert grab_items["290008862000"]["maxStock"] == 17
    assert grab_items["290008862000"]["price"] == 7495
    # Corrupted conversion rate price (719 VND): price omitted so old Grab price is NOT overwritten with 719
    assert grab_items["290023377000"]["price"] is None
    assert grab_items["290023377000"]["availableStatus"] == "AVAILABLE"
    assert grab_items["290023377000"]["maxStock"] == 500
    # 1 VND carton SKU: forced UNAVAILABLE / 0 stock & price omitted
    assert grab_items["290031910000"]["price"] is None
    assert grab_items["290031910000"]["availableStatus"] == "UNAVAILABLE"
    assert grab_items["290031910000"]["maxStock"] == 0

    # ShopeeMart received 17 normal_stock for 290008862000 and ONLY updated price for >= 1000 VND SKU
    sm_stock_calls = [c.kwargs["stock_list"][0]["seller_stock"][0]["stock"] for c in mock_sm_stock.await_args_list]
    assert sm_stock_calls == [17, 500, 0]
    mock_sm_price.assert_awaited_once()
    assert mock_sm_price.await_args.kwargs["item_id"] == 55501
    assert mock_sm_price.await_args.kwargs["original_price"] == 7495.0

    assert mock_err_log.await_count == 2
    assert [c.kwargs["module"] for c in mock_err_log.await_args_list] == ["GRABMART", "SHOPEEMART"]
    assert all(c.kwargs["error_code"] == "PRICE_ANOMALY_BLOCKED" for c in mock_err_log.await_args_list)


@pytest.mark.asyncio
async def test_apply_channel_governance_converts_raw_kg_stock_once():
    db = MagicMock()
    prod = Product(
        id="p1",
        sku="290008862000",
        name="Ớt đỏ 50g",
        base_price=149900.0,
        conversion_rate=0.05,
        is_active=True,
    )
    db.execute = AsyncMock(return_value=_scalars_result([prod]))
    with patch("app.services.poppies_channel_push.load_channel_governance_for_products", new=AsyncMock(return_value=(True, False, {}))):
        adjusted = await apply_channel_governance_to_stock_items(
            db=db,
            raw_channel_code="GRAB",
            stock_items=[{"sku": "290008862000", "available_stock": 0.85, "is_out_of_stock": False}],
        )
    assert adjusted[0]["available_stock"] == 17
    assert adjusted[0]["is_out_of_stock"] is False
    assert adjusted[0]["price"] == 7495.0


@pytest.mark.asyncio
async def test_order_service_snapshots_reserved_qty_across_midorder_conversion_rate_change(db_session: AsyncSession):
    store = Store(id="st-ord", code="10004", name="NVT", is_active=True)
    ch = Channel(id="ch-ord", code="GRAB", name="GrabMart", is_active=True)
    cat = Category(id="cat-ord", code="FRESH", name="Fresh", sequence=1)
    p1 = Product(id="p-1", sku="290023377000", name="Bí đỏ", unit="KG", base_price=119900.0, conversion_rate=0.05, category_id=cat.id, is_active=True)
    p2 = Product(id="p-2", sku="290018096000", name="Đậu que", unit="KG", base_price=99900.0, conversion_rate=0.5, category_id=cat.id, is_active=True)
    scm = StoreChannelMapping(id="scm-ord", store_id=store.id, channel_id=ch.id, partner_store_id="5-ORDER", is_active=True)
    # inv1 has 0.85 available -> flow B reserves full 0.85 (OOS), then edit drops p1 -> restocks fractional 0.85!
    inv1 = StoreInventory(id="i-1", store_id=store.id, product_id=p1.id, sku=p1.sku, total_stock=0.85, reserved_stock=0.0, available_stock=0.85, safety_stock=0.0, is_out_of_stock=False)
    inv2 = StoreInventory(id="i-2", store_id=store.id, product_id=p2.id, sku=p2.sku, total_stock=10.0, reserved_stock=0.0, available_stock=9.0, safety_stock=1.0, is_out_of_stock=False)
    db_session.add_all([store, ch, cat, p1, p2, scm, inv1, inv2])
    await db_session.commit()

    grab_adapter = GrabMartChannelAdapter()
    grab_sync_mock = AsyncMock()
    channel_registry.register(grab_adapter)

    with patch.object(grab_adapter, "sync_inventory", grab_sync_mock):
        # Flow A: Create order with p1(conv=0.05) & p2(conv=0.5), change conv mid-flight, then DELIVER
        order_a, created = await OrderService.create_or_get_inbound_order(
            channel_code="GRAB",
            partner_store_id="5-ORDER",
            channel_order_id="GRAB-ORD-A",
            order_data={"status": "ACCEPTED", "total_amount": 50000, "raw_payload": {"orderID": "GRAB-ORD-A"}},
            items_data=[
                {"sku": "290023377000", "item_name": "Bí đỏ", "quantity": 1, "unit_price": 5995, "total_price": 5995},
                {"sku": "290018096000", "item_name": "Đậu que", "quantity": 1, "unit_price": 49950, "total_price": 49950},
            ],
            db=db_session,
        )
        assert created is True
        assert order_a.raw_payload["_ump_reserved_qty_map"] == {"290023377000": 0.05, "290018096000": 0.5}
        await db_session.refresh(inv1)
        await db_session.refresh(inv2)
        assert float(inv1.reserved_stock) == 0.05
        assert float(inv2.reserved_stock) == 0.5

        # Mid-flight admin changes conversion_rate on Product!
        p1.conversion_rate = 1.0
        p2.conversion_rate = 0.25
        await db_session.commit()

        await OrderService.update_order_status(
            order_id=order_a.id,
            update_data=OrderStatusUpdateSchema(new_status=UnifiedOrderStatus.DELIVERED, changed_by="WEBHOOK"),
            db=db_session,
            sync_to_channel=False,
        )
        await db_session.refresh(inv1)
        await db_session.refresh(inv2)
        assert float(inv1.reserved_stock) == 0.0
        assert float(inv2.reserved_stock) == 0.0

        # Flow B: Create order B reserving 0.85 kg -> depleted to OOS -> edit removes p1 -> restocks fractional 0.85 kg!
        p1.conversion_rate = 0.85
        await db_session.commit()
        order_b, _ = await OrderService.create_or_get_inbound_order(
            channel_code="GRAB",
            partner_store_id="5-ORDER",
            channel_order_id="GRAB-ORD-B",
            order_data={"status": "ACCEPTED", "total_amount": 100000, "raw_payload": {"orderID": "GRAB-ORD-B"}},
            items_data=[
                {"sku": "290023377000", "item_name": "Bí đỏ", "quantity": 1, "unit_price": 101915, "total_price": 101915},
                {"sku": "290018096000", "item_name": "Đậu que", "quantity": 1, "unit_price": 24975, "total_price": 24975},
            ],
            db=db_session,
        )
        await db_session.refresh(inv1)
        assert float(inv1.reserved_stock) == 0.85
        assert inv1.is_out_of_stock is True

        # Mid-flight conversion rate changes again, then order B is edited to drop p1 & change p2 to qty=2
        p1.conversion_rate = 1.0
        p2.conversion_rate = 0.5
        await db_session.commit()

        edited_b = await OrderService.reconcile_edited_inbound_order(
            order_id=order_b.id,
            order_data={"total_amount": 99900, "raw_payload": {"orderID": "GRAB-ORD-B", "_ump_edited": True}},
            items_data=[
                {"sku": "290018096000", "item_name": "Đậu que", "quantity": 2, "unit_price": 49950, "total_price": 99900},
            ],
            db=db_session,
        )
        await db_session.refresh(inv1)
        await db_session.refresh(inv2)
        assert float(inv1.reserved_stock) == 0.0
        assert float(inv1.available_stock) == 0.85
        assert inv1.is_out_of_stock is False
        assert float(inv2.reserved_stock) == 1.0
        assert edited_b.raw_payload["_ump_reserved_qty_map"] == {"290018096000": 1.0}
        # Fractional float available_stock preserved (0.85, not truncated to int 0!)
        assert grab_sync_mock.await_args.kwargs["stock_items"][0]["available_stock"] == pytest.approx(0.85)

        await OrderService.update_order_status(
            order_id=order_b.id,
            update_data=OrderStatusUpdateSchema(
                new_status=UnifiedOrderStatus.CANCELLED,
                changed_by="ADMIN",
                cancellation_reason="Khách đổi ý hủy đơn",
            ),
            db=db_session,
            sync_to_channel=False,
        )
        await db_session.refresh(inv2)
        assert float(inv2.reserved_stock) == 0.0


@pytest.mark.asyncio
async def test_shopeemart_ensure_sku_listed_acquires_row_lock_and_skips_already_listed(db_session: AsyncSession):
    cat = Category(id="cat-lock", code="ICE", name="Kem", sequence=1)
    prod = Product(
        id="p-lock-1",
        sku="SKU-LOCK-1",
        name="Kem Bellany",
        base_price=53000.0,
        conversion_rate=1.0,
        category_id=cat.id,
        is_active=True,
        metadata_json={},
    )
    db_session.add_all([cat, prod])
    await db_session.commit()

    # Simulate another concurrent worker having already persisted shopee_mart_item_id + outlet item_id in DB
    # before our stale `prod` instance reloads inside `ensure_sku_listed_on_shopee`'s FOR UPDATE query
    prod_stale = Product(
        id="p-lock-1",
        sku="SKU-LOCK-1",
        name="Kem Bellany",
        base_price=53000.0,
        conversion_rate=1.0,
        category_id=cat.id,
        is_active=True,
        metadata_json={},
    )
    prod.metadata_json = {
        "shopee_mart_item_id": 888999,
        "shopee_items_by_shop": {"1925848521": 888999, "1925850293": 999111},
    }
    await db_session.commit()

    adapter = ShopeeMartChannelAdapter()
    with (
        patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
        patch.object(channel_service, "is_feature_enabled", new=AsyncMock(return_value=True)),
        patch.object(shopeemart_client, "get_mart_shop_id", return_value="1925848521"),
        patch.object(shopeemart_client, "push_erp_product_to_shopee", new=AsyncMock()) as mock_push,
        patch.object(shopeemart_client, "publish_item_to_outlet_shop", new=AsyncMock()) as mock_pub,
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", new=True),
    ):
        res = await adapter.ensure_sku_listed_on_shopee(
            product=prod_stale,
            db=db_session,
            outlet_targets=[("st-1", "1925850293")],
            effective_price=53000.0,
        )

    assert res["already_listed"] is True
    assert res["mart_item_id"] == 888999
    mock_push.assert_not_awaited()
    mock_pub.assert_not_awaited()
