from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models.channel import Channel
from app.models.product import Product
from app.models.promotion import ChannelPromotionMapping, PoppiesPromotion
from app.models.shopee_mapping import ShopeeItemMapping, ShopeeSyncSetting
from app.modules.shopee.client import shopee_mall_client
from app.services.daily_audit_service import DailyAnomalyAuditService
from app.services.error_service import error_service
from app.services.promotion_sync_service import promotion_sync_service


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest.mark.asyncio
async def test_shopee_mall_promotion_sync_dry_run_live_and_stop(db_session: AsyncSession):
    now = datetime.now(timezone.utc)
    ch = Channel(id="ch-shopee", code="SHOPEE", name="Shopee Mall", is_active=True, config={})
    p1 = Product(id="p1", sku="SKU100", name="Hạt Điều", base_price=100000.0, is_active=True)
    p2 = Product(id="p2", sku="SKU200", name="Hạt Macca", base_price=150000.0, is_active=True)
    setting = ShopeeSyncSetting(id="default", shop_id="555111", default_order_store_code="10008")
    m1 = ShopeeItemMapping(shop_id="555111", item_id=701, model_id=0, matched_sku="SKU100", product_id="p1", item_status="NORMAL")
    m2 = ShopeeItemMapping(shop_id="555111", item_id=702, model_id=9001, matched_sku="SKU200", product_id="p2", item_status="NORMAL", has_ongoing_promotion=True)

    promo = PoppiesPromotion(
        promotion_code="KM_MALL_01",
        poppies_promotion_id="KM_MALL_01",
        name="Sale Shopee Mall Tháng 12",
        status="active",
        discount_type="DISCOUNT_PERCENT",
        discount_value=15.0,
        is_consumer_promo=True,
        channel_scope="SPECIFIC",
        customer_scope="ALL",
        channel_codes=["SHOPEE_MALL"],
        branch_codes=["10008"],
        start_at=now + timedelta(hours=2),
        end_at=now + timedelta(days=5),
        is_eligible=True,
        items_json=[
            {"sku": "SKU100", "normal_price": 100000, "channel_normal_price": 100000, "channel_promo_price": 85000},
            {"sku": "SKU200", "normal_price": 150000, "channel_normal_price": 150000, "channel_promo_price": 127500},
        ],
    )
    db_session.add_all([ch, p1, p2, setting, m1, m2, promo])
    await db_session.commit()

    # 1. Disabled by default -> no SHOPEE promo mapping created
    res_off = await promotion_sync_service.sync_promotion(db_session, "KM_MALL_01", dry_run=True)
    assert res_off["results"] == []

    # 2. Enable shopee_mall_enabled -> Dry-Run skips conflicting SKU200 and plans SKU100
    await promotion_sync_service.update_settings(db_session, shopee_mall_enabled=True, updated_by="tester")
    with (
        patch.object(shopee_mall_client, "hydrate_from_db", AsyncMock()),
        patch.object(shopee_mall_client, "has_valid_token", return_value=False),
    ):
        res_dry = await promotion_sync_service.sync_promotion(db_session, "KM_MALL_01", dry_run=True, channel_codes=["SHOPEE"])
    assert len(res_dry["results"]) == 1
    assert res_dry["results"][0]["status"] == "DRY_RUN"
    assert res_dry["results"][0]["applied_skus"] == ["SKU100"]

    # 3. Live sync -> add_discount + add_discount_item, then stop -> end_discount
    add_disc = AsyncMock(return_value={"response": {"discount_id": 889900}})
    add_item = AsyncMock(return_value={"response": {"failure_list": []}})
    end_disc = AsyncMock(return_value={"response": {"discount_id": 889900}})
    with (
        patch.object(shopee_mall_client, "hydrate_from_db", AsyncMock()),
        patch.object(shopee_mall_client, "has_valid_token", return_value=True),
        patch.object(shopee_mall_client, "get_discount_list", AsyncMock(return_value={"response": {"discount_list": []}})),
        patch.object(shopee_mall_client, "add_discount", add_disc),
        patch.object(shopee_mall_client, "add_discount_item", add_item),
        patch.object(shopee_mall_client, "end_discount", end_disc),
    ):
        res_live = await promotion_sync_service.sync_promotion(db_session, "KM_MALL_01", dry_run=False, channel_codes=["SHOPEE"])
        assert res_live["results"][0]["discount_id"] == "889900"
        assert add_disc.await_count == 1
        assert add_item.await_count == 1

        stop_res = await promotion_sync_service.stop_promotion_on_channels(db_session, "KM_MALL_01", channel_code="SHOPEE")
        assert stop_res["stopped_count"] == 1
        assert end_disc.await_count == 1


@pytest.mark.asyncio
async def test_system_health_and_daily_audit_report_shopee_mall(db_session: AsyncSession):
    db_session.add_all([
        ShopeeSyncSetting(id="default", shop_id="555111"),
        ShopeeItemMapping(shop_id="555111", item_id=1, model_id=0, matched_sku="SKU1", last_sync_status="FAILED", last_sync_error="Err"),
    ])
    await db_session.commit()

    # System Health surfaces dedicated Shopee Mall component without changing 5 core workers
    health = await error_service.get_system_health(db_session)
    comp_map = {c.name: c for c in health.components}
    assert "Background Sync Workers" in comp_map
    assert "Shopee Mall API (SHOPEE)" in comp_map

    # Daily audit snapshot & finding builder
    snap = await DailyAnomalyAuditService._snapshot_shopee_mall_health(db_session)
    assert snap["has_setting"] is True
    assert snap["total_mappings"] == 1
    assert snap["failed_count"] == 1
    finding = DailyAnomalyAuditService._build_shopee_mall_finding(snap)
    assert finding["check_code"] == "SHOPEE_MALL_SYNC_HEALTH"
    assert finding["module"] == "SHOPEE"
