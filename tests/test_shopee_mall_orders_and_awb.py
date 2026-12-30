from __future__ import annotations

import json
from datetime import timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models.channel import Channel
from app.models.haravan_order import HaravanOrder
from app.models.inventory import StoreInventory
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.product import Product
from app.models.store import Store
from app.models.user import User, UserRole
from app.modules.shopee.adapter import ShopeeMallChannelAdapter
from app.modules.shopee.client import ShopeeMallClient
from app.modules.shopee.inventory_price_service import ShopeeCatalogPriceStockService
from app.services.haravan_order_service import HaravanOrderService


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _seed_order_env(db: AsyncSession):
    ch = Channel(id="ch-shopee", code="SHOPEE", name="Shopee Mall Nam An", is_active=True, config={})
    s_ecom = Store(id="st-10008", code="10008", name="Kho Online Ecom", is_active=True)
    s_nvt = Store(id="st-10006", code="10006", name="303 NVT", is_active=True)
    prod = Product(id="p1", sku="001020", name="Sữa Tươi", base_price=50000.0, conversion_rate=1.0, is_active=True)
    inv_ecom = StoreInventory(store_id="st-10008", product_id="p1", sku="001020", total_stock=20.0, reserved_stock=0.0, safety_stock=0.0, available_stock=20.0)
    inv_nvt = StoreInventory(store_id="st-10006", product_id="p1", sku="001020", total_stock=15.0, reserved_stock=0.0, safety_stock=0.0, available_stock=15.0)
    db.add_all([ch, s_ecom, s_nvt, prod, inv_ecom, inv_nvt])
    await db.commit()


@pytest.mark.asyncio
async def test_shopee_mall_order_ingest_cs_reassign_and_status_sync(db_session: AsyncSession, tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_CREDENTIALS_STORE_PATH", tmp_path / "creds.json")
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_TOKEN_STORE_PATH", tmp_path / "tokens.json")
    await _seed_order_env(db_session)

    client = ShopeeMallClient()
    client.default_shop_id = "555111"
    client._token_cache["555111"] = {"access_token": "tok", "refresh_token": "rt", "expires_at": 9999999999.0}
    client.get_order_detail = AsyncMock(
        return_value={
            "response": {
                "order_list": [
                    {
                        "order_sn": "261215MALL001",
                        "order_status": "READY_TO_SHIP",
                        "create_time": 1766990000,
                        "total_amount": 100000.0,
                        "shipping_carrier": "SPX Express",
                        "recipient_address": {"name": "Nguyễn Văn A", "phone": "0909111222", "full_address": "123 Lê Lợi, Q1"},
                        "item_list": [
                            {"item_id": 101, "model_sku": "001020", "item_name": "Sữa Tươi", "model_quantity_purchased": 2, "model_discounted_price": 50000.0}
                        ],
                    }
                ]
            }
        }
    )

    cat_svc = ShopeeCatalogPriceStockService(client=client)
    adapter = ShopeeMallChannelAdapter(client=client, catalog_service=cat_svc)

    raw_webhook = json.dumps({"code": 3, "shop_id": 555111, "data": {"ordersn": "261215MALL001", "status": "READY_TO_SHIP"}}).encode()
    res = await adapter.handle_order_webhook({}, raw_webhook, db_session)
    await db_session.commit()

    assert res["code"] == 0
    assert res["created"] is True
    assert res["status"] == "ACCEPTED"

    order = (
        await db_session.execute(
            select(UnifiedOrder)
            .where(UnifiedOrder.channel_order_id == "261215MALL001")
        )
    ).scalar_one()
    await db_session.refresh(order, ["items"])
    assert order.store_id == "st-10008"
    assert order.subtotal_amount == 100000.0
    assert order.display_order_id == "261215MALL001"
    order_dt_utc = order.order_time if order.order_time.tzinfo else order.order_time.replace(tzinfo=timezone.utc)
    assert int(order_dt_utc.timestamp()) == 1766990000
    assert order.items[0].item_name == "Sữa Tươi"

    inv_ecom = (await db_session.execute(select(StoreInventory).where(StoreInventory.store_id == "st-10008"))).scalar_one()
    assert inv_ecom.reserved_stock == 2.0

    # CS reassigns order from 10008 -> 10006 -> virtual stock reservation transfers cleanly!
    await adapter.reassign_order_store("261215MALL001", "10006", changed_by="cs_user", note="Gần khách", db=db_session)
    inv_ecom = (await db_session.execute(select(StoreInventory).where(StoreInventory.store_id == "st-10008"))).scalar_one()
    inv_nvt = (await db_session.execute(select(StoreInventory).where(StoreInventory.store_id == "st-10006"))).scalar_one()
    assert inv_ecom.reserved_stock == 0.0
    assert inv_nvt.reserved_stock == 2.0

    # Subsequent status update webhook (PROCESSED -> READY) MUST preserve CS store 10006 & capture tracking_no!
    client.get_order_detail = AsyncMock(
        return_value={"response": {"order_list": [{"order_sn": "261215MALL001", "order_status": "PROCESSED", "total_amount": 100000.0}]}}
    )
    client.get_tracking_number = AsyncMock(
        return_value={"response": {"tracking_number": "SPXVN012345678"}}
    )
    res2 = await adapter.handle_order_webhook({}, raw_webhook, db_session)
    await db_session.commit()
    assert res2["created"] is False
    order_reloaded = (await db_session.execute(select(UnifiedOrder).where(UnifiedOrder.channel_order_id == "261215MALL001"))).scalar_one()
    assert order_reloaded.store_id == "st-10006"
    assert order_reloaded.status == UnifiedOrderStatus.READY
    assert order_reloaded.raw_payload.get("tracking_no") == "SPXVN012345678"


@pytest.mark.asyncio
async def test_shopee_mall_poll_cursor_and_outbound_ship_awb(db_session: AsyncSession, tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_CREDENTIALS_STORE_PATH", tmp_path / "creds.json")
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_TOKEN_STORE_PATH", tmp_path / "tokens.json")
    await _seed_order_env(db_session)

    client = ShopeeMallClient()
    client.default_shop_id = "555111"
    client._token_cache["555111"] = {"access_token": "tok", "refresh_token": "rt", "expires_at": 9999999999.0}
    client.get_order_list = AsyncMock(
        side_effect=[
            {"response": {"order_list": [{"order_sn": "SN_P1", "order_status": "READY_TO_SHIP"}], "more": True, "next_cursor": "CUR_2"}},
            {"response": {"order_list": [{"order_sn": "SN_P2", "order_status": "PROCESSED"}], "more": False, "next_cursor": ""}},
        ]
    )
    client.get_order_detail = AsyncMock(
        side_effect=[
            {"response": {"order_list": [{"order_sn": "SN_P1", "order_status": "READY_TO_SHIP", "total_amount": 50000.0, "item_list": []}]}},
            {"response": {"order_list": [{"order_sn": "SN_P2", "order_status": "PROCESSED", "total_amount": 80000.0, "item_list": []}]}},
        ]
    )
    client.ship_order = AsyncMock(return_value={"error": "", "response": {}})

    adapter = ShopeeMallChannelAdapter(client=client, catalog_service=ShopeeCatalogPriceStockService(client=client))
    poll_res = await adapter.poll_recent_orders(db_session, shop_id="555111", hours_back=2)
    assert poll_res["total_checked"] == 2
    assert poll_res["newly_created"] == 2
    assert poll_res["has_errors"] is False

    ok_ship = await adapter.update_order_status("SN_P1", "555111", UnifiedOrderStatus.READY, db=db_session)
    assert ok_ship is True
    assert client.ship_order.await_count == 1


@pytest.mark.asyncio
async def test_haravan_shopee_deduplication_toggle(db_session: AsyncSession):
    await _seed_order_env(db_session)
    admin = User(
        id="u-admin", username="admin", email="a@naman.vn", full_name="Admin Test", hashed_password="x",
        role=UserRole.SUPER_ADMIN.value, is_active=True, is_superuser=True,
    )
    db_session.add_all([
        admin,
        # Legacy in-flight Haravan Shopee order (NOT in unified_orders) -> MUST stay visible!
        HaravanOrder(
            id="hrv-old",
            order_number="261220OLD001",
            source="shopee",
            order_processing_status="Đã phân tuyến",
            payload={"id": "hrv-old", "order_number": "261220OLD001", "source": "shopee", "total_price": 120000.0},
            internal={"order_processing_status": "Đã phân tuyến", "assigned_store": "10008"},
        ),
        # Mirrored Haravan Shopee order (EXISTS in unified_orders under SHOPEE) -> MUST be suppressed!
        HaravanOrder(
            id="hrv-dup",
            order_number="261229DUP001",
            source="shopee",
            order_processing_status="Đơn hàng mới",
            payload={"id": "hrv-dup", "order_number": "261229DUP001", "source": "shopee", "total_price": 150000.0},
            internal={"order_processing_status": "Đơn hàng mới"},
        ),
        # Normal Website Haravan order -> always visible!
        HaravanOrder(
            id="hrv-web",
            order_number="#NA1002",
            source="web",
            order_processing_status="Đơn hàng mới",
            payload={"id": "hrv-web", "order_number": "#NA1002", "source": "web", "total_price": 200000.0},
            internal={"order_processing_status": "Đơn hàng mới"},
        ),
        UnifiedOrder(
            id="uo-dup-1",
            order_code="NAM-SHO-20261229-DUP001",
            channel_id="ch-shopee",
            store_id="st-10006",
            channel_order_id="261229DUP001",
            display_order_id="261229DUP001",
            status=UnifiedOrderStatus.READY,
            total_amount=150000.0,
            subtotal_amount=150000.0,
            raw_payload={"tracking_no": "SPXVN999888"},
        ),
    ])
    await db_session.commit()

    hrv_svc = HaravanOrderService()
    cat_svc = ShopeeCatalogPriceStockService(client=ShopeeMallClient())

    # Default: order_sync_enabled=False -> Haravan shows ALL 3 orders
    orders_before, total_before = await hrv_svc.list_orders(admin, db=db_session)
    assert total_before == 3

    # Turn ON Shopee Mall direct order ingestion + dedupe:
    # Suppress ONLY 261229DUP001 (present in unified_orders); keep 261220OLD001 & #NA1002 visible!
    await cat_svc.update_settings(db_session, {"order_sync_enabled": True, "dedupe_haravan_shopee_orders": True})
    orders_after, total_after = await hrv_svc.list_orders(admin, db=db_session)
    assert total_after == 2
    ids_after = {o["id"] for o in orders_after}
    assert ids_after == {"hrv-old", "hrv-web"}

    # Explicit source='shopee' filter still lets admin inspect ALL Haravan Shopee orders
    legacy_orders, legacy_total = await hrv_svc.list_orders(admin, source="shopee", db=db_session)
    assert legacy_total == 2

    # AI-POS F10 lookup prefers UnifiedOrder (SHOPEE) with tracking_no & CS branch 10006, and search dedupes!
    from app.services.pos_online_order_service import PosOnlineOrderService

    looked_up = await PosOnlineOrderService.lookup_online_order(db_session, "261229DUP001")
    assert looked_up.origin_table == "unified_orders"
    assert looked_up.channel_code == "SHOPEE"
    assert looked_up.branch_code == "10006"
    assert looked_up.tracking_code == "SPXVN999888"

    by_tracking = await PosOnlineOrderService.lookup_online_order(db_session, "SPXVN999888")
    assert by_tracking.origin_table == "unified_orders"
    assert by_tracking.external_order_id == "261229DUP001"

    search_res = await PosOnlineOrderService.search_online_orders(db_session, q="261229DUP001")
    assert search_res.total == 1
    assert search_res.items[0].origin_table == "unified_orders"

    # Legacy Haravan-only Shopee order still resolves cleanly in POS F10!
    legacy_pos = await PosOnlineOrderService.lookup_online_order(db_session, "261220OLD001")
    assert legacy_pos.origin_table == "haravan_orders"
    assert legacy_pos.channel_code == "SHOPEE"

    # ReportService maps Haravan source='shopee' to SHOPEE (not SHOPEEMART)
    from app.services.report_service import ReportService

    rep_rows = await ReportService._fetch_haravan_orders_for_report(db_session, existing_keys={"261229DUP001"})
    shopee_rep = [r for r in rep_rows if r.display_order_id == "261220OLD001"]
    assert len(shopee_rep) == 1
    assert shopee_rep[0].channel_code == "SHOPEE"
    assert all(r.display_order_id != "261229DUP001" for r in rep_rows)
