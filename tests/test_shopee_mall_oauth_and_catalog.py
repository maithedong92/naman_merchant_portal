from __future__ import annotations

import hashlib
import hmac
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models.channel import Channel
from app.models.product import ChannelProductMapping, Product
from app.models.shopee_mapping import ShopeeItemMapping
from app.modules.shopee.client import ShopeeMallClient
from app.modules.shopee.inventory_price_service import ShopeeCatalogPriceStockService


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


def test_shopee_mall_hmac_signatures_and_webhook_verification(tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_CREDENTIALS_STORE_PATH", tmp_path / "creds.json")
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_TOKEN_STORE_PATH", tmp_path / "tokens.json")

    client = ShopeeMallClient()
    client.save_credentials(partner_id="2099999", partner_key="super_secret_key_123", shop_id="777888")

    assert client.is_configured is True
    pub_sign = client.generate_public_sign("/api/v2/shop/auth_partner", 1700000000)
    expected_pub = hmac.new(
        b"super_secret_key_123",
        b"2099999/api/v2/shop/auth_partner1700000000",
        hashlib.sha256,
    ).hexdigest()
    assert pub_sign == expected_pub

    shop_sign = client.generate_shop_sign("/api/v2/product/get_item_list", 1700000000, "tok_abc", "777888")
    expected_shop = hmac.new(
        b"super_secret_key_123",
        b"2099999/api/v2/product/get_item_list1700000000tok_abc777888",
        hashlib.sha256,
    ).hexdigest()
    assert shop_sign == expected_shop

    url = "https://ump.namanmarket.com/api/v1/shopee/webhooks/order"
    body = b'{"code":3,"shop_id":777888,"data":{"ordersn":"261215ABC"}}'
    good_sig = hmac.new(b"super_secret_key_123", f"{url}|".encode() + body, hashlib.sha256).hexdigest()
    assert client.verify_webhook_signature(url, body, good_sig) is True
    assert client.verify_webhook_signature(url, body, "deadbeef") is False


@pytest.mark.asyncio
async def test_shopee_mall_db_isolation_and_catalog_sync(db_session: AsyncSession, tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_CREDENTIALS_STORE_PATH", tmp_path / "creds.json")
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_TOKEN_STORE_PATH", tmp_path / "tokens.json")

    ch_shopee = Channel(id="ch-shopee", code="SHOPEE", name="Shopee Mall Nam An", is_active=True, config={})
    ch_mart = Channel(id="ch-mart", code="SHOPEEMART", name="ShopeeMart", is_active=True, config={"marker": "keep"})
    p1 = Product(id="p1", sku="001020", name="Sữa Tươi Hữu Cơ", base_price=55000.0, is_active=True)
    p2 = Product(id="p2", sku="001021", name="Táo Envy New Zealand", base_price=120000.0, is_active=True)
    cpm1 = ChannelProductMapping(product_id="p1", channel_id="ch-shopee", custom_price=62000.0, is_enabled=True)
    db_session.add_all([ch_shopee, ch_mart, p1, p2, cpm1])
    await db_session.commit()

    client = ShopeeMallClient()
    client.save_credentials(partner_id="2099999", partner_key="mall_secret_key_xyz", shop_id="555111")
    client._token_cache["555111"] = {
        "access_token": "live_mall_access",
        "refresh_token": "live_mall_refresh",
        "expires_at": 9999999999.0,
    }
    await client.persist_to_db(db_session)

    # Confirm SHOPEEMART channel config was NOT touched
    mart_row = (await db_session.execute(select(Channel).where(Channel.code == "SHOPEEMART"))).scalar_one()
    assert mart_row.config == {"marker": "keep"}

    # Mock catalog APIs: item 1001 has 2 models (one matched, one unmatched), item 1002 single item with promo
    client.get_item_list = AsyncMock(
        side_effect=[
            {"response": {"item": [{"item_id": 1001, "item_status": "NORMAL"}, {"item_id": 1002, "item_status": "NORMAL"}], "has_next_page": False}},
            {"response": {"item": [], "has_next_page": False}},
        ]
    )
    client.get_item_base_info = AsyncMock(
        return_value={
            "response": {
                "item_list": [
                    {"item_id": 1001, "item_name": "Sữa Tươi", "item_sku": "PARENT1", "item_status": "NORMAL", "has_model": True},
                    {
                        "item_id": 1002,
                        "item_name": "Táo Envy",
                        "item_sku": "001021",
                        "item_status": "NORMAL",
                        "has_model": False,
                        "price_info": [{"original_price": 130000.0, "current_price": 115000.0, "promotion_id": 999}],
                        "stock_info_v2": {"summary_info": {"total_available_stock": 14}, "seller_stock": [{"location_id": "VN01", "stock": 14}]},
                    },
                ]
            }
        }
    )
    client.get_model_list = AsyncMock(
        return_value={
            "response": {
                "model": [
                    {
                        "model_id": 5001,
                        "model_sku": "001020",
                        "model_name": "Hộp 1L",
                        "price_info": [{"original_price": 62000.0, "current_price": 62000.0}],
                        "stock_info_v2": {"seller_stock": [{"stock": 8}]},
                    },
                    {
                        "model_id": 5002,
                        "model_sku": "UNKNOWN_SKU_999",
                        "model_name": "Combo cũ",
                        "price_info": [{"original_price": 100000.0, "current_price": 100000.0}],
                        "stock_info_v2": {"seller_stock": [{"stock": 0}]},
                    },
                ]
            }
        }
    )

    svc = ShopeeCatalogPriceStockService(client=client)
    res = await svc.sync_catalog_mappings(db_session, shop_id="555111")

    assert res["total_shopee_items"] == 2
    assert res["total_variants"] == 3
    assert res["matched_variants"] == 2
    assert res["unmatched_variants"] == 1
    assert res["promo_locked_variants"] == 1

    rows = (await db_session.execute(select(ShopeeItemMapping).order_by(ShopeeItemMapping.item_id, ShopeeItemMapping.model_id))).scalars().all()
    assert len(rows) == 3
    assert rows[0].matched_sku == "001020" and rows[0].sync_eligible is True
    assert rows[1].product_id is None and rows[1].ineligible_reason == "UNMATCHED_SKU"
    assert rows[2].matched_sku == "001021" and rows[2].has_ongoing_promotion is True
    assert rows[2].location_stocks_json == {"VN01": 14}

    # Verify ChannelProductMapping.channel_item_id was linked
    cpm_reloaded = (await db_session.execute(select(ChannelProductMapping).where(ChannelProductMapping.product_id == "p1"))).scalar_one()
    assert cpm_reloaded.channel_item_id == "1001"


@pytest.mark.asyncio
async def test_shopee_mall_user_configurable_settings(db_session: AsyncSession):
    svc = ShopeeCatalogPriceStockService(client=ShopeeMallClient())
    default_st = await svc.get_or_create_settings(db_session)
    assert default_st.warehouse_mode == "SINGLE"
    assert default_st.auto_stock_sync_enabled is False
    assert default_st.auto_price_sync_enabled is False
    assert default_st.order_sync_enabled is False
    assert default_st.dedupe_haravan_shopee_orders is True

    updated = await svc.update_settings(
        db_session,
        {
            "warehouse_mode": "MULTI_WAREHOUSE",
            "warehouse_store_map": {"10008": "VN_LOC_ECOM", "10006": "VN_LOC_NVT"},
            "stock_source": "ARITO_DIRECT",
            "default_order_store_code": "10006",
            "max_price_drop_percent": 35.0,
            "order_sync_enabled": True,
        },
        updated_by="admin_test",
    )
    assert updated.warehouse_mode == "MULTI_WAREHOUSE"
    assert updated.warehouse_store_map == {"10008": "VN_LOC_ECOM", "10006": "VN_LOC_NVT"}
    assert updated.stock_source == "ARITO_DIRECT"
    assert updated.default_order_store_code == "10006"
    assert updated.max_price_drop_percent == 35.0
    assert updated.order_sync_enabled is True
    assert updated.updated_by == "admin_test"


@pytest.mark.asyncio
async def test_shopee_mall_oauth_router_url_and_callback(db_session: AsyncSession):
    """Regression test: router `/auth/url` and `/auth/callback` must call valid ShopeeMallClient methods."""
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from app.api.deps import get_current_user
    from app.core.database import get_db
    from app.main import app
    from app.models.user import User, UserRole
    from app.modules.shopee import router as shopee_router

    ch_shopee = Channel(id="ch-sp-oauth", code="SHOPEE", name="Shopee Mall", is_active=True, config={})
    db_session.add(ch_shopee)
    await db_session.commit()

    async def _override_get_db():
        yield db_session

    fake_admin = User(
        id="u-sp-admin",
        username="sp_admin",
        email="sp_admin@namanmarket.local",
        hashed_password="x",
        full_name="SP Admin",
        role=UserRole.SUPER_ADMIN,
        is_active=True,
        is_superuser=True,
    )

    prev_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = lambda: fake_admin

    cli = shopee_router.shopee_mall_client
    prev_pid, prev_key, prev_base = cli.partner_id, cli.partner_key, cli.base_url
    try:
        cli.partner_id = "2045141"
        cli.partner_key = "test_live_partner_key"
        cli.base_url = "https://partner.shopeemobile.com"

        client = TestClient(app)
        url_resp = client.get(
            "/api/v1/shopee/auth/url",
            params={"redirect_url": "https://ump.namanmarket.com/api/v1/shopee/auth/callback"},
        )
        assert url_resp.status_code == 200
        body = url_resp.json()["data"]
        assert body["auth_url"].startswith("https://partner.shopeemobile.com/api/v2/shop/auth_partner?")
        assert "partner_id=2045141" in body["auth_url"]

        with (
            patch.object(cli, "hydrate_from_db", new_callable=AsyncMock),
            patch.object(cli, "exchange_code_for_token", new_callable=AsyncMock, return_value={"access_token": "tok"}) as mock_exch,
            patch.object(cli, "persist_to_db", new_callable=AsyncMock),
            patch.object(cli, "get_shop_info", new_callable=AsyncMock, return_value={"shop_name": "Nam An Market Official"}),
            patch.object(cli, "get_warehouse_detail", new_callable=AsyncMock, return_value={"response": [{"location_id": "VN01"}]}),
        ):
            cb_resp = client.get(
                "/api/v1/shopee/auth/callback",
                params={"code": "abc123", "shop_id": "65786327"},
            )
            assert cb_resp.status_code == 200
            assert "65786327" in cb_resp.text
            assert "Nam An Market Official" in cb_resp.text
            mock_exch.assert_awaited_once()
    finally:
        cli.partner_id, cli.partner_key, cli.base_url = prev_pid, prev_key, prev_base
        app.dependency_overrides = prev_overrides

