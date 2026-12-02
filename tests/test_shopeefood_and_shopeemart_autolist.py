from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_db
from app.core.database import Base
from app.main import app
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.product import Category, ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.modules.shopeefood.service import ShopeeFoodClient
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.modules.shopeemart.service import ShopeeMartClient, shopeemart_client
from app.schemas.sync import SyncResult
from app.services.channel_registry import channel_registry
from app.services.channel_service import channel_service
from app.services.poppies_channel_push import propagate_skus_to_external_channel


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
async def test_shopeefood_get_order_details_accepts_optional_partner_restaurant_id():
    sf_client = ShopeeFoodClient()
    with patch.object(
        sf_client,
        "call_api",
        new=AsyncMock(return_value={"result": "success", "reply": {"code": "25116-624455735"}}),
    ) as mock_call:
        res = await sf_client.get_order_details(
            order_code="25116-624455735",
            mark_as_received=0,
            partner_restaurant_id="10001",
        )

    assert res["result"] == "success"
    mock_call.assert_awaited_once_with(
        method="POST",
        endpoint="/s2s/order/get_details",
        body={"order_code": "25116-624455735", "mark_as_received": 0},
    )


def test_shopeemart_normalize_image_url_upgrades_trusted_haravan_cdn_only():
    assert (
        ShopeeMartClient._normalize_image_url(
            "http://product.hstatic.net/1000282430/product/bellany_choco_mint_icecream_125ml.jpg"
        )
        == "https://product.hstatic.net/1000282430/product/bellany_choco_mint_icecream_125ml.jpg"
    )
    assert (
        ShopeeMartClient._normalize_image_url("http://file.hstatic.net/1000282430/file/img.png")
        == "https://file.hstatic.net/1000282430/file/img.png"
    )

    for untrusted in (
        "http://example.com/img.jpg",
        "http://127.0.0.1/img.jpg",
        "http://product.hstatic.net:8080/img.jpg",
        "http://user:pass@product.hstatic.net/img.jpg",
    ):
        assert ShopeeMartClient._normalize_image_url(untrusted) == untrusted
        with pytest.raises(ValueError):
            ShopeeMartClient._validate_image_url_parts(untrusted)


@pytest.mark.asyncio
async def test_shopeemart_recommend_category_picks_best_first_leaf():
    sm = ShopeeMartClient()
    sm.partner_id = "20123"
    sm.partner_key = "secret"
    sm.default_shop_id = "1925848521"
    sm._token_cache = {"1925848521": {"access_token": "tok", "expires_at": 9999999999}}

    with patch.object(
        sm,
        "call_api",
        new=AsyncMock(return_value={"response": {"category_id": [100843, 100893, 100440]}}),
    ) as mock_call:
        cid = await sm.recommend_category("Kem chocolate bạc hà Bellany 125ml", shop_id="1925848521")

    assert cid == 100843
    mock_call.assert_awaited_once()


@pytest.mark.asyncio
async def test_shopeemart_get_mandatory_attributes_uses_attribute_tree():
    sm = ShopeeMartClient()
    sm.partner_id = "20123"
    sm.partner_key = "secret"
    sm._token_cache = {"1925848521": {"access_token": "tok", "expires_at": 9999999999}}

    tree_resp = {
        "response": {
            "list": [
                {
                    "category_id": 100843,
                    "attribute_tree": [
                        {
                            "attribute_id": 100010,
                            "name": "shelf lifes",
                            "mandatory": True,
                            "attribute_value_list": [
                                {"value_id": 574, "name": "3 Months", "multi_lang": []},
                                {"value_id": 593, "name": "12 Months", "multi_lang": []},
                            ],
                        },
                        {
                            "attribute_id": 100037,
                            "name": "Region of Origin",
                            "mandatory": True,
                            "attribute_value_list": [
                                {"value_id": 1, "name": "Japan", "multi_lang": [{"language": "vi", "value": "Nhật Bản"}]},
                                {"value_id": 93, "name": "Others", "multi_lang": [{"language": "vi", "value": "Khác"}]},
                                {"value_id": 149, "name": "Germany", "multi_lang": [{"language": "vi", "value": "Đức"}]},
                            ],
                        },
                        {
                            "attribute_id": 100048,
                            "name": "Storage Type",
                            "mandatory": False,
                            "attribute_value_list": [{"value_id": 12353, "name": "Frozen"}],
                        },
                    ],
                }
            ]
        }
    }

    with patch.object(sm, "call_api", new=AsyncMock(return_value=tree_resp)):
        attrs_imported = await sm.get_mandatory_attributes(
            100843,
            shop_id="1925848521",
            country_origin="Nhập Khẩu",
            shelf_life_days=300,
        )
        attrs_germany = await sm.get_mandatory_attributes(
            100843,
            shop_id="1925848521",
            country_origin="Germany",
            shelf_life_days=90,
        )

    assert attrs_imported == [
        {"attribute_id": 100010, "attribute_value_list": [{"value_id": 593}]},
        {"attribute_id": 100037, "attribute_value_list": [{"value_id": 93}]},
    ]
    assert attrs_germany == [
        {"attribute_id": 100010, "attribute_value_list": [{"value_id": 574}]},
        {"attribute_id": 100037, "attribute_value_list": [{"value_id": 149}]},
    ]


@pytest.mark.asyncio
async def test_shopeemart_publish_item_to_outlet_shop_live_uses_singular_outlet_id():
    sm = ShopeeMartClient()
    sm.partner_id = "20123"
    sm.partner_key = "secret"
    sm._token_cache = {"1925848521": {"access_token": "tok", "expires_at": 9999999999}}

    calls = []

    async def fake_call_api(**kwargs):
        calls.append(kwargs)
        outlet_sid = kwargs["body"]["outlet_shop_id"]
        return {"response": {"item_id": 900000 + int(outlet_sid)}}

    with patch.object(sm, "call_api", side_effect=fake_call_api):
        res = await sm.publish_item_to_outlet_shop(
            shop_id="1925848521",
            item_id=777888,
            outlet_shop_id_list=[1925850293, 1925852159],
            original_price=49900.0,
            outlet_stock_map={1925850293: 5, 1925852159: 3},
        )

    assert len(calls) == 2
    assert calls[0]["body"] == {
        "mart_item_id": 777888,
        "outlet_shop_id": 1925850293,
        "publish_item": {
            "model": [
                {
                    "relate_mart_model_id": 0,
                    "original_price": 49900.0,
                    "seller_stock": [{"stock": 5}],
                }
            ],
            "item_status": "NORMAL",
        },
    }
    assert res["success_count"] == 2
    assert res["published_outlets"]["1925850293"]["item_id"] == 900000 + 1925850293
    assert res["published_outlets"]["1925852159"]["item_id"] == 900000 + 1925852159


@pytest.mark.asyncio
async def test_shopeemart_publish_item_to_outlet_shop_retries_with_default_mart_model_id():
    sm = ShopeeMartClient()
    sm.partner_id = "20123"
    sm.partner_key = "secret"
    sm._token_cache = {"1925848521": {"access_token": "tok", "expires_at": 9999999999}}

    calls = []

    async def fake_call_api(**kwargs):
        calls.append(kwargs["body"])
        rel_id = kwargs["body"]["publish_item"]["model"][0]["relate_mart_model_id"]
        if rel_id == 0:
            raise RuntimeError(
                "ShopeeMart Error [product.error_busi]: external system business error : lack model setting info for relate_model_id:316779516298"
            )
        return {"response": {"item_id": 910000 + int(kwargs["body"]["outlet_shop_id"])}}

    with patch.object(sm, "call_api", side_effect=fake_call_api):
        res = await sm.publish_item_to_outlet_shop(
            shop_id="1925848521",
            item_id=46622283418,
            outlet_shop_id_list=[1925850293, 1925852159],
            original_price=49900.0,
            outlet_stock_map={1925850293: 7, 1925852159: 8},
        )

    assert len(calls) == 3
    assert calls[0]["publish_item"]["model"][0]["relate_mart_model_id"] == 0
    assert calls[1]["publish_item"]["model"][0]["relate_mart_model_id"] == 316779516298
    assert calls[2]["publish_item"]["model"][0]["relate_mart_model_id"] == 316779516298
    assert res["success_count"] == 2
    assert res["error_count"] == 0


@pytest.mark.asyncio
async def test_propagate_skus_auto_creates_and_publishes_unmapped_shopeemart_sku(db_session: AsyncSession):
    adapter = ShopeeMartChannelAdapter()
    channel_registry.register(adapter)

    st1 = Store(id="st-1", code="10001", name="Thảo Điền", is_active=True)
    st2 = Store(id="st-2", code="10004", name="Nguyễn Văn Trỗi", is_active=True)
    ch = Channel(
        id="ch-sm",
        code="SHOPEEMART",
        name="ShopeeMart",
        is_active=True,
        config={
            "partner_id": "20123",
            "default_shop_id": "1925848521",
            "mart_shop_id": "1925848521",
            "menu_sync_enabled": True,
            "stock_sync_enabled": True,
            "has_partner_pricing": True,
        },
    )
    scm1 = StoreChannelMapping(store_id=st1.id, channel_id=ch.id, partner_store_id="1925850293", is_active=True)
    scm2 = StoreChannelMapping(store_id=st2.id, channel_id=ch.id, partner_store_id="1925852159", is_active=True)
    cat = Category(id="cat-1", code="ICE", name="Kem", sequence=1)
    prod = Product(
        id="prod-bellany-1",
        sku="290000071000",
        name="Kem chocolate bạc hà Bellany 125ml",
        unit="Hũ",
        base_price=49900.0,
        conversion_rate=1.0,
        image_url="http://product.hstatic.net/1000282430/product/bellany_choco_mint_icecream_125ml.jpg",
        category_id=cat.id,
        is_active=True,
        metadata_json={"countryOrigin": "Nhập Khẩu", "tthh": {"hsd": 300}},
    )
    cpm = ChannelProductMapping(
        product_id=prod.id,
        channel_id=ch.id,
        custom_price=53000.0,
        is_enabled=True,
    )
    inv1 = StoreInventory(store_id=st1.id, product_id=prod.id, sku=prod.sku, total_stock=6, reserved_stock=0, available_stock=6, is_out_of_stock=False)
    inv2 = StoreInventory(store_id=st2.id, product_id=prod.id, sku=prod.sku, total_stock=4, reserved_stock=0, available_stock=4, is_out_of_stock=False)
    db_session.add_all([st1, st2, ch, scm1, scm2, cat, prod, cpm, inv1, inv2])
    await db_session.commit()

    sync_mock = AsyncMock(
        return_value=SyncResult(
            channel_code="SHOPEEMART",
            store_id="st-1",
            sync_type="STOCK",
            success=True,
            total_synced=1,
            message="ok",
        )
    )

    with patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()), \
         patch.object(channel_service, "is_feature_enabled", new=AsyncMock(return_value=True)), \
         patch.object(shopeemart_client, "get_mart_shop_id", return_value="1925848521"), \
         patch.object(shopeemart_client, "push_erp_product_to_shopee", new=AsyncMock(return_value={
             "mode": "LIVE",
             "is_configured": True,
             "shop_id": "1925848521",
             "shopee_response": {"response": {"item_id": 888001}},
         })) as mock_push, \
         patch.object(shopeemart_client, "publish_item_to_outlet_shop", new=AsyncMock(return_value={
             "mart_item_id": 888001,
             "mart_shop_id": "1925848521",
             "published_outlets": {
                 "1925850293": {"item_id": 999101, "response": {}},
                 "1925852159": {"item_id": 999102, "response": {}},
             },
             "failed_outlets": [],
             "success_count": 2,
             "error_count": 0,
         })) as mock_pub, \
         patch.object(adapter, "sync_inventory", new=sync_mock), \
         patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", new=True):
        summaries = await propagate_skus_to_external_channel(db_session, "SHOPEEMART", ["290000071000"])

    assert len(summaries) == 2
    mock_push.assert_awaited_once()
    assert mock_push.await_args.kwargs["price"] == 53000.0
    assert mock_push.await_args.kwargs["stock"] == 6
    assert mock_push.await_args.kwargs["country_origin"] == "Nhập Khẩu"
    assert mock_push.await_args.kwargs["shelf_life_days"] == 300
    mock_pub.assert_awaited_once()
    assert sorted(mock_pub.await_args.kwargs["outlet_shop_id_list"]) == [1925850293, 1925852159]
    await db_session.refresh(prod)
    assert prod.metadata_json["shopee_mart_item_id"] == 888001
    assert prod.metadata_json["shopee_items_by_shop"] == {
        "1925848521": 888001,
        "1925850293": 999101,
        "1925852159": 999102,
    }


@pytest.mark.asyncio
async def test_propagate_skus_skips_autolist_when_bulk_over_20_skus(db_session: AsyncSession):
    adapter = ShopeeMartChannelAdapter()
    channel_registry.register(adapter)

    st1 = Store(id="st-b1", code="10001", name="Thảo Điền", is_active=True)
    ch = Channel(id="ch-smb", code="SHOPEEMART", name="ShopeeMart", is_active=True, config={})
    scm1 = StoreChannelMapping(store_id=st1.id, channel_id=ch.id, partner_store_id="1925850293", is_active=True)
    cat = Category(id="cat-b1", code="DRY", name="Đồ khô", sequence=1)
    prods = [
        Product(
            id=f"pb-{i}",
            sku=f"SKU-BULK-{i:03d}",
            name=f"Sản phẩm Bulk {i}",
            unit="Cái",
            base_price=25000.0,
            category_id=cat.id,
            is_active=True,
        )
        for i in range(25)
    ]
    db_session.add_all([st1, ch, scm1, cat, *prods])
    await db_session.commit()

    with patch.object(adapter, "ensure_sku_listed_on_shopee", new=AsyncMock()) as mock_ensure, \
         patch.object(adapter, "sync_inventory", new=AsyncMock(return_value=SyncResult(
             channel_code="SHOPEEMART",
             store_id=st1.id,
             sync_type="STOCK",
             success=True,
             total_synced=25,
             message="ok",
         ))):
        await propagate_skus_to_external_channel(db_session, "SHOPEEMART", [p.sku for p in prods])

    mock_ensure.assert_not_awaited()


@pytest.mark.asyncio
async def test_poppies_channel_status_webhook_alias_auth_and_forwarding(db_session: AsyncSession):
    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    fake_settings = SimpleNamespace(POPPIES_WEBHOOK_KEY="super-secret-webhook-key")

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with patch("app.api.v1.pricing.settings", fake_settings):
                unauth = await client.post(
                    "/api/v1/webhooks/poppies/channel-status",
                    json={"event": "CHANNEL_PUBLISH_STATUS_CHANGED", "sku": "290000071000"},
                )
                assert unauth.status_code == 401

                with patch(
                    "app.api.v1.pricing.poppies_service.process_price_change_webhook",
                    new=AsyncMock(return_value={"success": True, "duplicate": False, "event_id": "evt-alias-1"}),
                ) as mock_proc:
                    ok = await client.post(
                        "/api/v1/webhooks/poppies/channel-status",
                        json={"event": "CHANNEL_PUBLISH_STATUS_CHANGED", "sku": "290000071000"},
                        headers={
                            "X-Poppies-Webhook-Key": "super-secret-webhook-key",
                            "X-Event-Id": "evt-alias-1",
                        },
                    )
                    assert ok.status_code == 200
                    assert ok.json()["data"]["event_id"] == "evt-alias-1"
                    mock_proc.assert_awaited_once()
                    assert mock_proc.await_args.kwargs["event_id_header"] == "evt-alias-1"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_shopeemart_publish_item_to_outlet_shop_enters_cooldown_on_listing_limit():
    """MPSKU lockID: 4 puts outlet into auto-publish cooldown while still allowing forced manual retries."""
    sm = ShopeeMartClient()
    sm.partner_id = "20123"
    sm.partner_key = "secret"
    sm._token_cache = {"1925848521": {"access_token": "tok", "expires_at": 9999999999}}

    mock_call = AsyncMock(
        side_effect=RuntimeError(
            "ShopeeMart Error [product.error_busi]: external system business error : "
            "call marketplace.listing.upload.product error: lock: {itemID: 0, "
            "[lockID: 4, msg: shop's current MPSKU number exceeds listing limit, cannot publish MPSKU]}"
        )
    )

    with patch.object(sm, "call_api", mock_call):
        res1 = await sm.publish_item_to_outlet_shop(
            shop_id="1925848521",
            item_id=54672460173,
            outlet_shop_id_list=[1925850299],
        )
        assert res1["error_count"] == 1
        assert mock_call.await_count == 1
        assert sm.is_outlet_listing_limit_active(1925850299) is True

        res2 = await sm.publish_item_to_outlet_shop(
            shop_id="1925848521",
            item_id=54672460174,
            outlet_shop_id_list=[1925850299],
        )
        assert res2["error_count"] == 1
        assert mock_call.await_count == 1
        assert res2["failed_outlets"] == [
            {
                "outlet_shop_id": 1925850299,
                "error": "outlet_listing_limit_cooldown",
                "skipped": True,
            }
        ]

        res3 = await sm.publish_item_to_outlet_shop(
            shop_id="1925848521",
            item_id=54672460175,
            outlet_shop_id_list=[1925850299],
            respect_limit_cooldown=False,
        )
        assert res3["error_count"] == 1
        assert mock_call.await_count == 2


@pytest.mark.asyncio
async def test_shopeemart_push_erp_product_enforces_description_length_bounds():
    """ShopeeMart add_item requires 100..3000 chars for item description."""
    sm = ShopeeMartClient()
    sm.partner_id = "20123"
    sm.partner_key = "secret"
    sm.default_shop_id = "1925848521"
    sm._token_cache = {"1925848521": {"access_token": "tok", "expires_at": 9999999999}}

    captured_descs = []

    async def fake_add_item(shop_id: str, item_data: dict):
        captured_descs.append(item_data["description"])
        return {"response": {"item_id": 999001}}

    with (
        patch.object(sm, "upload_image_from_url", new=AsyncMock(return_value="img-123")),
        patch.object(sm, "recommend_category", new=AsyncMock(return_value=100844)),
        patch.object(sm, "get_mandatory_attributes", new=AsyncMock(return_value=[])),
        patch.object(sm, "get_logistics_channel_list", new=AsyncMock(return_value=[])),
        patch.object(sm, "add_item", side_effect=fake_add_item),
    ):
        short_orig = "ORGANIC SILKIE CHICKEN EGGS KATA FARM 6 EGGS/PACK"
        assert len(short_orig) == 49
        await sm.push_erp_product_to_shopee(
            sku="290031441000",
            name="Trứng Gà Sâm Hữu Cơ Kata Farm 6 Quả/Hộp",
            price=109900,
            stock=5,
            unit="Hộp",
            description=short_orig,
            image_url="https://cdn.hstatic.net/products/1000282430/kata_6.jpg",
            shop_id="1925848521",
        )
        assert 100 <= len(captured_descs[-1]) <= 3000
        assert short_orig in captured_descs[-1]

        await sm.push_erp_product_to_shopee(
            sku="290031441000",
            name="Trứng Gà Sâm Hữu Cơ Kata Farm 6 Quả/Hộp",
            price=109900,
            stock=5,
            description="A" * 3500,
            shop_id="1925848521",
        )
        assert len(captured_descs[-1]) == 3000

        valid_desc = "M" * 150
        await sm.push_erp_product_to_shopee(
            sku="290031441000",
            name="Trứng Gà Sâm Hữu Cơ Kata Farm 6 Quả/Hộp",
            price=109900,
            stock=5,
            description=valid_desc,
            shop_id="1925848521",
        )
        assert captured_descs[-1] == valid_desc


