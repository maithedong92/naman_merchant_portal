from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models.inventory import StoreInventory
from app.models.product import Category, Product
from app.models.store import Store
from app.modules.haravan.inventory_sync_service import HaravanInventorySyncService
from app.services.arito_sql_client import AritoSQLError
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


async def _seed_store_and_products(db_session: AsyncSession):
    st = Store(id="st-arito-1", code="10001", name="Thảo Điền", is_active=True)
    cat = Category(id="cat-arito-1", code="DRY", name="Đồ khô", sequence=1)
    p1 = Product(
        id="prod-arito-1",
        sku="SKU-KEEP",
        name="Sản phẩm còn tồn",
        unit="Gói",
        base_price=50000.0,
        conversion_rate=1.0,
        category_id=cat.id,
        is_active=True,
    )
    p2 = Product(
        id="prod-arito-2",
        sku="SKU-SOLD-OUT",
        name="Sản phẩm bán hết",
        unit="Gói",
        base_price=60000.0,
        conversion_rate=1.0,
        category_id=cat.id,
        is_active=True,
    )
    inv1 = StoreInventory(
        id="inv-arito-1",
        store_id=st.id,
        product_id=p1.id,
        sku=p1.sku,
        total_stock=10.0,
        reserved_stock=1.0,
        safety_stock=2.0,
        available_stock=7.0,
        is_out_of_stock=False,
    )
    inv2 = StoreInventory(
        id="inv-arito-2",
        store_id=st.id,
        product_id=p2.id,
        sku=p2.sku,
        total_stock=8.0,
        reserved_stock=0.0,
        safety_stock=2.0,
        available_stock=6.0,
        is_out_of_stock=False,
    )
    db_session.add_all([st, cat, p1, p2, inv1, inv2])
    await db_session.commit()
    return st, p1, p2, inv1, inv2


@pytest.mark.asyncio
async def test_stock_sync_reads_only_arito_and_zeroes_absent_sold_out_skus(db_session: AsyncSession):
    await _seed_store_and_products(db_session)

    svc = PoppiesMasterDataSyncService()
    svc.client = MagicMock()
    svc.client.get_cttk_records = AsyncMock(side_effect=AssertionError("Poppies CTTK must NEVER be called"))
    svc.arito_sql_client = MagicMock()
    # SKU-KEEP rises 10 -> 15; SKU-SOLD-OUT disappeared from dbo.cttk -> must zero out cleanly
    svc.arito_sql_client.fetch_stock_by_branches = AsyncMock(
        return_value={("SKU-KEEP", "10001"): 15.0}
    )

    with patch.object(svc, "_resolve_arito_stock_error_isolated", new=AsyncMock()) as mock_resolve:
        res = await svc.sync_stock_cttk_realtime(db=db_session, store_code="10001")

    assert res["success"] is True
    assert res["source"] == "ARITO_DIRECT"
    assert res["fail_closed"] is False
    assert res["inventories_updated"] == 2
    assert set(res["availability_changed_skus"]) == {"SKU-KEEP", "SKU-SOLD-OUT"}
    svc.client.get_cttk_records.assert_not_awaited()
    mock_resolve.assert_awaited_once()

    inv1 = (await db_session.execute(select(StoreInventory).where(StoreInventory.sku == "SKU-KEEP"))).scalar_one()
    inv2 = (await db_session.execute(select(StoreInventory).where(StoreInventory.sku == "SKU-SOLD-OUT"))).scalar_one()
    assert float(inv1.total_stock) == 15.0
    assert float(inv1.available_stock) == 12.0  # 15 - 1 reserved - 2 safety
    assert inv1.is_out_of_stock is False
    assert float(inv2.total_stock) == 0.0
    assert float(inv2.available_stock) == 0.0
    assert inv2.is_out_of_stock is True


@pytest.mark.asyncio
async def test_stock_sync_strict_fail_closed_on_arito_error_and_empty_snapshot(db_session: AsyncSession):
    await _seed_store_and_products(db_session)

    svc = PoppiesMasterDataSyncService()
    svc.client = MagicMock()
    svc.client.get_cttk_records = AsyncMock(side_effect=AssertionError("Must never fallback to Poppies"))
    svc.arito_sql_client = MagicMock()
    svc.arito_sql_client.fetch_stock_by_branches = AsyncMock(
        side_effect=AritoSQLError("TimeoutError connecting 14.225.217.149:55492")
    )

    with patch.object(svc, "_log_arito_stock_error_isolated", new=AsyncMock()) as mock_log:
        res_err = await svc.sync_stock_cttk_realtime(db=db_session, store_code="10001")

    assert res_err["success"] is False
    assert res_err["fail_closed"] is True
    assert res_err["inventories_updated"] == 0
    mock_log.assert_awaited_once()

    # Empty snapshot must also fail-closed and never wipe stock to 0
    svc.arito_sql_client.fetch_stock_by_branches = AsyncMock(return_value={})
    with patch.object(svc, "_log_arito_stock_error_isolated", new=AsyncMock()) as mock_log_empty:
        res_empty = await svc.sync_stock_cttk_realtime(db=db_session)

    assert res_empty["success"] is False
    assert res_empty["fail_closed"] is True
    assert res_empty["inventories_updated"] == 0
    mock_log_empty.assert_awaited_once()

    inv1 = (await db_session.execute(select(StoreInventory).where(StoreInventory.sku == "SKU-KEEP"))).scalar_one()
    inv2 = (await db_session.execute(select(StoreInventory).where(StoreInventory.sku == "SKU-SOLD-OUT"))).scalar_one()
    assert float(inv1.total_stock) == 10.0
    assert float(inv2.total_stock) == 8.0


@pytest.mark.asyncio
async def test_poppies_master_data_sync_does_not_overwrite_existing_arito_stock(db_session: AsyncSession):
    await _seed_store_and_products(db_session)

    svc = PoppiesMasterDataSyncService()
    fake_page = {
        "total": 1,
        "items": [
            {
                "skuCode": "SKU-KEEP",
                "productName": "Sản phẩm còn tồn (Poppies updated name)",
                "unitName": "Gói",
                "status": "01",
                "categoryName": "Đồ khô",
                "pricing": {"baseSalePriceVat": 55000.0},
                "inventoryCttk": {"details": [{"storeCode": "10001", "slTon": 999.0}]},
            }
        ],
    }

    with patch.object(svc.client, "get_snapshot", new=AsyncMock(return_value=fake_page)):
        res = await svc.sync_master_data_from_poppies(db_session, branch_code="10001", limit=100)

    assert res["success"] is True
    inv1 = (await db_session.execute(select(StoreInventory).where(StoreInventory.sku == "SKU-KEEP"))).scalar_one()
    # Existing Arito total_stock=10.0 must NOT be overwritten with Poppies slTon=999.0!
    assert float(inv1.total_stock) == 10.0
    assert float(inv1.available_stock) == 7.0


@pytest.mark.asyncio
async def test_haravan_inventory_sync_auto_resolves_arito_sql_error_on_live_success(db_session: AsyncSession):
    service = HaravanInventorySyncService()
    with (
        patch.object(service, "_evaluate_targets", new=AsyncMock(return_value=([], [], {}))),
        patch(
            "app.modules.haravan.inventory_sync_service.error_service.auto_resolve_by_code",
            new=AsyncMock(),
        ) as mock_resolve,
    ):
        res = await service.sync_inventory(
            db_session,
            dry_run=False,
            triggered_by="TEST",
            reason="scheduled_delta",
        )

    assert res["success"] is True
    mock_resolve.assert_awaited_once()
    assert mock_resolve.await_args.kwargs["module"] == "HARAVAN"
    assert mock_resolve.await_args.kwargs["error_code"] == "HARAVAN_ARITO_SQL_ERROR"


@pytest.mark.asyncio
async def test_arito_sql_client_matches_poppies_ssot_no_ma_lo_filter_and_excludes_position_b():
    """INQ-20261218-0043: Arito query must include blank ma_lo (LOCHUNG) and exclude Position B."""
    import sys
    from app.services.arito_sql_client import AritoSQLClient

    executed = []

    class FakeCursor:
        def execute(self, sql, params):
            executed.append((sql, params))

        def fetchall(self):
            return [("290009739000", "10008", 1.0), ("290021696000", "10001", 0.0)]

        def close(self):
            pass

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    fake_pytds = MagicMock()
    fake_pytds.connect.return_value = FakeConn()

    client = AritoSQLClient(
        enabled=True, host="127.0.0.1", port=55492, database="NAMAN2025", user="u", password="p"
    )
    with patch.dict(sys.modules, {"pytds": fake_pytds}):
        res_all = await client.fetch_stock_by_branches(["10001", "10008"])
        res_skus = await client.fetch_stock_by_branches(["10001", "10008"], skus=["290009739000"])

    assert len(executed) == 2
    for sql, _ in executed:
        assert "FROM dbo.cttk WITH (NOLOCK)" in sql
        assert "ma_lo" not in sql
        assert "RIGHT(UPPER(LTRIM(RTRIM(ISNULL(ma_vi_tri, '')))), 1) <> 'B'" in sql
        assert "LIKE '%" not in sql
        assert "sl_ton > 0" not in sql
    assert res_all[("290009739000", "10008")] == 1.0
    assert res_skus[("290021696000", "10001")] == 0.0
