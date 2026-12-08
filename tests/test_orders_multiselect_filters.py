"""Tests for multi-select order filtering across Platform Orders, Haravan Orders, and orders.html UI."""

from datetime import datetime, timezone
from pathlib import Path
import subprocess
import tempfile
import re

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user, get_db
from app.core.database import Base
from app.main import app
from app.models.channel import Channel
from app.models.haravan_order import HaravanOrder
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.store import Store
from app.models.user import User, UserRole
from app.schemas.order import OrderFilterParams
from app.services.haravan_order_service import HaravanOrderService
from app.services.order_service import OrderService

ROOT_DIR = Path(__file__).resolve().parent.parent
ORDERS_HTML_PATH = ROOT_DIR / "app" / "templates" / "orders.html"


def _make_admin() -> User:
    return User(
        id="admin-multi-1",
        username="admin_multi",
        email="admin_multi@namanmarket.com",
        role=UserRole.SUPER_ADMIN.value,
        is_active=True,
        is_superuser=True,
    )


def _make_branch_staff(store_id: str, store_code: str) -> User:
    store = Store(id=store_id, code=store_code, name=f"Nam An {store_code}")
    user = User(
        id=f"staff-{store_code}",
        username=f"staff_{store_code}",
        email=f"staff_{store_code}@namanmarket.com",
        role=UserRole.STAFF.value,
        store_id=store_id,
        is_active=True,
        is_superuser=False,
    )
    user.store = store
    return user


@pytest.mark.asyncio
async def test_platform_orders_and_summary_multiselect_with_rbac():
    """Verify Platform OrderService & API support comma-separated store_code, channel_code, and status with strict RBAC."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    now = datetime.now(timezone.utc)
    try:
        async with session_local() as db:
            stores = [
                Store(id="st-10001", code="10001", name="21 Thao Dien"),
                Store(id="st-10004", code="10004", name="46 Hung Phuc"),
                Store(id="st-10005", code="10005", name="17 Mai Chi Tho"),
            ]
            channels = [
                Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood"),
                Channel(id="ch-grab", code="GRABMART", name="GrabMart"),
                Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart"),
            ]
            orders = [
                UnifiedOrder(
                    id="uo-1",
                    order_code="NAM-SF-1",
                    channel_order_id="SF-1",
                    store_id="st-10001",
                    channel_id="ch-sf",
                    status=UnifiedOrderStatus.PENDING,
                    total_amount=120000.0,
                    created_at=now,
                ),
                UnifiedOrder(
                    id="uo-2",
                    order_code="NAM-GR-2",
                    channel_order_id="GR-2",
                    store_id="st-10004",
                    channel_id="ch-grab",
                    status=UnifiedOrderStatus.READY,
                    total_amount=230000.0,
                    created_at=now,
                ),
                UnifiedOrder(
                    id="uo-3",
                    order_code="NAM-SM-3",
                    channel_order_id="SM-3",
                    store_id="st-10005",
                    channel_id="ch-sm",
                    status=UnifiedOrderStatus.DELIVERED,
                    total_amount=340000.0,
                    created_at=now,
                ),
                UnifiedOrder(
                    id="uo-4",
                    order_code="NAM-SF-4",
                    channel_order_id="SF-4",
                    store_id="st-10005",
                    channel_id="ch-sf",
                    status=UnifiedOrderStatus.CANCELLED,
                    total_amount=50000.0,
                    created_at=now,
                ),
            ]
            db.add_all(stores + channels + orders)
            await db.commit()

            # 1. Service multi store_code
            items, total = await OrderService.list_orders(
                OrderFilterParams(page=1, page_size=20, store_code="10001,10004"),
                db,
            )
            assert total == 2
            assert {o.order_code for o in items} == {"NAM-SF-1", "NAM-GR-2"}

            # 2. Service multi channel_code
            items_ch, total_ch = await OrderService.list_orders(
                OrderFilterParams(page=1, page_size=20, channel_code="SHOPEEFOOD,GRABMART"),
                db,
            )
            assert total_ch == 3
            assert {o.order_code for o in items_ch} == {"NAM-SF-1", "NAM-GR-2", "NAM-SF-4"}

            # 3. Service multi status & INCOMPLETE
            items_st, total_st = await OrderService.list_orders(
                OrderFilterParams(page=1, page_size=20, status="PENDING,READY"),
                db,
            )
            assert total_st == 2
            assert {o.order_code for o in items_st} == {"NAM-SF-1", "NAM-GR-2"}

            items_inc, total_inc = await OrderService.list_orders(
                OrderFilterParams(page=1, page_size=20, status="INCOMPLETE"),
                db,
            )
            assert total_inc == 2
            assert {o.order_code for o in items_inc} == {"NAM-SF-1", "NAM-GR-2"}

            # 4. Summary multi store_ids + multi channel_code
            summary = await OrderService.get_order_summary(
                store_id=None,
                db=db,
                channel_code="SHOPEEFOOD,GRABMART",
                store_ids=["st-10001", "st-10004"],
            )
            assert summary["total_orders"] == 2
            assert summary["pending_count"] == 1
            assert summary["ready_count"] == 1

            # 5. API multi store_code + multi channel_code + RBAC strict enforcement
            admin = _make_admin()
            staff_10001 = _make_branch_staff("st-10001", "10001")

            async def _override_db():
                yield db

            app.dependency_overrides[get_db] = _override_db
            app.dependency_overrides[get_current_user] = lambda: admin

            try:
                client = TestClient(app)
                res_admin = client.get("/api/v1/orders?store_code=10001,10004&channel_code=SHOPEEFOOD,GRABMART")
                assert res_admin.status_code == 200
                assert res_admin.json()["data"]["meta"]["total_items"] == 2

                res_admin_sum = client.get("/api/v1/orders/summary?store_code=10001,10004&channel_code=SHOPEEFOOD,GRABMART")
                assert res_admin_sum.status_code == 200
                assert res_admin_sum.json()["data"]["total_orders"] == 2

                # Branch staff cannot widen beyond st-10001 even via comma-separated store_code
                app.dependency_overrides[get_current_user] = lambda: staff_10001
                res_staff = client.get("/api/v1/orders?store_code=10001,10004,10005")
                assert res_staff.status_code == 200
                staff_items = res_staff.json()["data"]["items"]
                assert len(staff_items) == 1
                assert staff_items[0]["order_code"] == "NAM-SF-1"

                res_staff_sum = client.get("/api/v1/orders/summary?store_code=10001,10004,10005")
                assert res_staff_sum.status_code == 200
                assert res_staff_sum.json()["data"]["total_orders"] == 1
            finally:
                app.dependency_overrides.clear()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_haravan_orders_multiselect_source_store_status_and_rbac():
    """Verify HaravanOrderService supports comma-separated source, store_code, status & enforces RBAC."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    svc = HaravanOrderService(session_factory=session_local)
    admin = _make_admin()
    staff_10001 = _make_branch_staff("st-10001", "10001")

    try:
        async with session_local() as db:
            db.add_all([
                HaravanOrder(
                    id="h-1",
                    order_number="#NA1001",
                    source="zalo",
                    assigned_store="10001",
                    order_processing_status="Đã phân tuyến",
                    payload={"id": "h-1"},
                    internal={"assigned_store": "10001", "order_processing_status": "Đã phân tuyến"},
                ),
                HaravanOrder(
                    id="h-2",
                    order_number="#NA1002",
                    source="web",
                    assigned_store="10005",
                    order_processing_status="Đã đóng gói",
                    payload={"id": "h-2"},
                    internal={"assigned_store": "10005", "order_processing_status": "Đã đóng gói"},
                ),
                HaravanOrder(
                    id="h-3",
                    order_number="#NA1003",
                    source="omni_web",
                    assigned_store=None,
                    order_processing_status="Đơn hàng mới",
                    payload={"id": "h-3"},
                    internal={"order_processing_status": "Đơn hàng mới"},
                ),
                HaravanOrder(
                    id="h-4",
                    order_number="#NA1004",
                    source="shopee",
                    assigned_store="10006",
                    order_processing_status="Hoàn thành",
                    payload={"id": "h-4"},
                    internal={"assigned_store": "10006", "order_processing_status": "Hoàn thành"},
                ),
            ])
            await db.commit()

            # 1. Multi-source filter (zalo + web + omni_web)
            items_src, total_src = await svc.list_orders(admin, source="zalo,web,omni_web", db=db)
            assert total_src == 3
            assert {it["id"] for it in items_src} == {"h-1", "h-2", "h-3"}

            # 2. Multi-store filter (10001,10005)
            items_st, total_st = await svc.list_orders(admin, store_code="10001,10005", db=db)
            assert total_st == 2
            assert {it["id"] for it in items_st} == {"h-1", "h-2"}

            # 3. Multi-status filter (Đã phân tuyến,Đã đóng gói)
            items_stat, total_stat = await svc.list_orders(
                admin,
                status="Đơn hàng mới,Đã phân tuyến,Đã đóng gói",
                db=db,
            )
            assert total_stat == 3
            assert {it["id"] for it in items_stat} == {"h-1", "h-2", "h-3"}

            # 4. Summary + incomplete count with multi-source & multi-store
            summary = await svc.get_orders_summary(admin, store_code="10001,10005", source="zalo,web", db=db)
            assert summary["total_orders"] == 2
            assert summary["assigned_count"] == 1
            assert summary["packed_count"] == 1

            incomplete_cnt = await svc.count_incomplete_orders(admin, store_code="10001,10005", source="zalo,web", db=db)
            assert incomplete_cnt == 2

            # 5. RBAC enforcement: staff_10001 passing store_code="10001,10005" only sees 10001
            rbac_items, rbac_total = await svc.list_orders(staff_10001, store_code="10001,10005", db=db)
            assert rbac_total == 1
            assert rbac_items[0]["id"] == "h-1"
    finally:
        await engine.dispose()


def test_orders_html_multiselect_toolbar_and_channels_contract():
    """Verify orders.html contains the multi-select popovers, expanded channels (Zalo, Website, etc.), chips bar, and valid JS."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")

    expected_tokens = [
        'id="channel-dropdown-menu"',
        'id="store-dropdown-menu"',
        'id="status-dropdown-menu"',
        'id="channel-options-container"',
        'id="store-options-container"',
        'id="status-options-container"',
        'id="active-filter-chips-bar"',
        'id="btn-reset-all-filters"',
        'id="btn-incomplete-filter"',
        'id="btn-unassigned-filter"',
        'id="platform-urgent-badge"',
        "Haravan Omnichannel",
        "Website",
        "Zalo",
        "Shopee",
        "Lazada",
        "TikTok Shop",
        "Facebook / Social",
        "Google Shop",
        "Hotline / Nội bộ",
        "function renderMixedOrders(",
        "function toggleFilterPopover(",
        "function toggleChannelSelection(",
        "function toggleStoreSelection(",
        "function toggleStatusSelection(",
        "function resetAllFilters(",
    ]
    for token in expected_tokens:
        assert token in html, f"Expected token missing in orders.html: {token}"

    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.DOTALL | re.IGNORECASE)
    assert scripts
    for idx, body in enumerate(scripts):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tmp:
            tmp.write(body)
            tmp_path = Path(tmp.name)
        try:
            proc = subprocess.run(["node", "--check", str(tmp_path)], capture_output=True, text=True)
            assert proc.returncode == 0, f"JS syntax error in script #{idx}: {proc.stderr}"
        finally:
            tmp_path.unlink(missing_ok=True)
