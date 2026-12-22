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

                    # 4. Scan endpoint invokes service cleanly
                    with patch.object(
                        sync_monitor_service,
                        "scan_shopeemart_price_drift",
                        new=AsyncMock(return_value={"checked_count": 10, "drifted_count": 0, "promo_locked_count": 0, "conversion_drift_count": 0, "items": []}),
                    ):
                        r_scan = await client.post(
                            "/api/v1/sync-monitor/scan-price-drift",
                            json={},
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
                    metadata_json={"shopee_item_id_by_shop": {"1601428430": 123456}},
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

