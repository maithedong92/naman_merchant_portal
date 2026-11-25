from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

from fastapi import APIRouter, HTTPException
from fastapi.testclient import TestClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user
from app.core.database import Base, get_db
from app.main import app
from app.models.channel import Channel
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity, ErrorStatus, OperationalErrorLog
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.product import Category, ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.models.user import User, UserRole
from app.modules.grabmart.adapter import GrabMartChannelAdapter
from app.modules.shopeefood.adapter import ShopeeFoodChannelAdapter
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.schemas.product import ProductResponse
from app.services.error_service import error_service
from app.services.order_service import OrderService
from app.services.product_service import ProductService

ROOT_DIR = Path(__file__).resolve().parent.parent
SYSTEM_STATUS_HTML = ROOT_DIR / "app" / "templates" / "system_status.html"


@pytest_asyncio.fixture
async def async_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_local() as db:
        yield db, session_local
    await engine.dispose()


@pytest.mark.asyncio
async def test_product_service_eager_loads_channel_mappings_without_missing_greenlet(async_db):
    db, _ = async_db
    cat = Category(id="cat-1", code="DAIRY", name="Dairy", sequence=1)
    ch = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True)
    prod = Product(id="p-1", sku="SKU-DAIRY-1", name="Sua tuoi", unit="Hop", base_price=45000.0, category_id="cat-1")
    cpm = ChannelProductMapping(id="cpm-1", product_id="p-1", channel_id="ch-sm", channel_item_id="5550001", is_enabled=True)
    db.add_all([cat, ch, prod, cpm])
    await db.commit()

    # Clear identity map to simulate fresh async read before FastAPI Pydantic validation
    db.expunge_all()
    items, total = await ProductService.list_products(page=1, page_size=20, category_id=None, search=None, db=db)
    assert total == 1
    serialized_list = [ProductResponse.model_validate(it) for it in items]
    assert serialized_list[0].channel_mappings[0].channel_code == "SHOPEEMART"

    db.expunge_all()
    single = await ProductService.get_product_by_id("p-1", db)
    serialized_one = ProductResponse.model_validate(single)
    assert serialized_one.channel_mappings[0].channel_code == "SHOPEEMART"


@pytest.mark.asyncio
async def test_shopeemart_sync_inventory_scopes_by_shop_prunes_stale_and_auto_resolves(async_db):
    db, _ = async_db
    ch = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True, config={"features": {"stock_sync_enabled": True}})
    st = Store(id="st-6", code="10006", name="303NVT", is_active=True)
    cat = Category(id="cat-1", code="DRY", name="Dry", sequence=1)
    p_stale = Product(
        id="p-stale",
        sku="SKU-STALE",
        name="Stale item",
        unit="Goi",
        base_price=20000.0,
        category_id="cat-1",
        metadata_json={"shopee_item_id": 9990001},
    )
    p_valid = Product(
        id="p-valid",
        sku="SKU-VALID",
        name="Valid item",
        unit="Goi",
        base_price=30000.0,
        category_id="cat-1",
        metadata_json={"shopee_items_by_shop": {"1925850296": 1110002, "1925850299": 2220003}},
    )
    prior_err = OperationalErrorLog(
        id="err-sm-prev",
        error_code="SHOPEEMART_STOCK_SYNC_ERROR",
        severity=ErrorSeverity.ERROR.value,
        module="SHOPEEMART",
        message="ShopeeMart Error [product.error_item_not_found]: Item_id is not found.",
        resolution_status=ErrorStatus.OPEN.value,
        error_hash="h-prev",
    )
    db.add_all([ch, st, cat, p_stale, p_valid, prior_err])
    await db.commit()

    called_item_ids = []

    async def fake_update_stock(shop_id=None, item_id=None, stock_list=None):
        called_item_ids.append((shop_id, item_id))
        if item_id == 9990001:
            raise RuntimeError("ShopeeMart Error [product.error_item_not_found]: Item_id is not found.")
        return {"error": "", "response": {"success": True}}

    with (
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", new_callable=PropertyMock, return_value=True),
        patch("app.modules.shopeemart.adapter.shopeemart_client.hydrate_from_db", new=AsyncMock()),
        patch("app.modules.shopeemart.adapter.shopeemart_client._pick_best_shop_id", return_value="1925850296"),
        patch("app.modules.shopeemart.adapter.shopeemart_client.update_stock", side_effect=fake_update_stock),
    ):
        adapter = ShopeeMartChannelAdapter()
        result = await adapter.sync_inventory(
            store_id="st-6",
            partner_store_id="1925850296",
            stock_items=[
                {"sku": "SKU-STALE", "available_stock": 5},
                {"sku": "SKU-VALID", "available_stock": 12},
            ],
            db=db,
        )

    assert result.success is True
    assert result.total_synced == 1
    assert ("1925850296", 1110002) in called_item_ids
    assert ("1925850296", 9990001) in called_item_ids

    refreshed_stale = (await db.execute(select(Product).where(Product.id == "p-stale"))).scalar_one()
    assert "shopee_item_id" not in (refreshed_stale.metadata_json or {})

    resolved_err = (await db.execute(select(OperationalErrorLog).where(OperationalErrorLog.id == "err-sm-prev"))).scalar_one()
    assert resolved_err.resolution_status == ErrorStatus.RESOLVED.value
    assert resolved_err.resolved_by == "AUTO_RECOVERY"


@pytest.mark.asyncio
async def test_out_of_order_webhooks_ignored_gracefully_without_error_logs(async_db):
    db, _ = async_db
    st = Store(id="st-1", code="10001", name="Thao Dien", is_active=True)
    ch_sf = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood", is_active=True, config={"features": {"order_webhook_enabled": True}})
    ch_sm = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True, config={"features": {"order_webhook_enabled": True}})
    ch_gm = Channel(id="ch-gm", code="GRABMART", name="GrabMart", is_active=True, config={"features": {"order_webhook_enabled": True}})
    db.add_all([st, ch_sf, ch_sm, ch_gm])
    db.add_all([
        StoreChannelMapping(id="m-sf", store_id="st-1", channel_id="ch-sf", partner_store_id="10001", is_active=True),
        StoreChannelMapping(id="m-sm", store_id="st-1", channel_id="ch-sm", partner_store_id="1925850293", is_active=True),
        StoreChannelMapping(id="m-gm", store_id="st-1", channel_id="ch-gm", partner_store_id="GM-10001", is_active=True),
    ])
    db.add_all([
        UnifiedOrder(id="o-sf", order_code="NAM-SF-1", channel_order_id="SF-CANCELLED-1", channel_id="ch-sf", store_id="st-1", status=UnifiedOrderStatus.CANCELLED, total_amount=100000),
        UnifiedOrder(id="o-sm", order_code="NAM-SM-1", channel_order_id="SM-PICKED-1", channel_id="ch-sm", store_id="st-1", status=UnifiedOrderStatus.PICKED_UP, total_amount=150000),
        UnifiedOrder(id="o-gm", order_code="NAM-GM-1", channel_order_id="GM-CANCELLED-1", channel_id="ch-gm", store_id="st-1", status=UnifiedOrderStatus.CANCELLED, total_amount=200000),
    ])
    await db.commit()

    # 1. ShopeeFood late status=2 (DELIVERED) on CANCELLED order
    sf_res = await ShopeeFoodChannelAdapter().handle_order_webhook(
        headers={},
        raw_body=b'{"order_code":"SF-CANCELLED-1","partner_restaurant_id":"10001","status":2,"update_type":0}',
        db=db,
    )
    assert sf_res["result"] == "success"

    # 2. ShopeeMart stale status=READY_TO_SHIP (ACCEPTED) on PICKED_UP order
    with patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", new_callable=PropertyMock, return_value=False):
        sm_res = await ShopeeMartChannelAdapter().handle_order_webhook(
            headers={},
            raw_body=b'{"code":3,"shop_id":1925850293,"data":{"ordersn":"SM-PICKED-1","status":"READY_TO_SHIP"}}',
            db=db,
        )
    assert sm_res["code"] == 0

    # 3. GrabMart late COLLECTED / DELIVERED on CANCELLED order
    gm_res = await GrabMartChannelAdapter().handle_order_state_webhook(
        headers={},
        raw_body=b'{"merchantID":"GM-10001","partnerMerchantID":"10001","orderID":"GM-CANCELLED-1","state":"DELIVERED"}',
        db=db,
    )
    assert gm_res["status"] == "OK"

    # Verify statuses preserved and ZERO OperationalErrorLog created
    assert (await db.execute(select(UnifiedOrder).where(UnifiedOrder.id == "o-sf"))).scalar_one().status == UnifiedOrderStatus.CANCELLED
    assert (await db.execute(select(UnifiedOrder).where(UnifiedOrder.id == "o-sm"))).scalar_one().status == UnifiedOrderStatus.PICKED_UP
    assert (await db.execute(select(UnifiedOrder).where(UnifiedOrder.id == "o-gm"))).scalar_one().status == UnifiedOrderStatus.CANCELLED
    assert (await db.execute(select(OperationalErrorLog))).scalars().all() == []


@pytest.mark.asyncio
async def test_inbound_order_resolves_channel_item_id_and_barcode_before_stock_warning(async_db):
    db, _ = async_db
    st = Store(id="st-1", code="10001", name="Thao Dien", is_active=True)
    ch = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood", is_active=True)
    cat = Category(id="cat-1", code="CHEESE", name="Cheese", sequence=1)
    prod = Product(id="p-cheese", sku="290019761000", barcode="5704025036062", name="Emborg Cheese", unit="Goi", base_price=69000.0, category_id="cat-1")
    cpm = ChannelProductMapping(id="cpm-sf", product_id="p-cheese", channel_id="ch-sf", channel_item_id="1057058885", is_enabled=True)
    scm = StoreChannelMapping(id="scm-sf", store_id="st-1", channel_id="ch-sf", partner_store_id="10001", is_active=True)
    inv = StoreInventory(id="inv-cheese", store_id="st-1", product_id="p-cheese", sku="290019761000", total_stock=10.0, reserved_stock=0.0, available_stock=9.0, safety_stock=1.0, is_out_of_stock=False)
    db.add_all([st, ch, cat, prod, cpm, scm, inv])
    await db.commit()

    # Order 1 uses ShopeeFood partner_dish_id mapped in ChannelProductMapping.channel_item_id
    o1, c1 = await OrderService.create_or_get_inbound_order(
        channel_code="SHOPEEFOOD",
        partner_store_id="10001",
        channel_order_id="SF-MAP-1",
        order_data={"total_amount": 69000.0},
        items_data=[{"sku": "1057058885", "item_name": "Emborg Cheese", "quantity": 1, "unit_price": 69000.0, "total_price": 69000.0}],
        db=db,
    )
    assert c1 is True
    assert o1.items[0].product_id == "p-cheese"

    # Order 2 uses Product.barcode
    o2, c2 = await OrderService.create_or_get_inbound_order(
        channel_code="SHOPEEFOOD",
        partner_store_id="10001",
        channel_order_id="SF-BAR-2",
        order_data={"total_amount": 69000.0},
        items_data=[{"sku": "5704025036062", "item_name": "Emborg Cheese", "quantity": 2, "unit_price": 69000.0, "total_price": 138000.0}],
        db=db,
    )
    assert c2 is True
    assert o2.items[0].product_id == "p-cheese"

    inv_after = (await db.execute(select(StoreInventory).where(StoreInventory.id == "inv-cheese"))).scalar_one()
    assert float(inv_after.reserved_stock) == 3.0
    assert float(inv_after.available_stock) == 6.0
    assert (await db.execute(select(OperationalErrorLog))).scalars().all() == []


@pytest.mark.asyncio
async def test_error_service_normalization_spike_redaction_bulk_and_health_probes(async_db):
    db, _ = async_db

    # 12 recurring errors with varying order codes, UUIDs, secrets -> collapse to 1 SPIKE incident
    for idx in range(12):
        log = await error_service.log_error(
            db=db,
            error_code="PARTNER_SYNC_FAIL",
            message=f"Sync order NAM-SF-20261125-00{idx:02d} failed for uuid 11111111-1111-1111-1111-11111111{idx:04d} with Authorization: Bearer topsecret_{idx}",
            severity=ErrorSeverity.WARNING,
            module="SHOPEEFOOD",
            stack_trace="access_token=tok_secret_value\nTraceback...",
            endpoint="/api/v1/orders",
            request_payload={"order_idx": idx, "access_token": f"raw_{idx}"},
        )

    rows = (await db.execute(select(OperationalErrorLog))).scalars().all()
    assert len(rows) == 1
    entry = rows[0]
    assert entry.occurrence_count == 12
    assert "topsecret_" not in entry.message
    assert "tok_secret_value" not in (entry.stack_trace or "")
    assert entry.request_payload["access_token"] == "****** [REDACTED]"
    assert len(entry.request_payload["recent_samples"]) == 5
    assert entry.request_payload["is_spike"] is True

    # Ignore + Reopen + Bulk Resolve + System Health transition -> HEALTHY
    ignored = await error_service.ignore_error(db, entry.id, "Noise test", "sec_admin")
    assert ignored.resolution_status == ErrorStatus.IGNORED.value

    reopened = await error_service.reopen_error(db, entry.id)
    assert reopened.resolution_status == ErrorStatus.INVESTIGATING.value

    updated_cnt = await error_service.bulk_update_status(
        db=db,
        target_status=ErrorStatus.RESOLVED,
        resolution_notes="Đã xử lý dứt điểm toàn bộ nhóm lỗi.",
        resolved_by="sec_admin",
        module="SHOPEEFOOD",
    )
    assert updated_cnt == 1

    health = await error_service.get_system_health(db)
    comp_names = {c.name for c in health.components}
    assert "PostgreSQL Local Database" in comp_names
    assert "Poppies ERP & Kho CTTK (PostgreSQL)" in comp_names
    assert "Background Sync Workers" in comp_names
    assert not any("mongo" in name.lower() for name in comp_names)
    assert health.error_summary.open_errors == 0
    assert health.error_summary.critical_errors == 0
    assert health.status == "HEALTHY"


def test_app_contains_zero_mongodb_or_pymongo_imports():
    """Verify pymongo, bson, and MongoClient have been completely removed from app/."""
    import pathlib
    import re

    app_dir = pathlib.Path(__file__).resolve().parent.parent / "app"
    offenders = []
    for py_file in app_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        if re.search(r"^\s*(?:from|import)\s+(?:pymongo|bson|motor)\b|MongoClient", text, re.MULTILINE):
            offenders.append(str(py_file))
    assert offenders == [], f"Unexpected MongoDB references found: {offenders}"


@pytest.mark.asyncio
async def test_http_5xx_logged_and_system_endpoints_rbac_and_bulk_resolve(async_db):
    db, session_local = async_db

    # Mount a temporary test router with HTTPException(503) and HTTPException(404)
    if not any(getattr(r, "path", "") == "/__test-err-503" for r in app.routes):
        test_router = APIRouter()

        @test_router.get("/__test-err-503")
        async def _raise_503():
            raise HTTPException(status_code=503, detail="Upstream unavailable test")

        @test_router.get("/__test-err-404")
        async def _raise_404():
            raise HTTPException(status_code=404, detail="Not found test")

        app.include_router(test_router)

    current_actor = {"user": User(id="u-staff", username="staff_1", email="s@n.com", role=UserRole.STAFF.value, is_active=True, is_superuser=False)}

    async def override_db():
        yield db

    async def override_user():
        return current_actor["user"]

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user

    try:
        with patch("app.main.AsyncSessionLocal", side_effect=lambda: session_local()):
            client = TestClient(app, raise_server_exceptions=False)
            assert client.get("/__test-err-404").status_code == 404
            assert client.get("/__test-err-503").status_code == 503

        logs = (await db.execute(select(OperationalErrorLog))).scalars().all()
        assert len(logs) == 1
        assert logs[0].error_code == "HTTP_503"
        err_id = logs[0].id

        # Non-superadmin blocked on /ignore and /bulk-resolve
        assert client.post(f"/api/v1/system/errors/{err_id}/ignore", json={"resolution_notes": "skip"}).status_code == 403
        assert client.post("/api/v1/system/errors/bulk-resolve", json={"action": "RESOLVED", "resolution_notes": "fixed"}).status_code == 403

        # SUPER_ADMIN succeeds
        current_actor["user"] = User(id="u-admin", username="admin", email="a@n.com", role=UserRole.SUPER_ADMIN.value, is_active=True, is_superuser=True)
        res_ignore = client.post(f"/api/v1/system/errors/{err_id}/ignore", json={"resolution_notes": "Transient test 503"})
        assert res_ignore.status_code == 200
        assert res_ignore.json()["data"]["resolution_status"] == "IGNORED"

        # Add another open error & bulk-resolve it
        await error_service.log_error(db=db, error_code="BULK_ME", message="Test bulk", severity=ErrorSeverity.ERROR, module="CORE")
        res_bulk = client.post("/api/v1/system/errors/bulk-resolve", json={"action": "RESOLVED", "resolution_notes": "Bulk resolved ok", "module": "CORE"})
        assert res_bulk.status_code == 200
        assert res_bulk.json()["data"]["updated_count"] == 1
    finally:
        app.dependency_overrides.clear()

    html = SYSTEM_STATUS_HTML.read_text(encoding="utf-8")
    assert "btn-bulk-resolve-errors" in html
    assert "/api/v1/system/errors/bulk-resolve" in html
    assert "/api/v1/system/errors/${encodeURIComponent(errorId)}/ignore" in html
    assert "environment | default('production')) | lower != 'production'" in html
    assert "⚡ SPIKE" in html
