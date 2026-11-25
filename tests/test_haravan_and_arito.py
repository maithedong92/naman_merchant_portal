from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from httpx import Response
from starlette.testclient import TestClient

from app.api.deps import get_current_user, require_store_manager, require_super_admin
from app.main import app
from app.models.user import User, UserRole
from app.modules.haravan.client import HaravanClient
from app.modules.haravan.sync_worker import HaravanSyncWorker
from app.services.arito_service import AritoInventoryService


@pytest.fixture
def mock_admin_user():
    return User(
        id="user-superadmin",
        username="admin",
        email="admin@naman.com",
        role=UserRole.SUPER_ADMIN.value,
        is_active=True,
        is_superuser=True,
    )


@pytest.mark.asyncio
async def test_haravan_client_check_connection():
    """Verify HaravanClient checks connection and handles responses."""
    client = HaravanClient(base_url="https://test-apis.haravan.com", token="test-token")
    mock_response = Response(200, json={"orders": [{"id": 123, "order_number": "#NA100"}]})

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = mock_response
        result = await client.check_connection()
        assert result["connected"] is True
        assert result["status_code"] == 200
        assert result["sample_order_count"] == 1


@pytest.mark.asyncio
async def test_haravan_client_fetch_latest_orders():
    """Verify HaravanClient fetches orders with pagination."""
    client = HaravanClient(base_url="https://test-apis.haravan.com", token="test-token")
    mock_orders = [{"id": i, "order_number": f"#NA{i}"} for i in range(1, 26)]
    mock_response = Response(200, json={"orders": mock_orders})

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = mock_response
        orders = await client.fetch_latest_orders(limit=25)
        assert len(orders) == 25
        assert orders[0]["order_number"] == "#NA1"


def test_haravan_sync_worker_normalize_order_preserves_internal():
    """Verify that internal field is removed from set payload to prevent overwriting dispatch data."""
    raw_doc = {
        "id": 987654321,
        "order_number": "#NA229000",
        "total_price": 450000.0,
        "internal": {
            "assigned_store": "10001",
            "order_processing_status": "Đã phân tuyến",
        },
    }
    clean = HaravanSyncWorker.normalize_order_doc(raw_doc)
    assert clean["id"] == "987654321"
    assert "internal" not in clean
    assert clean["total_price"] == 450000.0


@pytest.mark.asyncio
async def test_haravan_sync_worker_upsert_order_preserves_internal():
    """Verify upsert_order saves Haravan orders to PostgreSQL while preserving dispatch internal state."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.haravan_order import HaravanOrder

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        worker = HaravanSyncWorker(session_factory=session_local)
        async with session_local() as db:
            ok1 = await worker.upsert_order(
                db,
                {
                    "id": "112233",
                    "order_number": "#NA1122",
                    "source": "shopee",
                    "total_price": 450000,
                    "internal": {"assigned_store": "10008"},
                },
            )
            await db.commit()
            assert ok1 is True

            row = await db.get(HaravanOrder, "112233")
            assert row is not None
            assert row.order_number == "#NA1122"
            assert row.assigned_store is None
            assert row.order_processing_status == "Đơn hàng mới"

            # Simulate operator dispatch assignment in DB
            row.assigned_store = "10001"
            row.order_processing_status = "Đã phân tuyến"
            row.internal = {**row.internal, "assigned_store": "10001", "order_processing_status": "Đã phân tuyến"}
            await db.commit()

            # Re-sync updated Haravan payload -> internal & assigned_store MUST stay intact!
            ok2 = await worker.upsert_order(
                db,
                {
                    "id": "112233",
                    "order_number": "#NA1122",
                    "source": "shopee",
                    "financial_status": "paid",
                    "total_price": 450000,
                },
            )
            await db.commit()
            assert ok2 is True

            await db.refresh(row)
            assert row.financial_status == "paid"
            assert row.assigned_store == "10001"
            assert row.order_processing_status == "Đã phân tuyến"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_haravan_sync_once_dual_stream_catches_missed_created_order_and_by_code():
    """Verify sync_once merges created_at desc stream so new orders are not dropped when updated_at desc has bulk updates."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.haravan_order import HaravanOrder

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        bulk_updated = [
            {
                "id": f"old-{i}",
                "order_number": f"#NAOLD{i}",
                "created_at": "2026-04-21T08:00:00Z",
                "updated_at": "2026-11-24T09:31:38Z",
            }
            for i in range(5)
        ]
        missed_created = [
            {
                "id": "1873718760",
                "order_number": "26112464YTDA10",
                "source": "shopee",
                "created_at": "2026-11-24T09:25:21Z",
                "updated_at": "2026-11-24T09:25:32Z",
                "total_price": 250000,
            }
        ]

        mock_client = MagicMock()
        mock_client.fetch_latest_orders = AsyncMock(return_value=bulk_updated)
        mock_client.fetch_recent_created_orders = AsyncMock(return_value=missed_created)
        mock_client.fetch_orders_by_query = AsyncMock(
            return_value=[
                {
                    "id": "1873718086",
                    "order_number": "26112464XGDV1D",
                    "source": "shopee",
                    "created_at": "2026-11-24T09:24:37Z",
                    "updated_at": "2026-11-24T09:24:47Z",
                }
            ]
        )

        worker = HaravanSyncWorker(client=mock_client, session_factory=session_local)
        res = await worker.sync_once(limit=10)
        assert res["success"] is True
        assert res["processed"] == 6
        assert worker.last_sync_count == 6

        by_code = await worker.sync_order_by_code("26112464XGDV1D")
        assert by_code["success"] is True
        assert by_code["processed"] == 1

        async with session_local() as db:
            ids = {r.order_number for r in (await db.execute(select(HaravanOrder))).scalars().all()}
            assert "26112464YTDA10" in ids
            assert "26112464XGDV1D" in ids
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_arito_inventory_service_sync_and_ranking():
    """Verify AritoInventoryService aggregates PostgreSQL store_inventories accurately."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.inventory import StoreInventory
    from app.models.product import Product
    from app.models.store import Store

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with session_local() as db:
            st1 = Store(id="s1", code="10001", name="TD", is_active=True)
            st4 = Store(id="s4", code="10004", name="HP", is_active=True)
            prod = Product(id="p1", sku="SKU_BEEF", name="Beef", base_price=100000.0, is_active=True)
            db.add_all([st1, st4, prod])
            await db.flush()
            db.add_all([
                StoreInventory(store_id=st1.id, product_id=prod.id, sku="SKU_BEEF", total_stock=15.0, reserved_stock=0.0, available_stock=13.0, safety_stock=2.0),
                StoreInventory(store_id=st4.id, product_id=prod.id, sku="SKU_BEEF", total_stock=3.0, reserved_stock=0.0, available_stock=1.0, safety_stock=2.0),
            ])
            await db.commit()

            service = AritoInventoryService(session_factory=session_local)
            stock = await service.get_inventory_by_skus(["SKU_BEEF"], db=db)
            assert "SKU_BEEF" in stock
            assert stock["SKU_BEEF"]["branches"]["10001"]["stock"] == 15.0
            assert stock["SKU_BEEF"]["branches"]["10004"]["stock"] == 3.0
            assert stock["SKU_BEEF"]["branches"]["10005"]["stock"] == 0.0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_arito_recommend_best_store():
    """Verify recommendation algorithm picks the branch with highest stock fulfillment."""
    service = AritoInventoryService()
    mock_stock = {
        "SKU_MILK": {
            "sku": "SKU_MILK",
            "branches": {
                "10001": {"branch_name": "Thao Dien", "stock": 10.0},
                "10004": {"branch_name": "Hung Phuc", "stock": 0.0},
                "10005": {"branch_name": "Mai Chi Tho", "stock": 5.0},
                "10006": {"branch_name": "NVT", "stock": 2.0},
            },
        }
    }

    with patch.object(service, "get_inventory_by_skus", new_callable=AsyncMock) as mock_get_inv:
        mock_get_inv.return_value = mock_stock
        rec = await service.recommend_best_store_for_order([{"sku": "SKU_MILK", "quantity": 8}])
        assert rec["recommended_store"] == "10001"
        assert rec["fulfilled_items_count"] == 1


@pytest.mark.asyncio
async def test_haravan_api_endpoints(mock_admin_user):
    """Verify FastAPI router endpoints for Haravan status and inventory check."""
    app.dependency_overrides[get_current_user] = lambda: mock_admin_user
    app.dependency_overrides[require_store_manager] = lambda: mock_admin_user
    app.dependency_overrides[require_super_admin] = lambda: mock_admin_user

    client = TestClient(app)

    # 1. Status endpoint
    with patch("app.modules.haravan.sync_worker.haravan_sync_worker.client.check_connection", new_callable=AsyncMock) as mock_conn:
        mock_conn.return_value = {"connected": True, "message": "OK"}
        res_status = client.get("/api/v1/haravan/status")
        assert res_status.status_code == 200
        assert res_status.json()["success"] is True

    # 2. Inventory check endpoint
    with patch("app.services.arito_service.arito_service.get_inventory_by_skus", new_callable=AsyncMock) as mock_inv:
        mock_inv.return_value = {
            "SKU_APPLE": {
                "sku": "SKU_APPLE",
                "branches": {"10001": {"stock": 12.0}},
            }
        }
        res_inv = client.get("/api/v1/haravan/inventory-check?skus=SKU_APPLE")
        assert res_inv.status_code == 200
        assert res_inv.json()["data"]["SKU_APPLE"]["branches"]["10001"]["stock"] == 12.0

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_haravan_order_dispatch_workflow(mock_admin_user):
    """
    Test End-to-End quy trình phân tuyến & vòng đời đơn hàng theo 100% logic pmdonhang:
    1. SuperAdmin thấy đơn chưa phân tuyến.
    2. Điều phối viên phân tuyến về chi nhánh 10001 (chụp snapshot Arito).
    3. Cửa hàng 10001 yêu cầu phân tuyến lại (gỡ bỏ assigned_store = None).
    4. Phân tuyến lại -> Đóng gói -> Gửi vận đơn -> Hoàn thành đơn hàng.
    """
    from app.models.store import Store
    store_10001 = Store(id="store-10001", code="10001", name="21 Thảo Điền")
    staff_10001 = User(
        id="user-staff-10001",
        username="staff_10001",
        email="staff10001@naman.com",
        role=UserRole.STAFF.value,
        store_id="store-10001",
        store=store_10001,
        is_active=True,
    )
    mock_order_doc = {
        "_id": "670102030405060708090a0b",
        "id": "HV_TEST_999",
        "order_number": "#NA999",
        "source": "checkout_next",
        "total_price": 500000.0,
        "line_items": [{"sku": "SKU_001", "name": "Bò Úc", "quantity": 1}],
        "internal": {
            "order_processing_status": "Đơn hàng mới",
            "assigned_store": None,
            "history": [],
        },
    }

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.haravan_order import HaravanOrder
    from app.services.haravan_order_service import HaravanOrderService

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with session_local() as db:
            db.add(
                HaravanOrder(
                    id="HV_TEST_999",
                    order_number="#NA999",
                    source="checkout_next",
                    total_price=500000.0,
                    order_processing_status="Đơn hàng mới",
                    assigned_store=None,
                    payload=mock_order_doc,
                    internal=mock_order_doc["internal"],
                )
            )
            await db.commit()

        svc = HaravanOrderService(session_factory=session_local)
        with patch("app.services.haravan_order_service.arito_service.get_inventory_by_skus", new_callable=AsyncMock) as mock_inv:
            mock_inv.return_value = {"SKU_001": {"branches": {"10001": {"stock": 10.0}}}}

            # 1. SuperAdmin list unassigned orders
            orders, total = await svc.list_orders(
                current_user=mock_admin_user,
                unassigned_only=True,
            )
            assert total == 1
            assert orders[0]["order_number"] == "#NA999"

            # 2. Phân tuyến đơn cho chi nhánh 10001
            assigned = await svc.assign_order(
                order_id_or_sn="HV_TEST_999",
                store_code="10001",
                reason="Gần cửa hàng",
                note="Khách cần gấp trước 12h",
                current_user=mock_admin_user,
            )
            assert assigned["internal"]["assigned_store"] == "10001"
            assert assigned["internal"]["order_processing_status"] == "Đã phân tuyến"
            assert "assignment_stock" in assigned["internal"]

            # 3. Nhân viên 10001 yêu cầu phân tuyến lại (thiếu hàng)
            reassigned = await svc.request_reassignment(
                order_id_or_sn="HV_TEST_999",
                reason="Cửa hàng không có hàng",
                note="Hết thăn bò Úc tại kệ",
                current_user=staff_10001,
            )
            assert reassigned["internal"]["assigned_store"] is None
            assert reassigned["internal"]["order_processing_status"] == "Yêu cầu phân tuyến lại"

            # Re-assign back to 10001 so staff_10001 can pack/ship/complete
            await svc.assign_order("HV_TEST_999", "10001", "Phân tuyến lại", "", mock_admin_user)

            # 4. Đóng gói đơn hàng
            packed = await svc.pack_order(
                order_id_or_sn="HV_TEST_999",
                current_user=staff_10001,
            )
            assert packed["internal"]["order_processing_status"] == "Đã đóng gói"

            # 5. Gửi vận đơn
            shipped = await svc.ship_order(
                order_id_or_sn="HV_TEST_999",
                tracking_code="AHA12345678",
                carrier="Ahamove",
                current_user=staff_10001,
            )
            assert shipped["internal"]["order_processing_status"] == "Đã gửi vận đơn"
            assert shipped["internal"]["tracking_code"] == "AHA12345678"

            # 6. Hoàn thành đơn hàng
            completed = await svc.complete_order(
                order_id_or_sn="HV_TEST_999",
                actual_total=505000.0,
                actual_shipping=25000.0,
                actual_carrier="Ahamove",
                tracking_code="AHA12345678",
                note="Giao thành công, khách đã trả tiền mặt",
                current_user=staff_10001,
            )
            assert completed["internal"]["order_processing_status"] == "Hoàn thành"
            assert completed["internal"]["completion_info"]["actual_total"] == 505000.0
            assert completed["internal"]["completion_info"]["actual_carrier"] == "Ahamove"
    finally:
        await engine.dispose()


def test_haravan_orders_html_ui_components():
    """Verify that orders.html contains Haravan Omnichannel filter pills and dispatch modals matching pmdonhang."""
    from unittest.mock import AsyncMock, MagicMock, patch
    client = TestClient(app)
    with patch("app.web.router._get_authenticated_web_user", new_callable=AsyncMock, return_value=MagicMock(is_active=True, is_superuser=True, role="SUPER_ADMIN")):
        response = client.get("/admin/orders")
    assert response.status_code == 200
    html = response.text

    # 1. Header controls
    assert "btn-sync-haravan" in html
    assert "Đồng bộ Haravan" in html

    # 2. Channel Pills & Unassigned quick filter
    assert "Haravan Omnichannel" in html
    assert "btn-unassigned-filter" in html
    assert "Cần Phân Tuyến (Haravan)" in html

    # 3. Haravan Modals (Follow 100% pmdonhang)
    assert "haravan-assign-modal" in html
    assert "Tồn Kho Thực Tế Arito ERP (5 Chi Nhánh &amp; Kho)" in html
    assert "10001 (21TD)" in html
    assert "10004 (46NLB)" in html
    assert "10005 (17MCT)" in html
    assert "10006 (303NVT)" in html
    assert "10008 (Ecom)" in html

    assert "haravan-reassign-modal" in html
    assert "Cửa hàng không có hàng" in html
    assert "Cửa hàng quá tải" in html

    assert "haravan-ship-modal" in html
    assert "Mã vận đơn (Tracking Code)" in html

    assert "haravan-complete-modal" in html
    assert "Tổng tiền thực tế" in html

    # 4. Incomplete Orders Filter (pmdonhang parity)
    assert "btn-incomplete-filter" in html
    assert "Chưa Hoàn Thành" in html
    assert "incomplete-counter-badge" in html


@pytest.mark.asyncio
async def test_haravan_incomplete_orders_filter_query(mock_admin_user):
    """Verify that incomplete orders filter excludes Hoàn thành and Đã hủy in PostgreSQL."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.haravan_order import HaravanOrder
    from app.services.haravan_order_service import HaravanOrderService

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with session_local() as db:
            db.add_all([
                HaravanOrder(id="1", order_number="#1", order_processing_status="Đơn hàng mới", payload={"id": "1"}, internal={"order_processing_status": "Đơn hàng mới"}),
                HaravanOrder(id="2", order_number="#2", order_processing_status="Đã phân tuyến", assigned_store="10001", payload={"id": "2"}, internal={"order_processing_status": "Đã phân tuyến", "assigned_store": "10001"}),
                HaravanOrder(id="3", order_number="#3", order_processing_status="Hoàn thành", assigned_store="10001", payload={"id": "3"}, internal={"order_processing_status": "Hoàn thành", "assigned_store": "10001"}),
                HaravanOrder(id="4", order_number="#4", order_processing_status="Đã hủy", payload={"id": "4"}, internal={"order_processing_status": "Đã hủy"}),
            ])
            await db.commit()

        svc = HaravanOrderService(session_factory=session_local)
        items, total = await svc.list_orders(current_user=mock_admin_user, incomplete_only=True)
        assert total == 2
        assert {i["id"] for i in items} == {"1", "2"}

        items2, total2 = await svc.list_orders(current_user=mock_admin_user, status="Chưa hoàn thành")
        assert total2 == 2
        assert {i["id"] for i in items2} == {"1", "2"}

        cnt = await svc.count_incomplete_orders(current_user=mock_admin_user)
        assert cnt == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_haravan_count_incomplete_orders(mock_admin_user):
    """Verify counting incomplete orders with cancelled_status exclusion."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.haravan_order import HaravanOrder
    from app.services.haravan_order_service import HaravanOrderService

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with session_local() as db:
            db.add_all([
                HaravanOrder(id="1", order_number="#1", order_processing_status="Đơn hàng mới", cancelled_status="uncancelled", payload={"id": "1"}, internal={"order_processing_status": "Đơn hàng mới"}),
                HaravanOrder(id="2", order_number="#2", order_processing_status="Đơn hàng mới", cancelled_status="cancelled", payload={"id": "2"}, internal={"order_processing_status": "Đơn hàng mới"}),
            ])
            await db.commit()

        svc = HaravanOrderService(session_factory=session_local)
        assert await svc.count_incomplete_orders(current_user=mock_admin_user) == 1
    finally:
        await engine.dispose()


def test_haravan_incomplete_count_api_endpoint(mock_admin_user):
    """Verify GET /api/v1/haravan/incomplete-count endpoint."""
    app.dependency_overrides[get_current_user] = lambda: mock_admin_user
    client = TestClient(app)

    with patch("app.api.v1.haravan.haravan_order_service.count_incomplete_orders", new_callable=AsyncMock) as mock_count:
        mock_count.return_value = 28
        res = client.get("/api/v1/haravan/incomplete-count")
        assert res.status_code == 200
        data = res.json()
        assert data["success"] is True
        assert data["data"]["count"] == 28

    app.dependency_overrides.clear()


def test_haravan_update_admin_note_endpoint(mock_admin_user):
    """Verify POST /api/v1/haravan/orders/{order_id}/admin-note endpoint."""
    app.dependency_overrides[get_current_user] = lambda: mock_admin_user
    client = TestClient(app)

    with patch("app.api.v1.haravan.haravan_order_service.update_admin_note", new_callable=AsyncMock) as mock_update:
        mock_update.return_value = {
            "id": 12345,
            "order_number": "#NA12345",
            "internal": {"admin_notes": "Khách VIP, giao buổi sáng"},
        }
        res = client.post(
            "/api/v1/haravan/orders/12345/admin-note",
            json={"note": "Khách VIP, giao buổi sáng"},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["success"] is True
        assert data["data"]["internal"]["admin_notes"] == "Khách VIP, giao buổi sáng"

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_haravan_sync_once_skips_unchanged_orders():
    """Verify HaravanSyncWorker skips redundant PostgreSQL writes when order version fingerprint matches."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        orders_batch = [
            {
                "id": "9001",
                "order_number": "#NA9001",
                "updated_at": "2026-11-07T14:00:00Z",
                "financial_status": "paid",
                "fulfillment_status": "notfulfilled",
                "cancelled_status": "uncancelled",
            },
            {
                "id": "9002",
                "order_number": "#NA9002",
                "updated_at": "2026-11-07T14:01:00Z",
                "financial_status": "pending",
                "fulfillment_status": "notfulfilled",
                "cancelled_status": "uncancelled",
            },
        ]
        mock_client = MagicMock()
        mock_client.fetch_latest_orders = AsyncMock(return_value=orders_batch)
        mock_client.fetch_recent_created_orders = AsyncMock(return_value=[])
        worker = HaravanSyncWorker(client=mock_client, session_factory=session_local)

        res1 = await worker.sync_once(limit=10)
        assert res1["processed"] == 2
        assert res1["unchanged"] == 0

        # Second poll with identical `updated_at` & statuses -> 0 DB writes!
        res2 = await worker.sync_once(limit=10)
        assert res2["processed"] == 0
        assert res2["unchanged"] == 2
    finally:
        await engine.dispose()


def test_haravan_full_address_helper_renders_ward_district_province():
    """Verify formatHaravanAddress in orders.html renders full Vietnam address hierarchy without prefix collision or duplication."""
    import json
    import pathlib
    import re
    import subprocess

    html = (pathlib.Path(__file__).resolve().parent.parent / "app" / "templates" / "orders.html").read_text(encoding="utf-8")

    # Ensure legacy address1+city snippet is completely replaced
    assert "shipping_address.address1" not in html
    assert html.count("formatHaravanAddress(") >= 5  # definition + 4 Haravan call sites

    # Extract JS function cleanly
    m = re.search(r"function formatHaravanAddress\([^)]*\)\s*\{", html)
    assert m, "formatHaravanAddress helper not found in orders.html"
    brace_start = html.find("{", m.start())
    depth = 0
    fn_end = -1
    for i in range(brace_start, len(html)):
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
            if depth == 0:
                fn_end = i + 1
                break
    assert fn_end > brace_start
    fn_src = html[m.start():fn_end]

    script = f"""
{fn_src}
const cases = {{
  na245663: formatHaravanAddress({{
    shipping_address: {{
      address1: "14 Bà Huyện Thanh Quan, Phường Xuân Hòa",
      address2: null,
      city: null,
      ward: "Phường 06",
      district: "Quận 3",
      province: "Hồ Chí Minh"
    }}
  }}),
  dedup_exact: formatHaravanAddress({{
    shipping_address: {{
      company: "Công ty Nam An",
      address1: "123 Lê Lợi, Quận 1",
      address2: "Tầng 3",
      ward: "Phường Bến Nghé",
      district: "Quận 1",
      city: "Hồ Chí Minh",
      province: "Hồ Chí Minh"
    }}
  }}),
  no_prefix_collision: formatHaravanAddress({{
    shipping_address: {{
      address1: "100 Đường ABC, Phường 10",
      ward: "Phường 1",
      district: "Quận 3",
      province: "Hồ Chí Minh"
    }}
  }}),
  fallback_default_addr: formatHaravanAddress({{
    shipping_address: {{}},
    billing_address: null,
    customer: {{
      default_address: {{
        address1: "90/12/2 Lữ Gia",
        ward: "Phường 9",
        district: "Thành phố Đà Lạt",
        province: "Lâm Đồng"
      }}
    }}
  }}),
  fallback_empty: formatHaravanAddress({{ shipping_address: null }}, "Nhận tại quầy")
}};
console.log(JSON.stringify(cases));
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=15)
    out = json.loads(proc.stdout.strip())
    assert out["na245663"] == "14 Bà Huyện Thanh Quan, Phường Xuân Hòa, Phường 06, Quận 3, Hồ Chí Minh"
    assert out["dedup_exact"] == "Công ty Nam An, 123 Lê Lợi, Quận 1, Tầng 3, Phường Bến Nghé, Hồ Chí Minh"
    assert out["no_prefix_collision"] == "100 Đường ABC, Phường 10, Phường 1, Quận 3, Hồ Chí Minh"
    assert out["fallback_default_addr"] == "90/12/2 Lữ Gia, Phường 9, Thành phố Đà Lạt, Lâm Đồng"
    assert out["fallback_empty"] == "Nhận tại quầy"


@pytest.mark.asyncio
async def test_haravan_advisory_lock_sync_commits_persisted_orders():
    """Verify _sync_once_with_advisory_lock commits orders so a separate DB session reads them back."""
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.haravan_order import HaravanOrder

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_pg_lock_stubs(dbapi_connection, _connection_record):
        dbapi_connection.create_function("pg_try_advisory_lock", 1, lambda _key: 1)
        dbapi_connection.create_function("pg_advisory_unlock", 1, lambda _key: 1)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        new_orders = [
            {
                "id": "1874595098",
                "order_number": "26112581UFUPPY",
                "source": "shopee",
                "created_at": "2026-11-25T03:34:49Z",
                "updated_at": "2026-11-25T03:35:02Z",
                "cancelled_status": "uncancelled",
                "financial_status": "pending",
                "fulfillment_status": "notfulfilled",
            }
        ]
        mock_client = MagicMock()
        mock_client.fetch_latest_orders = AsyncMock(return_value=[])
        mock_client.fetch_recent_created_orders = AsyncMock(return_value=new_orders)
        worker = HaravanSyncWorker(client=mock_client, session_factory=session_local)

        res = await worker._sync_once_with_advisory_lock()
        assert res["success"] is True
        assert res["processed"] == 1

        # Fresh session MUST see committed row (previous bug rolled back lock session)
        async with session_local() as verify_db:
            row = await verify_db.get(HaravanOrder, "1874595098")
            assert row is not None
            assert row.order_number == "26112581UFUPPY"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_haravan_fingerprint_not_poisoned_on_commit_error_and_manual_bypass():
    """Verify failed commit does not cache fingerprints and bypass_fingerprint=True forces upsert."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.haravan_order import HaravanOrder

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    real_session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    fail_once = {"should_fail": True}

    class _FailingOnceFactory:
        def __call__(self):
            return self._cm()

        class _cm:
            async def __aenter__(self):
                self.inner = real_session_local()
                self.session = await self.inner.__aenter__()
                if fail_once["should_fail"]:
                    fail_once["should_fail"] = False
                    orig_commit = self.session.commit

                    async def _boom():
                        await self.session.rollback()
                        raise RuntimeError("simulated DB commit failure")

                    self.session.commit = _boom
                    self._orig_commit = orig_commit
                return self.session

            async def __aexit__(self, exc_type, exc, tb):
                return await self.inner.__aexit__(exc_type, exc, tb)

    try:
        order_doc = {
            "id": "9010",
            "order_number": "#NA9010",
            "updated_at": "2026-11-25T03:35:00Z",
            "financial_status": "pending",
            "fulfillment_status": "notfulfilled",
            "cancelled_status": "uncancelled",
        }
        mock_client = MagicMock()
        mock_client.fetch_latest_orders = AsyncMock(return_value=[order_doc])
        mock_client.fetch_recent_created_orders = AsyncMock(return_value=[])
        worker = HaravanSyncWorker(client=mock_client, session_factory=_FailingOnceFactory())

        # 1. Commit fails -> sync returns error and fingerprint MUST NOT be cached
        res_fail = await worker.sync_once(limit=10)
        assert res_fail["success"] is False
        assert "9010" not in worker._seen_order_versions

        async with real_session_local() as verify_db:
            assert await verify_db.get(HaravanOrder, "9010") is None

        # 2. Next cycle retries and commits cleanly
        res_ok = await worker.sync_once(limit=10)
        assert res_ok["success"] is True
        assert res_ok["processed"] == 1
        assert "9010" in worker._seen_order_versions

        async with real_session_local() as verify_db:
            row = await verify_db.get(HaravanOrder, "9010")
            assert row is not None
            assert row.order_number == "#NA9010"

        # 3. Normal cycle skips unchanged order; bypass_fingerprint=True forces upsert
        res_skip = await worker.sync_once(limit=10)
        assert res_skip["processed"] == 0
        assert res_skip["unchanged"] == 1

        res_forced = await worker.sync_once(limit=10, bypass_fingerprint=True)
        assert res_forced["processed"] == 1
        assert res_forced["unchanged"] == 0
    finally:
        await engine.dispose()





