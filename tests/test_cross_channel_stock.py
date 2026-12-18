from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user, get_db
from app.core.database import Base
from app.main import app
from app.models.channel import Channel
from app.models.haravan_inventory import HaravanInventorySyncSetting, HaravanVariantMapping
from app.models.inventory import StoreInventory
from app.models.product import ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.models.user import User, UserRole
from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service
from app.modules.shopeefood.service import shopeefood_client
from app.modules.shopeemart.service import shopeemart_client
from app.schemas.sync import SyncResult
from app.services.arito_sql_client import AritoSQLError, arito_sql_client
from app.services.cross_channel_stock_service import (
    cross_channel_stock_service,
    normalize_channel_list,
)


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _seed_catalog(db: AsyncSession):
    st1 = Store(id="st-10001", code="10001", name="Thảo Điền", is_active=True)
    st4 = Store(id="st-10004", code="10004", name="Hưng Phúc", is_active=True)
    ch_sf = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood", is_active=True, config={"stock_sync_enabled": True, "has_partner_pricing": True})
    ch_sm = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True, config={"stock_sync_enabled": True, "has_partner_pricing": True})
    ch_gm = Channel(id="ch-gm", code="GRAB", name="GrabMart", is_active=True, config={"stock_sync_enabled": True, "has_partner_pricing": True})
    ch_sp = Channel(id="ch-sp", code="SHOPEE", name="Shopee Mall", is_active=True, config={"stock_sync_enabled": True})

    prod = Product(
        id="p-marou",
        sku="290009739000",
        barcode="8936073140012",
        name="Bột Cacao Marou 250G",
        unit="Lon",
        base_price=290900.0,
        conversion_rate=1.0,
        is_active=True,
        metadata_json={
            "shopee_items_by_shop": {
                "1925850293": 555001,
                "1925852159": 555004,
            }
        },
    )
    inv1 = StoreInventory(
        id="inv-1", store_id=st1.id, product_id=prod.id, sku=prod.sku,
        total_stock=5.0, reserved_stock=1.0, available_stock=4.0, safety_stock=0.0, is_out_of_stock=False,
    )
    inv4 = StoreInventory(
        id="inv-4", store_id=st4.id, product_id=prod.id, sku=prod.sku,
        total_stock=0.0, reserved_stock=0.0, available_stock=0.0, safety_stock=0.0, is_out_of_stock=True,
    )
    scm_sf1 = StoreChannelMapping(id="scm-sf1", store_id=st1.id, channel_id=ch_sf.id, partner_store_id="10001", is_active=True)
    scm_sf4 = StoreChannelMapping(id="scm-sf4", store_id=st4.id, channel_id=ch_sf.id, partner_store_id="10004", is_active=True)
    scm_sm1 = StoreChannelMapping(id="scm-sm1", store_id=st1.id, channel_id=ch_sm.id, partner_store_id="1925850293", is_active=True)
    scm_sm4 = StoreChannelMapping(id="scm-sm4", store_id=st4.id, channel_id=ch_sm.id, partner_store_id="1925852159", is_active=True)
    scm_gm1 = StoreChannelMapping(id="scm-gm1", store_id=st1.id, channel_id=ch_gm.id, partner_store_id="GM-10001", is_active=True)

    hrv_set = HaravanInventorySyncSetting(
        id=1,
        location_id=123456,
        location_name="Kho Website",
        source_store_codes=["10001", "10004"],
        auto_sync_enabled=True,
    )
    hrv_map = HaravanVariantMapping(
        haravan_variant_id=9001001,
        haravan_product_id=1017933674,
        sku=prod.sku,
        product_id=prod.id,
        product_title=prod.name,
        is_published=True,
        sync_eligible=True,
    )

    db.add_all([
        st1, st4, ch_sf, ch_sm, ch_gm, ch_sp, prod, inv1, inv4,
        scm_sf1, scm_sf4, scm_sm1, scm_sm4, scm_gm1, hrv_set, hrv_map,
    ])
    await db.commit()
    return prod, st1, st4


def test_normalize_channel_list_resolves_aliases():
    assert normalize_channel_list(["web", "grab", "foody", "shopee_mart"]) == [
        "HARAVAN", "GRABMART", "SHOPEEFOOD", "SHOPEEMART"
    ]


@pytest.mark.asyncio
async def test_search_and_inspect_cross_channel_detects_all_drifts(db_session: AsyncSession):
    await _seed_catalog(db_session)

    found = await cross_channel_stock_service.search_products(db_session, "Marou")
    assert len(found) == 1
    assert found[0]["sku"] == "290009739000"

    async def _fake_sf_dishes(*, partner_restaurant_id: str, **kwargs):
        if partner_restaurant_id == "10001":
            # Expected active=True, live=True -> SYNCED
            return {"result": "success", "reply": {"dishes": [
                {"dish_id": 11, "partner_dish_id": "290009739000", "is_active": True, "price": 290900}
            ]}}
        # Store 10004: expected active=False (stock 0), live=True -> DRIFT!
        return {"result": "success", "reply": {"dishes": [
            {"dish_id": 14, "partner_dish_id": "290009739000", "is_active": True, "price": 290900}
        ]}}

    async def _fake_sm_base_info(item_id_list, shop_id=None):
        # Shop 1925850293 (10001): live=9 vs expected=4 -> DRIFT!
        # Shop 1925852159 (10004): live=0 vs expected=0 -> SYNCED
        qty = 9 if shop_id == "1925850293" else 0
        return {"response": {"item_list": [{
            "item_id": item_id_list[0],
            "item_status": "NORMAL",
            "has_model": False,
            "stock_info_v2": {"summary_info": {"total_available_stock": qty}},
            "price_info": [{"current_price": 290900}],
        }]}}

    with (
        patch.object(arito_sql_client, "is_configured", return_value=True),
        patch.object(arito_sql_client, "fetch_stock_by_branches", AsyncMock(return_value={
            ("290009739000", "10001"): 7.0,  # Arito=7 vs UMP total=5 -> Arito drift!
            ("290009739000", "10004"): 0.0,
        })),
        patch.object(haravan_inventory_sync_service.client, "fetch_inventory_locations", AsyncMock(return_value={
            9001001: {"variant_id": 9001001, "qty_available": 10},  # Live=10 vs expected=4 -> DRIFT!
        })),
        patch.object(shopeefood_client, "get_dishes", AsyncMock(side_effect=_fake_sf_dishes)),
        patch.object(shopeemart_client, "hydrate_from_db", AsyncMock()),
        patch.object(shopeemart_client, "_pick_best_shop_id", side_effect=lambda s: s),
        patch.object(type(shopeemart_client), "is_configured", True),
        patch.object(shopeemart_client, "get_item_base_info", AsyncMock(side_effect=_fake_sm_base_info)),
    ):
        report = await cross_channel_stock_service.inspect_product_stock(db_session, "290009739000")

    assert report["product"]["sku"] == "290009739000"
    assert report["arito"]["drift_stores"] == 1
    assert report["summary"]["in_sync"] is False
    assert set(report["summary"]["drifted_channels"]) == {
        "ARITO_UMP", "HARAVAN", "SHOPEEFOOD", "SHOPEEMART"
    }

    by_ch = {c["channel_code"]: c for c in report["channels"]}
    assert by_ch["HARAVAN"]["items"][0]["live_stock"] == 10
    assert by_ch["HARAVAN"]["items"][0]["expected_stock"] == 4
    assert by_ch["SHOPEEFOOD"]["status"] == "DRIFT"
    assert by_ch["SHOPEEMART"]["status"] == "DRIFT"
    assert by_ch["GRABMART"]["status"] == "PUSH_ONLY"
    assert by_ch["SHOPEE"]["status"] == "NOT_CONNECTED"


@pytest.mark.asyncio
async def test_resync_refreshes_arito_and_pushes_selected_channels_and_fails_closed(db_session: AsyncSession):
    await _seed_catalog(db_session)

    # 1. Fail-Closed when Arito SQL fails -> no external channel push called
    with (
        patch.object(arito_sql_client, "fetch_stock_by_branches", AsyncMock(side_effect=AritoSQLError("SQL timeout"))),
        patch.object(haravan_inventory_sync_service, "sync_inventory", AsyncMock()) as mock_hrv_fail,
    ):
        fail_res = await cross_channel_stock_service.resync_product_stock(
            db_session, "290009739000", channels=["HARAVAN"], refresh_from_arito=True, verify_after=False
        )
    assert fail_res["success"] is False
    assert "Fail-Closed" in fail_res["message"]
    mock_hrv_fail.assert_not_awaited()

    # 2. Successful Arito refresh (10001 -> 8, reserved=1 => available=7; 10004 -> 0) + channel pushes
    sf_push = AsyncMock(return_value=SyncResult(channel_code="SHOPEEFOOD", store_id="st-1", sync_type="STOCK", success=True, total_synced=1, message="OK"))
    sm_push = AsyncMock(return_value=SyncResult(channel_code="SHOPEEMART", store_id="st-1", sync_type="STOCK", success=True, total_synced=1, message="OK"))
    gm_push = AsyncMock(return_value=SyncResult(channel_code="GRAB", store_id="st-1", sync_type="STOCK", success=True, total_synced=1, message="OK"))
    hrv_push = AsyncMock(return_value={"success": True, "status": "SUCCESS", "updated_variants": 1, "message": "Haravan OK"})

    with (
        patch.object(arito_sql_client, "fetch_stock_by_branches", AsyncMock(return_value={
            ("290009739000", "10001"): 8.0,
            ("290009739000", "10004"): 0.0,
        })),
        patch.object(haravan_inventory_sync_service, "sync_inventory", hrv_push),
        patch("app.services.cross_channel_stock_service.ShopeeFoodChannelAdapter.sync_inventory", sf_push),
        patch("app.services.cross_channel_stock_service.ShopeeMartChannelAdapter.sync_inventory", sm_push),
        patch("app.services.cross_channel_stock_service.GrabMartChannelAdapter.sync_inventory", gm_push),
    ):
        ok_res = await cross_channel_stock_service.resync_product_stock(
            db_session,
            "290009739000",
            channels=["HARAVAN", "SHOPEEFOOD", "SHOPEEMART", "GRABMART"],
            refresh_from_arito=True,
            verify_after=False,
        )

    assert ok_res["success"] is True
    assert ok_res["arito_refresh"]["updated_stores"] == 1
    inv1 = (await db_session.execute(select(StoreInventory).where(StoreInventory.id == "inv-1"))).scalar_one()
    assert float(inv1.total_stock) == 8.0
    assert float(inv1.available_stock) == 7.0  # 8 total - 1 reserved

    hrv_push.assert_awaited_once()
    assert sf_push.await_count == 2
    assert sm_push.await_count == 2
    assert gm_push.await_count == 1
    # Verify Store 10001 pushed available_stock=7 (post-Arito refresh!)
    first_sf_items = sf_push.await_args_list[0].kwargs["stock_items"]
    assert first_sf_items[0]["available_stock"] == 7
    assert first_sf_items[0]["is_out_of_stock"] is False


def test_cross_channel_api_routes_rbac_and_web_route():
    client = TestClient(app)

    auditor = User(id="u-aud", username="auditor", role=UserRole.HQ_AUDITOR.value, is_active=True, is_superuser=False)
    branch_staff = User(
        id="u-st", username="staff10001", role=UserRole.STAFF.value,
        store_id="st-10001", is_active=True, is_superuser=False,
        store=Store(id="st-10001", code="10001", name="Thảo Điền", is_active=True),
    )
    mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db

    try:
        # 1. Auditor cannot resync (403)
        app.dependency_overrides[get_current_user] = lambda: auditor
        resp_aud = client.post("/api/v1/inventory/cross-channel/290009739000/resync", json={"channels": ["SHOPEEFOOD"]})
        assert resp_aud.status_code == 403

        # 2. Branch 10001 staff cannot resync branch 10004 (403)
        app.dependency_overrides[get_current_user] = lambda: branch_staff
        resp_other = client.post(
            "/api/v1/inventory/cross-channel/290009739000/resync",
            json={"channels": ["SHOPEEFOOD"], "store_codes": ["10004"]},
        )
        assert resp_other.status_code == 403

        # 3. Authenticated user can inspect via GET route (scoped to branch 10001)
        fake_report = {"product": {"sku": "290009739000"}, "stores": [], "channels": [], "summary": {"in_sync": True}}
        with patch.object(cross_channel_stock_service, "inspect_product_stock", AsyncMock(return_value=fake_report)) as mock_insp:
            resp_get = client.get("/api/v1/inventory/cross-channel/290009739000")
        assert resp_get.status_code == 200
        assert resp_get.json()["data"]["product"]["sku"] == "290009739000"
        assert mock_insp.await_args.kwargs["allowed_store_codes"] == {"10001"}

        # 4. Unauthenticated /admin/stock-check redirects to login
        resp_web = client.get("/admin/stock-check", follow_redirects=False)
        assert resp_web.status_code == 302
    finally:
        app.dependency_overrides.clear()


def test_stock_display_templates_hide_zero_reserved_suffix():
    """Inventory and order modals must render '17' instead of '17-0' when reserved_stock == 0."""
    from pathlib import Path

    inv_html = Path("app/templates/inventory.html").read_text(encoding="utf-8")
    ord_html = Path("app/templates/orders.html").read_text(encoding="utf-8")

    assert "Number(item.reserved_stock || 0) > 0 ?" in inv_html
    assert "stInfo.reserved > 0 ? `${totalDisp}-${reservedDisp}` : totalDisp" in ord_html
    assert "info.reserved > 0 ? `${totalDisp}-${reservedDisp}` : totalDisp" in ord_html
    assert "? `${totalDisp}-${reservedDisp}` : '-'" not in ord_html


def test_stock_check_template_renders_script_block_and_valid_tailwind():
    """Regression: stock_check.html MUST use base.html's extra_scripts block so JS actually loads."""
    import re
    from pathlib import Path
    from jinja2 import Environment, FileSystemLoader

    tpl_src = Path("app/templates/stock_check.html").read_text(encoding="utf-8")
    assert "{% block extra_scripts %}" in tpl_src
    assert "{% block extra_js %}" not in tpl_src
    assert not re.search(r'onclick="[^"]*\$\{', tpl_src), "No inline JS template interpolation in onclick"

    class _DummyReq:
        class url:
            path = "/admin/stock-check"

    env = Environment(loader=FileSystemLoader("app/templates"))
    rendered = env.get_template("stock_check.html").render(request=_DummyReq(), current_user=None)
    assert "async function inspectSku" in rendered
    assert "async function resyncSku" in rendered
    assert "/api/v1/inventory/cross-channel/" in rendered
    assert "id=\"stock-check-form\"" in rendered

    css = Path("app/static/css/tailwind.css").read_text(encoding="utf-8")
    html_part = tpl_src.split("<script>")[0]
    custom_ignore = {"autocomplete-item", "btn-resync-channel"}
    missing = []
    for match in re.findall(r'class="([^"]+)"', html_part):
        for tok in match.split():
            if any(ch in tok for ch in "{}$") or tok in custom_ignore:
                continue
            escaped = re.sub(r"([:/.\[\]%!()])", r"\\\1", tok)
            if f".{escaped}" not in css and f".{tok}" not in css:
                missing.append(tok)
    assert missing == [], f"Uncompiled Tailwind classes in stock_check.html: {missing}"


def test_inventory_template_decluttered_workspace_structure():
    """Inventory workspace collapses Poppies/Haravan into drawer and keeps compact KPI chips + stock-check entry."""
    from pathlib import Path

    inv_html = Path("app/templates/inventory.html").read_text(encoding="utf-8")
    assert 'id="sync-connections-drawer" class="hidden' in inv_html
    assert 'id="inventory-sync-dropdown"' in inv_html
    assert 'href="/admin/stock-check"' in inv_html
    assert '/admin/stock-check?sku=' in inv_html
    assert 'id="kpi-total-skus"' in inv_html
    assert 'id="kpi-in-stock"' in inv_html
    assert 'id="kpi-out-of-stock"' in inv_html
    assert 'id="kpi-low-stock"' in inv_html
    assert 'overflow-x-auto whitespace-nowrap' in inv_html
