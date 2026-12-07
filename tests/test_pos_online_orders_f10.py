from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import AsyncGenerator

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api import deps
from app.core.config import Settings
from app.core.database import Base, get_db
from app.main import app
from app.models.channel import Channel
from app.models.haravan_order import HaravanOrder
from app.models.order import OrderItem, UnifiedOrder, UnifiedOrderStatus
from app.models.product import Product
from app.models.store import Store

VALID_POS_KEY = "test_ai_pos_s2s_key_strong_48bytes_0123456789abcdef"


@asynccontextmanager
async def _pos_test_client(
    api_key: str = VALID_POS_KEY,
    rate_limit: int = 120,
) -> AsyncGenerator[tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]], None]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_local() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    prev_key = deps.settings.AI_POS_API_KEY
    prev_limit = deps.settings.POS_API_RATE_LIMIT_PER_MINUTE
    deps.settings.AI_POS_API_KEY = api_key
    deps.settings.POS_API_RATE_LIMIT_PER_MINUTE = rate_limit
    deps.reset_pos_rate_limiter()
    app.dependency_overrides[get_db] = override_get_db

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac, session_local
    finally:
        app.dependency_overrides.pop(get_db, None)
        deps.settings.AI_POS_API_KEY = prev_key
        deps.settings.POS_API_RATE_LIMIT_PER_MINUTE = prev_limit
        deps.reset_pos_rate_limiter()
        await engine.dispose()


async def _seed_master_and_orders(db: AsyncSession) -> None:
    now = datetime(2026, 11, 25, 6, 30, 0, tzinfo=timezone.utc)

    store_10001 = Store(id="st-10001", code="10001", name="Nam An Thảo Điền", is_active=True)
    store_10004 = Store(id="st-10004", code="10004", name="Nam An Hưng Phúc Q7", is_active=True)
    store_10006 = Store(id="st-10006", code="10006", name="Nam An Nguyễn Văn Trỗi", is_active=True)
    store_10008 = Store(id="st-10008", code="10008", name="Nam An Ecom", is_active=True)
    db.add_all([store_10001, store_10004, store_10006, store_10008])

    ch_grab = Channel(id="ch-grab", code="GRAB", name="GrabMart Express", is_active=True)
    ch_sf = Channel(id="ch-sf", code="SHOPEEFOOD", name="ShopeeFood / Now", is_active=True)
    ch_sm = Channel(id="ch-sm", code="SHOPEEMART", name="ShopeeMart", is_active=True)
    db.add_all([ch_grab, ch_sf, ch_sm])

    p_salmon = Product(
        id="prod-salmon",
        sku="290031743000",
        barcode="8938531097591",
        name="Cá hồi Na Uy phi lê (phần thân) 300G",
        unit="KG",
        base_price=999900.0,
        conversion_rate=0.3,
        is_active=True,
    )
    p_ngogai = Product(
        id="prod-ngogai",
        sku="290005925000",
        barcode="                    ",
        name="Lá Ngò Gai",
        unit="KG",
        base_price=153900.0,
        conversion_rate=0.1,  # DB default differs from 50G Haravan variant!
        is_active=True,
    )
    p_dambong = Product(
        id="prod-dambong",
        sku="290012029000",
        barcode="                    ",
        name="Dăm bông Nipponham (g)",
        unit="KG",
        base_price=414900.0,
        conversion_rate=0.2,
        is_active=True,
    )
    p_quebot = Product(
        id="prod-quebot",
        sku="290018797000",
        barcode="8936012345678",
        name="Quế Bột Hữu Cơ Miss Vietspice 50G",
        unit="Hủ",
        base_price=54900.0,
        conversion_rate=1.0,
        is_active=True,
    )
    db.add_all([p_salmon, p_ngogai, p_dambong, p_quebot])

    # 1. Haravan Zalo order (#NA245723) with weight items + variant 50G override + blank barcode
    db.add(
        HaravanOrder(
            id="1874700001",
            order_number="#NA245723",
            source="zalo",
            assigned_store="10001",
            order_processing_status="Đã phân tuyến",
            cancelled_status="uncancelled",
            financial_status="pending",
            fulfillment_status="notfulfilled",
            total_price=607635.0,
            customer_name="Hợp Lê",
            customer_phone="0888980066",
            haravan_created_at=now - timedelta(minutes=15),
            haravan_updated_at=now - timedelta(minutes=10),
            payload={
                "id": 1874700001,
                "order_number": "#NA245723",
                "source": "zalo",
                "source_name": "zalo",
                "note": "13:00-14:00 giao gấp",
                "subtotal_price": 607635.0,
                "total_discounts": 0.0,
                "total_price": 607635.0,
                "shipping_lines": [{"code": "Standard", "price": 0.0}],
                "shipping_address": {
                    "name": "Hợp Lê",
                    "phone": "0888980066",
                    "address1": "46 Nguyễn Cừ",
                    "ward": "Thảo Điền",
                    "district": "TP Thủ Đức",
                    "province": "TP.HCM",
                },
                "line_items": [
                    {
                        "id": 2713945501,
                        "sku": "290031743000",
                        "barcode": None,
                        "title": "Cá hồi Na Uy phi lê 300G",
                        "variant_title": "300G",
                        "quantity": 2,
                        "price": 299970.0,
                        "price_original": 299970.0,
                        "total_discount": 0.0,
                        "grams": 0.0,
                        "properties": [],
                    },
                    {
                        "id": 2713945502,
                        "sku": "290005925000",
                        "barcode": "   ",
                        "title": "Lá Ngò Gai 50G",
                        "variant_title": "50G",
                        "quantity": 1,
                        "price": 7695.0,
                        "price_original": 7695.0,
                        "total_discount": 0.0,
                        "grams": 100.0,  # bogus Haravan grams ignored!
                        "properties": [],
                    },
                ],
            },
            internal={
                "assigned_store": "10001",
                "order_processing_status": "Đã phân tuyến",
                "admin_notes": "Gửi bill nhóm CS",
            },
        )
    )

    # 2. Haravan Shopee order with combo 28xxxx + tracking_code
    db.add(
        HaravanOrder(
            id="1874699214",
            order_number="2611258B4DATE3",
            source="shopee",
            assigned_store="10008",
            order_processing_status="Đã gửi vận đơn",
            cancelled_status="uncancelled",
            financial_status="paid",
            fulfillment_status="fulfilled",
            total_price=82455.0,
            customer_name="Nguyễn Thùy Dung",
            customer_phone="0977171955",
            haravan_created_at=now - timedelta(minutes=30),
            haravan_updated_at=now - timedelta(minutes=20),
            payload={
                "id": 1874699214,
                "order_number": "2611258B4DATE3",
                "source": "shopee",
                "source_name": "shopee",
                "subtotal_price": 82455.0,
                "total_discounts": 0.0,
                "total_price": 82455.0,
                "line_items": [
                    {
                        "id": 2713955981,
                        "sku": "280001119642",
                        "barcode": "280001119642",
                        "title": "Combo 3 Bún Gạo Jimmy 250G - Nam An Market",
                        "variant_title": "",
                        "quantity": 1,
                        "price": 82455.0,
                        "price_original": 82455.0,
                        "total_discount": 0.0,
                        "grams": 0.0,
                        "properties": [{"name": "X-Haravan-SalesChannel-LineId", "value": "2856514482-"}],
                    }
                ],
            },
            internal={
                "assigned_store": "10008",
                "order_processing_status": "Đã gửi vận đơn",
                "tracking_code": "SPXVN06997379280B",
                "carrier": "SPX Express",
            },
        )
    )

    # 3. Haravan order matched only via fulfillments[0].tracking_number + cancelled Haravan order
    db.add(
        HaravanOrder(
            id="1874600009",
            order_number="#NA245600",
            source="web",
            assigned_store="10006",
            order_processing_status="Đã phân tuyến",
            cancelled_status="cancelled",
            financial_status="refunded",
            fulfillment_status="notfulfilled",
            total_price=54900.0,
            customer_name="Minh Trần",
            customer_phone="0901234567",
            haravan_created_at=now - timedelta(hours=1),
            payload={
                "order_number": "#NA245600",
                "source": "web",
                "cancel_reason": "Khách đổi ý đặt lại",
                "cancelled_at": "2026-11-25T05:45:00Z",
                "fulfillments": [
                    {"tracking_number": "SPXVN_FALLBACK_01", "tracking_company": "Ahamove"}
                ],
                "line_items": [
                    {
                        "id": 2713900001,
                        "sku": "290018797000",
                        "title": "Quế Bột Hữu Cơ",
                        "quantity": 1,
                        "price": 54900.0,
                        "price_original": 59900.0,
                        "total_discount": 0.0,
                    }
                ],
            },
            internal={"assigned_store": "10006"},
        )
    )

    # 4. GrabMart duplicate display_order_id ("GM-875") across 10004 (older) and 10006 (newer)
    uo_grab_10004 = UnifiedOrder(
        id="uo-grab-10004",
        order_code="NAM-GM-20261125-FAAUWE-B223",
        channel_id=ch_grab.id,
        store_id=store_10004.id,
        channel_order_id="001663841979-C8LYTU52FAAUWE",
        display_order_id="GM-875",
        status=UnifiedOrderStatus.READY,
        subtotal_amount=82980.0,
        discount_amount=0.0,
        delivery_fee=0.0,
        total_amount=82980.0,
        customer_name=None,
        customer_phone=None,
        order_time=now - timedelta(minutes=25),
        created_at=now - timedelta(minutes=25),
        raw_payload={
            "orderID": "001663841979-C8LYTU52FAAUWE",
            "shortOrderNumber": "GM-875",
            "paymentType": "CASHLESS",
            "receiver": {
                "name": "Anh Khoa",
                "virtualContact": {"phoneNumber": "+842899991111", "PIN": "1234"},
            },
            "items": [
                {
                    "id": "290012029000",
                    "grabItemID": "VNITE20261104023043044030",
                    "quantity": 1,
                    "price": 82980,
                    "specifications": "Cắt lát mỏng",
                }
            ],
        },
    )
    uo_grab_10004.items.append(
        OrderItem(
            id="oi-grab-1",
            order_id=uo_grab_10004.id,
            product_id=p_dambong.id,
            sku="290012029000",
            item_name="GrabMart Product 290012029000",
            quantity=1,
            unit_price=82980.0,
            total_price=82980.0,
            notes="",
        )
    )
    uo_grab_10006 = UnifiedOrder(
        id="uo-grab-10006",
        order_code="NAM-GM-20261125-NEWEST-0006",
        channel_id=ch_grab.id,
        store_id=store_10006.id,
        channel_order_id="001663841979-NEWEST10006",
        display_order_id="GM-875",
        status=UnifiedOrderStatus.ACCEPTED,
        subtotal_amount=54900.0,
        total_amount=54900.0,
        order_time=now - timedelta(minutes=5),
        created_at=now - timedelta(minutes=5),
        raw_payload={"paymentType": "CASH"},
    )
    uo_grab_10006.items.append(
        OrderItem(
            id="oi-grab-2",
            order_id=uo_grab_10006.id,
            product_id=p_quebot.id,
            sku="290018797000",
            item_name="GrabMart Product 290018797000",
            quantity=1,
            unit_price=54900.0,
            total_price=54900.0,
        )
    )
    db.add_all([uo_grab_10004, uo_grab_10006])

    # 5. ShopeeFood with legacy external dish_id SKU & real customer phone
    uo_sf = UnifiedOrder(
        id="uo-sf-1",
        order_code="NAM-SF-20261125-183648-907B",
        channel_id=ch_sf.id,
        store_id=store_10006.id,
        channel_order_id="25116-443183648",
        display_order_id="183648",
        status=UnifiedOrderStatus.DELIVERED,
        subtotal_amount=401800.0,
        discount_amount=30000.0,
        delivery_fee=18200.0,
        total_amount=346257.0,
        customer_name="Phương Nguyễn",
        customer_phone="0909655089",
        order_time=now - timedelta(minutes=40),
        created_at=now - timedelta(minutes=40),
        raw_payload={"s2s_order_details": {"note": "Lấy đũa muỗng"}},
    )
    uo_sf.items.append(
        OrderItem(
            id="oi-sf-1",
            order_id=uo_sf.id,
            product_id=None,
            sku="1037784370",
            item_name="Cá Chẽm Phi Lê Đông Lạnh Better Fish 340G",
            quantity=2,
            unit_price=200900.0,
            total_price=401800.0,
        )
    )
    db.add(uo_sf)

    # 6. ShopeeMart with masked customer ("****") and package_number tracking fallback
    uo_sm = UnifiedOrder(
        id="uo-sm-1",
        order_code="NAM-SM-20261125-MQCBD0-7CB2",
        channel_id=ch_sm.id,
        store_id=store_10006.id,
        channel_order_id="26112585MQCBD0",
        display_order_id="85MQCBD0",
        status=UnifiedOrderStatus.PICKED_UP,
        subtotal_amount=311352.0,
        total_amount=281352.0,
        customer_name="****",
        customer_phone="****",
        order_time=now - timedelta(minutes=12),
        created_at=now - timedelta(minutes=12),
        raw_payload={
            "shipping_carrier": "beDelivery - Hỏa Tốc",
            "package_list": [{"package_number": "OFG249280930256675", "shipping_carrier": "beDelivery - Hỏa Tốc"}],
        },
    )
    uo_sm.items.append(
        OrderItem(
            id="oi-sm-1",
            order_id=uo_sm.id,
            product_id=p_quebot.id,
            sku="290018797000",
            item_name="Quế Bột Hữu Cơ Miss Vietspice 50G",
            quantity=3,
            unit_price=54900.0,
            total_price=164700.0,
        )
    )
    db.add(uo_sm)
    await db.commit()


# ---------------------------------------------------------------------------
# 1. Auth, Config Validation & Rate Limiting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pos_api_auth_fail_closed_and_health():
    async with _pos_test_client(api_key="") as (ac, _):
        r1 = await ac.get("/api/v1/pos/online-orders/health", headers={"X-POS-API-Key": ""})
        assert r1.status_code == 401
        assert r1.json()["error_code"] == "UNAUTHORIZED"

    async with _pos_test_client(api_key="CHANGE_ME_POS_KEY_LONG_ENOUGH") as (ac, _):
        r2 = await ac.get("/api/v1/pos/online-orders/health", headers={"X-POS-API-Key": "CHANGE_ME_POS_KEY_LONG_ENOUGH"})
        assert r2.status_code == 401

    async with _pos_test_client(api_key="short_key") as (ac, _):
        r3 = await ac.get("/api/v1/pos/online-orders/health", headers={"X-POS-API-Key": "short_key"})
        assert r3.status_code == 401

    async with _pos_test_client(api_key=VALID_POS_KEY) as (ac, _):
        assert (await ac.get("/api/v1/pos/online-orders/health")).status_code == 401
        assert (await ac.get("/api/v1/pos/online-orders/health", headers={"X-POS-API-Key": "wrong-key"})).status_code == 401

        ok_primary = await ac.get("/api/v1/pos/online-orders/health", headers={"X-POS-API-Key": VALID_POS_KEY})
        assert ok_primary.status_code == 200
        assert ok_primary.json()["data"]["status"] == "UP"

        ok_alias = await ac.get("/api/v1/pos/online-orders/health", headers={"X-API-Key": VALID_POS_KEY})
        assert ok_alias.status_code == 200


@pytest.mark.asyncio
async def test_pos_api_rate_limiting():
    async with _pos_test_client(api_key=VALID_POS_KEY, rate_limit=2) as (ac, session_local):
        async with session_local() as db:
            await _seed_master_and_orders(db)

        headers = {"X-POS-API-Key": VALID_POS_KEY}
        assert (await ac.get("/api/v1/pos/online-orders/NA245723", headers=headers)).status_code == 200
        assert (await ac.get("/api/v1/pos/online-orders/NA245723", headers=headers)).status_code == 200
        limited = await ac.get("/api/v1/pos/online-orders/NA245723", headers=headers)
        assert limited.status_code == 429
        assert limited.json()["error_code"] == "RATE_LIMIT_EXCEEDED"


def test_validate_production_security_checks_ai_pos_key():
    cfg_ok = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        DEBUG=False,
        JWT_SECRET_KEY="J" * 48,
        INTERNAL_API_SECRET="I" * 32,
        AI_POS_API_KEY="P" * 32,
        ALLOWED_ORIGINS=["https://ump.namanmarket.com"],
    )
    cfg_ok.validate_production_security()

    for bad_key in ("short", "CHANGE_ME_POS_API_KEY_123456"):
        cfg_bad = Settings(
            _env_file=None,
            ENVIRONMENT="production",
            DEBUG=False,
            JWT_SECRET_KEY="J" * 48,
            INTERNAL_API_SECRET="I" * 32,
            AI_POS_API_KEY=bad_key,
            ALLOWED_ORIGINS=["https://ump.namanmarket.com"],
        )
        with pytest.raises(RuntimeError, match="AI_POS_API_KEY"):
            cfg_bad.validate_production_security()


# ---------------------------------------------------------------------------
# 2. Haravan Lookup, Weight Items, Combos, Tracking & Cancelled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_haravan_lookup_variants_weight_combo_and_cancelled():
    async with _pos_test_client() as (ac, session_local):
        async with session_local() as db:
            await _seed_master_and_orders(db)

        headers = {"X-POS-API-Key": VALID_POS_KEY}

        for url in (
            "/api/v1/pos/online-orders/NA245723",
            "/api/v1/pos/online-orders/%23na245723",
            "/api/v1/pos/online-orders/lookup?code=%23NA245723",
        ):
            res = await ac.get(url, headers=headers)
            assert res.status_code == 200, f"Failed for {url}: {res.text}"
            data = res.json()["data"]
            assert data["order_number"] == "#NA245723"
            assert data["origin_table"] == "haravan_orders"
            assert data["matched_by"] == "order_number"
            assert data["channel_code"] == "ZALO"
            assert data["arito_channel_code"] == "K20"
            assert data["branch_code"] == "10001"
            assert data["customer_phone"] == "0888980066"
            assert data["is_phone_masked"] is False
            assert "[CS]: Gửi bill nhóm CS" in data["note"]

            salmon, ngogai = data["items"]
            assert salmon["sku"] == "290031743000"
            assert salmon["barcode"] == "8938531097591"
            assert salmon["is_weight_item"] is True
            assert salmon["unit"] == "KG"
            assert salmon["ordered_quantity"] == 2
            assert salmon["conversion_rate"] == 0.3
            assert salmon["quantity"] == 0.6
            assert salmon["price"] == 999900.0
            assert salmon["pack_price"] == 299970.0
            assert salmon["line_total"] == 599940.0

            assert ngogai["sku"] == "290005925000"
            assert ngogai["barcode"] is None
            assert ngogai["is_weight_item"] is True
            assert ngogai["conversion_rate"] == 0.05
            assert ngogai["quantity"] == 0.05
            assert ngogai["price"] == 153900.0
            assert ngogai["line_total"] == 7695.0

        # Tracking code fallback on internal.tracking_code + combo 28xxxx
        res_combo = await ac.get("/api/v1/pos/online-orders/SPXVN06997379280B", headers=headers)
        assert res_combo.status_code == 200
        d_combo = res_combo.json()["data"]
        assert d_combo["order_number"] == "2611258B4DATE3"
        assert d_combo["matched_by"] == "tracking_code"
        assert d_combo["channel_code"] == "SHOPEE"
        assert d_combo["arito_channel_code"] == "K20"
        assert d_combo["has_partner_pricing"] is True
        combo_item = d_combo["items"][0]
        assert combo_item["is_combo_kit"] is True
        assert combo_item["is_weight_item"] is False
        assert combo_item["unit"] == "Combo"
        assert combo_item["sku_match_status"] == "COMBO_KIT"

        # Fulfillment[0].tracking_number fallback + cancelled flag
        res_canc = await ac.get("/api/v1/pos/online-orders/SPXVN_FALLBACK_01", headers=headers)
        assert res_canc.status_code == 200
        d_canc = res_canc.json()["data"]
        assert d_canc["order_number"] == "#NA245600"
        assert d_canc["status"] == "CANCELLED"
        assert d_canc["is_cancelled"] is True
        assert d_canc["cancel_reason"] == "Khách đổi ý đặt lại"


# ---------------------------------------------------------------------------
# 3. Parametrized Canonical Channel Mapping Across Real Haravan Sources
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_source,payload_source_name,expected_canon",
    [
        ("shopee", None, "SHOPEE"),
        ("zalo", None, "ZALO"),
        ("web", None, "WEB"),
        ("lazada", None, "LAZADA"),
        ("googleshop", None, "GOOGLESHOP"),
        ("tiktokshop", None, "TIKTOK"),
        ("fb", None, "FACEBOOK"),
        ("phone", None, "PHONE"),
        ("staff", None, "PHONE"),
        ("haravan_draft_order", None, "PHONE"),
        ("harasocial", None, "HARASOCIAL"),
        ("instagram", None, "INSTAGRAM"),
        ("omni_web", None, "WEB"),
        ("omni_web", "zalo", "ZALO"),
    ],
)
def test_canonical_channel_resolution_table(raw_source, payload_source_name, expected_canon):
    from app.services.pos_online_order_service import resolve_canonical_channel

    meta = resolve_canonical_channel(raw_source, payload_source_name)
    assert meta["channel_code"] == expected_canon


# ---------------------------------------------------------------------------
# 4. UnifiedOrder Lookup, Disambiguation, Masked PII, 404 & Search
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unified_orders_grab_sf_sm_disambiguation_search_and_404():
    async with _pos_test_client() as (ac, session_local):
        async with session_local() as db:
            await _seed_master_and_orders(db)

        headers = {"X-POS-API-Key": VALID_POS_KEY}

        # GrabMart duplicate GM-875 disambiguated by branch_code (supports CH10004 & 10004)
        res_grab_10004 = await ac.get(
            "/api/v1/pos/online-orders/GM-875?branch_code=CH10004", headers=headers
        )
        assert res_grab_10004.status_code == 200
        d_g4 = res_grab_10004.json()["data"]
        assert d_g4["origin_table"] == "unified_orders"
        assert d_g4["matched_by"] == "display_order_id"
        assert d_g4["channel_code"] == "GRAB"
        assert d_g4["arito_channel_code"] == "K15"
        assert d_g4["branch_code"] == "10004"
        assert d_g4["customer_phone"] == "+842899991111"
        g4_item = d_g4["items"][0]
        assert g4_item["name"] == "Dăm bông Nipponham (g)"  # replaced placeholder!
        assert g4_item["is_weight_item"] is True
        assert g4_item["conversion_rate"] == 0.2
        assert g4_item["quantity"] == 0.2
        assert g4_item["price"] == 414900.0
        assert g4_item["barcode"] is None

        res_grab_default = await ac.get("/api/v1/pos/online-orders/GM-875", headers=headers)
        assert res_grab_default.status_code == 200
        assert res_grab_default.json()["data"]["branch_code"] == "10006"
        assert res_grab_default.json()["data"]["financial_status"] == "pending"

        # ShopeeFood lookup + legacy 10-digit SKU + phone preserved
        res_sf = await ac.get("/api/v1/pos/online-orders/183648", headers=headers)
        assert res_sf.status_code == 200
        d_sf = res_sf.json()["data"]
        assert d_sf["channel_code"] == "SHOPEEFOOD"
        assert d_sf["arito_channel_code"] == "K22"
        assert d_sf["customer_phone"] == "0909655089"
        assert d_sf["is_phone_masked"] is False
        assert d_sf["items"][0]["sku_match_status"] == "UNMATCHED_EXTERNAL_ID"

        # ShopeeMart lookup by package_number + masked PII handling
        res_sm = await ac.get("/api/v1/pos/online-orders/OFG249280930256675", headers=headers)
        assert res_sm.status_code == 200
        d_sm = res_sm.json()["data"]
        assert d_sm["channel_code"] == "SHOPEEMART"
        assert d_sm["matched_by"] == "tracking_code"
        assert d_sm["customer_name"] is None
        assert d_sm["customer_phone"] is None
        assert d_sm["raw_customer_phone"] == "****"
        assert d_sm["is_phone_masked"] is True

        # Unified search across both tables
        res_search = await ac.get("/api/v1/pos/online-orders?branch_code=10006&limit=10", headers=headers)
        assert res_search.status_code == 200
        assert res_search.json()["data"]["total"] >= 3

        # Non-existent code -> 404 ORDER_NOT_FOUND
        res_404 = await ac.get("/api/v1/pos/online-orders/NOT_FOUND_999999", headers=headers)
        assert res_404.status_code == 404
        assert res_404.json()["error_code"] == "ORDER_NOT_FOUND"


@pytest.mark.asyncio
async def test_f10_lookup_resolves_legacy_10digit_shopeefood_sku_via_haravan_mapping():
    """F10 lookup maps un-backfilled 10-digit Haravan product_id items to canonical ERP SKU via HaravanVariantMapping."""
    from app.models.haravan_inventory import HaravanVariantMapping

    async with _pos_test_client() as (ac, session_local):
        async with session_local() as db:
            await _seed_master_and_orders(db)

            p_mapped = Product(
                id="prod-sf-hvm",
                sku="290001616000",
                barcode="8930001616000",
                name="Ba Chỉ Heo Muối Guanciale 100G",
                unit="Gói",
                base_price=145000.0,
                conversion_rate=1.0,
                is_active=True,
            )
            db.add(p_mapped)
            db.add(
                HaravanVariantMapping(
                    haravan_variant_id=1030423889,
                    haravan_product_id=1016037365,
                    sku="290001616000",
                    product_id=p_mapped.id,
                    is_published=True,
                    sync_eligible=True,
                )
            )
            uo_sf_hvm = UnifiedOrder(
                id="uo-sf-hvm",
                order_code="NAM-SF-20261207-242203-AE41",
                channel_id="ch-sf",
                store_id="st-10001",
                channel_order_id="07126-999242203",
                display_order_id="242203",
                status=UnifiedOrderStatus.PENDING,
                subtotal_amount=145000.0,
                total_amount=145000.0,
                customer_name="Khách Test",
                customer_phone="0909111222",
                order_time=datetime(2026, 12, 7, 5, 0, 0, tzinfo=timezone.utc),
                created_at=datetime(2026, 12, 7, 5, 0, 0, tzinfo=timezone.utc),
            )
            uo_sf_hvm.items.append(
                OrderItem(
                    id="oi-sf-hvm-1",
                    order_id=uo_sf_hvm.id,
                    product_id=None,
                    sku="1016037365",
                    item_name="Ba Chỉ Heo Muối Guanciale 100G",
                    quantity=1,
                    unit_price=145000.0,
                    total_price=145000.0,
                )
            )
            db.add(uo_sf_hvm)
            await db.commit()

        res = await ac.get(
            "/api/v1/pos/online-orders/NAM-SF-20261207-242203-AE41",
            headers={"X-POS-API-Key": VALID_POS_KEY},
        )
        assert res.status_code == 200
        item = res.json()["data"]["items"][0]
        assert item["sku"] == "290001616000"
        assert item["sku_match_status"] == "MATCHED"
        assert item["external_item_id"] == "1016037365"
        assert item["barcode"] == "8930001616000"
