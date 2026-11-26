from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user, get_db
from app.core.database import Base
from app.main import app
from app.models.channel import Channel
from app.models.product import Category, ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.models.user import User, UserRole
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.modules.shopeemart.service import ShopeeMartClient, shopeemart_client
from app.schemas.sync import SyncResult
from app.services.poppies_service import PoppiesMasterDataSyncService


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
async def test_poppies_sync_master_data_preserves_shopee_metadata(db_session: AsyncSession):
    st = Store(id="st-1", code="10001", name="Thảo Điền", is_active=True)
    cat = Category(id="cat-1", code="DRY", name="Đồ khô", sequence=1)
    prod = Product(
        id="p-keep",
        sku="290009739000",
        name="Bột cacao Marou 250g",
        unit="Gói",
        base_price=290900.0,
        category_id=cat.id,
        is_active=True,
        metadata_json={
            "shopee_item_id": 56971127205,
            "shopee_shop_id": "1925850293",
            "shopee_mart_item_id": 45421100001,
            "shopee_items_by_shop": {"1925850293": 56971127205, "1925848521": 45421100001},
            "shopee_models_by_shop": {"1925850293": [{"model_id": 406697861323, "model_sku": "290009739000"}]},
        },
    )
    db_session.add_all([st, cat, prod])
    await db_session.commit()

    svc = PoppiesMasterDataSyncService()
    fake_page = {
        "total": 1,
        "items": [
            {
                "skuCode": "290009739000",
                "productName": "Bột cacao Marou 250g (Updated)",
                "unitName": "Gói",
                "status": "01",
                "categoryName": "Đồ khô",
                "pricing": {"baseSalePriceVat": 295000.0},
                "inventoryCttk": {"details": [{"storeCode": "10001", "slTon": 12}]},
            }
        ],
    }

    with patch.object(svc.client, "get_snapshot", new=AsyncMock(return_value=fake_page)):
        summary = await svc.sync_master_data_from_poppies(db_session, branch_code="10001", limit=100)

    assert summary["success"] is True
    assert summary["products_updated"] == 1

    refreshed = (await db_session.execute(select(Product).where(Product.sku == "290009739000"))).scalar_one()
    meta = refreshed.metadata_json or {}
    assert meta["shopee_items_by_shop"]["1925850293"] == 56971127205
    assert meta["shopee_models_by_shop"]["1925850293"][0]["model_id"] == 406697861323
    assert meta["shopee_mart_item_id"] == 45421100001
    assert meta["pricing"]["baseSalePriceVat"] == 295000.0


@pytest.mark.asyncio
async def test_shopeemart_client_update_price_models_and_mart_hydration(db_session: AsyncSession):
    ch = Channel(
        id="ch-sm-hyd",
        code="SHOPEEMART",
        name="ShopeeMart",
        is_active=True,
        config={
            "mart_shop_id": "1925848521",
            "default_shop_id": "1925850299",
            "shop_tokens": {},
        },
    )
    db_session.add(ch)
    await db_session.commit()

    client = ShopeeMartClient()
    client._load_credentials = lambda: None
    client._load_token_cache = lambda: None
    client._write_token_cache_file = lambda: None
    client.partner_id = "2045141"
    client.partner_key = "live_partner_key"
    client.default_shop_id = "1925850299"
    client.mart_shop_id = ""

    await client.hydrate_from_db(db_session)
    assert client.mart_shop_id == "1925848521"
    assert client.get_mart_shop_id() == "1925848521"

    captured = []

    async def fake_call_api(method, path, shop_id=None, body=None, params=None, require_token=True):
        captured.append((method, path, shop_id, body, params))
        return {"error": "", "response": {}}

    client.call_api = fake_call_api  # type: ignore[method-assign]

    await client.update_price("1925850293", 55071141193, 40193)
    await client.update_price("1925850293", 56971127205, original_price=327308, model_id=406697861323)
    await client.update_price(
        "1925850293",
        56971127205,
        price_list=[{"model_id": 406697861323, "original_price": 290900}],
    )
    await client.get_model_list(56971127205, shop_id="1925850293")
    await client.get_shop_info(shop_id="1925848521")

    assert captured[0] == (
        "POST",
        "/api/v2/product/update_price",
        "1925850293",
        {"item_id": 55071141193, "price_list": [{"original_price": 40193.0}]},
        None,
    )
    assert captured[1] == (
        "POST",
        "/api/v2/product/update_price",
        "1925850293",
        {"item_id": 56971127205, "price_list": [{"model_id": 406697861323, "original_price": 327308.0}]},
        None,
    )
    assert captured[2] == (
        "POST",
        "/api/v2/product/update_price",
        "1925850293",
        {"item_id": 56971127205, "price_list": [{"model_id": 406697861323, "original_price": 290900.0}]},
        None,
    )
    assert captured[3] == ("GET", "/api/v2/product/get_model_list", "1925850293", None, {"item_id": 56971127205})
    assert captured[4] == ("GET", "/api/v2/shop/get_shop_info", "1925848521", None, None)


@pytest.mark.asyncio
async def test_shopeemart_sync_menu_scans_unlist_mart_models_and_pushes_prices_and_titles(db_session: AsyncSession):
    st = Store(id="st-10001", code="10001", name="Thảo Điền", is_active=True)
    ch = Channel(
        id="ch-sm",
        code="SHOPEEMART",
        name="ShopeeMart",
        is_active=True,
        config={
            "menu_sync_enabled": True,
            "stock_sync_enabled": True,
            "has_partner_pricing": True,
            "mart_shop_id": "1925848521",
            "default_shop_id": "1925848521",
        },
    )
    cat = Category(id="cat-1", code="PANTRY", name="Đồ khô", sequence=1)

    # 1. UNLIST standard item -> enabled with custom_price 45900 (currently 40193 on Shopee) -> push price
    p_unlist = Product(
        id="p-unlist", sku="290010695000", name="Ổi Phúc Lộc Thọ", base_price=69900.0,
        conversion_rate=0.5, unit="Kg", category_id=cat.id, is_active=True,
    )
    # 2. Variation item (has_model=True) -> enabled with base_price 290900 (currently 327308 on Shopee) + custom title -> push model price & item_name
    p_model = Product(
        id="p-model", sku="290009739000", name="Bột cacao Marou 250g", base_price=290900.0,
        conversion_rate=1.0, unit="Hộp", category_id=cat.id, is_active=True,
    )
    # 3. Same price -> skip update_price
    p_same = Product(
        id="p-same", sku="290001236000", name="Bánh Mì Baguette Pháp", base_price=20585.0,
        conversion_rate=1.0, unit="Ổ", category_id=cat.id, is_active=True,
    )
    # 4. Disabled SKU on SHOPEEMART -> map ID only, NEVER push price
    p_dis = Product(
        id="p-dis", sku="290000723000", name="Bánh Quy Chessmen", base_price=149900.0,
        conversion_rate=1.0, unit="Gói", category_id=cat.id, is_active=True,
    )
    db_session.add_all([st, ch, cat, p_unlist, p_model, p_same, p_dis])
    await db_session.flush()

    db_session.add_all([
        StoreChannelMapping(store_id=st.id, channel_id=ch.id, partner_store_id="1925850293", is_active=True),
        ChannelProductMapping(product_id=p_unlist.id, channel_id=ch.id, custom_price=91800.0, is_enabled=True),  # 91800 * 0.5 = 45900
        ChannelProductMapping(product_id=p_model.id, channel_id=ch.id, custom_price=None, custom_name_vi="Bột Cacao Marou Nguyên Chất 250g", is_enabled=True),
        ChannelProductMapping(product_id=p_same.id, channel_id=ch.id, custom_price=20585.0, is_enabled=True),
        ChannelProductMapping(product_id=p_dis.id, channel_id=ch.id, custom_price=149900.0, is_enabled=False),
    ])
    await db_session.commit()

    async def fake_call_api(method, path, shop_id=None, body=None, params=None, require_token=True):
        if path == "/api/v2/product/get_item_list":
            st_filter = (params or {}).get("item_status")
            if str(shop_id) == "1925848521":
                if st_filter == "NORMAL":
                    return {"error": "", "response": {"item": [{"item_id": 990001}], "has_next_page": False}}
                return {"error": "", "response": {"item": [{"item_id": 990002}], "has_next_page": False}}
            if str(shop_id) == "1925850293":
                if st_filter == "NORMAL":
                    return {"error": "", "response": {"item": [{"item_id": 56971127205}, {"item_id": 51471158214}, {"item_id": 52321091986}], "has_next_page": False}}
                return {"error": "", "response": {"item": [{"item_id": 55071141193}], "has_next_page": False}}
        return {"error": "", "response": {}}

    async def fake_base_info(item_id_list, shop_id=None):
        if str(shop_id) == "1925848521":
            return {
                "error": "",
                "response": {
                    "item_list": [
                        {"item_id": 990001, "item_sku": "290001236000", "item_status": "NORMAL", "has_model": False, "price_info": [{"original_price": 120000000}]},
                        {"item_id": 990002, "item_sku": "290010695000", "item_status": "UNLIST", "has_model": False, "price_info": [{"original_price": 120000000}]},
                    ]
                },
            }
        return {
            "error": "",
            "response": {
                "item_list": [
                    {"item_id": 55071141193, "item_sku": "290010695000", "item_name": "Ổi", "item_status": "UNLIST", "has_model": False, "price_info": [{"original_price": 40193}]},
                    {"item_id": 56971127205, "item_sku": "290009739000", "item_name": "Bột Cacao Marou 250G", "item_status": "NORMAL", "has_model": True, "price_info": None},
                    {"item_id": 51471158214, "item_sku": "290001236000", "item_name": "Bánh Mì Baguette Pháp", "item_status": "NORMAL", "has_model": False, "price_info": [{"original_price": 20585}]},
                    {"item_id": 52321091986, "item_sku": "290000723000", "item_name": "Bánh Quy", "item_status": "NORMAL", "has_model": False, "price_info": [{"original_price": 172385}]},
                ]
            },
        }

    async def fake_model_list(item_id, shop_id=None):
        return {
            "error": "",
            "response": {
                "model": [
                    {"model_id": 406697861323, "model_sku": "290009739000", "price_info": [{"original_price": 327308}]}
                ]
            },
        }

    price_calls = []
    item_calls = []

    async def fake_update_price(shop_id, item_id, original_price=None, model_id=None, price_list=None):
        price_calls.append({"shop_id": shop_id, "item_id": item_id, "original_price": original_price, "price_list": price_list})
        return {"error": "", "response": {}}

    async def fake_update_item(shop_id, item_id, update_data):
        item_calls.append({"shop_id": shop_id, "item_id": item_id, "update_data": update_data})
        return {"error": "", "response": {}}

    adapter = ShopeeMartChannelAdapter()
    with (
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", True),
        patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
        patch.object(shopeemart_client, "_pick_best_shop_id", return_value="1925850293"),
        patch.object(shopeemart_client, "get_mart_shop_id", return_value="1925848521"),
        patch.object(shopeemart_client, "call_api", side_effect=fake_call_api),
        patch.object(shopeemart_client, "get_item_base_info", side_effect=fake_base_info),
        patch.object(shopeemart_client, "get_model_list", side_effect=fake_model_list),
        patch.object(shopeemart_client, "update_price", side_effect=fake_update_price),
        patch.object(shopeemart_client, "update_item", side_effect=fake_update_item),
    ):
        res = await adapter.sync_menu(store_id=st.id, partner_store_id="1925850293", db=db_session)

    assert res.success is True
    assert res.details["shopee_items_scanned"] == 4
    assert res.details["mapped_shopee_items"] == 4
    assert res.details["mart_items_mapped"] == 2
    assert res.details["prices_updated"] == 2
    assert res.details["prices_unchanged"] == 1
    assert res.details["skipped_disabled"] == 1
    assert res.details["titles_updated"] == 1

    # Verify update_price only sent to Outlet (never Mart 1925848521) with model_id on variation item
    assert len(price_calls) == 2
    assert {"shop_id": "1925850293", "item_id": 55071141193, "original_price": 45900.0, "price_list": None} in price_calls
    assert {
        "shop_id": "1925850293",
        "item_id": 56971127205,
        "original_price": None,
        "price_list": [{"model_id": 406697861323, "original_price": 290900.0}],
    } in price_calls

    assert item_calls == [
        {"shop_id": "1925850293", "item_id": 56971127205, "update_data": {"item_name": "Bột Cacao Marou Nguyên Chất 250g"}}
    ]

    ref_model = (await db_session.execute(select(Product).where(Product.id == "p-model"))).scalar_one()
    assert ref_model.metadata_json["shopee_models_by_shop"]["1925850293"][0]["model_id"] == 406697861323
    ref_unlist = (await db_session.execute(select(Product).where(Product.id == "p-unlist"))).scalar_one()
    assert ref_unlist.metadata_json["shopee_mart_item_id"] == 990002
    assert ref_unlist.metadata_json["shopee_items_by_shop"]["1925850293"] == 55071141193


@pytest.mark.asyncio
async def test_shopeemart_sync_inventory_stock_only_vs_price_and_lazy_model_retry(db_session: AsyncSession):
    ch = Channel(
        id="ch-sm-inv", code="SHOPEEMART", name="ShopeeMart", is_active=True,
        config={"stock_sync_enabled": True, "has_partner_pricing": True, "mart_shop_id": "1925848521"},
    )
    cat = Category(id="cat-inv", code="GEN", name="Tổng hợp", sequence=1)
    # Variation item WITHOUT cached model_id initially -> tests lazy get_model_list + retry!
    p_lazy = Product(
        id="p-lazy", sku="290009739000", name="Bột cacao Marou 250g", base_price=290900.0,
        unit="Hộp", category_id=cat.id, is_active=True,
        metadata_json={"shopee_items_by_shop": {"1925850293": 56971127205}},
    )
    p_std = Product(
        id="p-std", sku="290001236000", name="Bánh Mì Baguette", base_price=18900.0,
        unit="Ổ", category_id=cat.id, is_active=True,
        metadata_json={"shopee_items_by_shop": {"1925850293": 51471158214}},
    )
    p_disabled = Product(
        id="p-disabled", sku="290000723000", name="Bánh Quy Disabled", base_price=149900.0,
        unit="Hộp", category_id=cat.id, is_active=True,
        metadata_json={"shopee_items_by_shop": {"1925850293": 52321091986}},
    )
    db_session.add_all([ch, cat, p_lazy, p_std, p_disabled])
    await db_session.flush()
    db_session.add(ChannelProductMapping(product_id=p_disabled.id, channel_id=ch.id, is_enabled=False))
    await db_session.commit()

    adapter = ShopeeMartChannelAdapter()
    stock_calls = []
    price_calls = []

    async def fake_update_stock(shop_id, stock_list, item_id=None):
        stock_calls.append({"shop_id": shop_id, "item_id": item_id, "stock_list": stock_list})
        if item_id == 56971127205 and stock_list[0]["model_id"] == 0:
            raise RuntimeError("ShopeeMart Error [product.error_param]: model_id is required for item with models")
        return {"error": "", "response": {}}

    async def fake_update_price(shop_id, item_id, original_price=None, model_id=None, price_list=None):
        price_calls.append({"shop_id": shop_id, "item_id": item_id, "original_price": original_price, "price_list": price_list})
        return {"error": "", "response": {}}

    async def fake_model_list(item_id, shop_id=None):
        return {
            "error": "",
            "response": {"model": [{"model_id": 406697861323, "model_sku": "290009739000", "price_info": [{"original_price": 327308}]}]},
        }

    with (
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", True),
        patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
        patch.object(shopeemart_client, "_pick_best_shop_id", return_value="1925850293"),
        patch.object(shopeemart_client, "get_mart_shop_id", return_value="1925848521"),
        patch.object(shopeemart_client, "update_stock", side_effect=fake_update_stock),
        patch.object(shopeemart_client, "update_price", side_effect=fake_update_price),
        patch.object(shopeemart_client, "get_model_list", side_effect=fake_model_list),
    ):
        # A. Stock-only sync -> must NOT push prices
        res_stock_only = await adapter.sync_inventory(
            store_id="st-1", partner_store_id="1925850293",
            stock_items=[{"sku": "290001236000", "available_stock": 10}],
            db=db_session,
        )
        assert res_stock_only.success is True
        assert price_calls == []

        stock_calls.clear()

        # B. Stock + price sync -> pushes stock & price, retries lazy model_id, skips price for disabled SKU
        res_with_price = await adapter.sync_inventory(
            store_id="st-1", partner_store_id="1925850293",
            stock_items=[
                {"sku": "290009739000", "available_stock": 7, "price": 290900.0},
                {"sku": "290001236000", "available_stock": 5, "price": 18900.0},
                {"sku": "290000723000", "available_stock": 12, "price": 149900.0},
            ],
            db=db_session,
        )

    assert res_with_price.success is True
    assert res_with_price.total_synced == 3
    assert res_with_price.details["prices_updated"] == 2

    # Disabled SKU forced to stock=0, and NO price push
    disabled_stock_call = [c for c in stock_calls if c["item_id"] == 52321091986][0]
    assert disabled_stock_call["stock_list"][0]["seller_stock"] == [{"stock": 0}]

    assert {"shop_id": "1925850293", "item_id": 56971127205, "original_price": None, "price_list": [{"model_id": 406697861323, "original_price": 290900.0}]} in price_calls
    assert {"shop_id": "1925850293", "item_id": 51471158214, "original_price": 18900.0, "price_list": None} in price_calls
    assert all(c["item_id"] != 52321091986 for c in price_calls)

    # Cached lazily into DB
    ref_lazy = (await db_session.execute(select(Product).where(Product.id == "p-lazy"))).scalar_one()
    assert ref_lazy.metadata_json["shopee_models_by_shop"]["1925850293"][0]["model_id"] == 406697861323


@pytest.mark.asyncio
async def test_channels_sync_menu_all_branches_and_rbac(db_session: AsyncSession):
    ch = Channel(id="ch-sm-all", code="SHOPEEMART", name="ShopeeMart", is_active=True)
    st1 = Store(id="st-10001", code="10001", name="Thảo Điền", is_active=True)
    st4 = Store(id="st-10004", code="10004", name="Quận 7", is_active=True)
    db_session.add_all([ch, st1, st4])
    await db_session.flush()
    db_session.add_all([
        StoreChannelMapping(store_id=st1.id, channel_id=ch.id, partner_store_id="1925850293", is_active=True),
        StoreChannelMapping(store_id=st4.id, channel_id=ch.id, partner_store_id="1925852159", is_active=True),
    ])
    await db_session.commit()

    hq_admin = User(id="u-hq", username="admin", email="a@naman.com", role=UserRole.SUPER_ADMIN.value, is_active=True, is_superuser=True)
    branch_mgr = User(id="u-br", username="mgr1", email="m@naman.com", role=UserRole.STORE_MANAGER.value, store_id="st-10001", is_active=True, is_superuser=False)

    fake_adapter = MagicMock()
    fake_adapter.channel_code = "SHOPEEMART"

    async def fake_sync_menu(store_id, partner_store_id, db):
        return SyncResult(
            channel_code="SHOPEEMART",
            store_id=store_id,
            sync_type="MENU",
            success=True,
            total_synced=11,
            message=f"OK {partner_store_id}",
        )

    fake_adapter.sync_menu = AsyncMock(side_effect=fake_sync_menu)

    prev_overrides = dict(app.dependency_overrides)

    async def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        transport = ASGITransport(app=app)
        with patch("app.api.v1.channels.channel_registry.get", return_value=fake_adapter):
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                app.dependency_overrides[get_current_user] = lambda: branch_mgr
                res_forbidden = await ac.post("/api/v1/channels/SHOPEEMART/sync-menu?store_id=ALL")
                assert res_forbidden.status_code == 403

                app.dependency_overrides[get_current_user] = lambda: hq_admin
                res_ok = await ac.post("/api/v1/channels/SHOPEEMART/sync-menu?store_id=ALL")
            assert res_ok.status_code == 200
            body = res_ok.json()["data"]
            assert body["store_id"] == "ALL"
            assert body["total_synced"] == 22
            assert body["details"]["stores_total"] == 2
            assert body["details"]["stores_succeeded"] == 2
            assert fake_adapter.sync_menu.await_count == 2
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev_overrides)
