import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.core.database as db_module
import app.services.poppies_channel_push as push_module
from app.core.database import Base, get_db, get_optional_db
from app.models.channel import Channel
from app.models.order import UnifiedOrderStatus
from app.models.product import ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.modules.grabmart.adapter import (
    GrabMartChannelAdapter,
    _store_menu_cache,
    _store_menu_cache_ts,
    clear_menu_notify_cooldown,
)
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.services.channel_registry import channel_registry
from app.services.poppies_service import PoppiesMasterDataSyncService


async def _setup_sqlite():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, session_local


@pytest.mark.asyncio
async def test_poppies_matching_report_uses_sql_aggregate_counts():
    """Verify matching report aggregates override & blocked counts via SQL without loading full ORM rows."""
    engine, session_local = await _setup_sqlite()
    try:
        async with session_local() as db:
            grab_ch = Channel(id="ch-grab", code="GRAB", name="GrabMart", is_active=True)
            p1 = Product(id="p-1", sku="SKU-1", name="SP 1", base_price=10000.0, is_active=True)
            p2 = Product(id="p-2", sku="SKU-2", name="SP 2", base_price=20000.0, is_active=True)
            p3 = Product(id="p-3", sku="SKU-3", name="SP 3", base_price=30000.0, is_active=True)
            m1 = ChannelProductMapping(id="m-1", product_id="p-1", channel_id="ch-grab", custom_price=15000.0, is_enabled=True)
            m2 = ChannelProductMapping(id="m-2", product_id="p-2", channel_id="ch-grab", custom_price=None, is_enabled=False)
            m3 = ChannelProductMapping(id="m-3", product_id="p-3", channel_id="ch-grab", custom_price=25000.0, is_enabled=False)
            db.add_all([grab_ch, p1, p2, p3, m1, m2, m3])
            await db.commit()

            svc = PoppiesMasterDataSyncService()
            fake_poppies = {
                "source": "poppies_live",
                "channels": [
                    {
                        "channel_code": "GRAB_MART",
                        "channel_name": "GrabMart",
                        "is_active": True,
                        "has_partner_pricing": True,
                    }
                ],
            }
            report = await svc.get_poppies_channel_matching_report(
                db=db, preloaded_poppies=fake_poppies
            )
            assert report["total_local_products"] == 3
            assert len(report["channels"]) == 1
            grab_row = report["channels"][0]
            assert grab_row["channel_code"] == "GRAB"
            assert grab_row["custom_price_skus_count"] == 2
            assert grab_row["blocked_skus_count"] == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_channel_name_webhook_defers_and_coalesces_menu_sync():
    """Verify burst CHANNEL_NAME_UPDATED webhooks evict cache at once and coalesce into 1 debounced sync."""
    engine, session_local = await _setup_sqlite()
    if not channel_registry.get("GRABMART"):
        channel_registry.register(GrabMartChannelAdapter())
    grab_adp = channel_registry.get("GRABMART")

    try:
        async with session_local() as db:
            grab_ch = Channel(id="ch-grab", code="GRAB", name="GrabMart", is_active=True)
            store = Store(id="st-1", code="10001", name="Thảo Điền", is_active=True)
            scm = StoreChannelMapping(
                id="scm-1",
                store_id="st-1",
                channel_id="ch-grab",
                partner_store_id="10001",
                is_active=True,
            )
            prods = [
                Product(id=f"p-{i}", sku=f"SKU-{i}", name=f"SP {i}", base_price=50000.0, is_active=True)
                for i in range(5)
            ]
            db.add_all([grab_ch, store, scm, *prods])
            await db.commit()

            _store_menu_cache["10001"] = {"stale": True}
            _store_menu_cache["5-C4AWPFN3T4AUSA"] = {"stale": True}
            _store_menu_cache_ts["10001"] = 9999999999.0

            svc = PoppiesMasterDataSyncService()
            svc.client = MagicMock()

            with (
                patch.object(push_module, "MENU_SYNC_DEBOUNCE_SECONDS", 0.2),
                patch.object(
                    push_module,
                    "propagate_channel_menu_to_external_channel",
                    new_callable=AsyncMock,
                    return_value=[{"success": True}],
                ) as mock_prop_menu,
            ):
                for i in range(5):
                    res = await svc.process_price_change_webhook(
                        db=db,
                        event_id_header=f"evt-burst-{i}",
                        payload={
                            "event_type": "CHANNEL_NAME_UPDATED",
                            "channel_code": "GRAB_MART",
                            "sku": f"SKU-{i}",
                            "custom_name_vi": f"Custom {i}",
                            "action": "UPDATE",
                        },
                    )
                    assert res["success"] is True
                    assert res["external_channel_sync"][0]["deferred"] is True

                assert "10001" not in _store_menu_cache
                assert "5-C4AWPFN3T4AUSA" not in _store_menu_cache
                assert mock_prop_menu.await_count == 0

                await asyncio.sleep(0.65)
                assert mock_prop_menu.await_count == 1
                call_kwargs = mock_prop_menu.await_args.kwargs
                assert call_kwargs["raw_channel_code"] == "GRAB"
                assert call_kwargs["use_isolated_sessions"] is True
    finally:
        await push_module.cancel_pending_debounced_menu_syncs()
        if grab_adp is not None:
            grab_adp.invalidate_cached_menu("10001", "5-C4AWPFN3T4AUSA")
        await engine.dispose()


@pytest.mark.asyncio
async def test_grabmart_sync_menu_respects_409_cooldown_and_logs_timeout_type():
    """Verify GrabMart 409 enters per-outlet cooldown and TimeoutError logs non-empty exception name."""
    adapter = GrabMartChannelAdapter()
    clear_menu_notify_cooldown()
    fake_menu = {
        "categories": [
            {"subCategories": [{"items": [{"id": "SKU-1"}]}]}
        ]
    }
    mock_db = AsyncMock()
    mock_db.rollback = AsyncMock()

    try:
        with (
            patch("app.modules.grabmart.adapter.channel_service.is_feature_enabled", AsyncMock(return_value=True)),
            patch.object(adapter, "build_catalog_menu", AsyncMock(return_value=fake_menu)),
            patch(
                "app.modules.grabmart.adapter.grabmart_client.notify_menu_update",
                AsyncMock(side_effect=RuntimeError("409 Conflict: sync menu too frequently, retry after 310 seconds")),
            ) as mock_notify,
        ):
            res1 = await adapter.sync_menu("st-1", "10001", mock_db)
            assert res1.success is True
            assert mock_notify.await_count == 1

            res2 = await adapter.sync_menu("st-1", "10001", mock_db)
            assert res2.success is True
            assert mock_notify.await_count == 1
            assert res2.details["notification_response"]["status"] == "cooldown_skipped"
            assert res2.details["notification_response"]["retry_after_seconds"] >= 1

        with (
            patch("app.modules.grabmart.adapter.channel_service.is_feature_enabled", AsyncMock(return_value=True)),
            patch.object(adapter, "build_catalog_menu", AsyncMock(side_effect=TimeoutError())),
            patch("app.modules.grabmart.adapter.error_service.log_error", AsyncMock()) as mock_err,
        ):
            res3 = await adapter.sync_menu("st-1", "10001", mock_db)
            assert res3.success is False
            assert "TimeoutError" in res3.message
            assert mock_err.await_count == 1
            assert "TimeoutError" in mock_err.await_args.kwargs["message"]
    finally:
        clear_menu_notify_cooldown()


@pytest.mark.asyncio
async def test_shopeemart_ready_package_already_shipped_is_idempotent():
    """Verify logistics.package_already_shipped on READY returns True without logging an operational error."""
    adapter = ShopeeMartChannelAdapter()
    mock_db = AsyncMock()

    with (
        patch(
            "app.modules.shopeemart.adapter.shopeemart_client.ship_order",
            AsyncMock(
                side_effect=RuntimeError(
                    "ShopeeMart Error [ logistics.package_already_shipped]: This parcel has already been shipped."
                )
            ),
        ),
        patch.object(adapter, "_record_operational_error", AsyncMock()) as mock_rec,
    ):
        ok = await adapter.update_order_status(
            channel_order_id="261130MCYT40VM",
            partner_store_id="1925850299",
            new_status=UnifiedOrderStatus.READY,
            db=mock_db,
        )
        assert ok is True
        assert mock_rec.await_count == 0

    from app.modules.shopeemart.adapter import clear_ship_order_dedup_cache

    clear_ship_order_dedup_cache("261130MCYT40VM")

    with (
        patch(
            "app.modules.shopeemart.adapter.shopeemart_client.ship_order",
            AsyncMock(side_effect=RuntimeError("ShopeeMart Error [logistics.invalid_state]: broken")),
        ),
        patch.object(adapter, "_record_operational_error", AsyncMock()) as mock_rec_err,
    ):
        failed = await adapter.update_order_status(
            channel_order_id="261130MCYT40VM",
            partner_store_id="1925850299",
            new_status=UnifiedOrderStatus.READY,
            db=mock_db,
        )
        assert failed is False
        assert mock_rec_err.await_count == 1


@pytest.mark.asyncio
async def test_shopeemart_handle_order_webhook_rolls_back_on_error():
    """Verify handle_order_webhook rolls back caller session on failure so polling loops do not hit PendingRollbackError."""
    engine, session_local = await _setup_sqlite()
    adapter = ShopeeMartChannelAdapter()
    try:
        async with session_local() as db:
            payload = json.dumps({
                "shop_id": "1925850296",
                "data": {"order_sn": "261130TEST01", "status": "READY_TO_SHIP"},
            }).encode("utf-8")

            with (
                patch(
                    "app.modules.shopeemart.adapter.OrderService.create_or_get_inbound_order",
                    AsyncMock(side_effect=RuntimeError("Simulated failure")),
                ),
                patch.object(adapter, "_record_operational_error", AsyncMock()),
                patch.object(db, "rollback", wraps=db.rollback) as mock_rb,
            ):
                res = await adapter.handle_order_webhook({}, payload, db)
                assert res["code"] == 500
                assert mock_rb.await_count >= 1

            # Caller session remains usable for subsequent queries
            stores = (await db.execute(select(Store))).scalars().all()
            assert stores == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_get_db_skips_commit_on_inactive_or_closed_transaction():
    """Verify get_db and get_optional_db roll back instead of committing when transaction is inactive."""
    for dep_fn in (get_db, get_optional_db):
        fake_session = MagicMock()
        fake_session.in_transaction.return_value = True
        fake_session.is_active = False
        fake_session.commit = AsyncMock()
        fake_session.rollback = AsyncMock()
        fake_session.close = AsyncMock()

        fake_ctx = MagicMock()
        fake_ctx.__aenter__ = AsyncMock(return_value=fake_session)
        fake_ctx.__aexit__ = AsyncMock(return_value=False)

        with patch.object(db_module, "AsyncSessionLocal", return_value=fake_ctx if dep_fn is get_db else fake_session):
            gen = dep_fn()
            yielded = await anext(gen)
            assert yielded is fake_session
            with pytest.raises(StopAsyncIteration):
                await anext(gen)

        assert fake_session.commit.await_count == 0
        assert fake_session.rollback.await_count == 1
        assert fake_session.close.await_count == 1


@pytest.mark.asyncio
async def test_dispatch_stock_to_channels_commits_and_isolates_postgres_sessions():
    """
    Verify InventoryService.dispatch_stock_to_channels releases the caller's Postgres
    read transaction BEFORE external channel HTTP calls and runs each adapter in an
    isolated AsyncSessionLocal session so FastAPI get_db() never hits asyncpg InterfaceError.
    """
    from sqlalchemy.ext.asyncio import AsyncEngine
    from app.schemas.sync import SyncResult
    from app.services.inventory_service import InventoryService

    fake_engine = MagicMock(spec=AsyncEngine)
    fake_engine.dialect = MagicMock()
    fake_engine.dialect.name = "postgresql"

    fake_channel = MagicMock()
    fake_channel.code = "SHOPEEFOOD"
    fake_mapping = MagicMock()
    fake_mapping.channel = fake_channel
    fake_mapping.partner_store_id = "10001"

    fake_mappings_res = MagicMock()
    fake_mappings_res.scalars.return_value.all.return_value = [fake_mapping]

    caller_db = MagicMock()
    caller_db.bind = fake_engine
    caller_db.in_transaction.return_value = True
    caller_db.execute = AsyncMock(return_value=fake_mappings_res)
    caller_db.commit = AsyncMock()

    isolated_db = MagicMock()
    isolated_db.close = AsyncMock()

    seen_dbs = []

    async def _fake_sync_inventory(**kwargs):
        # Caller's read transaction MUST already have been committed before HTTP push starts
        assert caller_db.commit.await_count == 1
        seen_dbs.append(kwargs["db"])
        return SyncResult(
            channel_code="SHOPEEFOOD",
            store_id=kwargs["store_id"],
            sync_type="STOCK",
            success=True,
            total_synced=1,
            message="ok",
        )

    fake_adapter = MagicMock()
    fake_adapter.sync_inventory = AsyncMock(side_effect=_fake_sync_inventory)

    with (
        patch("app.services.inventory_service.AsyncSessionLocal", return_value=isolated_db),
        patch("app.services.inventory_service.channel_registry.get", return_value=fake_adapter),
    ):
        results = await InventoryService.dispatch_stock_to_channels(
            store_id="store-1",
            stock_items=[{"sku": "290000129000", "available_stock": 5, "is_out_of_stock": False}],
            db=caller_db,
        )

    assert len(results) == 1
    assert results[0].success is True
    assert seen_dbs == [isolated_db]
    assert caller_db.commit.await_count == 1
    assert isolated_db.close.await_count == 1
