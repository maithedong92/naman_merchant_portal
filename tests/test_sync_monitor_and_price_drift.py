"""
Tests for Unified Cross-Channel Sync Observability & Zero-Leak `/system-status` Incident System.
"""

import asyncio
import pathlib
import re
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_db
from app.core.database import Base, get_optional_db
from app.core.rbac import WEB_ROUTE_BY_PATH, WEB_ROUTE_MAP
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models.operational_error import ErrorStatus, OperationalErrorLog
from app.models.rbac import Role, RolePermission, RoleRoutePermission, UserRouteOverride, UserStore
from app.models.store import Store
from app.models.sync_event import ChannelSyncEvent
from app.models.user import User, UserRole
from app.services.error_service import error_service
from app.services.sync_monitor_service import (
    SyncMonitorService,
    classify_sync_error,
    sync_monitor_service,
)


async def _make_sync_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[
                    ChannelSyncEvent.__table__,
                    OperationalErrorLog.__table__,
                    Role.__table__,
                    RolePermission.__table__,
                    RoleRoutePermission.__table__,
                    UserRouteOverride.__table__,
                    UserStore.__table__,
                    Store.__table__,
                    User.__table__,
                ],
            )
        )
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


def test_classify_sync_error_identifies_all_root_causes():
    # 1. ShopeeMart promo price lock
    src, label, _ = classify_sync_error(
        "product.error_update_price_fail: Cannot update price for variation because the product has promotion"
    )
    assert src == "PLATFORM_PROMO_LOCK"
    assert "ctkm" in label.lower()

    # 2. Platform auth/token expiry
    src, _, _ = classify_sync_error("HTTP 401 invalid_access_token expired")
    assert src == "PLATFORM_AUTH"

    # 3. Rate limit
    src, _, _ = classify_sync_error("HTTP 429 Too Many Requests: rate limit exceeded")
    assert src == "PLATFORM_RATE_LIMIT"

    # 4. SKU not found on platform
    src, _, _ = classify_sync_error("item_id not found on ShopeeMart outlet")
    assert src == "PLATFORM_NOT_FOUND"

    # 5. UMP price guard
    src, _, _ = classify_sync_error("PRICE_ANOMALY_BLOCKED: drop exceeds 50%")
    assert src == "UMP_PRICE_GUARD"

    # 6. ERP source error
    src, _, _ = classify_sync_error("AritoSQLConnectionError: timeout querying dbo.cttk")
    assert src == "ERP_SOURCE_ERROR"

    # 7. Network timeout
    src, _, _ = classify_sync_error("httpx.ReadTimeout: timed out reading response")
    assert src == "NETWORK_ERROR"

    # 8. Validation error
    src, _, _ = classify_sync_error("error_param: invalid price format")
    assert src == "PLATFORM_VALIDATION"

    # 9. Unknown fallback -> UMP_ADAPTER_ERROR
    src, _, _ = classify_sync_error("KeyError: 'unexpected_internal_field'")
    assert src == "UMP_ADAPTER_ERROR"


def test_zero_leak_sync_failure_mandatorily_writes_system_status_and_isolates_from_stock_autoresolve():
    async def _run():
        engine, factory = await _make_sync_db()
        try:
            async with factory() as db:
                svc = SyncMonitorService()

                # Record a ShopeeMart PRICE failure caused by active promotion
                ev = await svc.record_sync_event(
                    db,
                    channel_code="SHOPEEMART",
                    store_code="10008",
                    sync_type="PRICE",
                    status="FAILED",
                    sku="290018561000",
                    sku_count=1,
                    success_count=0,
                    failed_count=1,
                    trigger_source="POPPIES_PUSH",
                    summary_message="ShopeeMart từ chối cập nhật giá SKU 290018561000",
                    root_cause_detail="product.error_update_price_fail: Cannot update price for variation because the product has promotion",
                    items_sample=[{"sku": "290018561000", "target_price": 45000}],
                )
                await db.commit()

                # Zero-leak assertion: ChannelSyncEvent MUST link to an OperationalErrorLog row
                assert ev.error_source == "PLATFORM_PROMO_LOCK"
                assert ev.incident_id is not None

                inc = (
                    await db.execute(
                        select(OperationalErrorLog).where(OperationalErrorLog.id == ev.incident_id)
                    )
                ).scalar_one_or_none()
                assert inc is not None
                assert inc.resolution_status == ErrorStatus.OPEN.value
                assert inc.error_code == "SHOPEEMART_PRICE_PLATFORM_PROMO_LOCK"
                assert inc.module == "SHOPEEMART"

                # Simulate subsequent successful ShopeeMart STOCK sync auto-resolving SHOPEEMART_STOCK_SYNC_ERROR:
                # MUST NOT falsely resolve the dedicated PRICE incident!
                await error_service.auto_resolve_by_code(
                    db,
                    error_code="SHOPEEMART_STOCK_SYNC_ERROR",
                    module="SHOPEEMART",
                    resolution_notes="Stock sync recovered",
                )
                await db.commit()

                refreshed_inc = (
                    await db.execute(
                        select(OperationalErrorLog).where(OperationalErrorLog.id == ev.incident_id)
                    )
                ).scalar_one()
                assert refreshed_inc.resolution_status == ErrorStatus.OPEN.value

                # Verify SUCCESS event does NOT create an incident
                ok_ev = await svc.record_sync_event(
                    db,
                    channel_code="HARAVAN",
                    sync_type="STOCK",
                    status="SUCCESS",
                    sku_count=50,
                    success_count=50,
                    failed_count=0,
                    trigger_source="SCHEDULER",
                    summary_message="Haravan sync tồn thành công 50 SKU",
                )
                await db.commit()
                assert ok_ev.incident_id is None
                assert ok_ev.error_source is None

                # Verify overview aggregates correctly
                overview = await svc.get_overview(db, hours=24)
                assert overview["total_events"] == 2
                assert overview["failed_events"] == 1
                assert overview["open_sync_incidents"] == 1
                assert any(b["error_source"] == "PLATFORM_PROMO_LOCK" for b in overview["by_error_source"])
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_sync_monitor_rbac_registration_and_api_endpoints():
    # Canonical RBAC route registry check
    assert "route.sync_monitor" in WEB_ROUTE_MAP
    assert "/admin/sync-monitor" in WEB_ROUTE_BY_PATH
    assert WEB_ROUTE_MAP["route.sync_monitor"].default_cap == "system.view_health"

    async def _run():
        engine, factory = await _make_sync_db()
        try:
            async with factory() as db:
                role_admin = Role(
                    id="role-admin-sync",
                    code="HEAD_OFFICE_MANAGER",
                    name_vi="Head Office Manager",
                    role_rank=80,
                    is_active=True,
                )
                role_staff = Role(
                    id="role-staff-sync",
                    code="STORE_STAFF",
                    name_vi="Store Staff",
                    role_rank=20,
                    is_active=True,
                )
                db.add_all([role_admin, role_staff])
                await db.flush()
                db.add_all([
                    RolePermission(role_id=role_admin.id, permission_key="system.view_health"),
                    RolePermission(role_id=role_admin.id, permission_key="inventory.update_stock"),
                    RoleRoutePermission(role_id=role_admin.id, route_key="route.sync_monitor", is_allowed=True),
                ])

                u_admin = User(
                    id="u-sync-admin",
                    username="sync_ops_mgr",
                    email="sync_ops_mgr@namanmarket.com",
                    full_name="Sync Ops Manager",
                    hashed_password=hash_password("StrongPass123!"),
                    role=UserRole.STORE_MANAGER.value,
                    role_id=role_admin.id,
                    store_scope="ALL_STORES",
                    is_active=True,
                    is_superuser=False,
                    authz_version=1,
                )
                u_staff = User(
                    id="u-sync-staff",
                    username="sync_store_staff",
                    email="sync_store_staff@namanmarket.com",
                    full_name="Sync Store Staff",
                    hashed_password=hash_password("StrongPass123!"),
                    role=UserRole.STAFF.value,
                    role_id=role_staff.id,
                    store_scope="ALL_STORES",
                    is_active=True,
                    is_superuser=False,
                    authz_version=1,
                )
                db.add_all([u_admin, u_staff])

                await sync_monitor_service.record_sync_event(
                    db,
                    channel_code="SHOPEEMART",
                    store_code="10008",
                    sync_type="NAME",
                    status="FAILED",
                    sku="290009739000",
                    sku_count=1,
                    success_count=0,
                    failed_count=1,
                    trigger_source="POPPIES_NAME_PUSH",
                    summary_message="Lỗi đồng bộ tên sản phẩm ShopeeMart",
                    root_cause_detail="error_param: item_name too long",
                )
                await db.commit()

            async def _override_get_db():
                async with factory() as session:
                    yield session

            app.dependency_overrides[get_db] = _override_get_db
            app.dependency_overrides[get_optional_db] = _override_get_db
            try:
                tok_admin, _ = create_access_token(data={"sub": "u-sync-admin", "username": "sync_ops_mgr", "role": "STORE_MANAGER", "ver": 0})
                tok_staff, _ = create_access_token(data={"sub": "u-sync-staff", "username": "sync_store_staff", "role": "STAFF", "ver": 0})

                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    # 1. Unauthorized role gets 403
                    r_forbid = await client.get(
                        "/api/v1/sync-monitor/overview",
                        headers={"Authorization": f"Bearer {tok_staff}"},
                    )
                    assert r_forbid.status_code == 403

                    # 2. Authorized user gets overview + filtered events
                    r_ov = await client.get(
                        "/api/v1/sync-monitor/overview?hours=24",
                        headers={"Authorization": f"Bearer {tok_admin}"},
                    )
                    assert r_ov.status_code == 200
                    ov_data = r_ov.json()["data"]
                    assert ov_data["total_events"] == 1
                    assert ov_data["failed_events"] == 1
                    assert ov_data["open_sync_incidents"] == 1

                    r_ev = await client.get(
                        "/api/v1/sync-monitor/events?channel_code=SHOPEEMART&sync_type=NAME&status=FAILED",
                        headers={"Authorization": f"Bearer {tok_admin}"},
                    )
                    assert r_ev.status_code == 200
                    items = r_ev.json()["data"]["items"]
                    assert len(items) == 1
                    assert items[0]["error_source"] == "PLATFORM_VALIDATION"
                    assert items[0]["incident_id"] is not None

                    # 3. SSR page accessible for authorized user (via naman_access_token cookie)
                    client.cookies.set("naman_access_token", tok_admin)
                    r_ssr = await client.get("/admin/sync-monitor")
                    assert r_ssr.status_code == 200
                    assert "Giám Sát Đồng Bộ Đa Kênh" in r_ssr.text
                    client.cookies.clear()

                    # 4. Scan endpoint invokes multi-channel service cleanly
                    with patch.object(
                        sync_monitor_service,
                        "scan_all_channels_price_drift",
                        new=AsyncMock(return_value={"checked_items": 10, "drifted_count": 0, "channel_audits": [], "drifted_items": []}),
                    ):
                        r_scan = await client.post(
                            "/api/v1/sync-monitor/scan-price-drift",
                            json={"channel_code": "ALL"},
                            headers={"Authorization": f"Bearer {tok_admin}"},
                        )
                        assert r_scan.status_code == 200
                        assert r_scan.json()["success"] is True

                    # 5. Retry price endpoint invokes service cleanly
                    with patch.object(
                        sync_monitor_service,
                        "retry_sku_price_push",
                        new=AsyncMock(return_value={"status": "SUCCESS", "sku": "290018561000"}),
                    ):
                        r_retry = await client.post(
                            "/api/v1/sync-monitor/retry-price",
                            json={"channel_code": "SHOPEEMART", "sku": "290018561000"},
                            headers={"Authorization": f"Bearer {tok_admin}"},
                        )
                        assert r_retry.status_code == 200
                        assert r_retry.json()["data"]["status"] == "SUCCESS"
            finally:
                app.dependency_overrides.pop(get_db, None)
                app.dependency_overrides.pop(get_optional_db, None)
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_sync_monitor_template_uses_only_compiled_tailwind_classes():
    repo_root = pathlib.Path(__file__).resolve().parents[1]
    css = (repo_root / "app" / "static" / "css" / "tailwind.css").read_text(encoding="utf-8")
    html = (repo_root / "app" / "templates" / "sync_monitor.html").read_text(encoding="utf-8")
    sys_html = (repo_root / "app" / "templates" / "system_status.html").read_text(encoding="utf-8")

    assert "/admin/sync-monitor" in sys_html

    def _css_escape(cls: str) -> str:
        return "." + "".join("\\" + ch if ch in ":/[].%" else ch for ch in cls)

    classes = set()
    for m in re.findall(r'class=["\']([^"\']+)["\']', html):
        for tok in re.split(r"\s+", m):
            if re.match(r"^([a-z0-9\-]+:)*[a-z][a-z0-9\-\[\]/\.#]+$", tok):
                classes.add(tok)

    missing = [c for c in sorted(classes) if _css_escape(c) not in css]
    assert missing == [], f"Uncompiled Tailwind classes found in sync_monitor.html: {missing}"


def test_scan_shopeemart_price_drift_handles_orm_channel_product_mapping():
    from app.models.channel import Channel
    from app.models.product import ChannelProductMapping, Product
    from app.models.store import StoreChannelMapping
    from app.modules.shopeemart.service import shopeemart_client

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        Channel.__table__,
                        Store.__table__,
                        StoreChannelMapping.__table__,
                        Product.__table__,
                        ChannelProductMapping.__table__,
                        ChannelSyncEvent.__table__,
                        OperationalErrorLog.__table__,
                    ],
                )
            )
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as db:
                ch = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True)
                st = Store(id="st-10008", code="10008", name="Nam An 10008", is_active=True)
                scm = StoreChannelMapping(
                    id="scm-1",
                    store_id=st.id,
                    channel_id=ch.id,
                    partner_store_id="1601428430",
                    is_active=True,
                )
                prod = Product(
                    id="prod-1",
                    sku="290010320000",
                    name="Táo Envy",
                    base_price=126900.0,
                    conversion_rate=2.0,
                    is_active=True,
                    metadata_json={"shopee_items_by_shop": {"1601428430": 123456}},
                )
                cpm = ChannelProductMapping(
                    id="cpm-1",
                    channel_id=ch.id,
                    product_id=prod.id,
                    is_enabled=True,
                    custom_price=126900.0,
                )
                db.add_all([ch, st, scm, prod, cpm])
                await db.commit()

                fake_resp = {
                    "response": {
                        "item_list": [
                            {
                                "item_id": 123456,
                                "item_status": "NORMAL",
                                "price_info": [{"original_price": 126900.0, "current_price": 126900.0}],
                            }
                        ]
                    }
                }
                with (
                    patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
                    patch.object(shopeemart_client, "_pick_best_shop_id", return_value="1601428430"),
                    patch.object(shopeemart_client, "get_item_base_info", new=AsyncMock(return_value=fake_resp)),
                ):
                    res = await sync_monitor_service.scan_shopeemart_price_drift(db, trigger_source="TEST")
                    await db.commit()

                assert res["checked_items"] == 1
                assert res["drifted_count"] == 1
                assert res["drifted_items"][0]["error_source"] == "CONVERSION_RATE_DRIFT"
                assert res["incident_id"] is not None
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_shopeemart_promo_price_lock_forces_oos_holds_stock_zero_and_auto_restores_on_unlock():
    """
    End-to-end lifecycle for PLATFORM_PROMO_LOCK OOS guard on ShopeeMart:
    1. Price push fails with promo lock -> immediately pushes stock=0 & persists promo_price_lock_oos.
    2. Subsequent stock-only sync (available_stock=20) retries price FIRST -> still locked -> holds stock=0 (never restores 20!).
    3. Promo ends & next sync retries price -> update_price succeeds -> clears lock & restores stock=20 automatically!
    """
    from app.models.channel import Channel
    from app.models.product import ChannelProductMapping, Product
    from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
    from app.modules.shopeemart.service import shopeemart_client
    from app.services.channel_service import channel_service
    from app.services.sync_monitor_service import get_promo_price_lock

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        Channel.__table__,
                        Product.__table__,
                        ChannelProductMapping.__table__,
                        ChannelSyncEvent.__table__,
                        OperationalErrorLog.__table__,
                    ],
                )
            )
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as db:
                ch = Channel(id="ch-sm-lock", code="SHOPEEMART", name="ShopeeMart", is_active=True)
                prod = Product(
                    id="prod-promo-lock",
                    sku="290024798000",
                    name="Rượu vang Odfjell",
                    base_price=864900.0,
                    conversion_rate=1.0,
                    is_active=True,
                    metadata_json={"shopee_items_by_shop": {"1925850296": 58172230962}},
                )
                db.add_all([ch, prod])
                await db.commit()

                adapter = ShopeeMartChannelAdapter()
                stock_calls = []

                async def _fake_update_stock(*, shop_id, item_id, stock_list, **kwargs):
                    stock_calls.append({"shop_id": shop_id, "item_id": item_id, "stock": stock_list[0]["seller_stock"][0]["stock"]})
                    return {"error": "", "response": {}}

                promo_err = RuntimeError(
                    "product.error_update_price_fail: Cannot update price for variation because the product has promotion"
                )

                with (
                    patch.object(channel_service, "is_feature_enabled", new=AsyncMock(return_value=True)),
                    patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
                    patch.object(shopeemart_client, "_pick_best_shop_id", return_value="1925850296"),
                    patch.object(shopeemart_client, "get_mart_shop_id", return_value=""),
                    patch.object(type(shopeemart_client), "is_configured", property(lambda self: True)),
                    patch.object(shopeemart_client, "update_stock", new=AsyncMock(side_effect=_fake_update_stock)),
                    patch.object(shopeemart_client, "update_price", new=AsyncMock(side_effect=promo_err)) as mock_price,
                ):
                    # Step 1: Initial push with stock=15 & new price=864900 hits PLATFORM_PROMO_LOCK
                    res1 = await adapter.sync_inventory(
                        store_id="st-10006",
                        partner_store_id="1925850296",
                        stock_items=[{"sku": "290024798000", "available_stock": 15, "price": 864900.0}],
                        db=db,
                    )
                    assert res1.success is False
                    assert "290024798000" in (res1.details.get("forced_oos_skus") or [])
                    # Last update_stock call MUST be stock=0 (forced OOS!)
                    assert stock_calls[-1]["stock"] == 0
                    # Lock MUST be persisted on Product.metadata_json
                    p_ref = (await db.execute(select(Product).where(Product.sku == "290024798000"))).scalar_one()
                    lock = get_promo_price_lock(p_ref, "SHOPEEMART", "1925850296")
                    assert lock is not None
                    assert lock["target_price"] == 864900.0

                    # Step 2: Subsequent stock-only sync (available_stock=20, price=None) while STILL locked
                    stock_calls.clear()
                    res2 = await adapter.sync_inventory(
                        store_id="st-10006",
                        partner_store_id="1925850296",
                        stock_items=[{"sku": "290024798000", "available_stock": 20}],
                        db=db,
                    )
                    assert res2.success is False
                    # MUST NEVER flash stock=20; ONLY pushes stock=0!
                    assert len(stock_calls) == 1
                    assert stock_calls[0]["stock"] == 0
                    assert mock_price.await_count == 2

                # Step 3: Promotion ends -> update_price succeeds -> lock cleared & stock=20 restored!
                stock_calls.clear()
                with (
                    patch.object(channel_service, "is_feature_enabled", new=AsyncMock(return_value=True)),
                    patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
                    patch.object(shopeemart_client, "_pick_best_shop_id", return_value="1925850296"),
                    patch.object(shopeemart_client, "get_mart_shop_id", return_value=""),
                    patch.object(type(shopeemart_client), "is_configured", property(lambda self: True)),
                    patch.object(shopeemart_client, "update_stock", new=AsyncMock(side_effect=_fake_update_stock)),
                    patch.object(shopeemart_client, "update_price", new=AsyncMock(return_value={"error": ""})),
                ):
                    res3 = await adapter.sync_inventory(
                        store_id="st-10006",
                        partner_store_id="1925850296",
                        stock_items=[{"sku": "290024798000", "available_stock": 20}],
                        db=db,
                    )
                    assert res3.success is True
                    assert len(stock_calls) == 1
                    assert stock_calls[0]["stock"] == 20
                    p_unlocked = (await db.execute(select(Product).where(Product.sku == "290024798000"))).scalar_one()
                    assert get_promo_price_lock(p_unlocked, "SHOPEEMART", "1925850296") is None
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_shopee_mall_promo_price_lock_holds_stock_zero_until_price_sync_succeeds(tmp_path, monkeypatch):
    """Shopee Mall sync_price promo lock must push stock=0 & hold stock=0 in sync_stock until price sync succeeds."""
    from app.models.channel import Channel
    from app.models.inventory import StoreInventory
    from app.models.product import ChannelProductMapping, Product
    from app.models.shopee_mapping import ShopeeItemMapping, ShopeeSyncSetting
    from app.models.sync_log import SyncLog
    from app.modules.shopee.client import ShopeeMallClient
    from app.modules.shopee.inventory_price_service import ShopeeCatalogPriceStockService
    from app.services.sync_monitor_service import get_promo_price_lock

    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_CREDENTIALS_STORE_PATH", tmp_path / "creds.json")
    monkeypatch.setattr("app.modules.shopee.client.SHOPEE_TOKEN_STORE_PATH", tmp_path / "tokens.json")

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        Channel.__table__,
                        Store.__table__,
                        Product.__table__,
                        ChannelProductMapping.__table__,
                        StoreInventory.__table__,
                        ShopeeSyncSetting.__table__,
                        ShopeeItemMapping.__table__,
                        SyncLog.__table__,
                        ChannelSyncEvent.__table__,
                        OperationalErrorLog.__table__,
                    ],
                )
            )
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as db:
                ch = Channel(id="ch-mall", code="SHOPEE", name="Shopee Mall", is_active=True)
                st = Store(id="st-10008", code="10008", name="Nam An 10008", is_active=True)
                prod = Product(
                    id="prod-mall-1",
                    sku="SKU_MALL_LOCK",
                    name="Test Mall Product",
                    base_price=120000.0,
                    conversion_rate=1.0,
                    is_active=True,
                )
                inv = StoreInventory(
                    id="inv-mall-1",
                    store_id=st.id,
                    product_id=prod.id,
                    sku="SKU_MALL_LOCK",
                    total_stock=25.0,
                    available_stock=25.0,
                )
                mapping = ShopeeItemMapping(
                    id="map-mall-1",
                    shop_id="777888",
                    item_id=9001,
                    model_id=9002,
                    matched_sku="SKU_MALL_LOCK",
                    product_id=prod.id,
                    item_status="NORMAL",
                    current_shopee_price=100000.0,
                    current_shopee_stock=25,
                    has_ongoing_promotion=False,
                    sync_eligible=True,
                )
                db.add_all([ch, st, prod, inv, mapping])
                await db.commit()

                client = ShopeeMallClient()
                client.default_shop_id = "777888"
                stock_pushes = []

                async def _mock_update_stock(item_id, stock_list, shop_id=None):
                    stock_pushes.append(stock_list[0]["seller_stock"][0]["stock"])
                    return {"response": {"success_list": [{"model_id": 9002}], "failure_list": []}}

                client.update_stock = AsyncMock(side_effect=_mock_update_stock)
                client.update_price = AsyncMock(
                    return_value={
                        "response": {
                            "success_list": [],
                            "failure_list": [{"model_id": 9002, "failed_reason": "Cannot update price because the product has promotion"}],
                        }
                    }
                )
                svc = ShopeeCatalogPriceStockService(client=client)
                await svc.update_settings(db, {"shop_id": "777888", "source_store_codes": ["10008"]})

                # 1. Price sync hits promo lock -> pushes stock=0 & sets lock
                r1 = await svc.sync_price(db, dry_run=False)
                assert r1["failed"] == 1
                assert r1["forced_oos_count"] == 1
                assert stock_pushes[-1] == 0
                p_ref = (await db.execute(select(Product).where(Product.sku == "SKU_MALL_LOCK"))).scalar_one()
                assert get_promo_price_lock(p_ref, "SHOPEE", "777888") is not None

                # 2. Periodic sync_stock while locked -> MUST hold stock=0 (NOT restore 25!)
                stock_pushes.clear()
                await svc.sync_stock(db, dry_run=False, force_all=True)
                assert stock_pushes == [0]

                # 3. Promo ends -> sync_price succeeds -> clears lock -> sync_stock restores 25!
                client.update_price = AsyncMock(
                    return_value={"response": {"success_list": [{"model_id": 9002}], "failure_list": []}}
                )
                r2 = await svc.sync_price(db, dry_run=False)
                assert r2["pushed"] == 1
                p_ref2 = (await db.execute(select(Product).where(Product.sku == "SKU_MALL_LOCK"))).scalar_one()
                assert get_promo_price_lock(p_ref2, "SHOPEE", "777888") is None

                stock_pushes.clear()
                await svc.sync_stock(db, dry_run=False, force_all=True)
                assert stock_pushes == [25]
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_multi_channel_price_audit_combines_all_channels_in_overview():
    """scan_all_channels_price_drift & get_overview must combine all 5 channels with channel_code tags."""
    from app.models.channel import Channel
    from app.models.product import ChannelProductMapping, Product
    from app.models.shopee_mapping import ShopeeItemMapping
    from app.models.store import StoreChannelMapping
    from app.modules.haravan.client import HaravanClient
    from app.modules.shopeefood.service import shopeefood_client
    from app.modules.shopeemart.service import shopeemart_client

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        Channel.__table__,
                        Store.__table__,
                        StoreChannelMapping.__table__,
                        Product.__table__,
                        ChannelProductMapping.__table__,
                        ShopeeItemMapping.__table__,
                        ChannelSyncEvent.__table__,
                        OperationalErrorLog.__table__,
                    ],
                )
            )
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as db:
                ch_sm = Channel(id="ch-sm-mc", code="SHOPEEMART", name="ShopeeMart", is_active=True)
                ch_sf = Channel(id="ch-sf-mc", code="SHOPEEFOOD", name="ShopeeFood", is_active=True)
                ch_web = Channel(id="ch-web-mc", code="WEB", name="Haravan", is_active=True)
                st = Store(id="st-10006-mc", code="10006", name="Nam An 10006", is_active=True)
                scm = StoreChannelMapping(
                    id="scm-mc-1",
                    store_id=st.id,
                    channel_id=ch_sm.id,
                    partner_store_id="1925850296",
                    is_active=True,
                )
                prod = Product(
                    id="prod-mc-1",
                    sku="290010320000",
                    name="Dưa lưới Seamoon",
                    base_price=126900.0,
                    conversion_rate=2.0,
                    is_active=True,
                    metadata_json={"shopee_items_by_shop": {"1925850296": 555001}},
                )
                db.add_all([ch_sm, ch_sf, ch_web, st, scm, prod])
                await db.commit()

                sm_resp = {
                    "response": {
                        "item_list": [
                            {
                                "item_id": 555001,
                                "item_status": "NORMAL",
                                "price_info": [{"original_price": 126900.0, "current_price": 126900.0}],
                            }
                        ]
                    }
                }
                sf_resp = {
                    "result": "success",
                    "reply": {
                        "dishes": [
                            {"dish_id": 888, "partner_dish_id": "290010320000", "price": 126900, "is_active": True}
                        ]
                    },
                }
                hrv_prods = [
                    {
                        "id": 999,
                        "title": "Dưa lưới 1Kg",
                        "variants": [{"id": 9991, "sku": "290010320000", "price": 110000.0}],
                    }
                ]

                with (
                    patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
                    patch.object(shopeemart_client, "_pick_best_shop_id", return_value="1925850296"),
                    patch.object(shopeemart_client, "get_item_base_info", new=AsyncMock(return_value=sm_resp)),
                    patch.object(shopeefood_client, "get_dishes", new=AsyncMock(return_value=sf_resp)),
                    patch.object(HaravanClient, "fetch_products_catalog", new=AsyncMock(return_value=hrv_prods)),
                    patch.object(HaravanClient, "close", new=AsyncMock()),
                ):
                    res = await sync_monitor_service.scan_all_channels_price_drift(
                        db, trigger_source="TEST_ALL", store_code="10006"
                    )
                    await db.commit()

                assert len(res["channel_audits"]) == 5
                ch_codes_drifted = {it["channel_code"] for it in res["drifted_items"]}
                assert {"SHOPEEMART", "SHOPEEFOOD", "HARAVAN"}.issubset(ch_codes_drifted)

                ov = await sync_monitor_service.get_overview(db, hours=24)
                audit = ov["latest_price_audit"]
                assert audit is not None
                assert len(audit["channel_audits"]) == 5
                assert {it["channel_code"] for it in audit["items_sample"]} >= {"SHOPEEMART", "SHOPEEFOOD", "HARAVAN"}
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_sync_master_data_from_poppies_auto_propagates_changed_conversion_rate_and_price():
    """Changing conversion_rate or base_price in sync_master_data_from_poppies must auto-propagate to channels."""
    from app.models.inventory import StoreInventory
    from app.models.product import Category, Product
    from app.services.poppies_client import poppies_client
    from app.services.poppies_service import poppies_service

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        Store.__table__,
                        Category.__table__,
                        Product.__table__,
                        StoreInventory.__table__,
                    ],
                )
            )
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as db:
                st = Store(id="st-pop-1", code="10001", name="Nam An 10001", is_active=True)
                cat = Category(id="cat-pop-1", code="FRUIT", name="Trái cây")
                prod = Product(
                    id="prod-pop-1",
                    sku="290010320000",
                    name="Dưa lưới Seamoon",
                    unit="KG",
                    base_price=126900.0,
                    conversion_rate=1.0,
                    category_id=cat.id,
                    is_active=True,
                )
                db.add_all([st, cat, prod])
                await db.commit()

                fake_snap = {
                    "items": [
                        {
                            "skuCode": "290010320000",
                            "productName": "Dưa lưới Seamoon",
                            "unitName": "KG",
                            "salePrice": 126900.0,
                            "conversionRate": 2.0,
                            "categoryCode": "FRUIT",
                            "categoryName": "Trái cây",
                            "status": "01",
                        }
                    ],
                    "total": 1,
                }
                mock_prop = AsyncMock(return_value=[])
                with (
                    patch.object(poppies_service.client, "get_snapshot", new=AsyncMock(return_value=fake_snap)),
                    patch("app.services.poppies_service.propagate_skus_to_external_channel", new=mock_prop),
                ):
                    res = await poppies_service.sync_master_data_from_poppies(
                        db=db, branch_code="10001", fetch_all=False, auto_propagate=True
                    )

                assert res["price_or_conv_changed"] == 1
                assert set(res["propagated_channels"]) == {"GRAB", "SHOPEEFOOD", "SHOPEEMART"}
                assert mock_prop.await_count == 3
                p_ref = (await db.execute(select(Product).where(Product.sku == "290010320000"))).scalar_one()
                assert float(p_ref.conversion_rate) == 2.0
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_haravan_variant_weight_parser_and_price_push():
    """Haravan weight parser must eliminate KG-variant false positives and retry_sku_price_push must push exact variant price."""
    from app.models.channel import Channel
    from app.models.product import ChannelProductMapping, Product
    from app.modules.haravan.client import HaravanClient
    from app.services.sync_monitor_service import parse_haravan_variant_weight_kg

    assert parse_haravan_variant_weight_kg("100G", "KG") == 0.1
    assert parse_haravan_variant_weight_kg("250G", "Kg") == 0.25
    assert parse_haravan_variant_weight_kg("300g", "KG") == 0.3
    assert parse_haravan_variant_weight_kg("500G", "KG") == 0.5
    assert parse_haravan_variant_weight_kg("1KG", "KG") == 1.0
    assert parse_haravan_variant_weight_kg("Box", "Hộp") is None
    assert parse_haravan_variant_weight_kg("65G", "LO") is None
    assert parse_haravan_variant_weight_kg("Default Title", "KG") is None

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        Channel.__table__,
                        Product.__table__,
                        ChannelProductMapping.__table__,
                        ChannelSyncEvent.__table__,
                        OperationalErrorLog.__table__,
                    ],
                )
            )
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as db:
                ch_web = Channel(id="ch-web-hrv", code="WEB", name="Haravan", is_active=True)
                p_ok = Product(id="p-hrv-ok", sku="290001793000", name="Đùi gà", unit="KG", base_price=298900.0, conversion_rate=1.0, is_active=True)
                p_drift = Product(id="p-hrv-dr", sku="290012372000", name="Ớt sừng", unit="KG", base_price=195900.0, conversion_rate=0.1, is_active=True)
                db.add_all([ch_web, p_ok, p_drift])
                await db.commit()

                fake_catalog = [
                    {"id": 1, "title": "Đùi gà 1Kg", "variants": [{"id": 1056505201, "sku": "290001793000", "title": "500G", "price": 149450.0}]},
                    {"id": 2, "title": "Ớt sừng 100G", "variants": [{"id": 1124978739, "sku": "290012372000", "title": "100G", "price": 16990.0}]},
                ]
                with (
                    patch.object(HaravanClient, "fetch_products_catalog", new=AsyncMock(return_value=fake_catalog)),
                    patch.object(HaravanClient, "close", new=AsyncMock()),
                ):
                    scan = await sync_monitor_service.scan_haravan_price_drift(db, trigger_source="TEST")
                    await db.commit()

                # 500G chicken (149,450 == 298,900 * 0.5) is NOT drifted; 100G chilli IS drifted (16,990 vs 19,590)
                assert scan["checked_items"] == 2
                assert scan["drifted_count"] == 1
                item0 = scan["drifted_items"][0]
                assert item0["sku"] == "290012372000"
                assert item0["expected_price"] == 19590.0
                assert item0["diff_vnd"] == -2600
                assert item0["can_retry_price"] is True

                # Retry price push for Haravan variant #1124978739 -> pushes 19,590 VND
                mock_upd = AsyncMock(return_value={"id": 1124978739, "price": 19590.0})
                with (
                    patch.object(HaravanClient, "get_variant", new=AsyncMock(return_value={"id": 1124978739, "title": "100G", "price": 16990.0})),
                    patch.object(HaravanClient, "update_variant_price", new=mock_upd),
                    patch.object(HaravanClient, "close", new=AsyncMock()),
                ):
                    retry_res = await sync_monitor_service.retry_sku_price_push(
                        db,
                        channel_code="HARAVAN",
                        sku="290012372000",
                        store_code="WEB",
                        item_id=1124978739,
                        actor_username="tester",
                    )
                    await db.commit()

                assert retry_res["status"] == "SUCCESS"
                mock_upd.assert_awaited_once_with(1124978739, 19590.0)
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_shopeemart_name_push_uses_mart_parent_shop_and_name_drift_audit_works():
    """
    1. _propagate_shopeemart_names MUST call update_item on Mart Parent Shop (NOT Outlet shop).
    2. _propagate_shopeefood_names MUST push `name` via bulk_update_dishes.
    3. scan_all_channels_name_drift MUST detect name drifts on ShopeeMart & ShopeeFood and expose latest_name_audit.
    """
    from app.models.channel import Channel
    from app.models.product import ChannelProductMapping, Product
    from app.models.store import StoreChannelMapping
    from app.modules.shopeefood.service import shopeefood_client
    from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
    from app.modules.shopeemart.service import shopeemart_client
    from app.services.poppies_channel_push import _propagate_shopeefood_names, _propagate_shopeemart_names

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        Channel.__table__,
                        Store.__table__,
                        StoreChannelMapping.__table__,
                        Product.__table__,
                        ChannelProductMapping.__table__,
                        ChannelSyncEvent.__table__,
                        OperationalErrorLog.__table__,
                    ],
                )
            )
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as db:
                ch_sm = Channel(id="ch-sm-nm", code="SHOPEEMART", name="ShopeeMart", is_active=True)
                ch_sf = Channel(id="ch-sf-nm", code="SHOPEEFOOD", name="ShopeeFood", is_active=True)
                st = Store(id="st-10006-nm", code="10006", name="Nam An 10006", is_active=True)
                scm = StoreChannelMapping(
                    id="scm-nm-1",
                    store_id=st.id,
                    channel_id=ch_sm.id,
                    partner_store_id="1925850296",
                    is_active=True,
                )
                prod = Product(
                    id="prod-nm-1",
                    sku="290011723000",
                    name="Thịt thăn nội bò Úc Homestead 1.8kg - 2.2kg",
                    base_price=249000.0,
                    conversion_rate=1.0,
                    is_active=True,
                    metadata_json={
                        "shopee_mart_item_id": 45872649961,
                        "shopee_items_by_shop": {"1925848521": 45872649961, "1925850296": 51072611576},
                    },
                )
                cpm_sm = ChannelProductMapping(
                    id="cpm-sm-nm",
                    channel_id=ch_sm.id,
                    product_id=prod.id,
                    is_enabled=True,
                    custom_name_vi="Thịt thăn nội bò Úc Homestead 300G",
                )
                db.add_all([ch_sm, ch_sf, st, scm, prod, cpm_sm])
                await db.commit()

                # 1. ShopeeMart name push MUST target Mart Shop 1925848521 (item 45872649961), NOT outlet 1925850296
                mock_sm_upd = AsyncMock(return_value={"error": ""})
                with (
                    patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", True),
                    patch("app.services.channel_service.channel_service.is_feature_enabled", new=AsyncMock(return_value=True)),
                    patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
                    patch.object(shopeemart_client, "get_mart_shop_id", return_value="1925848521"),
                    patch.object(shopeemart_client, "update_item", new=mock_sm_upd),
                ):
                    res_sm = await _propagate_shopeemart_names(
                        db=db,
                        adapter=ShopeeMartChannelAdapter(),
                        canon_code="SHOPEEMART",
                        clean_skus=["290011723000"],
                        branch_code=None,
                    )
                assert res_sm[0]["success"] is True
                assert res_sm[0]["partner_store_id"] == "1925848521"
                mock_sm_upd.assert_awaited_once_with(
                    shop_id="1925848521",
                    item_id=45872649961,
                    update_data={"item_name": "Thịt thăn nội bò Úc Homestead 300G"},
                )

                # 2. ShopeeFood name push MUST send `name` via bulk_update_dishes
                mock_sf_upd = AsyncMock(return_value={"result": "success", "reply": None})
                with patch.object(shopeefood_client, "bulk_update_dishes", new=mock_sf_upd):
                    res_sf = await _propagate_shopeefood_names(
                        db=db, clean_skus=["290011723000"], branch_code="10006"
                    )
                assert res_sf[0]["success"] is True
                called_dishes = mock_sf_upd.await_args.kwargs["dishes"]
                assert called_dishes[0]["partner_dish_id"] == "290011723000"
                assert called_dishes[0]["name"] == "Thịt thăn nội bò Úc Homestead 1.8kg - 2.2kg"

                # 3. Multi-channel Name Drift Scan detects mismatches on ShopeeMart + ShopeeFood
                sm_info = {"response": {"item_list": [{"item_id": 45872649961, "item_name": "Thịt thăn nội bò Úc Homestead 1.8kg - 2.2kg"}]}}
                sf_info = {"result": "success", "reply": {"dishes": [{"dish_id": 77, "partner_dish_id": "290011723000", "name": "Old Dish Name", "is_active": True}]}}
                with (
                    patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
                    patch.object(shopeemart_client, "get_mart_shop_id", return_value="1925848521"),
                    patch.object(shopeemart_client, "get_item_base_info", new=AsyncMock(return_value=sm_info)),
                    patch.object(shopeefood_client, "get_dishes", new=AsyncMock(return_value=sf_info)),
                ):
                    scan = await sync_monitor_service.scan_all_channels_name_drift(
                        db, trigger_source="TEST_NAME", store_code="10006"
                    )
                    await db.commit()
                assert scan["drifted_count"] == 2
                ov = await sync_monitor_service.get_overview(db, hours=24)
                assert ov["latest_name_audit"] is not None
                assert ov["latest_name_audit"]["drifted_count"] == 2
                assert {it["channel_code"] for it in ov["latest_name_audit"]["items_sample"]} == {"SHOPEEMART", "SHOPEEFOOD"}
        finally:
            await engine.dispose()

    asyncio.run(_run())






