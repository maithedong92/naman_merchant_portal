import csv
from datetime import datetime, timedelta, timezone
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user
from app.core.database import Base, get_db
from app.core.security import hash_password
from app.main import app
from app.models.channel import Channel
from app.models.daily_audit import DailyAuditReport
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity, ErrorStatus, OperationalErrorLog
from app.models.order import OrderItem, UnifiedOrder, UnifiedOrderStatus
from app.models.product import Category, ChannelProductMapping, Product
from app.models.store import Store, StoreChannelMapping
from app.models.user import User, UserRole
from app.modules.shopeefood.service import shopeefood_client
from app.modules.shopeemart.service import shopeemart_client
from app.services.daily_audit_service import (
    DailyAnomalyAuditService,
    current_audit_date_str,
    parse_expected_kg_from_name,
)
from app.services.daily_audit_worker import compute_next_run_time, daily_audit_worker
from app.web.router import _get_authenticated_web_user


@pytest_asyncio.fixture
async def audit_db():
    """Isolated in-memory SQLite engine + factory usable by 3-phase AsyncSessionLocal calls."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _make_user(
    *,
    uid: str = "u-admin",
    username: str = "super_admin_test",
    role: UserRole = UserRole.SUPER_ADMIN,
    is_superuser: bool = True,
) -> User:
    return User(
        id=uid,
        username=username,
        email=f"{username}@namanmarket.com.vn",
        hashed_password=hash_password("StrongPass123!"),
        full_name=f"User {username}",
        role=role.value,
        is_active=True,
        is_superuser=is_superuser,
    )


def test_compute_next_run_time_asia_hcm_boundaries():
    """03:59 ICT runs same day 04:00 ICT; 04:01 ICT advances to next day; bad TZ falls back cleanly."""
    # 2026-12-01 20:59 UTC == 2026-12-02 03:59 ICT
    before_four = datetime(2026, 12, 1, 20, 59, 0, tzinfo=timezone.utc)
    nxt_same = compute_next_run_time(now_utc=before_four, hour=4, minute=0, tz_name="Asia/Ho_Chi_Minh")
    assert nxt_same == datetime(2026, 12, 1, 21, 0, 0, tzinfo=timezone.utc)

    # Exact 04:00 ICT and 04:01 ICT must roll to the next calendar day
    after_four = datetime(2026, 12, 1, 21, 1, 0, tzinfo=timezone.utc)
    nxt_next = compute_next_run_time(now_utc=after_four, hour=4, minute=0, tz_name="Asia/Ho_Chi_Minh")
    assert nxt_next == datetime(2026, 12, 2, 21, 0, 0, tzinfo=timezone.utc)

    # Invalid TZ string safely uses UTC+7 fallback
    fallback_nxt = compute_next_run_time(now_utc=before_four, hour=4, minute=0, tz_name="Invalid/Timezone")
    assert fallback_nxt == datetime(2026, 12, 1, 21, 0, 0, tzinfo=timezone.utc)


def test_parse_expected_kg_from_name_skips_multipacks_and_liquids():
    assert parse_expected_kg_from_name("Trái Tắc 500G") == 0.5
    assert parse_expected_kg_from_name("Rau cải ngọt 250g") == 0.25
    assert parse_expected_kg_from_name("Gạo ST25 1Kg") == 1.0
    assert parse_expected_kg_from_name("Gừng thái lát 1,5 kg") == 1.5
    assert parse_expected_kg_from_name("Bơ Nhạt Anchor 7Gx10") is None
    assert parse_expected_kg_from_name("Yến Tươi 100Ml*10") is None
    assert parse_expected_kg_from_name("Sữa Tươi Meiji 946Ml") is None
    assert parse_expected_kg_from_name("Combo 500g + 250g") is None


@pytest.mark.asyncio
async def test_daily_audit_all_20_checks_and_auto_resolve(audit_db):
    """Verify all 20 anomaly checks fire accurately, log grouped incidents, and auto-resolve when fixed."""
    now = datetime.now(timezone.utc)
    stale_time = now - timedelta(hours=30)
    recent_time = now - timedelta(minutes=10)
    stuck_order_time = now - timedelta(hours=6)

    async with audit_db() as s:
        cat_default = Category(id="cat-def", code="DEFAULT", name="Bách Hóa", sequence=1)
        s.add(cat_default)

        st_1 = Store(id="st-1", code="10001", name="21 Thảo Điền", is_active=True)
        st_4 = Store(id="st-4", code="10004", name="46 Hưng Phúc", is_active=True)
        st_off = Store(id="st-8", code="10008", name="Offline Test", is_active=True)
        s.add_all([st_1, st_4, st_off])

        ch_store = Channel(
            id="ch-st",
            code="STORE",
            name="Store POS",
            is_active=True,
            config={"last_snapshot_at": stale_time.isoformat()},
        )
        ch_grab = Channel(
            id="ch-gr",
            code="GRAB",
            name="GrabMart",
            is_active=True,
            config={"has_partner_pricing": True, "last_snapshot_at": recent_time.isoformat()},
        )
        ch_sf = Channel(
            id="ch-sf",
            code="SHOPEEFOOD",
            name="ShopeeFood",
            is_active=True,
            config={"has_partner_pricing": True, "last_snapshot_at": recent_time.isoformat()},
        )
        ch_sm = Channel(
            id="ch-sm",
            code="SHOPEEMART",
            name="ShopeeMart",
            is_active=True,
            config={"has_partner_pricing": True, "last_snapshot_at": recent_time.isoformat()},
        )
        s.add_all([ch_store, ch_grab, ch_sf, ch_sm])

        s.add(
            StoreChannelMapping(
                id="scm-sm-1",
                store_id="st-1",
                channel_id="ch-sm",
                partner_store_id="90001",
                is_active=True,
            )
        )

        # Product 1: valid healthy item (has open RESERVED order qty=2 -> should NOT be flagged stuck!)
        p_ok = Product(
            id="p-ok",
            sku="290000000001",
            name="Sản phẩm chuẩn A 1Kg",
            description="Mô tả đầy đủ chuẩn ShopeeMart lớn hơn 100 ký tự " + ("x" * 70),
            unit="Gói",
            base_price=120000.0,
            conversion_rate=1.0,
            image_url="https://cdn.example/a.jpg",
            category_id="cat-def",
            is_active=True,
            metadata_json={"shopee_mart_item_id": 5001, "shopee_items_by_shop": {"90001": 6001}},
        )
        # Product 2: low price (< 1,000đ after conversion_rate) + out-of-range conversion_rate (< 0.05) + custom price >50% + no img/desc
        p_low = Product(
            id="p-low",
            sku="290000000002",
            name="Gia vị nhỏ",
            description="Mô tả ngắn",
            unit="Gói",
            base_price=20000.0,
            conversion_rate=0.02,
            image_url="",
            category_id="cat-def",
            is_active=True,
            metadata_json={},
        )
        # Product 3: Trái Tắc 500G with wrong conversion_rate 0.25 + enabled on ShopeeMart (BANNED on live!)
        p_tac = Product(
            id="p-tac",
            sku="290010921000",
            name="Trái Tắc 500G",
            description="Trái tắc tươi đóng túi 500g đạt chuẩn bán đa kênh " + ("a" * 70),
            unit="Kg",
            base_price=59900.0,
            conversion_rate=0.25,
            image_url="https://cdn.example/tac.jpg",
            category_id="cat-def",
            is_active=True,
            metadata_json={"shopee_mart_item_id": 5003, "shopee_items_by_shop": {"90001": 6003}},
        )
        s.add_all([p_ok, p_low, p_tac])

        # ShopeeFood legacy DB channel_item_id + custom_price deviation on Grab
        s.add_all([
            ChannelProductMapping(
                id="cpm-sf-1",
                product_id="p-ok",
                channel_id="ch-sf",
                channel_item_id="1038616365",
                custom_price=120000.0,
                is_enabled=True,
            ),
            ChannelProductMapping(
                id="cpm-gr-dev",
                product_id="p-low",
                channel_id="ch-gr",
                custom_price=100000.0,  # +400% vs 20,000 base_price
                is_enabled=True,
            ),
        ])

        # StoreInventory:
        # - st-1 has recent sync, p-ok has reserved_stock=2 (valid, matches open RESERVED order!),
        #   p-low has stuck reserved_stock=3 (NO open order!) and negative available_stock=-1
        # - st-4 has ALL rows stale > 24h -> INVENTORY_STALE_SYNC CRITICAL
        s.add_all([
            StoreInventory(
                id="inv-1-ok",
                store_id="st-1",
                product_id="p-ok",
                sku="290000000001",
                total_stock=10.0,
                reserved_stock=2.0,
                available_stock=8.0,
                last_synced_at=recent_time,
            ),
            StoreInventory(
                id="inv-1-stuck",
                store_id="st-1",
                product_id="p-low",
                sku="290000000002",
                total_stock=2.0,
                reserved_stock=3.0,
                available_stock=-1.0,
                last_synced_at=recent_time,
            ),
            StoreInventory(
                id="inv-4-stale",
                store_id="st-4",
                product_id="p-ok",
                sku="290000000001",
                total_stock=5.0,
                reserved_stock=0.0,
                available_stock=5.0,
                last_synced_at=stale_time,
            ),
            StoreInventory(
                id="inv-off",
                store_id="st-8",
                product_id="p-ok",
                sku="290000000001",
                total_stock=-99.0,
                reserved_stock=99.0,
                available_stock=-99.0,
                last_synced_at=stale_time,
            ),
        ])

        # Open Grab order older than 4h with RESERVED stock qty=2 for (st-1, p-ok)
        ord_grab = UnifiedOrder(
            id="ord-gr-1",
            order_code="NAM-GR-STUCK-1",
            channel_id="ch-gr",
            store_id="st-1",
            channel_order_id="GF-999",
            status=UnifiedOrderStatus.ACCEPTED,
            stock_reservation_status="RESERVED",
            order_time=stuck_order_time,
        )
        s.add(ord_grab)
        s.add(
            OrderItem(
                id="oi-gr-1",
                order_id="ord-gr-1",
                sku="290000000001",
                item_name="Sản phẩm chuẩn A 1Kg",
                quantity=2,
                unit_price=120000.0,
                total_price=240000.0,
            )
        )

        # Aging open CRITICAL incident > 24h
        s.add(
            OperationalErrorLog(
                id="err-old-1",
                error_code="OLD_CHANNEL_FAILURE",
                severity=ErrorSeverity.CRITICAL.value,
                module="GRABMART",
                message="Lỗi cũ >24h chưa xử lý",
                resolution_status=ErrorStatus.OPEN.value,
                last_occurred_at=stale_time,
            )
        )
        await s.commit()

    # Mocks for external ShopeeFood & ShopeeMart live APIs
    async def fake_sf_get_dishes(*, partner_restaurant_id=None, **kwargs):
        if partner_restaurant_id == "10001":
            return {
                "result": "success",
                "reply": {
                    "dishes": [
                        # Valid SKU with drifted price (115000 vs 120000) & missing picture
                        {
                            "dish_id": 101,
                            "partner_dish_id": "290000000001",
                            "name": "Sản phẩm chuẩn A 1Kg",
                            "price": 115000,
                            "is_active": True,
                            "picture": {},
                        },
                        # Duplicate active dish with same name/SKU
                        {
                            "dish_id": 102,
                            "partner_dish_id": "290000000001",
                            "name": "Sản phẩm chuẩn A 1Kg",
                            "price": 120000,
                            "is_active": True,
                            "picture": {"url": "https://img/1.jpg"},
                        },
                        # Legacy non-SKU active dish
                        {
                            "dish_id": 103,
                            "partner_dish_id": "1099999999",
                            "name": "Món Haravan Cũ",
                            "price": 50000,
                            "is_active": True,
                            "picture": {"url": "https://img/2.jpg"},
                        },
                    ]
                },
            }
        return {"result": "success", "reply": {"dishes": []}}

    async def fake_sm_item_limit(shop_id=None):
        return {"error": "", "response": {"item_count_limit": {"max_limit": 1000}}}

    async def fake_sm_item_list(shop_id=None, item_status="NORMAL", offset=0, page_size=100):
        if item_status == "NORMAL":
            return {
                "error": "",
                "response": {
                    "total_count": 1003,
                    "has_next_page": False,
                    "item": [{"item_id": 6001}],
                },
            }
        if item_status == "BANNED":
            return {
                "error": "",
                "response": {"total_count": 1, "item": [{"item_id": 6003}]},
            }
        return {"error": "", "response": {"total_count": 2, "item": []}}

    async def fake_sm_base_info(item_id_list, shop_id=None):
        return {
            "error": "",
            "response": {
                "item_list": [
                    {
                        "item_id": 6001,
                        "item_sku": "290000000001",
                        "has_model": False,
                        "price_info": [{"original_price": 110000}],  # Drifted vs 120,000
                    }
                ]
            },
        }

    fake_token_cache = {
        "90001": {
            "access_token": "tok-valid",
            "refresh_token": "rt-valid",
            "expires_at": (now + timedelta(minutes=20)).timestamp(),  # <30m -> token warning too!
            "unlinked": False,
        },
        "90009": {
            "access_token": "tok-unlinked",
            "refresh_token": "rt-2",
            "expires_at": (now + timedelta(days=5)).timestamp(),
            "unlinked": True,
        },
    }

    svc = DailyAnomalyAuditService()
    with (
        patch("app.services.daily_audit_service.AsyncSessionLocal", audit_db),
        patch.object(shopeefood_client, "app_id", "10045"),
        patch.object(shopeefood_client, "get_dishes", side_effect=fake_sf_get_dishes),
        patch.object(shopeemart_client, "_token_cache", fake_token_cache),
        patch.object(shopeemart_client, "mart_shop_id", "88888"),
        patch.object(shopeemart_client, "default_shop_id", "88888"),
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", True),
        patch.object(shopeemart_client, "get_item_limit", side_effect=fake_sm_item_limit),
        patch.object(shopeemart_client, "get_item_list", side_effect=fake_sm_item_list),
        patch.object(shopeemart_client, "get_item_base_info", side_effect=fake_sm_base_info),
    ):
        res = await svc.run_full_audit(
            trigger_type="MANUAL", triggered_by="tester", include_live_channels=True
        )

    assert res["success"] is True
    assert res["skipped"] is False
    assert res["total_checks"] == 20
    assert res["overall_status"] == "CRITICAL"

    async with audit_db() as s:
        report = (
            await s.execute(select(DailyAuditReport).where(DailyAuditReport.id == res["report_id"]))
        ).scalar_one()
        by_code = {f["check_code"]: f for f in (report.findings_json or [])}

        assert by_code["PRICING_INVALID_OR_LOW"]["severity"] == "CRITICAL"
        assert by_code["CONVERSION_RATE_OUT_OF_RANGE"]["severity"] == "WARNING"
        assert by_code["CONVERSION_RATE_NAME_MISMATCH"]["severity"] == "WARNING"
        assert by_code["CONVERSION_RATE_NAME_MISMATCH"]["samples"][0]["sku"] == "290010921000"
        assert by_code["CHANNEL_CUSTOM_PRICE_DEVIATION"]["severity"] == "WARNING"

        assert by_code["SHOPEEFOOD_LIVE_NON_SKU_DISHES"]["severity"] == "CRITICAL"
        assert by_code["SHOPEEFOOD_LIVE_DUPLICATES"]["severity"] == "CRITICAL"
        assert by_code["SHOPEEFOOD_LIVE_PRICE_DRIFT"]["severity"] == "WARNING"
        assert by_code["SHOPEEFOOD_LIVE_MISSING_PICTURES"]["severity"] == "WARNING"
        assert by_code["SHOPEEFOOD_LEGACY_DB_MAPPINGS"]["severity"] == "WARNING"

        assert by_code["SHOPEEMART_OUTLET_LISTING_LIMIT"]["severity"] == "CRITICAL"
        assert by_code["SHOPEEMART_UNMAPPED_AND_BLOCKERS"]["severity"] == "WARNING"
        assert by_code["SHOPEEMART_LIVE_PRICE_AND_STATUS_DRIFT"]["severity"] == "CRITICAL"

        assert by_code["GRABMART_CATALOG_BLOCKERS_AND_ORDERS"]["severity"] == "WARNING"
        assert by_code["INVENTORY_STALE_SYNC"]["severity"] == "CRITICAL"
        assert by_code["INVENTORY_STUCK_RESERVATION"]["severity"] == "WARNING"
        # p-ok has valid reserved_stock=2 matching open RESERVED order -> MUST NOT be in stuck samples!
        stuck_skus = {x["sku"] for x in by_code["INVENTORY_STUCK_RESERVATION"]["samples"]}
        assert stuck_skus == {"290000000002"}
        assert by_code["INVENTORY_NEGATIVE_STOCK"]["severity"] == "WARNING"

        assert by_code["SHOPEEMART_TOKEN_HEALTH"]["severity"] == "CRITICAL"
        assert by_code["POPPIES_SNAPSHOT_STALE"]["severity"] == "CRITICAL"
        assert by_code["OPEN_INCIDENTS_AGING"]["severity"] == "CRITICAL"

        # Verify grouped incident logs were created (one per anomalous check)
        open_audit_logs = (
            await s.execute(
                select(OperationalErrorLog).where(
                    OperationalErrorLog.error_code.like("DAILY_AUDIT_%"),
                    OperationalErrorLog.resolution_status == ErrorStatus.OPEN.value,
                )
            )
        ).scalars().all()
        assert len(open_audit_logs) == (report.critical_checks + report.warning_checks)

        # Clean up DB anomalies and run again -> prior DAILY_AUDIT_* incidents must auto-resolve!
        (await s.execute(select(Product).where(Product.id == "p-low"))).scalar_one().is_active = False
        (await s.execute(select(Product).where(Product.id == "p-tac"))).scalar_one().conversion_rate = 0.5
        (await s.execute(select(ChannelProductMapping).where(ChannelProductMapping.id == "cpm-sf-1"))).scalar_one().channel_item_id = None
        (await s.execute(select(ChannelProductMapping).where(ChannelProductMapping.id == "cpm-gr-dev"))).scalar_one().is_enabled = False
        inv_stuck = (await s.execute(select(StoreInventory).where(StoreInventory.id == "inv-1-stuck"))).scalar_one()
        inv_stuck.reserved_stock = 0.0
        inv_stuck.available_stock = 2.0
        (await s.execute(select(StoreInventory).where(StoreInventory.id == "inv-4-stale"))).scalar_one().last_synced_at = recent_time
        (await s.execute(select(UnifiedOrder).where(UnifiedOrder.id == "ord-gr-1"))).scalar_one().order_time = recent_time
        (await s.execute(select(Channel).where(Channel.id == "ch-st"))).scalar_one().config = {"last_snapshot_at": recent_time.isoformat()}
        (await s.execute(select(OperationalErrorLog).where(OperationalErrorLog.id == "err-old-1"))).scalar_one().resolution_status = ErrorStatus.RESOLVED.value
        await s.commit()

    clean_tokens = {
        "88888": {"access_token": "tok-m", "refresh_token": "rt-m", "expires_at": (now + timedelta(days=5)).timestamp(), "unlinked": False},
        "90001": {"access_token": "tok-1", "refresh_token": "rt-1", "expires_at": (now + timedelta(days=5)).timestamp(), "unlinked": False},
    }
    with (
        patch("app.services.daily_audit_service.AsyncSessionLocal", audit_db),
        patch.object(shopeefood_client, "app_id", "10045"),
        patch.object(
            shopeefood_client,
            "get_dishes",
            AsyncMock(
                return_value={
                    "result": "success",
                    "reply": {
                        "dishes": [
                            {
                                "dish_id": 101,
                                "partner_dish_id": "290000000001",
                                "name": "Sản phẩm chuẩn A 1Kg",
                                "price": 120000,
                                "is_active": True,
                                "picture": {"url": "https://img/a.jpg"},
                            }
                        ]
                    },
                }
            ),
        ),
        patch.object(shopeemart_client, "_token_cache", clean_tokens),
        patch.object(shopeemart_client, "mart_shop_id", "88888"),
        patch.object(shopeemart_client, "default_shop_id", "88888"),
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", True),
        patch.object(shopeemart_client, "get_item_limit", AsyncMock(return_value={"error": "", "response": {"item_count_limit": {"max_limit": 1000}}})),
        patch.object(
            shopeemart_client,
            "get_item_list",
            AsyncMock(
                side_effect=lambda shop_id=None, item_status="NORMAL", offset=0, page_size=100: (
                    {"error": "", "response": {"total_count": 100, "has_next_page": False, "item": [{"item_id": 6001}]}}
                    if item_status == "NORMAL"
                    else {"error": "", "response": {"total_count": 0, "item": []}}
                )
            ),
        ),
        patch.object(
            shopeemart_client,
            "get_item_base_info",
            AsyncMock(
                return_value={
                    "error": "",
                    "response": {
                        "item_list": [{"item_id": 6001, "item_sku": "290000000001", "has_model": False, "price_info": [{"original_price": 120000}]}]
                    },
                }
            ),
        ),
    ):
        res2 = await svc.run_full_audit(
            trigger_type="MANUAL", triggered_by="tester", include_live_channels=True
        )

    assert res2["success"] is True
    assert res2["overall_status"] == "HEALTHY"
    assert res2["critical_checks"] == 0
    assert res2["warning_checks"] == 0
    assert res2["passed_checks"] == 20

    async with audit_db() as s:
        remaining_open = (
            await s.execute(
                select(OperationalErrorLog).where(
                    OperationalErrorLog.error_code.like("DAILY_AUDIT_%"),
                    OperationalErrorLog.resolution_status.in_(
                        [ErrorStatus.OPEN.value, ErrorStatus.INVESTIGATING.value]
                    ),
                )
            )
        ).scalars().all()
        assert remaining_open == []


@pytest.mark.asyncio
async def test_grabmart_1400_subcategory_cap_overflow_detected(audit_db):
    """GRABMART_CATEGORY_CAP_OVERFLOW fires CRITICAL when active enabled SKUs exceed 1,400/subcategory."""
    now = datetime.now(timezone.utc)
    async with audit_db() as s:
        s.add(Store(id="st-1", code="10001", name="21 Thảo Điền", is_active=True))
        s.add(Channel(id="ch-gr", code="GRAB", name="GrabMart", is_active=True, config={"last_snapshot_at": now.isoformat()}))
        s.add(Category(id="cat-def", code="DEFAULT", name="Bách Hóa", sequence=1))
        prods = [
            Product(
                id=f"p-gm-{i}",
                sku=f"299000{i:06d}",
                name=f"Món Grab {i}",
                unit="Gói",
                base_price=25000.0,
                conversion_rate=1.0,
                image_url="https://cdn.example/gm.jpg",
                category_id="cat-def",
                is_active=True,
            )
            for i in range(1405)
        ]
        s.add_all(prods)
        await s.commit()

    svc = DailyAnomalyAuditService()
    with (
        patch("app.services.daily_audit_service.AsyncSessionLocal", audit_db),
        patch("app.core.database.AsyncSessionLocal", audit_db),
        patch.object(shopeemart_client, "_token_cache", {}),
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", False),
    ):
        res = await svc.run_full_audit(
            trigger_type="MANUAL", triggered_by="tester", include_live_channels=False
        )

    assert res["success"] is True
    async with audit_db() as s:
        report = (
            await s.execute(select(DailyAuditReport).where(DailyAuditReport.id == res["report_id"]))
        ).scalar_one()
        gm_cap = next(
            f for f in (report.findings_json or [])
            if f["check_code"] == "GRABMART_CATEGORY_CAP_OVERFLOW"
        )
        assert gm_cap["severity"] == "CRITICAL"
        assert gm_cap["affected_count"] == 5


@pytest.mark.asyncio
async def test_audit_concurrency_lease_and_scheduled_dedup(audit_db):
    """Active RUNNING blocks concurrent audit; stale RUNNING >15m auto-fails; duplicate SCHEDULED same day skips."""
    now = datetime.now(timezone.utc)
    today_ict = current_audit_date_str(now)
    svc = DailyAnomalyAuditService()

    # 1. Fresh RUNNING row -> skipped already_running
    async with audit_db() as s:
        s.add(
            DailyAuditReport(
                id="run-fresh",
                audit_date=today_ict,
                trigger_type="MANUAL",
                status="RUNNING",
                overall_status="HEALTHY",
                started_at=now - timedelta(minutes=2),
            )
        )
        await s.commit()

    with (
        patch("app.services.daily_audit_service.AsyncSessionLocal", audit_db),
        patch("app.core.database.AsyncSessionLocal", audit_db),
        patch.object(shopeemart_client, "_token_cache", {}),
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", False),
    ):
        r1 = await svc.run_full_audit(trigger_type="MANUAL", include_live_channels=False)
    assert r1["skipped"] is True
    assert r1["reason"] == "already_running"
    assert r1["running_report_id"] == "run-fresh"

    # 2. Age RUNNING row past 15m -> auto-marked FAILED, new SCHEDULED audit completes
    async with audit_db() as s:
        row = (await s.execute(select(DailyAuditReport).where(DailyAuditReport.id == "run-fresh"))).scalar_one()
        row.started_at = now - timedelta(minutes=20)
        await s.commit()

    with (
        patch("app.services.daily_audit_service.AsyncSessionLocal", audit_db),
        patch("app.core.database.AsyncSessionLocal", audit_db),
        patch.object(shopeemart_client, "_token_cache", {}),
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", False),
    ):
        r2 = await svc.run_full_audit(trigger_type="SCHEDULED", include_live_channels=False)
    assert r2["skipped"] is False
    assert r2["status"] == "COMPLETED"

    async with audit_db() as s:
        old_row = (await s.execute(select(DailyAuditReport).where(DailyAuditReport.id == "run-fresh"))).scalar_one()
        assert old_row.status == "FAILED"

    # 3. Second SCHEDULED trigger on the same ICT audit_date -> skipped already_ran_today
    with (
        patch("app.services.daily_audit_service.AsyncSessionLocal", audit_db),
        patch("app.core.database.AsyncSessionLocal", audit_db),
        patch.object(shopeemart_client, "_token_cache", {}),
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", False),
    ):
        r3 = await svc.run_full_audit(trigger_type="SCHEDULED", include_live_channels=False)
    assert r3["skipped"] is True
    assert r3["reason"] == "already_ran_today"


@pytest.mark.asyncio
async def test_audit_api_endpoints_rbac_export_and_ui_html(audit_db):
    """Test SUPER_ADMIN audit APIs, 409 lock, CSV/JSON download, CS RBAC 403, and /system-status UI."""
    now = datetime.now(timezone.utc)
    super_admin = _make_user(uid="u-sa", username="boss", role=UserRole.SUPER_ADMIN, is_superuser=True)
    cs_user = _make_user(uid="u-cs", username="cs_user", role=UserRole.CS, is_superuser=False)

    async with audit_db() as s:
        s.add(
            DailyAuditReport(
                id="rep-seed-1",
                audit_date="2026-12-02",
                trigger_type="SCHEDULED",
                triggered_by="scheduler_0400",
                status="COMPLETED",
                overall_status="WARNING",
                started_at=now - timedelta(hours=1),
                completed_at=now - timedelta(minutes=59),
                duration_seconds=12.5,
                total_checks=20,
                passed_checks=19,
                warning_checks=1,
                critical_checks=0,
                total_anomalies=1,
                summary_json={"groups": {"PRICING": {"total_checks": 4, "passed": 3, "warning": 1, "critical": 0, "anomalies": 1}}},
                findings_json=[
                    {
                        "check_code": "CONVERSION_RATE_NAME_MISMATCH",
                        "group": "PRICING",
                        "module": "POPPIES",
                        "severity": "WARNING",
                        "title": "Lệch cân nặng",
                        "summary": "1 SKU lệch",
                        "affected_count": 1,
                        "samples": [{"sku": "290010921000", "store_code": "ALL", "detail": "Trái Tắc 500G"}],
                        "recommendation": "Sửa conversion_rate",
                    }
                ],
            )
        )
        await s.commit()

    async def override_get_db():
        async with audit_db() as session:
            yield session

    current_actor = {"user": super_admin}

    async def override_current_user():
        return current_actor["user"]

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_current_user
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Non-SUPER_ADMIN blocked (403)
            current_actor["user"] = cs_user
            r_forbidden = await client.get("/api/v1/system/audits")
            assert r_forbidden.status_code == 403

            # 2. SUPER_ADMIN lists audits, fetches latest, detail & health (5 workers)
            current_actor["user"] = super_admin
            r_list = await client.get("/api/v1/system/audits")
            assert r_list.status_code == 200
            list_data = r_list.json()["data"]
            assert list_data["schedule"]["hour"] == 4
            assert len(list_data["items"]) == 1

            r_latest = await client.get("/api/v1/system/audits/latest")
            assert r_latest.status_code == 200
            assert r_latest.json()["data"]["id"] == "rep-seed-1"

            r_detail = await client.get("/api/v1/system/audits/rep-seed-1")
            assert r_detail.status_code == 200
            assert r_detail.json()["data"]["findings_json"][0]["check_code"] == "CONVERSION_RATE_NAME_MISMATCH"

            r_missing = await client.get("/api/v1/system/audits/does-not-exist")
            assert r_missing.status_code == 404

            r_health = await client.get("/api/v1/system/health")
            assert r_health.status_code == 200
            worker_comp = next(c for c in r_health.json()["data"]["components"] if c["name"] == "Background Sync Workers")
            assert "5 background workers" in worker_comp["details"]

            # 3. Export CSV (UTF-8 BOM) & JSON
            r_csv = await client.get("/api/v1/system/audits/rep-seed-1/export?format=csv")
            assert r_csv.status_code == 200
            assert "text/csv" in r_csv.headers["content-type"]
            csv_text = r_csv.content.decode("utf-8")
            assert csv_text.startswith("\ufeff")
            rows = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
            assert rows[0][0] == "report_id"
            assert "290010921000" in rows[1]

            r_json = await client.get("/api/v1/system/audits/rep-seed-1/export?format=json")
            assert r_json.status_code == 200
            assert json.loads(r_json.content.decode("utf-8"))["id"] == "rep-seed-1"

            # 4. Manual trigger creates RUNNING record and second trigger gets 409
            with patch.object(daily_audit_worker, "schedule_manual_run", MagicMock()) as mock_sched:
                r_run = await client.post("/api/v1/system/audits/run")
                assert r_run.status_code == 200
                run_id = r_run.json()["data"]["id"]
                assert r_run.json()["data"]["status"] == "RUNNING"
                mock_sched.assert_called_once_with(report_id=run_id, triggered_by="boss")

                r_conflict = await client.post("/api/v1/system/audits/run")
                assert r_conflict.status_code == 409
                assert r_conflict.json()["error_code"] == "AUDIT_ALREADY_RUNNING"
                assert r_conflict.json()["data"]["running_report_id"] == run_id

            # 5. UI HTML /system-status contains new Daily Audit tab & controls
            with patch("app.web.router._get_authenticated_web_user", AsyncMock(return_value=super_admin)):
                r_html = await client.get("/system-status")
                assert r_html.status_code == 200
                body = r_html.text
                for marker in (
                    "tab-btn-audits",
                    "panel-daily-audits",
                    "btn-run-audit-now",
                    "triggerAuditNow",
                    "exportSelectedAudit",
                ):
                    assert marker in body
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_daily_audit_fixes_token_ttl_delta_sync_disabled_pricing_and_no_duplicates(audit_db):
    """Verify fixed thresholds (3h Shopee token OK, delta-sync OK, disabled low-price OK) and in-place dedup."""
    now = datetime.now(timezone.utc)
    stale_time = now - timedelta(hours=36)
    recent_time = now - timedelta(minutes=10)

    async with audit_db() as s:
        st_1 = Store(id="st-1", code="10001", name="21 Thảo Điền", is_active=True)
        ch_grab = Channel(id="ch-gr", code="GRAB", name="GrabMart", is_active=True, config={"last_snapshot_at": recent_time.isoformat()})
        ch_sf = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood", is_active=True, config={"last_snapshot_at": recent_time.isoformat()})
        ch_sm = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True, config={"last_snapshot_at": recent_time.isoformat()})
        s.add_all([st_1, ch_grab, ch_sf, ch_sm])
        s.add(StoreChannelMapping(id="scm-1", store_id="st-1", channel_id="ch-sm", partner_store_id="90001", is_active=True))

        # Low-price internal ERP product explicitly disabled on GRAB & SHOPEEMART with NO SHOPEEFOOD row -> must NOT trigger PRICING_INVALID_OR_LOW!
        p_internal = Product(
            id="p-int",
            sku="290099990001",
            name="Bao bì nội bộ",
            unit="Cái",
            base_price=0.0,
            conversion_rate=1.0,
            image_url="https://cdn.example/box.jpg",
            description="Bao bì nội bộ chỉ dùng tại quầy không bán online " + ("x" * 60),
            is_active=True,
            metadata_json={"shopee_mart_item_id": 7001, "shopee_items_by_shop": {"90001": 7001}},
        )
        # Valid active product with 1 recent delta sync row + 3 unchanged >24h rows -> must NOT trigger INVENTORY_STALE_SYNC!
        p_fresh = Product(
            id="p-fresh",
            sku="290099990002",
            name="Hàng chuẩn bán",
            unit="Gói",
            base_price=50000.0,
            conversion_rate=1.0,
            image_url="https://cdn.example/good.jpg",
            description="Sản phẩm bán chuẩn trên các kênh online " + ("y" * 70),
            is_active=True,
            metadata_json={"shopee_mart_item_id": 7002, "shopee_items_by_shop": {"90001": 7002}},
        )
        s.add_all([p_internal, p_fresh])
        s.add_all([
            ChannelProductMapping(id="cpm-int-gr", product_id="p-int", channel_id="ch-gr", is_enabled=False),
            ChannelProductMapping(id="cpm-int-sm", product_id="p-int", channel_id="ch-sm", is_enabled=False),
            ChannelProductMapping(id="cpm-fr-gr", product_id="p-fresh", channel_id="ch-gr", is_enabled=True),
            ChannelProductMapping(id="cpm-fr-sm", product_id="p-fresh", channel_id="ch-sm", is_enabled=True),
            ChannelProductMapping(id="cpm-fr-sf", product_id="p-fresh", channel_id="ch-sf", is_enabled=False),
        ])
        s.add_all([
            StoreInventory(id="inv-fresh", store_id="st-1", product_id="p-fresh", sku="290099990002", total_stock=5.0, reserved_stock=0.0, available_stock=5.0, last_synced_at=recent_time),
            StoreInventory(id="inv-delta-1", store_id="st-1", product_id="p-int", sku="290099990001", total_stock=0.0, reserved_stock=0.0, available_stock=0.0, last_synced_at=stale_time),
        ])
        await s.commit()

    # Shopee v2 access token lasts 4h: 3h remaining MUST be OK (warning only < 30m)!
    three_hour_tokens = {
        "88888": {"access_token": "tok-m", "refresh_token": "rt-m", "expires_at": (now + timedelta(hours=3)).timestamp(), "unlinked": False},
        "90001": {"access_token": "tok-1", "refresh_token": "rt-1", "expires_at": (now + timedelta(hours=3)).timestamp(), "unlinked": False},
    }

    # Include 1 real live ShopeeFood duplicate so DAILY_AUDIT_SHOPEEFOOD_LIVE_DUPLICATES fires twice across 2 runs -> must dedup to 1 OPEN log!
    sf_dup_resp = {
        "result": "success",
        "reply": {
            "dishes": [
                {"dish_id": 101, "partner_dish_id": "290099990002", "name": "Hàng chuẩn bán", "price": 50000, "is_active": True, "picture": {"url": "https://img/a.jpg"}},
                {"dish_id": 102, "partner_dish_id": "290099990002", "name": "Hàng chuẩn bán", "price": 50000, "is_active": True, "picture": {"url": "https://img/a.jpg"}},
            ]
        },
    }

    svc = DailyAnomalyAuditService()
    with (
        patch("app.services.daily_audit_service.AsyncSessionLocal", audit_db),
        patch.object(shopeefood_client, "app_id", "10045"),
        patch.object(shopeefood_client, "get_dishes", AsyncMock(return_value=sf_dup_resp)),
        patch.object(shopeemart_client, "_token_cache", three_hour_tokens),
        patch.object(shopeemart_client, "mart_shop_id", "88888"),
        patch.object(shopeemart_client, "default_shop_id", "88888"),
        patch("app.modules.shopeemart.service.ShopeeMartClient.is_configured", True),
        patch.object(shopeemart_client, "get_item_limit", AsyncMock(return_value={"error": "", "response": {"item_count_limit": {"max_limit": 1000}}})),
        patch.object(shopeemart_client, "get_item_list", AsyncMock(return_value={"error": "", "response": {"total_count": 1, "has_next_page": False, "item": [{"item_id": 7002}]}})),
        patch.object(shopeemart_client, "get_item_base_info", AsyncMock(return_value={"error": "", "response": {"item_list": [{"item_id": 7002, "item_sku": "290099990002", "has_model": False, "price_info": [{"original_price": 50000}]}]}})),
    ):
        with patch("app.services.daily_audit_service.current_audit_date_str", return_value="2026-12-02"):
            r1 = await svc.run_full_audit(trigger_type="MANUAL", triggered_by="tester", include_live_channels=True)
        with patch("app.services.daily_audit_service.current_audit_date_str", return_value="2026-12-03"):
            r2 = await svc.run_full_audit(trigger_type="SCHEDULED", triggered_by="scheduler", include_live_channels=True)

    assert r1["success"] is True and r2["success"] is True
    async with audit_db() as s:
        rep2 = (await s.execute(select(DailyAuditReport).where(DailyAuditReport.id == r2["report_id"]))).scalar_one()
        by_code = {f["check_code"]: f for f in (rep2.findings_json or [])}
        assert by_code["PRICING_INVALID_OR_LOW"]["severity"] == "OK"
        assert by_code["INVENTORY_STALE_SYNC"]["severity"] == "OK"
        assert by_code["SHOPEEMART_TOKEN_HEALTH"]["severity"] == "OK"

        dup_logs = (
            await s.execute(
                select(OperationalErrorLog).where(
                    OperationalErrorLog.error_code == "DAILY_AUDIT_SHOPEEFOOD_LIVE_DUPLICATES",
                    OperationalErrorLog.resolution_status == ErrorStatus.OPEN.value,
                )
            )
        ).scalars().all()
        assert len(dup_logs) == 1
        assert dup_logs[0].occurrence_count == 2
        assert "[Rà soát 2026-12-03]" in dup_logs[0].message
