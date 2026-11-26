from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user, get_db
from app.core.config import Settings
from app.core.database import Base
from app.main import app
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.order import OrderItem, UnifiedOrder, UnifiedOrderStatus
from app.models.product import Category, Product
from app.models.store import Store, StoreChannelMapping
from app.models.user import User, UserRole
from app.modules.grabmart.adapter import GrabMartChannelAdapter, _parse_grab_iso_datetime
from app.modules.grabmart.service import GrabMartClient, grabmart_client
from app.services.grabmart_sync_worker import GrabMartSyncWorker
from app.services.order_service import OrderService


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
async def test_get_orders_by_ids_repeats_query_params_and_batches():
    client = GrabMartClient()
    called_params = []

    async def fake_call_api(method, endpoint, body=None, params=None):
        called_params.append((method, endpoint, params))
        ids = [v for k, v in params if k == "orderIDs"]
        return {"orders": [{"orderID": oid, "orderState": "DELIVERED"} for oid in ids]}

    client.call_api = fake_call_api  # type: ignore[method-assign]

    order_ids = [f"ORD-{i}" for i in range(12)] + ["ORD-0", "  ", "ORD-5"]
    res = await client.get_orders_by_ids("5-C4CBEVB1TJLWRX", order_ids)

    assert len(called_params) == 2
    assert called_params[0][0] == "GET"
    assert called_params[0][1] == "/partner/v1/orders"
    assert isinstance(called_params[0][2], list)
    assert called_params[0][2][0] == ("merchantID", "5-C4CBEVB1TJLWRX")
    assert len([k for k, _ in called_params[0][2] if k == "orderIDs"]) == 10
    assert len([k for k, _ in called_params[1][2] if k == "orderIDs"]) == 2
    assert [o["orderID"] for o in res] == [f"ORD-{i}" for i in range(12)]


def test_parse_grab_iso_datetime_handles_nanoseconds_and_invalid():
    dt9 = _parse_grab_iso_datetime("2026-11-10T03:50:02.241244877Z")
    assert dt9 == datetime(2026, 11, 10, 3, 50, 2, 241244, tzinfo=timezone.utc)

    dt8 = _parse_grab_iso_datetime("2026-11-20T10:44:46.08313951Z")
    assert dt8 == datetime(2026, 11, 20, 10, 44, 46, 83139, tzinfo=timezone.utc)

    assert _parse_grab_iso_datetime(None) is None
    assert _parse_grab_iso_datetime("") is None
    assert _parse_grab_iso_datetime("invalid-ts") is None


@pytest.mark.asyncio
async def test_reconcile_stale_orders_updates_terminal_states_and_preserves_timestamps(db_session: AsyncSession):
    now_utc = datetime.now(timezone.utc)
    hist_created = datetime(2026, 11, 10, 2, 30, 0, tzinfo=timezone.utc)

    store = Store(id="st-10005", code="10005", name="Nam An Mai Chí Thọ", is_active=True)
    channel = Channel(id="ch-grab", code="GRAB", name="GrabMart", is_active=True)
    cat = Category(id="cat-1", code="PANTRY", name="Đồ khô", sequence=1)
    prod = Product(
        id="prod-1",
        sku="SKU-RECON-1",
        name="Sữa Tươi Test",
        unit="Hộp",
        base_price=45000.0,
        category_id=cat.id,
        is_active=True,
    )
    inv = StoreInventory(
        id="inv-1",
        store_id=store.id,
        product_id=prod.id,
        sku="SKU-RECON-1",
        total_stock=10.0,
        reserved_stock=2.0,
        available_stock=8.0,
        safety_stock=0.0,
        is_out_of_stock=False,
    )
    mapping = StoreChannelMapping(
        id="map-10005",
        store_id=store.id,
        channel_id=channel.id,
        partner_store_id="5-C4CBEVB1TJLWRX",
        is_active=True,
    )
    db_session.add_all([store, channel, cat, prod, inv, mapping])

    # 1. Stale PICKED_UP -> should reconcile to DELIVERED keeping Nov 10 completeTime
    ord_delivered = UnifiedOrder(
        id="ord-deliv",
        order_code="NAM-GM-20261110-L643A2",
        channel_id=channel.id,
        store_id=store.id,
        channel_order_id="001413199438-C8LCTBADL643A2",
        display_order_id="GM-227",
        status=UnifiedOrderStatus.PICKED_UP,
        stock_reservation_status="CONSUMED",
        total_amount=90000.0,
        order_time=hist_created,
        picked_up_at=datetime(2026, 11, 10, 3, 10, 0, tzinfo=timezone.utc),
        raw_payload={"merchantID": "5-C4CBEVB1TJLWRX"},
        created_at=hist_created,
    )
    # 2. Stale ACCEPTED with virtual stock reserved -> should reconcile to CANCELLED & release stock
    ord_cancelled = UnifiedOrder(
        id="ord-cancel",
        order_code="NAM-GM-20261110-CAN001",
        channel_id=channel.id,
        store_id=store.id,
        channel_order_id="001413199439-CANCEL",
        display_order_id="GM-228",
        status=UnifiedOrderStatus.ACCEPTED,
        stock_reservation_status="RESERVED",
        total_amount=90000.0,
        order_time=hist_created,
        raw_payload={"merchantID": "5-C4CBEVB1TJLWRX"},
        created_at=hist_created,
    )
    # 3. Stale ACCEPTED whose Grab state is DRIVER_ALLOCATED -> unchanged
    ord_unchanged = UnifiedOrder(
        id="ord-unchanged",
        order_code="NAM-GM-20261110-DRV001",
        channel_id=channel.id,
        store_id=store.id,
        channel_order_id="001413199440-DRIVER",
        display_order_id="GM-229",
        status=UnifiedOrderStatus.ACCEPTED,
        stock_reservation_status="RESERVED",
        total_amount=45000.0,
        order_time=hist_created,
        raw_payload={"merchantID": "5-C4CBEVB1TJLWRX"},
        created_at=hist_created,
    )
    # 4. Young ACCEPTED (2 min ago) -> skipped due to min_age_minutes=15
    ord_young = UnifiedOrder(
        id="ord-young",
        order_code="NAM-GM-TODAY-YOUNG1",
        channel_id=channel.id,
        store_id=store.id,
        channel_order_id="001413199441-YOUNG",
        display_order_id="GM-230",
        status=UnifiedOrderStatus.ACCEPTED,
        stock_reservation_status="NONE",
        total_amount=45000.0,
        order_time=now_utc - timedelta(minutes=2),
        raw_payload={"merchantID": "5-C4CBEVB1TJLWRX"},
        created_at=now_utc - timedelta(minutes=2),
    )
    cancel_item = OrderItem(
        id="oi-cancel-1",
        order_id=ord_cancelled.id,
        product_id=prod.id,
        sku="SKU-RECON-1",
        item_name="Sữa Tươi Test",
        quantity=2,
        unit_price=45000.0,
        total_price=90000.0,
    )
    db_session.add_all([ord_delivered, ord_cancelled, ord_unchanged, ord_young, cancel_item])
    await db_session.commit()

    grab_mock_orders = [
        {
            "orderID": "001413199438-C8LCTBADL643A2",
            "merchantID": "5-C4CBEVB1TJLWRX",
            "orderState": "DELIVERED",
            "completeTime": "2026-11-10T03:50:02.241244877Z",
        },
        {
            "orderID": "001413199439-CANCEL",
            "merchantID": "5-C4CBEVB1TJLWRX",
            "orderState": "CANCELLED",
        },
        {
            "orderID": "001413199440-DRIVER",
            "merchantID": "5-C4CBEVB1TJLWRX",
            "orderState": "DRIVER_ALLOCATED",
        },
    ]

    adapter = GrabMartChannelAdapter()
    with patch.object(
        grabmart_client,
        "get_orders_by_ids",
        new=AsyncMock(return_value=grab_mock_orders),
    ) as mock_batch:
        summary = await adapter.reconcile_stale_orders(db=db_session, min_age_minutes=15, limit=100)

    mock_batch.assert_awaited_once()
    called_ids = mock_batch.await_args.kwargs["order_ids"]
    assert "001413199441-YOUNG" not in called_ids
    assert set(called_ids) == {
        "001413199438-C8LCTBADL643A2",
        "001413199439-CANCEL",
        "001413199440-DRIVER",
    }

    assert summary["checked"] == 3
    assert summary["updated"] == 2
    assert summary["unchanged"] == 1
    assert summary["errors"] == []

    refreshed_deliv = await db_session.get(UnifiedOrder, "ord-deliv")
    assert refreshed_deliv.status == UnifiedOrderStatus.DELIVERED
    assert refreshed_deliv.completed_at.replace(tzinfo=timezone.utc) == datetime(
        2026, 11, 10, 3, 50, 2, 241244, tzinfo=timezone.utc
    )

    refreshed_cancel = await db_session.get(UnifiedOrder, "ord-cancel")
    assert refreshed_cancel.status == UnifiedOrderStatus.CANCELLED
    assert refreshed_cancel.cancelled_by == "GRABMART_RECONCILER"
    assert refreshed_cancel.stock_reservation_status == "RELEASED"

    refreshed_inv = (
        await db_session.execute(select(StoreInventory).where(StoreInventory.id == "inv-1"))
    ).scalar_one()
    assert float(refreshed_inv.reserved_stock) == 0.0
    assert float(refreshed_inv.available_stock) == 10.0

    # Historical Nov 10 completion must NOT inflate today's delivered count
    kpi = await OrderService.get_order_summary(store_id=store.id, db=db_session)
    assert kpi["delivered_today_count"] == 0


@pytest.mark.asyncio
async def test_grabmart_sync_worker_skips_and_runs_cleanly():
    worker = GrabMartSyncWorker()

    disabled_settings = Settings(
        ENVIRONMENT="production",
        GRABMART_ENABLED=True,
        GRABMART_RECONCILE_ENABLED=False,
    )
    with patch("app.services.grabmart_sync_worker.get_settings", return_value=disabled_settings):
        res_disabled = await worker.reconcile_once()
    assert res_disabled == {"success": True, "skipped": True, "reason": "grabmart_reconcile_disabled"}

    enabled_settings = Settings(
        ENVIRONMENT="production",
        GRABMART_ENABLED=True,
        GRABMART_RECONCILE_ENABLED=True,
        GRABMART_RECONCILE_MIN_AGE_MINUTES=15,
    )
    with patch("app.services.grabmart_sync_worker.get_settings", return_value=enabled_settings):
        with patch.object(GrabMartClient, "is_configured", False):
            res_unconf = await worker.reconcile_once()
    assert res_unconf == {"success": True, "skipped": True, "reason": "grabmart_not_configured"}

    # Advisory lock busy path (simulated PG dialect)
    busy_session = MagicMock()
    busy_session.bind = MagicMock()
    busy_session.bind.dialect = MagicMock()
    busy_session.bind.dialect.name = "postgresql"
    busy_lock_res = MagicMock()
    busy_lock_res.scalar.return_value = False
    busy_session.execute = AsyncMock(return_value=busy_lock_res)

    class _BusyCM:
        async def __aenter__(self):
            return busy_session

        async def __aexit__(self, exc_type, exc, tb):
            return False

    with patch("app.services.grabmart_sync_worker.get_settings", return_value=enabled_settings):
        with patch.object(GrabMartClient, "is_configured", True):
            with patch("app.services.grabmart_sync_worker.AsyncSessionLocal", return_value=_BusyCM()):
                res_busy = await worker.reconcile_once()
    assert res_busy == {"success": True, "skipped": True, "reason": "advisory_lock_busy"}

    # Successful cycle recording last_summary
    ok_session = MagicMock()
    ok_session.bind = None
    ok_session.commit = AsyncMock()
    ok_session.rollback = AsyncMock()

    class _OkCM:
        async def __aenter__(self):
            return ok_session

        async def __aexit__(self, exc_type, exc, tb):
            return False

    expected_reconcile = {"checked": 3, "updated": 2, "unchanged": 1, "errors": [], "details": []}
    with patch("app.services.grabmart_sync_worker.get_settings", return_value=enabled_settings):
        with patch.object(GrabMartClient, "is_configured", True):
            with patch("app.services.grabmart_sync_worker.AsyncSessionLocal", return_value=_OkCM()):
                with patch(
                    "app.services.grabmart_sync_worker.GrabMartChannelAdapter.reconcile_stale_orders",
                    new=AsyncMock(return_value=expected_reconcile),
                ) as mock_reconcile:
                    res_ok = await worker.reconcile_once()

    mock_reconcile.assert_awaited_once_with(db=ok_session, min_age_minutes=15, limit=100)
    assert res_ok == {"success": True, **expected_reconcile}
    assert worker.last_summary == res_ok
    assert worker.last_error is None


@pytest.mark.asyncio
async def test_reconcile_endpoint_rbac_and_store_scoping(db_session: AsyncSession):
    read_only_user = User(
        id="u-ro",
        username="viewer",
        email="viewer@naman.com",
        role=UserRole.READ_ONLY.value,
        is_active=True,
        is_superuser=False,
    )
    branch_manager = User(
        id="u-mgr-10005",
        username="mgr_10005",
        email="mgr@naman.com",
        role=UserRole.STORE_MANAGER.value,
        store_id="st-10005",
        is_active=True,
        is_superuser=False,
    )
    hq_manager = User(
        id="u-hq",
        username="hq_mgr",
        email="hq@naman.com",
        role=UserRole.STORE_MANAGER.value,
        store_id=None,
        is_active=True,
        is_superuser=False,
    )

    prev_overrides = dict(app.dependency_overrides)

    async def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # READ_ONLY blocked -> 403
            app.dependency_overrides[get_current_user] = lambda: read_only_user
            res_ro = await ac.post("/api/v1/grabmart/orders/reconcile")
            assert res_ro.status_code == 403

            # Branch STORE_MANAGER scoped to own store_id
            app.dependency_overrides[get_current_user] = lambda: branch_manager
            with patch(
                "app.modules.grabmart.router.adapter.reconcile_stale_orders",
                new=AsyncMock(return_value={"checked": 2, "updated": 1, "unchanged": 1, "errors": [], "details": []}),
            ) as mock_branch_rec:
                res_mgr = await ac.post("/api/v1/grabmart/orders/reconcile?min_age_minutes=30&limit=50")
                assert res_mgr.status_code == 200
                assert res_mgr.json()["success"] is True
                mock_branch_rec.assert_awaited_once()
                assert mock_branch_rec.await_args.kwargs["store_id"] == "st-10005"
                assert mock_branch_rec.await_args.kwargs["min_age_minutes"] == 30
                assert mock_branch_rec.await_args.kwargs["limit"] == 50

            # Branch STORE_MANAGER cannot force another store_id
            res_cross = await ac.post("/api/v1/grabmart/orders/reconcile?store_id=st-99999")
            assert res_cross.status_code == 403

            # Head-office STORE_MANAGER runs chain-wide (store_id=None)
            app.dependency_overrides[get_current_user] = lambda: hq_manager
            with patch(
                "app.modules.grabmart.router.adapter.reconcile_stale_orders",
                new=AsyncMock(return_value={"checked": 9, "updated": 9, "unchanged": 0, "errors": [], "details": []}),
            ) as mock_hq_rec:
                res_hq = await ac.post("/api/v1/grabmart/orders/reconcile")
                assert res_hq.status_code == 200
                assert res_hq.json()["data"]["updated"] == 9
                assert mock_hq_rec.await_args.kwargs["store_id"] is None
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev_overrides)
