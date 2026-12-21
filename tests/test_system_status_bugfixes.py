"""Regression tests for all `/system-status` production bugfixes."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity, ErrorStatus, OperationalErrorLog
from app.models.order import UnifiedOrderStatus
from app.models.product import ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.modules.shopeemart.service import ShopeeMartAPIError, shopeemart_client
from app.schemas.order import OrderStatusUpdateSchema
from app.services.daily_audit_worker import DailyAuditWorker
from app.services.grabmart_sync_worker import GrabMartSyncWorker
from app.services.order_service import OrderService
from app.services.poppies_channel_push import (
    _safe_execute,
    apply_channel_governance_to_stock_items,
)


@pytest_asyncio.fixture
async def bugfix_db():
    """Isolated in-memory SQLite async engine for incident bugfix verification."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_order_ingested_picked_up_or_delivered_does_not_reserve_stock(bugfix_db):
    """Orders created directly in PICKED_UP/DELIVERED must NOT reserve virtual stock that cannot be released."""
    async with bugfix_db() as db:
        st = Store(id="st-1", code="10006", name="Nam An", is_active=True)
        ch = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True)
        prod = Product(id="p-1", sku="290001922000", name="Món Test", base_price=50000.0, conversion_rate=1.0, is_active=True)
        db.add_all([st, ch, prod])
        await db.flush()
        db.add(StoreChannelMapping(id="scm-1", store_id="st-1", channel_id="ch-sm", partner_store_id="1925850296", is_active=True))
        db.add(StoreInventory(id="inv-1", store_id="st-1", product_id="p-1", sku="290001922000", total_stock=10.0, reserved_stock=0.0, available_stock=10.0, is_out_of_stock=False))
        await db.commit()

        o_picked, created_1 = await OrderService.create_or_get_inbound_order(
            channel_code="SHOPEEMART",
            partner_store_id="1925850296",
            channel_order_id="2612020VWPUS",
            order_data={"initial_status": UnifiedOrderStatus.PICKED_UP, "total_amount": 50000.0},
            items_data=[{"sku": "290001922000", "item_name": "Món Test", "quantity": 4, "unit_price": 50000.0, "total_price": 200000.0}],
            db=db,
        )
        o_deliv, created_2 = await OrderService.create_or_get_inbound_order(
            channel_code="SHOPEEMART",
            partner_store_id="1925850296",
            channel_order_id="261202DELIV1",
            order_data={"initial_status": UnifiedOrderStatus.DELIVERED, "total_amount": 50000.0},
            items_data=[{"sku": "290001922000", "item_name": "Món Test", "quantity": 2, "unit_price": 50000.0, "total_price": 100000.0}],
            db=db,
        )
        await db.commit()

        assert created_1 is True and created_2 is True
        assert o_picked.stock_reservation_status == "NONE"
        assert o_deliv.stock_reservation_status == "NONE"
        inv = (await db.execute(select(StoreInventory).where(StoreInventory.id == "inv-1"))).scalar_one()
        assert float(inv.reserved_stock) == 0.0
        assert float(inv.available_stock) == 10.0


@pytest.mark.asyncio
async def test_picked_up_to_delivered_releases_legacy_stuck_reserved_stock(bugfix_db):
    """Transitioning PICKED_UP -> DELIVERED must still release legacy orders stuck with stock_reservation_status=RESERVED."""
    async with bugfix_db() as db:
        st = Store(id="st-1", code="10006", name="Nam An", is_active=True)
        ch = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood", is_active=True)
        prod = Product(id="p-1", sku="290001922000", name="Món Test", base_price=50000.0, conversion_rate=1.0, is_active=True)
        db.add_all([st, ch, prod])
        await db.flush()
        db.add(StoreChannelMapping(id="scm-1", store_id="st-1", channel_id="ch-sf", partner_store_id="10006", is_active=True))
        db.add(StoreInventory(id="inv-1", store_id="st-1", product_id="p-1", sku="290001922000", total_stock=10.0, reserved_stock=4.0, available_stock=6.0, is_out_of_stock=False))
        await db.flush()

        # Simulate legacy order that was picked up while still marked RESERVED
        from app.models.order import OrderItem, UnifiedOrder
        ord_obj = UnifiedOrder(
            id="ord-legacy",
            order_code="NAM-SF-LEGACY-1",
            channel_id="ch-sf",
            store_id="st-1",
            channel_order_id="SF-LEG-1",
            status=UnifiedOrderStatus.PICKED_UP,
            stock_reservation_status="RESERVED",
            order_time=datetime.now(timezone.utc),
        )
        db.add(ord_obj)
        db.add(OrderItem(id="oi-1", order_id="ord-legacy", product_id="p-1", sku="290001922000", item_name="Món Test", quantity=4, unit_price=50000.0, total_price=200000.0))
        await db.commit()

        updated = await OrderService.update_order_status(
            order_id="ord-legacy",
            update_data=OrderStatusUpdateSchema(new_status=UnifiedOrderStatus.DELIVERED, changed_by="TEST"),
            db=db,
            sync_to_channel=False,
        )
        await db.commit()

        assert updated.stock_reservation_status == "CONSUMED"
        inv = (await db.execute(select(StoreInventory).where(StoreInventory.id == "inv-1"))).scalar_one()
        assert float(inv.reserved_stock) == 0.0
        assert float(inv.available_stock) == 10.0


@pytest.mark.asyncio
async def test_shopeemart_ship_order_not_ready_idempotent_when_already_processed():
    """Pre-flight get_order_detail blocks ship_order for PROCESSED+/TO_CONFIRM_RECEIVE (returns True) and UNPAID (returns False) without calling ship_order."""
    from app.modules.shopeemart.adapter import clear_ship_order_dedup_cache

    clear_ship_order_dedup_cache()
    adapter = ShopeeMartChannelAdapter()
    ship_err = ShopeeMartAPIError("ShopeeMart Error [logistics.ship_order_not_ready_to_ship]: Package is not ready to ship")

    # 1. Live status is TO_CONFIRM_RECEIVE -> pre-flight skips ship_order, returns idempotent True, no error logged
    with (
        patch.object(shopeemart_client, "ship_order", AsyncMock(side_effect=ship_err)) as mock_ship1,
        patch.object(
            shopeemart_client,
            "get_order_detail",
            AsyncMock(return_value={"response": {"order_list": [{"order_sn": "261203U1NKXT7Q", "order_status": "TO_CONFIRM_RECEIVE"}]}}),
        ),
        patch.object(adapter, "_record_operational_error", AsyncMock()) as mock_err_log,
    ):
        ok = await adapter.update_order_status(
            channel_order_id="261203U1NKXT7Q",
            partner_store_id="1925850293",
            new_status=UnifiedOrderStatus.READY,
            db=AsyncMock(),
        )
        assert ok is True
        mock_ship1.assert_not_awaited()
        mock_err_log.assert_not_awaited()

    # 2. Live status is UNPAID -> pre-flight blocks ship_order (protects >90% API success rate), returns False cleanly
    with (
        patch.object(shopeemart_client, "ship_order", AsyncMock(side_effect=ship_err)) as mock_ship2,
        patch.object(
            shopeemart_client,
            "get_order_detail",
            AsyncMock(return_value={"response": {"order_list": [{"order_sn": "261203UNPAID", "order_status": "UNPAID"}]}}),
        ),
        patch.object(adapter, "_record_operational_error", AsyncMock()) as mock_err_log2,
    ):
        ok2 = await adapter.update_order_status(
            channel_order_id="261203UNPAID",
            partner_store_id="1925850293",
            new_status=UnifiedOrderStatus.READY,
            db=AsyncMock(),
        )
        assert ok2 is False
        mock_ship2.assert_not_awaited()
        mock_err_log2.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_channel_governance_skips_price_anomaly_for_disabled_sku(bugfix_db):
    """Disabled SKUs (e.g. Khay xốp 500đ disabled on ShopeeMart) must be set OOS with no PRICE_ANOMALY_BLOCKED noise."""
    async with bugfix_db() as db:
        ch_sm = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True, config={"has_partner_pricing": True})
        p_tray = Product(id="p-tray", sku="290016058000", name="Khay xốp trắng M12", base_price=500.0, conversion_rate=1.0, is_active=True)
        db.add_all([ch_sm, p_tray])
        await db.flush()
        db.add(ChannelProductMapping(id="cpm-1", product_id="p-tray", channel_id="ch-sm", custom_price=None, is_enabled=False))
        await db.commit()

        governed = await apply_channel_governance_to_stock_items(
            db=db,
            raw_channel_code="SHOPEEMART",
            stock_items=[{"sku": "290016058000", "available_stock": 20, "price": 500.0}],
        )
        assert len(governed) == 1
        assert governed[0]["is_out_of_stock"] is True
        assert governed[0]["available_stock"] == 0
        assert governed[0]["price"] is None
        assert "_price_anomaly" not in governed[0]


@pytest.mark.asyncio
async def test_safe_execute_recovers_from_pending_rollback_error():
    """_safe_execute rolls back and retries once on SQLAlchemy PendingRollbackError / invalid transaction."""
    fake_db = AsyncMock()
    expected_result = object()
    fake_db.execute = AsyncMock(
        side_effect=[
            PendingRollbackError("Can't reconnect until invalid transaction is rolled back"),
            expected_result,
        ]
    )
    res = await _safe_execute(fake_db, "SELECT 1")
    assert res is expected_result
    fake_db.rollback.assert_awaited_once()
    assert fake_db.execute.await_count == 2


@pytest.mark.asyncio
async def test_worker_auto_recovery_runs_on_first_clean_cycle_after_restart():
    """Workers must clear pre-restart OPEN incidents on first clean cycle even when in-memory consecutive_failures == 0."""
    da_worker = DailyAuditWorker()
    assert da_worker.consecutive_failures == 0
    assert da_worker._recovery_checked is False

    with (
        patch(
            "app.services.daily_audit_service.daily_audit_service.run_full_audit",
            AsyncMock(return_value={"success": True, "skipped": False}),
        ),
        patch(
            "app.services.error_service.error_service.report_worker_recovery",
            AsyncMock(),
        ) as mock_rec,
    ):
        await da_worker.run_scheduled_once()
        mock_rec.assert_awaited_once()
        assert da_worker._recovery_checked is True
        await da_worker.run_scheduled_once()
        assert mock_rec.await_count == 1

    gm_worker = GrabMartSyncWorker()
    assert gm_worker._recovery_checked is False
    fake_adapter = AsyncMock()
    fake_adapter.reconcile_stale_orders = AsyncMock(return_value={"checked": 0, "updated": 0, "errors": 0})
    with (
        patch("app.modules.grabmart.service.GrabMartClient.is_configured", True),
        patch("app.services.grabmart_sync_worker.GrabMartChannelAdapter", return_value=fake_adapter),
        patch("app.services.error_service.error_service.report_worker_recovery", AsyncMock()) as mock_gm_rec,
        patch("app.services.grabmart_sync_worker.AsyncSessionLocal") as mock_sess_cls,
    ):
        mock_sess = AsyncMock()
        mock_sess.bind = None
        mock_sess_cls.return_value.__aenter__ = AsyncMock(return_value=mock_sess)
        mock_sess_cls.return_value.__aexit__ = AsyncMock(return_value=False)
        await gm_worker.reconcile_once()
        mock_gm_rec.assert_awaited_once()
        assert gm_worker._recovery_checked is True
