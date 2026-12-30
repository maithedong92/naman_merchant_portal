from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.operational_error import OperationalErrorLog
from app.models.product import ChannelProductMapping, Product
from app.models.shopee_mapping import ShopeeItemMapping
from app.models.store import Store
from app.modules.shopee.client import ShopeeMallClient
from app.modules.shopee.inventory_price_service import ShopeeCatalogPriceStockService
from app.services.arito_sql_client import AritoSQLClient, AritoSQLError


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _seed_stock_price_env(db: AsyncSession):
    ch = Channel(id="ch-shopee", code="SHOPEE", name="Shopee Mall", is_active=True, config={})
    s1 = Store(id="st-10008", code="10008", name="Kho Ecom", is_active=True)
    s2 = Store(id="st-10006", code="10006", name="303 NVT", is_active=True)

    p1 = Product(id="p1", sku="SKU001", name="Sản phẩm 1", base_price=50000.0, conversion_rate=2.0, is_active=True)
    p2 = Product(id="p2", sku="SKU002", name="Sản phẩm 2 (disabled)", base_price=80000.0, conversion_rate=1.0, is_active=True)
    p3 = Product(id="p3", sku="SKU003", name="Sản phẩm 3 (promo)", base_price=100000.0, conversion_rate=1.0, is_active=True)
    p4 = Product(id="p4", sku="SKU004", name="Sản phẩm 4 (giá lỗi)", base_price=20000.0, conversion_rate=1.0, is_active=True)

    db.add_all([
        ch, s1, s2, p1, p2, p3, p4,
        ChannelProductMapping(product_id="p1", channel_id="ch-shopee", custom_price=40000.0, is_enabled=True),
        ChannelProductMapping(product_id="p2", channel_id="ch-shopee", custom_price=80000.0, is_enabled=False),
        ChannelProductMapping(product_id="p3", channel_id="ch-shopee", custom_price=95000.0, is_enabled=True),
        ChannelProductMapping(product_id="p4", channel_id="ch-shopee", custom_price=15000.0, is_enabled=True),
        # SKU001: 10008 has 11 - 1 reserved - 0 safety = 10; 10006 has 5 -> total 15 base -> floor(15/2)=7 packs
        StoreInventory(store_id="st-10008", product_id="p1", sku="SKU001", total_stock=11.0, reserved_stock=1.0, safety_stock=0.0),
        StoreInventory(store_id="st-10006", product_id="p1", sku="SKU001", total_stock=5.0, reserved_stock=0.0, safety_stock=0.0),
        StoreInventory(store_id="st-10008", product_id="p2", sku="SKU002", total_stock=25.0, reserved_stock=0.0, safety_stock=0.0),
        ShopeeItemMapping(
            shop_id="555111", item_id=101, model_id=1001, matched_sku="SKU001", product_id="p1",
            item_status="NORMAL", current_shopee_price=75000.0, current_shopee_stock=2, has_ongoing_promotion=False,
        ),
        ShopeeItemMapping(
            shop_id="555111", item_id=101, model_id=1002, matched_sku="SKU002", product_id="p2",
            item_status="NORMAL", current_shopee_price=80000.0, current_shopee_stock=10, has_ongoing_promotion=False,
        ),
        ShopeeItemMapping(
            shop_id="555111", item_id=102, model_id=0, matched_sku="SKU003", product_id="p3",
            item_status="NORMAL", current_shopee_price=100000.0, current_shopee_stock=5, has_ongoing_promotion=True,
        ),
        ShopeeItemMapping(
            shop_id="555111", item_id=103, model_id=0, matched_sku="SKU004", product_id="p4",
            item_status="NORMAL", current_shopee_price=100000.0, current_shopee_stock=5, has_ongoing_promotion=False,
        ),
    ])
    await db.commit()


@pytest.mark.asyncio
async def test_stock_sync_single_and_multi_warehouse_modes(db_session: AsyncSession, tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_CREDENTIALS_STORE_PATH", tmp_path / "creds.json")
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_TOKEN_STORE_PATH", tmp_path / "tokens.json")
    await _seed_stock_price_env(db_session)

    client = ShopeeMallClient()
    client.default_shop_id = "555111"
    client.update_stock = AsyncMock(return_value={"response": {"success_list": [], "failure_list": []}})
    svc = ShopeeCatalogPriceStockService(client=client)

    # 1. Default Dry-Run: evaluates without calling Shopee API
    await svc.update_settings(db_session, {"shop_id": "555111", "source_store_codes": ["10008", "10006"]})
    dry_res = await svc.sync_stock(db_session)
    assert dry_res["dry_run"] is True
    assert client.update_stock.await_count == 0
    by_sku = {p["sku"]: p for p in dry_res["preview"]}
    assert by_sku["SKU001"]["target_stock"] == 7  # floor((10 + 5) / 2)
    assert by_sku["SKU002"]["target_stock"] == 0  # disabled on SHOPEE -> forced 0

    # 2. Live SINGLE warehouse push
    live_res = await svc.sync_stock(db_session, dry_run=False, skus=["SKU001", "SKU002"])
    assert live_res["dry_run"] is False
    assert live_res["pushed"] == 2
    assert client.update_stock.await_count == 1
    call_args = client.update_stock.await_args
    assert call_args.args[0] == 101
    stock_payload = {row["model_id"]: row["seller_stock"] for row in call_args.args[1]}
    assert stock_payload[1001] == [{"stock": 7}]
    assert stock_payload[1002] == [{"stock": 0}]

    # 3. Live MULTI_WAREHOUSE push with user warehouse_store_map
    client.update_stock.reset_mock()
    await svc.update_settings(
        db_session,
        {
            "warehouse_mode": "MULTI_WAREHOUSE",
            "warehouse_store_map": {"10008": "VN_ECOM", "10006": "VN_NVT"},
        },
    )
    mw_res = await svc.sync_stock(db_session, dry_run=False, skus=["SKU001"], force_all=True)
    assert mw_res["warehouse_mode"] == "MULTI_WAREHOUSE"
    assert mw_res["pushed"] == 1
    mw_payload = client.update_stock.await_args.args[1][0]["seller_stock"]
    # 10008: floor(10/2)=5; 10006: floor(5/2)=2
    assert {"location_id": "VN_ECOM", "stock": 5} in mw_payload
    assert {"location_id": "VN_NVT", "stock": 2} in mw_payload


@pytest.mark.asyncio
async def test_stock_sync_arito_direct_fail_closed(db_session: AsyncSession, tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_CREDENTIALS_STORE_PATH", tmp_path / "creds.json")
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_TOKEN_STORE_PATH", tmp_path / "tokens.json")
    await _seed_stock_price_env(db_session)

    client = ShopeeMallClient()
    client.default_shop_id = "555111"
    client.update_stock = AsyncMock()

    arito = AritoSQLClient()
    arito.fetch_stock_by_branches = AsyncMock(side_effect=AritoSQLError("SQL timeout"))

    svc = ShopeeCatalogPriceStockService(client=client, arito_client=arito)
    await svc.update_settings(db_session, {"shop_id": "555111", "stock_source": "ARITO_DIRECT"})

    with pytest.raises(AritoSQLError):
        await svc.sync_stock(db_session, dry_run=False, skus=["SKU001"])

    assert client.update_stock.await_count == 0
    err_log = (
        await db_session.execute(
            select(OperationalErrorLog).where(OperationalErrorLog.error_code == "SHOPEE_ARITO_SQL_ERROR")
        )
    ).scalar_one_or_none()
    assert err_log is not None


@pytest.mark.asyncio
async def test_price_sync_guardrails_promo_lock_and_partial_failure(db_session: AsyncSession, tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_CREDENTIALS_STORE_PATH", tmp_path / "creds.json")
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_TOKEN_STORE_PATH", tmp_path / "tokens.json")
    await _seed_stock_price_env(db_session)

    client = ShopeeMallClient()
    client.default_shop_id = "555111"
    client.update_price = AsyncMock(
        return_value={
            "response": {
                "success_list": [{"model_id": 1001, "original_price": 80000.0}],
                "failure_list": [{"model_id": 1002, "failed_reason": "price locked by campaign"}],
            }
        }
    )
    svc = ShopeeCatalogPriceStockService(client=client)
    await svc.update_settings(db_session, {"shop_id": "555111", "max_price_drop_percent": 50.0})

    # SKU001: 40000 * 2.0 = 80000 (vs 75000 -> OK)
    # SKU002: 80000 (unchanged unless force_all=True)
    # SKU003: has_ongoing_promotion=True -> skipped_promo_locked=1
    # SKU004: 15000 vs 100000 (85% drop > 50% guard!) -> blocked_anomalies=1
    res = await svc.sync_price(db_session, dry_run=False, force_all=True)

    assert res["skipped_promo_locked"] == 1
    assert res["blocked_anomalies"] == 1
    assert res["blocked_samples"][0]["sku"] == "SKU004"
    assert res["pushed"] == 1
    assert res["failed"] == 1  # model 1002 failure isolated

    # Bypass drop guard explicitly pushes SKU004
    client.update_price.reset_mock()
    client.update_price = AsyncMock(return_value={"response": {"success_list": [], "failure_list": []}})
    bypass_res = await svc.sync_price(db_session, dry_run=False, skus=["SKU004"], bypass_drop_guard=True)
    assert bypass_res["blocked_anomalies"] == 0
    assert bypass_res["pushed"] == 1


@pytest.mark.asyncio
async def test_shopee_mall_adapter_sync_inventory_and_menu_contract(db_session: AsyncSession, tmp_path, monkeypatch):
    """ShopeeMallChannelAdapter must satisfy BaseChannelAdapter.sync_inventory & sync_menu signatures and SyncResult."""
    from app.modules.shopee.adapter import ShopeeMallChannelAdapter
    from app.schemas.sync import SyncResult

    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_CREDENTIALS_STORE_PATH", tmp_path / "creds.json")
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_TOKEN_STORE_PATH", tmp_path / "tokens.json")
    await _seed_stock_price_env(db_session)

    client = ShopeeMallClient()
    client.default_shop_id = "555111"
    client.update_stock = AsyncMock(return_value={"response": {"success_list": [], "failure_list": []}})
    svc = ShopeeCatalogPriceStockService(client=client)
    await svc.update_settings(db_session, {"shop_id": "555111", "source_store_codes": ["10008", "10006"]})

    adapter = ShopeeMallChannelAdapter(client=client, catalog_service=svc)

    # 1. BaseChannelAdapter.sync_inventory call signature (as called by poppies_channel_push & cross_channel_stock_service)
    inv_res = await adapter.sync_inventory(
        store_id="st-10008",
        partner_store_id="10008",
        stock_items=[{"sku": "SKU001", "available_stock": 7, "is_out_of_stock": False}],
        db=db_session,
    )
    assert isinstance(inv_res, SyncResult)
    assert inv_res.channel_code == "SHOPEE"
    assert inv_res.store_id == "st-10008"
    assert inv_res.sync_type == "STOCK"
    assert inv_res.success is True
    assert inv_res.total_synced >= 1
    assert inv_res.failed_count == 0

    # 2. BaseChannelAdapter.sync_menu call signature (success path)
    svc.sync_catalog_mappings = AsyncMock(
        return_value={"total_variants": 12, "matched_variants": 10, "unmatched_variants": 2}
    )
    menu_res = await adapter.sync_menu(
        store_id="st-10008",
        partner_store_id="10008",
        db=db_session,
    )
    assert isinstance(menu_res, SyncResult)
    assert menu_res.channel_code == "SHOPEE"
    assert menu_res.store_id == "st-10008"
    assert menu_res.sync_type == "MENU"
    assert menu_res.success is True
    assert menu_res.total_synced == 10
    assert menu_res.failed_count == 2

    # 3. Error paths still return valid SyncResult without Pydantic ValidationError
    svc.sync_catalog_mappings = AsyncMock(side_effect=RuntimeError("OAuth missing"))
    menu_err = await adapter.sync_menu(store_id="st-10008", partner_store_id="10008", db=db_session)
    assert isinstance(menu_err, SyncResult)
    assert menu_err.success is False
    assert menu_err.sync_type == "MENU"
    assert menu_err.failed_count == 1

    svc.sync_stock = AsyncMock(side_effect=RuntimeError("API down"))
    inv_err = await adapter.sync_inventory(
        store_id="st-10008",
        partner_store_id="10008",
        stock_items=[{"sku": "SKU001"}],
        db=db_session,
    )
    assert isinstance(inv_err, SyncResult)
    assert inv_err.success is False
    assert inv_err.sync_type == "STOCK"
    assert inv_err.failed_count == 1


@pytest.mark.asyncio
async def test_shopee_mall_promo_lock_only_forces_oos_when_live_price_lower_than_poppies(
    db_session: AsyncSession, tmp_path, monkeypatch
):
    """Shopee Mall promo-locked SKUs force stock=0 ONLY when live < Poppies (loss risk); higher live price skips OOS."""
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_CREDENTIALS_STORE_PATH", tmp_path / "creds.json")
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_TOKEN_STORE_PATH", tmp_path / "tokens.json")

    ch = Channel(id="ch-shopee", code="SHOPEE", name="Shopee Mall", is_active=True, config={})
    p_loss = Product(id="p-loss", sku="SKU_LOSS", name="SP Giá Sàn Thấp Hơn", base_price=100000.0, conversion_rate=1.0, is_active=True)
    p_high = Product(id="p-high", sku="SKU_HIGH", name="SP Giá Sàn Cao Hơn", base_price=90000.0, conversion_rate=1.0, is_active=True)
    db_session.add_all([
        ch, p_loss, p_high,
        ChannelProductMapping(product_id="p-loss", channel_id="ch-shopee", custom_price=100000.0, is_enabled=True),
        ChannelProductMapping(product_id="p-high", channel_id="ch-shopee", custom_price=90000.0, is_enabled=True),
        ShopeeItemMapping(
            shop_id="555111", item_id=201, model_id=0, matched_sku="SKU_LOSS", product_id="p-loss",
            item_status="NORMAL", current_shopee_price=80000.0, current_shopee_stock=12, has_ongoing_promotion=True,
        ),
        ShopeeItemMapping(
            shop_id="555111", item_id=202, model_id=0, matched_sku="SKU_HIGH", product_id="p-high",
            item_status="NORMAL", current_shopee_price=110000.0, current_shopee_stock=15, has_ongoing_promotion=True,
        ),
    ])
    await db_session.commit()

    client = ShopeeMallClient()
    client.default_shop_id = "555111"
    client.update_stock = AsyncMock(return_value={"response": {"success_list": [], "failure_list": []}})
    client.update_price = AsyncMock(return_value={"response": {"success_list": [], "failure_list": []}})

    svc = ShopeeCatalogPriceStockService(client=client)
    await svc.update_settings(db_session, {"shop_id": "555111", "default_location_id": "VNZ"})

    res = await svc.sync_price(db_session, dry_run=False)
    assert res["skipped_promo_locked"] == 2
    assert res["forced_oos_count"] == 1
    assert res["promo_locked_warnings"] == 1
    assert res["promo_locked_warning_samples"][0]["sku"] == "SKU_HIGH"
    # update_stock MUST be called ONLY ONCE — for item 201 (SKU_LOSS) with stock=0 and location_id='VNZ'!
    assert client.update_stock.await_count == 1
    assert client.update_stock.await_args.args[0] == 201
    assert client.update_stock.await_args.args[1] == [{"model_id": 0, "seller_stock": [{"stock": 0, "location_id": "VNZ"}]}]

    # Verify SKU_HIGH kept its stock untouched (15)
    m_high = (await db_session.execute(select(ShopeeItemMapping).where(ShopeeItemMapping.item_id == 202))).scalar_one()
    assert m_high.current_shopee_stock == 15
