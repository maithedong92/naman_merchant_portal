from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user
from app.core.database import Base, get_db
from app.main import app


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with session_factory() as session:
        yield session
    await engine.dispose()
from app.models.haravan_decoy import HaravanDecoyOrder, HaravanDecoySetting
from app.models.haravan_inventory import HaravanInventorySyncSetting, HaravanVariantMapping
from app.models.haravan_order import HaravanOrder
from app.models.product import Product
from app.models.store import Store
from app.models.user import User, UserRole
from app.modules.haravan.client import HaravanAPIError
from app.modules.haravan.decoy_generator import (
    DRY_RUN_PLACEHOLDER_PHONE,
    build_decoy_order_payload,
    normalize_phone_pool,
)
from app.modules.haravan.decoy_service import HaravanDecoyService
from app.modules.haravan.decoy_worker import HaravanDecoyWorker
from app.modules.haravan.sync_worker import HaravanSyncWorker
from app.services.haravan_order_service import haravan_order_service
from app.services.report_service import ReportService


async def _seed_catalog(db: AsyncSession) -> None:
    p1 = Product(sku="290000129000", name="Bơ Lạt Emborg 200g", unit="Hộp", base_price=89000.0, is_active=True)
    p2 = Product(sku="290009739000", name="Bột Cacao Marou 250g", unit="Hộp", base_price=195000.0, is_active=True)
    db.add_all([p1, p2])
    db.add_all([
        HaravanVariantMapping(
            haravan_product_id=10001,
            haravan_variant_id=20001,
            sku="290000129000",
            product_title="Bơ Lạt Emborg 200g",
            sync_eligible=True,
        ),
        HaravanVariantMapping(
            haravan_product_id=10002,
            haravan_variant_id=20002,
            sku="290009739000",
            product_title="Bột Cacao Marou 250g",
            sync_eligible=True,
        ),
        HaravanInventorySyncSetting(
            id="default",
            location_id=476571,
            location_name="Nam An Market",
            auto_sync_enabled=False,
        ),
    ])
    await db.commit()


def test_generator_strict_owned_phone_pool_and_bypass_invariants():
    catalog = [
        {"variant_id": 20001, "sku": "290000129000", "title": "Bơ Lạt", "price": 89000.0},
        {"variant_id": 20002, "sku": "290009739000", "title": "Cacao", "price": 195000.0},
    ]

    # Live mode must refuse empty phone pool
    with pytest.raises(ValueError, match="owned_phone_pool"):
        build_decoy_order_payload(owned_phone_pool=[], catalog_variants=catalog, dry_run=False)

    # Dry-run succeeds with empty pool using placeholder
    dry_payload = build_decoy_order_payload(owned_phone_pool=[], catalog_variants=catalog, dry_run=True)
    assert dry_payload["customer"]["phone"] == DRY_RUN_PLACEHOLDER_PHONE
    assert dry_payload["inventory_behaviour"] == "bypass"
    assert dry_payload["send_receipt"] is False
    assert dry_payload["send_fulfillment_receipt"] is False

    # Normalization cleans formats & dedupes
    owned = normalize_phone_pool(["+84 901.234.567", "0901234567", "84908765432", "bad-phone"])
    assert owned == ["0901234567", "0908765432"]

    # 200 generated live payloads strictly draw ONLY from owned pool with realistic email/address/note
    for _ in range(200):
        pl = build_decoy_order_payload(owned_phone_pool=owned, catalog_variants=catalog, dry_run=False)
        assert pl["customer"]["phone"] in owned
        assert pl["shipping_address"]["phone"] == pl["customer"]["phone"]
        assert "@" in pl["email"] and "decoy" not in pl["email"].lower() and ".invalid" not in pl["email"].lower()
        assert "ngày " in pl["note"] and "decoy" not in pl["note"].lower() and "fake" not in pl["note"].lower()
        assert len(pl["shipping_address"]["address1"]) >= 12
        assert pl["shipping_address"]["district_code"].startswith("HC")
        assert pl["shipping_address"]["ward_code"].isdigit()
        assert pl["inventory_behaviour"] == "bypass"
        assert pl["send_receipt"] is False
        assert pl["send_fulfillment_receipt"] is False
        assert "tags" not in pl
        assert 1 <= len(pl["line_items"]) <= 2


@pytest.mark.asyncio
async def test_create_decoy_order_preseeds_cancelled_and_hides_from_sync_orders_and_reports(db_session: AsyncSession):
    await _seed_catalog(db_session)

    fake_client = MagicMock()
    fake_client.create_order = AsyncMock(
        return_value={
            "id": 999000111,
            "order_number": "#109999",
            "name": "#109999",
            "source_name": "web",
            "financial_status": "pending",
            "fulfillment_status": None,
            "cancelled_status": None,
            "total_price": "89000",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "customer": {"first_name": "Minh An", "last_name": "Nguyễn", "phone": "0901234567"},
        }
    )

    svc = HaravanDecoyService(client=fake_client)
    await svc.update_settings(
        db_session,
        owned_phone_pool=["0901234567"],
        dry_run=False,
        enabled=True,
        daily_target=1000,
    )

    res = await svc.create_one_decoy_order(db_session, dry_run=False, verify_inventory=False, actor="test")
    assert res["success"] is True
    assert res["haravan_order_id"] == "999000111"

    # Seed a normal real Haravan order alongside the decoy order
    real_doc = {
        "id": "888000222",
        "order_number": "#108888",
        "source_name": "web",
        "financial_status": "pending",
        "fulfillment_status": None,
        "cancelled_status": None,
        "total_price": "250000",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "customer": {"first_name": "Khách Thật", "last_name": "Trần", "phone": "0912345678"},
    }
    sync_worker = HaravanSyncWorker(client=MagicMock())
    # Re-sync BOTH the decoy order (open on Haravan!) and the real order through HaravanSyncWorker
    await sync_worker._upsert_orders_batch(
        db_session,
        [fake_client.create_order.return_value, real_doc],
        bypass_fingerprint=True,
    )
    await db_session.commit()

    # Decoy order stays is_decoy=True and 'Đã hủy' even after HaravanSyncWorker polls it open on Haravan
    decoy_hrv = (await db_session.execute(select(HaravanOrder).where(HaravanOrder.id == "999000111"))).scalar_one()
    assert decoy_hrv.is_decoy is True
    assert decoy_hrv.order_processing_status == "Đã hủy"
    assert decoy_hrv.assigned_store is None

    admin_user = User(
        id="admin-1",
        username="admin",
        email="admin@naman.vn",
        hashed_password="x",
        role=UserRole.SUPER_ADMIN.value,
        is_superuser=True,
        is_active=True,
    )

    # Operational order listing, incomplete badge count, summary, and reports must completely hide decoy order
    items, total = await haravan_order_service.list_orders(admin_user, db=db_session)
    assert total == 1
    assert [it["id"] for it in items] == ["888000222"]

    incomplete_cnt = await haravan_order_service.count_incomplete_orders(admin_user, db=db_session)
    assert incomplete_cnt == 1

    summary = await haravan_order_service.get_orders_summary(admin_user, db=db_session)
    assert summary["total_orders"] == 1
    assert summary["unassigned_count"] == 1

    report_orders = await ReportService._fetch_haravan_orders_for_report(db_session)
    assert len(report_orders) == 1
    assert str(report_orders[0].id) == "hrv-888000222"


@pytest.mark.asyncio
async def test_cancel_due_waits_24h_and_uses_restock_false_and_canary_delta_guard(db_session: AsyncSession):
    await _seed_catalog(db_session)
    now_utc = datetime.now(timezone.utc)

    # Insert 1 future order (+24h) and 1 due order (-1h)
    db_session.add_all([
        HaravanDecoyOrder(
            haravan_order_id="FUTURE-1",
            haravan_order_number="#F1",
            status="CREATED",
            cancel_after_at=now_utc + timedelta(hours=23),
        ),
        HaravanDecoyOrder(
            haravan_order_id="DUE-1",
            haravan_order_number="#D1",
            status="CREATED",
            cancel_after_at=now_utc - timedelta(hours=1),
        ),
    ])
    await db_session.commit()

    fake_client = MagicMock()
    fake_client.cancel_order = AsyncMock(return_value={"order": {"id": "DUE-1", "cancelled_status": "cancelled"}})
    svc = HaravanDecoyService(client=fake_client)

    res = await svc.cancel_due_decoy_orders(db_session, max_batch=5)
    assert res["checked"] == 1
    assert res["cancelled"] == 1
    fake_client.cancel_order.assert_awaited_once_with(
        "DUE-1", reason="other", restock=False, email=False
    )

    due_row = (await db_session.execute(select(HaravanDecoyOrder).where(HaravanDecoyOrder.haravan_order_id == "DUE-1"))).scalar_one()
    future_row = (await db_session.execute(select(HaravanDecoyOrder).where(HaravanDecoyOrder.haravan_order_id == "FUTURE-1"))).scalar_one()
    assert due_row.status == "CANCELLED_ON_HARAVAN"
    assert future_row.status == "CREATED"

    # Canary inventory delta guard: if Haravan inventory drops by 1 despite bypass -> auto-cancel + auto-pause!
    await svc.update_settings(db_session, owned_phone_pool=["0901234567"], dry_run=False, enabled=True)
    fake_client.fetch_inventory_locations = AsyncMock(
        side_effect=[
            {20001: {"qty_available": 10, "qty_onhand": 10}, 20002: {"qty_available": 10, "qty_onhand": 10}},
            {20001: {"qty_available": 9, "qty_onhand": 10}, 20002: {"qty_available": 9, "qty_onhand": 10}},
        ]
    )
    fake_client.create_order = AsyncMock(return_value={"id": 777001, "order_number": "#777001"})
    fake_client.cancel_order = AsyncMock(return_value={"ok": True})

    canary = await svc.create_one_decoy_order(db_session, dry_run=False, verify_inventory=True, actor="canary")
    assert canary["success"] is False
    assert canary["inventory_verified_zero_delta"] is False
    fake_client.cancel_order.assert_awaited_once_with("777001", reason="other", restock=True, email=False)

    setting = await svc.get_or_create_settings(db_session)
    assert setting.enabled is False
    assert "trừ tồn kho" in (setting.auto_paused_reason or "")


@pytest.mark.asyncio
async def test_circuit_breaker_on_403_and_api_rbac_and_webhook_audit(db_session: AsyncSession):
    await _seed_catalog(db_session)
    fake_client = MagicMock()
    fake_client.create_order = AsyncMock(side_effect=HaravanAPIError(403, "Forbidden: missing write_orders"))
    fake_client.list_webhooks = AsyncMock(
        return_value=[
            {"id": 1, "topic": "orders/create", "address": "https://ump.namanmarket.com/hook"},
            {"id": 2, "topic": "orders/create", "address": "https://suspect-app.example.com/orders"},
            {"id": 3, "topic": "products/update", "address": "https://crm.example.com/prod"},
        ]
    )
    svc = HaravanDecoyService(client=fake_client)
    await svc.update_settings(db_session, owned_phone_pool=["0901234567"], dry_run=False, enabled=True)

    with pytest.raises(HaravanAPIError):
        await svc.create_one_decoy_order(db_session, dry_run=False, verify_inventory=False)

    setting = await svc.get_or_create_settings(db_session)
    assert setting.enabled is False
    assert "403" in (setting.auto_paused_reason or "")

    audit = await svc.audit_haravan_webhooks()
    assert audit["total_webhooks"] == 3
    assert audit["order_webhooks_count"] == 2
    assert audit["external_order_webhooks_count"] == 1
    assert audit["warning"] is not None

    # API RBAC tests
    staff_user = User(
        id="staff-1",
        username="staff1",
        email="s@naman.vn",
        hashed_password="x",
        role=UserRole.STAFF.value,
        is_superuser=False,
        is_active=True,
    )
    super_user = User(
        id="sa-1",
        username="superadmin",
        email="sa@naman.vn",
        hashed_password="x",
        role=UserRole.SUPER_ADMIN.value,
        is_superuser=True,
        is_active=True,
    )

    async def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        app.dependency_overrides[get_current_user] = lambda: staff_user
        assert client.get("/api/v1/haravan/decoy/status").status_code == 403
        assert client.get("/api/v1/haravan/decoy/audit-webhooks").status_code == 403

        app.dependency_overrides[get_current_user] = lambda: super_user
        r_status = client.get("/api/v1/haravan/decoy/status")
        assert r_status.status_code == 200
        assert r_status.json()["data"]["settings"]["daily_target"] == 1000

        # Cannot enable LIVE with empty pool
        r_bad = client.patch(
            "/api/v1/haravan/decoy/settings",
            json={"owned_phone_pool": [], "dry_run": False, "enabled": True},
        )
        assert r_bad.status_code == 400
    finally:
        app.dependency_overrides.clear()


def test_haravan_decoy_web_route_rbac_and_template_validity():
    """SuperAdmin-only /admin/haravan-decoy renders interactive JS and 100% compiled Tailwind CSS."""
    import re
    from pathlib import Path

    client = TestClient(app)

    # Unauthenticated -> redirect to /admin/login
    r_unauth = client.get("/admin/haravan-decoy", follow_redirects=False)
    assert r_unauth.status_code == 302
    assert "/admin/login" in r_unauth.headers["location"]

    staff_store = Store(id="st-decoy-1", code="10001", name="Thảo Điền", is_active=True)
    staff_user = User(
        id="staff-web-1",
        username="staff1",
        email="s@naman.vn",
        hashed_password="x",
        role=UserRole.STAFF.value,
        store_id="st-decoy-1",
        store=staff_store,
        is_superuser=False,
        is_active=True,
    )
    super_user = User(
        id="sa-web-1",
        username="superadmin",
        email="sa@naman.vn",
        hashed_password="x",
        role=UserRole.SUPER_ADMIN.value,
        is_superuser=True,
        is_active=True,
    )

    with patch("app.web.router._get_authenticated_web_user", new=AsyncMock(return_value=staff_user)):
        r_staff_decoy = client.get("/admin/haravan-decoy", follow_redirects=False)
        r_staff_admin = client.get("/admin", follow_redirects=False)
    assert r_staff_decoy.status_code == 403
    assert r_staff_admin.status_code == 302
    assert r_staff_admin.headers["location"] == "/admin/orders"

    with patch("app.web.router._get_authenticated_web_user", new=AsyncMock(return_value=super_user)):
        r_ok = client.get("/admin/haravan-decoy")
    assert r_ok.status_code == 200
    assert "Haravan Anti-Leak Decoy" in r_ok.text
    assert "async function loadStatus" in r_ok.text
    assert "/api/v1/haravan/decoy/status" in r_ok.text

    src = Path("app/templates/haravan_decoy.html").read_text(encoding="utf-8")
    assert "{% block extra_scripts %}" in src
    assert "{% block extra_js %}" not in src

    css = Path("app/static/css/tailwind.css").read_text(encoding="utf-8")
    html_only = src.split("<script>")[0]
    missing = []
    for m in re.findall(r'class="([^"]+)"', html_only):
        for tok in m.split():
            if any(ch in tok for ch in "{}$") or tok == "btn-force-cancel":
                continue
            escaped = re.sub(r"([:/.\[\]%!()])", r"\\\1", tok)
            if f".{escaped}" not in css and f".{tok}" not in css:
                missing.append(tok)
    assert missing == [], f"Uncompiled Tailwind classes in haravan_decoy.html: {missing}"


@pytest.mark.asyncio
async def test_decoy_auto_resolves_paused_incident_and_worker_persists_pacing(db_session: AsyncSession):
    """
    Verify:
    1. Open HARAVAN_DECOY_AUTO_PAUSED incident auto-resolves on update_settings(reset_errors=True)
       and on successful live decoy creation.
    2. Two separate HaravanDecoyWorker instances share persisted DB `last_created_at` pacing
       so a second uvicorn worker never double-fires immediately after the first creates an order.
    """
    from app.models.operational_error import ErrorStatus, OperationalErrorLog

    await _seed_catalog(db_session)

    # Seed an open HARAVAN_DECOY_AUTO_PAUSED error log from an earlier 403
    err_log = OperationalErrorLog(
        error_code="HARAVAN_DECOY_AUTO_PAUSED",
        severity="WARNING",
        module="HARAVAN",
        message="Auto-paused do lỗi quyền/xác thực Haravan (HTTP 403)",
        resolution_status=ErrorStatus.OPEN.value,
        occurrence_count=1,
        error_hash="test-decoy-auto-paused-hash",
    )
    db_session.add(err_log)
    await db_session.commit()

    order_seq = {"n": 0}

    async def _fake_create_order(_payload):
        order_seq["n"] += 1
        n = order_seq["n"]
        return {
            "id": 990000 + n,
            "order_number": f"#NA9900{n}",
            "name": f"#NA9900{n}",
            "total_price": "89000",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    fake_client = MagicMock()
    fake_client.create_order = AsyncMock(side_effect=_fake_create_order)
    fake_client.cancel_order = AsyncMock(return_value={"ok": True})
    svc = HaravanDecoyService(client=fake_client)

    # Enabling via update_settings auto-resolves the open incident
    await svc.update_settings(
        db_session,
        owned_phone_pool=["0901234567"],
        dry_run=False,
        enabled=True,
        daily_target=1000,
        reset_errors=True,
    )
    await db_session.refresh(err_log)
    assert err_log.resolution_status == ErrorStatus.RESOLVED.value

    # Re-open a fresh incident, then verify successful live creation auto-resolves it too
    err_log2 = OperationalErrorLog(
        error_code="HARAVAN_DECOY_AUTO_PAUSED",
        severity="WARNING",
        module="HARAVAN",
        message="Auto-paused transient",
        resolution_status=ErrorStatus.OPEN.value,
        occurrence_count=1,
        error_hash="test-decoy-auto-paused-hash-2",
    )
    db_session.add(err_log2)
    await db_session.commit()

    # Build a session_factory returning the same in-memory db_session via an async context manager
    class _SharedSessionCtx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, exc_type, exc, tb):
            return False

    worker_a = HaravanDecoyWorker(service=svc, session_factory=lambda: _SharedSessionCtx())
    worker_b = HaravanDecoyWorker(service=svc, session_factory=lambda: _SharedSessionCtx())

    # Worker A creates 1 order immediately (last_created_at was None)
    await worker_a.run_cycle_once()
    assert fake_client.create_order.await_count == 1
    await db_session.refresh(err_log2)
    assert err_log2.resolution_status == ErrorStatus.RESOLVED.value

    # Worker B runs immediately after -> MUST NOT double-fire because setting.last_created_at is recent!
    sleep_b = await worker_b.run_cycle_once()
    assert fake_client.create_order.await_count == 1
    assert 5.0 <= sleep_b <= 30.0

    # Once last_created_at is > 180s ago, Worker B creates the next order cleanly
    setting = await svc.get_or_create_settings(db_session)
    setting.last_created_at = datetime.now(timezone.utc) - timedelta(seconds=200)
    await db_session.commit()

    await worker_b.run_cycle_once()
    assert fake_client.create_order.await_count == 2
