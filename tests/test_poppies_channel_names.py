from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user, get_db
from app.core.database import Base
from app.main import app
from app.models.channel import Channel
from app.models.product import Category, ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.models.user import User, UserRole
from app.modules.grabmart.adapter import GrabMartChannelAdapter
from app.modules.shopeefood.adapter import ShopeeFoodChannelAdapter
from app.services.channel_registry import channel_registry
from app.services.poppies_channel_push import propagate_channel_names_to_external_channel
from app.services.poppies_channels import is_valid_channel_code, normalize_channel_code
from app.services.poppies_service import PoppiesMasterDataSyncService


async def _setup_sqlite():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, session_local


@pytest.mark.asyncio
async def test_channel_name_webhook_create_update_idempotency_ooo_and_reset():
    """
    Verify CHANNEL_NAME_UPDATED single/map webhook:
    - Normalizes alias `GRAB_MART -> GRAB`
    - Stores `custom_name_vi` / `custom_name_en` while preserving `is_enabled` and `custom_price`
    - Enforces idempotency via `event_id` and rejects stale out-of-order timestamps
    - Subsequent `price_changed` event preserves `channel_name_event_timestamp`
    - `action="RESET"` clears overrides back to None (`erpName` fallback) while keeping price/status
    """
    engine, session_local = await _setup_sqlite()
    try:
        async with session_local() as db:
            grab_ch = Channel(
                id="ch-grab",
                code="GRAB",
                name="GrabMart",
                is_active=True,
                config={"has_partner_pricing": True},
            )
            prod = Product(
                id="p-1",
                sku="290000071000",
                name="Kem chocolate bạc hà Bellany 125ml",
                base_price=85000.0,
                is_active=True,
            )
            mapping = ChannelProductMapping(
                id="m-1",
                product_id="p-1",
                channel_id="ch-grab",
                custom_price=99000.0,
                is_enabled=False,
            )
            db.add_all([grab_ch, prod, mapping])
            await db.commit()

            svc = PoppiesMasterDataSyncService()
            svc.client = MagicMock()

            t1 = datetime.now(timezone.utc) - timedelta(seconds=10)
            t0_older = t1 - timedelta(seconds=60)
            t2_newer = t1 + timedelta(seconds=5)

            with patch(
                "app.services.poppies_webhook_handler.propagate_channel_names_to_external_channel",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_prop:
                res1 = await svc.process_price_change_webhook(
                    db=db,
                    event_id_header="evt-cn-1",
                    payload={
                        "event": "price_changed",
                        "event_type": "CHANNEL_NAME_UPDATED",
                        "channel_code": "GRAB_MART",
                        "timestamp": t1.isoformat(),
                        "sku": "290000071000",
                        "custom_name_vi": "Kem Bạc Hà Chocolate Bellany (Grab)",
                        "custom_name_en": "Bellany Mint Choco 125ml",
                        "action": "CREATE",
                    },
                )
                assert res1["success"] is True
                assert res1["processed_count"] == 1
                mock_prop.assert_awaited_once()

                await db.refresh(mapping)
                assert mapping.custom_name_vi == "Kem Bạc Hà Chocolate Bellany (Grab)"
                assert mapping.custom_name_en == "Bellany Mint Choco 125ml"
                assert float(mapping.custom_price) == 99000.0
                assert mapping.is_enabled is False

                # Duplicate event_id is idempotent
                res_dup = await svc.process_price_change_webhook(
                    db=db,
                    event_id_header="evt-cn-1",
                    payload={
                        "event_type": "CHANNEL_NAME_UPDATED",
                        "channel_code": "GRAB_MART",
                        "sku": "290000071000",
                        "custom_name_vi": "SHOULD_NOT_APPLY",
                        "timestamp": t2_newer.isoformat(),
                    },
                )
                assert res_dup["duplicate"] is True
                assert res_dup["processed_count"] == 0

                # Older timestamp is ignored (Out-of-Order protection)
                res_stale = await svc.process_price_change_webhook(
                    db=db,
                    event_id_header="evt-cn-stale",
                    payload={
                        "event_type": "CHANNEL_NAME_UPDATED",
                        "channel_code": "GRAB",
                        "sku": "290000071000",
                        "custom_name_vi": "OLD_STALE_NAME",
                        "timestamp": t0_older.isoformat(),
                        "action": "UPDATE",
                    },
                )
                assert res_stale["skipped_out_of_order"] == 1
                await db.refresh(mapping)
                assert mapping.custom_name_vi == "Kem Bạc Hà Chocolate Bellany (Grab)"

                # Pure price_changed event must preserve custom names AND channel_name_event_timestamp
                res_price = await svc.process_price_change_webhook(
                    db=db,
                    event_id_header="evt-price-1",
                    payload={
                        "event": "price_changed",
                        "channel_code": "GRAB",
                        "affected_skus": ["290000071000"],
                        "prices": {"290000071000": 105000.0},
                        "timestamp": t2_newer.isoformat(),
                    },
                )
                assert res_price["processed_count"] == 1
                await db.refresh(mapping)
                assert float(mapping.custom_price) == 105000.0
                assert mapping.custom_name_vi == "Kem Bạc Hà Chocolate Bellany (Grab)"
                assert mapping.channel_sync_payload.get("channel_name_event_timestamp") == t1.isoformat()

                # RESET clears custom names while keeping price & publish flag
                res_reset = await svc.process_price_change_webhook(
                    db=db,
                    event_id_header="evt-cn-reset",
                    payload={
                        "event_type": "CHANNEL_NAME_UPDATED",
                        "channel_code": "GRAB_MART",
                        "timestamp": (t2_newer + timedelta(seconds=1)).isoformat(),
                        "affected_skus": ["290000071000"],
                        "channel_names": {
                            "290000071000": {
                                "channel_code": "GRAB_MART",
                                "vi": None,
                                "en": None,
                                "action": "RESET",
                            }
                        },
                    },
                )
                assert res_reset["processed_count"] == 1
                assert res_reset["reset_count"] == 1
                await db.refresh(mapping)
                assert mapping.custom_name_vi is None
                assert mapping.custom_name_en is None
                assert float(mapping.custom_price) == 105000.0
                assert mapping.is_enabled is False

                overview = await svc.get_sku_channel_publish_overview(db=db, sku="290000071000")
                by_code = {c["channel_code"]: c for c in overview["channels"]}
                assert by_code["GRAB"]["effective_name_vi"] == "Kem chocolate bạc hà Bellany 125ml"
                assert by_code["GRAB"]["name_source"] == "ERP"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_channel_name_webhook_dynamic_channel_creation_and_overview():
    """Verify arbitrary dynamic channels matching `^[A-Z0-9][A-Z0-9_-]{0,62}$` work without enum lock."""
    assert is_valid_channel_code("BACH_HOA_XANH_2026") is True
    long_code = "A" + ("B" * 62)
    assert len(long_code) == 63 and is_valid_channel_code(long_code) is True
    assert is_valid_channel_code("INVALID SPACE!") is False
    assert normalize_channel_code("SHOPEE_MART") == "SHOPEEMART"
    assert normalize_channel_code("HARAVAN_WEB") == "WEB"

    engine, session_local = await _setup_sqlite()
    try:
        async with session_local() as db:
            prod = Product(
                id="p-dyn",
                sku="SKU-DYN-1",
                name="Sữa Tươi Hữu Cơ",
                base_price=65000.0,
                is_active=True,
            )
            db.add(prod)
            await db.commit()

            svc = PoppiesMasterDataSyncService()
            svc.client = MagicMock()
            with patch(
                "app.services.poppies_webhook_handler.propagate_channel_names_to_external_channel",
                new_callable=AsyncMock,
                return_value=[],
            ):
                res = await svc.process_price_change_webhook(
                    db=db,
                    event_id_header="evt-dyn-ch",
                    payload={
                        "event_type": "CHANNEL_NAME_UPDATED",
                        "channel_code": long_code,
                        "affected_skus": ["SKU-DYN-1"],
                        "channel_names": {
                            "SKU-DYN-1": {
                                "channel_code": long_code,
                                "vi": "Sữa Hữu Cơ Kênh Đối Tác",
                                "en": "Organic Milk Partner",
                                "action": "CREATE",
                            }
                        },
                    },
                )
            assert res["success"] is True
            assert res["processed_count"] == 1

            overview = await svc.get_sku_channel_publish_overview(db=db, sku="SKU-DYN-1")
            by_code = {c["channel_code"]: c for c in overview["channels"]}
            assert long_code in by_code
            assert by_code[long_code]["custom_name_vi"] == "Sữa Hữu Cơ Kênh Đối Tác"
            assert by_code[long_code]["custom_name_en"] == "Organic Milk Partner"
            assert by_code[long_code]["name_source"] == "CUSTOM"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_channel_name_webhook_batch_over_200_pulls_poppies_api():
    """Verify batches > 200 SKUs trigger chunked GET /api/v1/ump/channel-names with only_custom=False."""
    engine, session_local = await _setup_sqlite()
    try:
        async with session_local() as db:
            ch = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood", is_active=True)
            prods = [
                Product(id=f"p-{i}", sku=f"SKU-{i:03d}", name=f"SP {i}", base_price=10000.0, is_active=True)
                for i in range(205)
            ]
            # Seed one existing custom name on SKU-204 that gets RESET remotely
            pre_map = ChannelProductMapping(
                id="m-204",
                product_id="p-204",
                channel_id="ch-sf",
                custom_name_vi="Old Custom 204",
                is_enabled=True,
            )
            db.add(ch)
            db.add_all(prods)
            db.add(pre_map)
            await db.commit()

            svc = PoppiesMasterDataSyncService()

            async def _fake_get_names(**kwargs):
                chunk = kwargs.get("skus") or []
                items = []
                for s in chunk:
                    if s == "SKU-204":
                        items.append({"sku": s, "channelCode": "SHOPEE_FOOD", "customNameVi": None, "customNameEn": None})
                    else:
                        items.append({"sku": s, "channelCode": "SHOPEE_FOOD", "customNameVi": f"SF {s}", "customNameEn": f"EN {s}"})
                return {"success": True, "total": len(items), "items": items}

            svc.client = MagicMock()
            svc.client.get_channel_names = AsyncMock(side_effect=_fake_get_names)

            with patch(
                "app.services.poppies_webhook_handler.propagate_channel_names_to_external_channel",
                new_callable=AsyncMock,
                return_value=[],
            ):
                res = await svc.process_price_change_webhook(
                    db=db,
                    event_id_header="evt-batch-205",
                    payload={
                        "event_type": "CHANNEL_NAME_UPDATED",
                        "channel_code": "SHOPEE_FOOD",
                        "affected_skus": [f"SKU-{i:03d}" for i in range(205)],
                    },
                )

            assert svc.client.get_channel_names.await_count == 2
            first_call = svc.client.get_channel_names.await_args_list[0].kwargs
            assert first_call["only_custom"] is False
            assert len(first_call["skus"]) == 200
            assert res["processed_count"] == 205
            assert res["reset_count"] == 1
            await db.refresh(pre_map)
            assert pre_map.custom_name_vi is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_snapshots_sync_reads_channel_names_and_never_wipes_on_empty():
    """
    Verify:
    1. `sync_master_data_from_poppies` ingests `item.channelNames`
    2. A subsequent Full Master Snapshot with `channelNames={}` / omitted NEVER wipes existing custom names
    3. `sync_channel_pricing_snapshot` NEVER wipes existing `custom_name_vi` / `custom_name_en`
    """
    engine, session_local = await _setup_sqlite()
    try:
        async with session_local() as db:
            db.add(Store(id="st-1", code="10001", name="TD", is_active=True))
            db.add(Channel(id="ch-grab", code="GRAB", name="GrabMart", is_active=True, config={"has_partner_pricing": True}))
            db.add(Channel(id="ch-zalo", code="ZALO", name="Zalo OA", is_active=True, config={"has_partner_pricing": False}))
            await db.commit()

            svc = PoppiesMasterDataSyncService()
            svc.client = MagicMock()
            svc.client.get_snapshot = AsyncMock(
                return_value={
                    "total": 1,
                    "items": [
                        {
                            "skuCode": "SKU-SNAP-1",
                            "productName": "Cà Chua Bi Hữu Cơ",
                            "categoryName": "Rau củ",
                            "pricing": {"baseSalePriceVat": 45000},
                            "channelNames": {
                                "GRAB_MART": {"vi": "Cà Chua Bi Ngọt 250g", "en": "Organic Cherry Tomato"},
                                "ZALO_OA": {"vi": "Cà Chua Bi Zalo"},
                            },
                        }
                    ],
                }
            )

            r1 = await svc.sync_master_data_from_poppies(db=db, branch_code="10001", fetch_all=False)
            assert r1["channel_names_updated"] == 2

            # Subsequent master snapshot has empty/absent channelNames -> custom names MUST remain
            svc.client.get_snapshot = AsyncMock(
                return_value={
                    "total": 1,
                    "items": [
                        {
                            "skuCode": "SKU-SNAP-1",
                            "productName": "Cà Chua Bi Hữu Cơ",
                            "categoryName": "Rau củ",
                            "pricing": {"baseSalePriceVat": 46000},
                            "channelNames": {},
                        }
                    ],
                }
            )
            r2 = await svc.sync_master_data_from_poppies(db=db, branch_code="10001", fetch_all=False)
            assert r2["channel_names_updated"] == 0

            # Subsequent pricing snapshot (both partner pricing and STORE-inherited) MUST preserve custom names
            svc.client.get_pricing_snapshot = AsyncMock(
                side_effect=[
                    {
                        "success": True,
                        "version": "v-grab",
                        "has_partner_pricing": True,
                        "prices": {"SKU-SNAP-1": {"effective_price": 52000}},
                        "exclusions": [],
                    },
                    {
                        "success": True,
                        "version": "v-zalo",
                        "has_partner_pricing": False,
                        "prices": {},
                        "exclusions": [],
                    },
                ]
            )
            with patch(
                "app.services.poppies_pricing_sync.propagate_skus_to_external_channel",
                new_callable=AsyncMock,
                return_value=[],
            ):
                await svc.sync_channel_pricing_snapshot(db=db, branch_code="10001", channel_code="GRAB")
                await svc.sync_channel_pricing_snapshot(db=db, branch_code="10001", channel_code="ZALO")

            overview = await svc.get_sku_channel_publish_overview(db=db, sku="SKU-SNAP-1")
            by_code = {c["channel_code"]: c for c in overview["channels"]}
            assert by_code["GRAB"]["custom_name_vi"] == "Cà Chua Bi Ngọt 250g"
            assert by_code["GRAB"]["custom_name_en"] == "Organic Cherry Tomato"
            assert by_code["ZALO"]["custom_name_vi"] == "Cà Chua Bi Zalo"
            assert float(by_code["GRAB"]["custom_price"]) == 52000.0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_external_adapters_menu_and_title_propagation_vi_en_and_reset():
    """
    Verify:
    - GrabMart menu uses `custom_name_vi` and `nameTranslation={"en": ...}` then reverts cleanly after RESET
    - ShopeeFood menu uses `custom_name_vi` and `name_en` then reverts cleanly after RESET
    - `propagate_channel_names_to_external_channel` calls ShopeeMart `update_item` when mapped
    """
    engine, session_local = await _setup_sqlite()
    try:
        async with session_local() as db:
            st = Store(id="st-1", code="10001", name="TD", is_active=True)
            cat = Category(id="cat-1", code="FRUITS_VEGGIES", name="Rau củ trái cây", sequence=1)
            ch_grab = Channel(id="ch-grab", code="GRAB", name="GrabMart", is_active=True, config={"has_partner_pricing": True})
            ch_sf = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood", is_active=True, config={"has_partner_pricing": True})
            ch_sm = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True, config={"has_partner_pricing": True})
            prod = Product(
                id="p-1",
                sku="SKU-ADAPT-1",
                name="Táo Envy New Zealand",
                base_price=120000.0,
                is_active=True,
                category_id="cat-1",
                metadata_json={"shopee_items_by_shop": {"99901": 555001}, "shopee_item_id": 555001, "shopee_shop_id": "99901"},
            )
            m_grab = ChannelProductMapping(
                id="mg-1",
                product_id="p-1",
                channel_id="ch-grab",
                custom_name_vi="Táo Envy VIP Grab",
                custom_name_en="Envy Apple VIP",
                is_enabled=True,
            )
            m_sf = ChannelProductMapping(
                id="msf-1",
                product_id="p-1",
                channel_id="ch-sf",
                custom_name_vi="Táo Envy ShopeeFood",
                custom_name_en="Envy Apple SF",
                is_enabled=True,
            )
            m_sm = ChannelProductMapping(
                id="msm-1",
                product_id="p-1",
                channel_id="ch-sm",
                custom_name_vi="Táo Envy ShopeeMart Chuẩn",
                is_enabled=True,
            )
            scm_sm = StoreChannelMapping(
                id="scm-sm",
                store_id="st-1",
                channel_id="ch-sm",
                partner_store_id="99901",
                is_active=True,
            )
            db.add_all([st, cat, ch_grab, ch_sf, ch_sm, prod, m_grab, m_sf, m_sm, scm_sm])
            await db.commit()

            grab_adapter = GrabMartChannelAdapter()
            grab_menu = await grab_adapter.build_catalog_menu(store_id="st-1", partner_store_id="10001", db=db)
            grab_item = grab_menu["categories"][0]["subCategories"][0]["items"][0]
            assert grab_item["name"] == "Táo Envy VIP Grab"
            assert grab_item["nameTranslation"] == {"en": "Envy Apple VIP"}

            sf_adapter = ShopeeFoodChannelAdapter()
            sf_menu = await sf_adapter.build_catalog_menu(store_id="st-1", partner_store_id="10001", db=db)
            sf_item = sf_menu["sections"][0]["categories"][0]["items"][0]
            assert sf_item["name"] == "Táo Envy ShopeeFood"
            assert sf_item["name_en"] == "Envy Apple SF"

            # After RESET -> revert to product.name and omit EN translation keys
            m_grab.custom_name_vi = None
            m_grab.custom_name_en = None
            m_sf.custom_name_vi = None
            m_sf.custom_name_en = None
            await db.commit()

            grab_menu_reset = await grab_adapter.build_catalog_menu(store_id="st-1", partner_store_id="10001", db=db)
            grab_item_reset = grab_menu_reset["categories"][0]["subCategories"][0]["items"][0]
            assert grab_item_reset["name"] == "Táo Envy New Zealand"
            assert "nameTranslation" not in grab_item_reset

            sf_menu_reset = await sf_adapter.build_catalog_menu(store_id="st-1", partner_store_id="10001", db=db)
            sf_item_reset = sf_menu_reset["sections"][0]["categories"][0]["items"][0]
            assert sf_item_reset["name"] == "Táo Envy New Zealand"
            assert "name_en" not in sf_item_reset

            # ShopeeMart outbound update_item propagation when configured
            sm_adapter = MagicMock()
            sm_adapter.channel_code = "SHOPEEMART"
            sm_adapter._resolve_shop_item_id = lambda meta, sid: 555001
            with (
                patch.object(channel_registry, "get", return_value=sm_adapter),
                patch("app.modules.shopeemart.service.shopeemart_client") as mock_sm_client,
                patch("app.services.channel_service.channel_service.is_feature_enabled", AsyncMock(return_value=True)),
            ):
                mock_sm_client.is_configured = True
                mock_sm_client._pick_best_shop_id.return_value = "99901"
                mock_sm_client.hydrate_from_db = AsyncMock()
                mock_sm_client.update_item = AsyncMock(return_value={"error": ""})

                prop_res = await propagate_channel_names_to_external_channel(
                    db=db, raw_channel_code="SHOPEEMART", skus=["SKU-ADAPT-1"]
                )
                assert len(prop_res) == 1
                assert prop_res[0]["success"] is True
                assert prop_res[0]["total_synced"] == 1
                mock_sm_client.update_item.assert_awaited_once_with(
                    shop_id="99901",
                    item_id=555001,
                    update_data={"item_name": "Táo Envy ShopeeMart Chuẩn"},
                )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_api_webhook_and_product_channel_overview_e2e():
    """Verify HTTP POST /api/v1/pricing/webhook/price-changed and GET /api/v1/pricing/products/{sku}/channels."""
    import app.api.v1.pricing as pricing_api

    engine, session_local = await _setup_sqlite()
    client = TestClient(app)
    admin = User(
        id="adm-cn",
        username="admin_cn",
        email="adm@naman.local",
        role=UserRole.SUPER_ADMIN.value,
        is_active=True,
        is_superuser=True,
    )
    try:
        async with session_local() as db:
            db.add(Channel(id="ch-grab", code="GRAB", name="GrabMart", is_active=True))
            db.add(Product(id="p-api", sku="SKU-API-1", name="Bánh Mì Hoa Cúc", base_price=95000.0, is_active=True))
            await db.commit()

            async def _override_db():
                yield db

            app.dependency_overrides[get_db] = _override_db
            app.dependency_overrides[get_current_user] = lambda: admin

            with (
                patch.object(pricing_api.settings, "POPPIES_WEBHOOK_KEY", "secret-poppies-test-key"),
                patch(
                    "app.services.poppies_webhook_handler.propagate_channel_names_to_external_channel",
                    new_callable=AsyncMock,
                    return_value=[],
                ),
            ):
                bad_res = client.post(
                    "/api/v1/pricing/webhook/price-changed",
                    headers={"X-Poppies-Webhook-Key": "wrong"},
                    json={"event_type": "CHANNEL_NAME_UPDATED", "sku": "SKU-API-1"},
                )
                assert bad_res.status_code == 401

                ok_res = client.post(
                    "/api/v1/pricing/webhook/price-changed",
                    headers={"X-Poppies-Webhook-Key": "secret-poppies-test-key", "X-Event-Id": "evt-http-cn-1"},
                    json={
                        "event": "price_changed",
                        "event_type": "CHANNEL_NAME_UPDATED",
                        "channel_code": "GRAB_MART",
                        "sku": "SKU-API-1",
                        "custom_name_vi": "Bánh Mì Hoa Cúc Pháp (Grab)",
                        "custom_name_en": "Brioche Loaf (Grab)",
                        "action": "CREATE",
                    },
                )
                assert ok_res.status_code == 200
                assert ok_res.json()["data"]["processed_count"] == 1

                ov_res = client.get("/api/v1/pricing/products/SKU-API-1/channels")
                assert ov_res.status_code == 200
                by_code = {c["channel_code"]: c for c in ov_res.json()["data"]["channels"]}
                assert by_code["GRAB"]["custom_name_vi"] == "Bánh Mì Hoa Cúc Pháp (Grab)"
                assert by_code["GRAB"]["custom_name_en"] == "Brioche Loaf (Grab)"
                assert by_code["GRAB"]["effective_name_vi"] == "Bánh Mì Hoa Cúc Pháp (Grab)"
                assert by_code["GRAB"]["name_source"] == "CUSTOM"
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()
