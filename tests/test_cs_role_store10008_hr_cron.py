from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import (
    get_current_user,
    has_cross_store_read_access,
    require_order_dispatcher,
    require_order_operator,
    require_staff,
    require_store_manager,
    require_super_admin,
)
from app.core.database import Base, get_db
from app.core.exceptions import ForbiddenError, UnauthorizedError
from app.core.security import hash_password
from app.main import app
from app.models.channel import Channel
from app.models.haravan_order import HaravanOrder
from app.models.inventory import StoreInventory
from app.models.store import Store, StoreChannelMapping
from app.models.user import User, UserRole
from app.schemas.user import UserCreate, UserUpdate
from app.services.auth_service import auth_service
from app.services.channel_service import (
    DEFAULT_STORES,
    NON_DELIVERY_APP_STORE_CODES,
    ChannelService,
    is_delivery_app_store,
)
from app.services.haravan_order_service import haravan_order_service
from app.services.inventory_service import InventoryService
from app.services.channel_registry import channel_registry
from app.modules.grabmart.adapter import GrabMartChannelAdapter
from app.modules.shopeefood.adapter import ShopeeFoodChannelAdapter
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.services.poppies_service import poppies_service
from app.services.poppies_sync_worker import PoppiesSyncWorker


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


def _make_user(
    *,
    uid: str = "u-1",
    username: str = "cs_dispatcher",
    role: UserRole = UserRole.CS,
    store: Store | None = None,
    is_superuser: bool = False,
) -> User:
    u = User(
        id=uid,
        username=username,
        email=f"{username}@namanmarket.com.vn",
        hashed_password=hash_password("StrongPass123!"),
        full_name=f"User {username}",
        role=role.value,
        store_id=store.id if store else None,
        is_active=True,
        is_superuser=is_superuser,
    )
    if store is not None:
        u.store = store
    return u


# ---------------------------------------------------------------------------
# 1. CS Role RBAC & Order Dispatcher Scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cs_role_guards_and_channel_mutation_denial():
    assert UserRole.CS.value == "CS"
    cs_user = _make_user(role=UserRole.CS)
    staff_unassigned = _make_user(uid="u-2", username="staff0", role=UserRole.STAFF)
    admin_user = _make_user(uid="u-3", username="root", role=UserRole.SUPER_ADMIN, is_superuser=True)

    assert await require_order_dispatcher(cs_user) is cs_user
    assert await require_order_operator(cs_user) is cs_user
    assert has_cross_store_read_access(cs_user) is True
    assert has_cross_store_read_access(staff_unassigned) is False

    for guard in (require_staff, require_store_manager, require_super_admin):
        with pytest.raises(ForbiddenError):
            await guard(cs_user)

    from app.services.authz_service import authz_service

    cs_ctx = authz_service.resolve_context_sync(cs_user)
    assert cs_ctx.can("orders.dispatch") is True
    assert cs_ctx.can("catalog.manage") is False
    assert cs_ctx.can("inventory.update_stock") is False
    assert cs_ctx.can("system.admin") is False

    ro_ctx = authz_service.resolve_context_sync(_make_user(uid="u-4", username="ro", role=UserRole.READ_ONLY))
    assert ro_ctx.can("orders.view") is True
    assert ro_ctx.can("orders.process") is False
    assert ro_ctx.can("inventory.update_stock") is False
    assert ro_ctx.can("catalog.manage") is False

    admin_ctx = authz_service.resolve_context_sync(admin_user)
    assert admin_ctx.can("system.admin") is True


@pytest.mark.asyncio
async def test_cs_api_allowed_reads_and_forbidden_mutations(db_session: AsyncSession):
    await ChannelService.ensure_default_stores(db_session)
    cs_user = _make_user(role=UserRole.CS)

    async def override_db():
        yield db_session

    app.dependency_overrides[get_current_user] = lambda: cs_user
    app.dependency_overrides[get_db] = override_db

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            with (
                patch("app.services.order_service.OrderService.list_orders", new_callable=AsyncMock, return_value=([], 0)),
                patch(
                    "app.services.order_service.OrderService.get_order_summary",
                    new_callable=AsyncMock,
                    return_value={
                        "pending_count": 0,
                        "preparing_count": 0,
                        "ready_count": 0,
                        "delivering_count": 0,
                        "delivered_today_count": 0,
                        "cancelled_today_count": 0,
                        "revenue_today": 0.0,
                    },
                ),
                patch(
                    "app.services.inventory_service.InventoryService.get_store_inventory_overview",
                    new_callable=AsyncMock,
                    return_value=(
                        [],
                        0,
                        {
                            "store_code": "10008",
                            "store_name": "Nam An Market - Kho Online Ecom",
                            "total_skus": 0,
                            "in_stock_count": 0,
                            "out_of_stock_count": 0,
                            "low_stock_count": 0,
                            "in_stock_skus": 0,
                            "out_of_stock_skus": 0,
                            "low_stock_skus": 0,
                            "categories_count": 0,
                        },
                    ),
                ),
                patch(
                    "app.services.report_service.report_service.get_full_analytics",
                    new_callable=AsyncMock,
                    return_value={
                        "filter_from": None,
                        "filter_to": None,
                        "summary": {},
                        "channels": [],
                        "stores": [],
                        "daily_trends": [],
                    },
                ),
            ):
                assert (await ac.get("/api/v1/orders")).status_code == 200
                assert (await ac.get("/api/v1/orders/summary")).status_code == 200
                stores_res = await ac.get("/api/v1/stores")
                assert stores_res.status_code == 200
                store_codes = {s["code"] for s in stores_res.json()["data"]}
                assert "10008" in store_codes
                assert (await ac.get("/api/v1/inventory/overview?store_code=10008")).status_code == 200
                assert (await ac.get("/api/v1/reports/analytics")).status_code == 200

            # Forbidden mutations & admin endpoints for CS
            assert (await ac.patch("/api/v1/orders/ord-1/status", json={"new_status": "ACCEPTED"})).status_code == 403
            assert (
                await ac.patch(
                    "/api/v1/inventory/toggle",
                    json={"store_code": "10001", "sku": "SKU-1", "is_out_of_stock": True},
                )
            ).status_code == 403
            assert (
                await ac.patch(
                    "/api/v1/inventory/quick-update",
                    json={"store_code": "10001", "sku": "SKU-1", "new_stock": 5, "sync_to_channels": False},
                )
            ).status_code == 403
            assert (await ac.post("/api/v1/inventory/sync-all?store_code=10001")).status_code == 403
            assert (
                await ac.post("/api/v1/stores", json={"code": "10099", "name": "Blocked Store"})
            ).status_code == 403
            assert (await ac.get("/api/v1/users")).status_code == 403
            assert (await ac.post("/api/v1/haravan/orders/ord-1/pack")).status_code == 403
            assert (await ac.post("/api/v1/haravan/orders/ord-1/complete", json={"actual_total": 10000})).status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_cs_can_dispatch_haravan_order_to_store_10008(db_session: AsyncSession):
    cs_user = _make_user(role=UserRole.CS)
    assert haravan_order_service._has_global_access(cs_user, allow_read_only=False) is True

    db_session.add(
        HaravanOrder(
            id="999001",
            order_number="#NA999001",
            order_processing_status="Đơn hàng mới",
            assigned_store=None,
            payload={
                "id": "999001",
                "order_number": "#NA999001",
                "line_items": [{"sku": "001020", "quantity": 1}],
            },
            internal={
                "order_processing_status": "Đơn hàng mới",
                "assigned_store": None,
                "history": [],
            },
        )
    )
    await db_session.commit()

    async def _override_db():
        yield db_session

    app.dependency_overrides[get_current_user] = lambda: cs_user
    app.dependency_overrides[get_db] = _override_db
    try:
        with patch(
            "app.services.haravan_order_service.arito_service.get_inventory_by_skus",
            new_callable=AsyncMock,
            return_value={"001020": {"10008": 15}},
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                assign_res = await ac.post(
                    "/api/v1/haravan/orders/999001/assign",
                    json={"store_code": "10008", "reason": "Khách online", "note": "Giao tu kho 10008"},
                )
                assert assign_res.status_code == 200
                body = assign_res.json()
                assert body["success"] is True
                assert body["data"]["internal"]["assigned_store"] == "10008"
                assert body["data"]["internal"]["order_processing_status"] == "Đã phân tuyến"

                reassign_res = await ac.post(
                    "/api/v1/haravan/orders/999001/reassign",
                    json={"reason": "Khách hàng yêu cầu đổi cửa hàng", "note": "Chuyen cua hang"},
                )
                assert reassign_res.status_code == 200
                assert reassign_res.json()["data"]["internal"]["assigned_store"] is None
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 2. Store 10008 (Receive-Only) Isolation
# ---------------------------------------------------------------------------


def test_store_10008_constants():
    codes = [s["code"] for s in DEFAULT_STORES]
    assert "10008" in codes
    assert "10008" in NON_DELIVERY_APP_STORE_CODES
    assert is_delivery_app_store("10008") is False
    assert is_delivery_app_store("10001") is True
    assert is_delivery_app_store(None) is False


@pytest.mark.asyncio
async def test_store_10008_seeded_without_delivery_app_mappings(db_session: AsyncSession):
    for adp in (ShopeeFoodChannelAdapter(), GrabMartChannelAdapter(), ShopeeMartChannelAdapter()):
        if not channel_registry.get(adp.channel_code):
            channel_registry.register(adp)

    await ChannelService.ensure_default_stores(db_session)
    stores = (await db_session.execute(select(Store).order_by(Store.code))).scalars().all()
    assert [s.code for s in stores] == ["10001", "10004", "10005", "10006", "10008"]

    # Reconcile Grab / ShopeeFood / ShopeeMart: store 10008 must receive 0 channel mappings
    fake_channels_resp = {
        "channels": [
            {"channel_code": "GRAB", "channel_name": "GrabMart", "is_active": True},
            {"channel_code": "SHOPEEFOOD", "channel_name": "ShopeeFood", "is_active": True},
            {"channel_code": "SHOPEEMART", "channel_name": "ShopeeMart", "is_active": True},
        ],
        "source": "mock_poppies",
    }
    with patch.object(
        poppies_service.client,
        "get_pricing_channels",
        new_callable=AsyncMock,
        return_value=fake_channels_resp,
    ):
        summary = await poppies_service.reconcile_channels_from_poppies(db_session, sync_store_outlets=True)

    store_10008 = (await db_session.execute(select(Store).where(Store.code == "10008"))).scalar_one()
    mappings_10008 = (
        await db_session.execute(select(StoreChannelMapping).where(StoreChannelMapping.store_id == store_10008.id))
    ).scalars().all()
    assert mappings_10008 == []
    assert summary["store_mappings_created"] == 12  # 4 retail stores x 3 channels

    # Seed sample catalog also creates inventory for 10008 without creating channel mappings for 10008
    await InventoryService.seed_sample_catalog(db_session)
    mappings_10008_after_seed = (
        await db_session.execute(select(StoreChannelMapping).where(StoreChannelMapping.store_id == store_10008.id))
    ).scalars().all()
    inv_10008 = (
        await db_session.execute(select(StoreInventory).where(StoreInventory.store_id == store_10008.id))
    ).scalars().all()
    assert mappings_10008_after_seed == []
    assert len(inv_10008) > 0


@pytest.mark.asyncio
async def test_poppies_sync_worker_skips_store_10008(db_session: AsyncSession):
    await ChannelService.ensure_default_stores(db_session)
    db_session.add(
        Channel(code="GRAB", name="GrabMart", is_active=True, config={"has_partner_pricing": True})
    )
    await db_session.commit()

    class _SQLiteLockProxy:
        def __init__(self, inner: AsyncSession):
            self._inner = inner

        async def execute(self, stmt, *args, **kwargs):
            if "pg_try_advisory_lock" in str(stmt) or "pg_advisory_unlock" in str(stmt):
                m = MagicMock()
                m.scalar.return_value = True
                return m
            return await self._inner.execute(stmt, *args, **kwargs)

        def __getattr__(self, item):
            return getattr(self._inner, item)

    class _SessionCM:
        async def __aenter__(self):
            return _SQLiteLockProxy(db_session)

        async def __aexit__(self, exc_type, exc, tb):
            return False

    worker = PoppiesSyncWorker()
    worker._channels_reconciled = True
    seen_branches = []

    async def _fake_sync_snapshot(*, branch_code, **kwargs):
        seen_branches.append(branch_code)
        return {"prices_updated": 0, "blocked_skus_count": 0}

    with (
        patch("app.services.poppies_sync_worker.AsyncSessionLocal", return_value=_SessionCM()),
        patch(
            "app.services.poppies_sync_worker.poppies_service.sync_channel_pricing_snapshot",
            side_effect=_fake_sync_snapshot,
        ),
        patch(
            "app.services.poppies_sync_worker.poppies_service.sync_stock_cttk_realtime",
            new_callable=AsyncMock,
            return_value={"total_cttk_records": 0, "inventories_updated": 0, "availability_changed_skus": []},
        ),
        patch(
            "app.services.poppies_sync_worker.poppies_service.sync_channel_names_from_poppies",
            new_callable=AsyncMock,
            return_value={"updated_count": 0},
        ),
        patch(
            "app.services.poppies_sync_worker.propagate_channel_menu_to_external_channel",
            new_callable=AsyncMock,
            return_value={"stores_pushed": 0},
        ),
    ):
        res = await worker.sync_once(force_full=True)

    assert res["success"] is True
    assert "10008" not in seen_branches
    assert set(seen_branches) == {"10001", "10004", "10005", "10006"}


# ---------------------------------------------------------------------------
# 3. Pure PostgreSQL User Creation, RBAC Preservation & Password Reset
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pg_user_create_and_superadmin_password_reset_revokes_tokens(db_session: AsyncSession):
    await ChannelService.ensure_default_stores(db_session)
    st_10001 = (await db_session.execute(select(Store).where(Store.code == "10001"))).scalar_one()

    created_user = await auth_service.create_user(
        db_session,
        UserCreate(
            username="nv.cs01",
            email="nv.cs01@namanmarket.com.vn",
            full_name="Nguyen Van CS",
            role=UserRole.STORE_MANAGER,
            store_id=st_10001.id,
            password="InitialPass123!",
        ),
    )
    assert created_user.role == UserRole.STORE_MANAGER.value
    assert created_user.store_id == st_10001.id
    assert created_user.is_superuser is False

    # Switch to CS clears store_id unless specified
    await auth_service.update_user(
        db_session,
        created_user.id,
        UserUpdate(role=UserRole.CS),
    )
    assert created_user.role == UserRole.CS.value
    assert created_user.store_id is None

    # SuperAdmin password reset works directly in PostgreSQL and bumps token_version
    prev_ver = int(created_user.token_version or 0)
    await auth_service.update_user(
        db_session,
        created_user.id,
        UserUpdate(password="ResetPass456!"),
    )
    assert created_user.token_version == prev_ver + 1

    # Can log in immediately with new password
    logged_in_user, token_resp = await auth_service.authenticate_user(
        db_session,
        username_or_email="nv.cs01",
        password="ResetPass456!",
    )
    assert logged_in_user.id == created_user.id
    assert token_resp.access_token


# ---------------------------------------------------------------------------
# 4. Username-Only Login Tests (No Email Lookup)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pg_login_rejects_email_and_accepts_username(db_session: AsyncSession):
    u = User(
        id="u-pg-login-1",
        username="nv.cs01",
        email="cs01@namanmarket.com.vn",
        hashed_password=hash_password("StrongPass123!"),
        full_name="Nhan Vien CS 01",
        role=UserRole.CS.value,
        is_active=True,
        is_superuser=False,
    )
    db_session.add(u)
    await db_session.commit()

    with pytest.raises(UnauthorizedError):
        await auth_service.authenticate_user(
            db_session,
            username_or_email="cs01@namanmarket.com.vn",
            password="StrongPass123!",
        )

    logged_in_user, token_resp = await auth_service.authenticate_user(
        db_session,
        username_or_email="NV.CS01",
        password="StrongPass123!",
    )
    assert logged_in_user.username == "nv.cs01"
    assert token_resp.access_token


# ---------------------------------------------------------------------------
# 5. Template Smoke Verification
# ---------------------------------------------------------------------------


def test_templates_contain_cs_store_10008_and_pure_pg_users_ui():
    root = Path(__file__).resolve().parents[1] / "app" / "templates"
    base_html = (root / "base.html").read_text(encoding="utf-8")
    users_html = (root / "users.html").read_text(encoding="utf-8")
    orders_html = (root / "orders.html").read_text(encoding="utf-8")
    inventory_html = (root / "inventory.html").read_text(encoding="utf-8")
    reports_html = (root / "reports.html").read_text(encoding="utf-8")
    login_html = (root / "login.html").read_text(encoding="utf-8")

    assert ("Toàn chuỗi" in base_html or "Chưa gán chi nhánh" in base_html)
    assert "/api/v1/users/roles" in users_html
    assert "sync-mongo" not in users_html
    assert "hr-sync" not in users_html
    assert "getOrderCaps" in orders_html and "can('orders.process')" in orders_html
    assert "allowed_stores" in inventory_html
    assert "can('inventory.update_stock')" in inventory_html
    assert "allowed_stores" in reports_html and "can('reports.view_financial')" in reports_html
    assert "Tên đăng nhập (Username)" in login_html
    assert "hoặc email" not in login_html
    assert "Tài khoản dùng thử phân quyền" not in login_html
    assert "selectDemoAccount" not in login_html


@pytest.mark.asyncio
async def test_lifespan_non_debug_seeds_default_stores(db_session: AsyncSession):
    """Verify DEBUG=False startup path does not hit UnboundLocalError and ensures stores exist."""
    from app.main import lifespan

    class _SessionCM:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _ConnCM:
        async def __aenter__(self):
            m = MagicMock()
            m.execute = AsyncMock(return_value=MagicMock())
            return m

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_engine = MagicMock()
    fake_engine.connect.return_value = _ConnCM()
    fake_engine.dispose = AsyncMock()

    with (
        patch("app.main.settings.DEBUG", False),
        patch("app.main.settings.ENVIRONMENT", "production"),
        patch("app.main.engine", fake_engine),
        patch("app.main.AsyncSessionLocal", return_value=_SessionCM()),
        patch("app.modules.shopeemart.service.shopeemart_client.hydrate_from_db", new_callable=AsyncMock),
        patch("app.modules.haravan.sync_worker.haravan_sync_worker.start_background_worker"),
        patch("app.services.poppies_sync_worker.poppies_sync_worker.start_background_worker"),
        patch("app.services.shopeemart_sync_worker.shopeemart_sync_worker.start_background_worker"),
        patch("app.main._stop_worker", new_callable=AsyncMock),
    ):
        async with lifespan(app):
            pass

    stores = (await db_session.execute(select(Store).order_by(Store.code))).scalars().all()
    assert "10008" in [s.code for s in stores]
