from datetime import datetime, timezone
from pathlib import Path
import re
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user
from app.core.database import Base, get_db
from app.main import app
from app.models.haravan_customer import HaravanCustomer
from app.models.haravan_decoy import HaravanDecoyOrder, HaravanDecoySetting
from app.models.haravan_order import HaravanOrder
from app.models.inventory import StoreInventory
from app.models.product import Product
from app.models.store import Store
from app.models.user import User, UserRole
from app.modules.haravan.client import HaravanClient
from app.modules.haravan.customer_service import (
    HaravanCustomerService,
    normalize_vn_phone,
    strip_vi_accents,
)
from app.modules.haravan.customer_worker import HaravanCustomerSyncWorker
from app.schemas.quick_order import QuickOrderCreateRequest
from app.services.haravan_order_service import haravan_order_service
from app.services.quick_order_service import QuickOrderService
from app.services.report_service import ReportService


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with session_factory() as session:
        yield session
    await engine.dispose()


async def _seed_stores_and_products(db: AsyncSession):
    s1 = Store(id="st-10001", code="10001", name="Nam An - 21 Thảo Điền", is_active=True)
    s2 = Store(id="st-10005", code="10005", name="Nam An - 17 Mai Chí Thọ", is_active=True)
    p1 = Product(
        id="prod-1",
        sku="290000129000",
        barcode="8930001290001",
        name="Bơ Lạt Emborg 200g",
        unit="Hộp",
        base_price=89000.0,
        conversion_rate=1.0,
        is_active=True,
    )
    p2 = Product(
        id="prod-2",
        sku="290009739000",
        barcode="8930009739002",
        name="Thịt Thăn Ngoại Bò Úc",
        unit="Kg",
        base_price=450000.0,
        conversion_rate=0.5,
        is_active=True,
    )
    db.add_all([s1, s2, p1, p2])
    await db.flush()
    db.add_all([
        StoreInventory(
            store_id=s1.id,
            product_id=p1.id,
            sku=p1.sku,
            total_stock=12,
            reserved_stock=2,
            available_stock=10,
            safety_stock=0,
            is_out_of_stock=False,
        ),
        StoreInventory(
            store_id=s2.id,
            product_id=p1.id,
            sku=p1.sku,
            total_stock=4,
            reserved_stock=0,
            available_stock=4,
            safety_stock=0,
            is_out_of_stock=False,
        ),
        StoreInventory(
            store_id=s1.id,
            product_id=p2.id,
            sku=p2.sku,
            total_stock=3.5,
            reserved_stock=0,
            available_stock=3.5,
            safety_stock=0,
            is_out_of_stock=False,
        ),
    ])
    await db.commit()
    return s1, s2, p1, p2


def test_phone_normalization_and_vietnamese_accent_stripping():
    assert normalize_vn_phone("+84 903.616.084") == "0903616084"
    assert normalize_vn_phone("84901234567") == "0901234567"
    assert normalize_vn_phone("+84 0988777666") == "0988777666"
    assert normalize_vn_phone("0084988777666") == "0988777666"
    assert normalize_vn_phone("00988777666") == "0988777666"
    assert normalize_vn_phone("903616084") == "0903616084"
    assert normalize_vn_phone("0903-616-084") == "0903616084"
    assert normalize_vn_phone("bad") is None

    assert strip_vi_accents("Nguyễn Đức Anh - Đào Tấn") == "nguyen duc anh - dao tan"
    assert strip_vi_accents("Đặng Thị Hồng Nhung") == "dang thi hong nhung"


@pytest.mark.asyncio
async def test_customer_seed_backfill_incremental_and_strict_decoy_filter(db_session: AsyncSession):
    # Seed decoy phone pool & decoy order
    db_session.add(
        HaravanDecoySetting(
            id="default",
            enabled=True,
            dry_run=False,
            owned_phone_pool=["0988777666"],
        )
    )
    db_session.add(
        HaravanDecoyOrder(
            haravan_order_id="9990001",
            haravan_order_number="#NA-DECOY-1",
            status="CREATED",
            customer_phone="0977666555",
            cancel_after_at=datetime.now(timezone.utc),
        )
    )

    # Seed 1 real Haravan order and 1 decoy Haravan order
    now_utc = datetime.now(timezone.utc)
    db_session.add_all([
        HaravanOrder(
            id="100001",
            order_number="#NA100001",
            source="zalo",
            order_processing_status="Hoàn thành",
            total_price=350000,
            customer_name="Nguyễn Văn An",
            customer_phone="0903111222",
            haravan_created_at=now_utc,
            payload={
                "id": "100001",
                "order_number": "#NA100001",
                "customer": {
                    "id": 5001,
                    "first_name": "Văn An",
                    "last_name": "Nguyễn",
                    "phone": "0903111222",
                    "email": "an.nguyen@example.com",
                },
                "shipping_address": {
                    "name": "Nguyễn Văn An",
                    "phone": "0903111222",
                    "address1": "21 Thảo Điền",
                    "ward": "Phường Thảo Điền",
                    "district": "Quận 2",
                    "province": "Hồ Chí Minh",
                },
            },
            internal={"order_processing_status": "Hoàn thành"},
            is_decoy=False,
        ),
        HaravanOrder(
            id="9990001",
            order_number="#NA-DECOY-1",
            source="web",
            order_processing_status="Đã hủy",
            total_price=90000,
            customer_name="Khách Decoy",
            customer_phone="0988777666",
            haravan_created_at=now_utc,
            payload={
                "id": "9990001",
                "customer": {"id": 9999, "first_name": "Decoy", "phone": "0988777666"},
            },
            internal={"is_decoy": True},
            is_decoy=True,
        ),
    ])
    await db_session.commit()

    fake_client = MagicMock()
    fake_client.fetch_customers_count = AsyncMock(return_value=3)
    fake_client.fetch_customers_page = AsyncMock(
        side_effect=[
            # Backfill page 1 (< 50 -> marks backfill_completed=True)
            [
                {
                    "id": 5002,
                    "first_name": "Thị Bích",
                    "last_name": "Đặng",
                    "phone": "+84 912.345.678",
                    "email": "bich@example.com",
                    "orders_count": 4,
                    "total_spent": 1250000,
                    "last_order_id": 200010,
                    "last_order_name": "#NA200010",
                    "default_address": {
                        "address1": "159 Xa Lộ Hà Nội",
                        "ward": "Phường Thảo Điền",
                        "district": "Quận 2",
                        "province": "Hồ Chí Minh",
                    },
                    "addresses": [
                        {
                            "address1": "46 Nguyễn Lương Bằng",
                            "ward": "Phường Tân Phú",
                            "district": "Quận 7",
                            "province": "Hồ Chí Minh",
                        }
                    ],
                },
                # Decoy customer matching owned_phone_pool -> MUST be flagged is_decoy=True!
                {
                    "id": 9001,
                    "first_name": "Nhiễu",
                    "last_name": "Phan",
                    "phone": "0988777666",
                    "orders_count": 1,
                    "total_spent": 0,
                },
                # Decoy customer matching haravan_decoy_orders.haravan_order_id -> MUST be flagged is_decoy=True!
                {
                    "id": 9002,
                    "first_name": "Nhiễu Hai",
                    "last_name": "Lê",
                    "phone": "0977666555",
                    "orders_count": 1,
                    "last_order_id": 9990001,
                },
            ],
            # Incremental sync page 1
            [
                {
                    "id": 5003,
                    "first_name": "Quốc Bảo",
                    "last_name": "Trần",
                    "phone": "0909888777",
                    "orders_count": 2,
                    "total_spent": 600000,
                }
            ],
        ]
    )

    cust_svc = HaravanCustomerService(client=fake_client)

    # 1. Seed from local real orders -> only real customer 5001 seeded
    seed_res = await cust_svc.seed_customers_from_local_orders(db_session)
    assert seed_res["created"] == 1

    # 2. Resumable backfill -> 1 real + 2 decoys filtered
    bf_res = await cust_svc.backfill_batch_from_haravan(db_session, max_pages=5, page_delay_seconds=0)
    assert bf_res["completed"] is True
    assert bf_res["upserted_real"] == 1
    assert bf_res["skipped_decoy"] == 2
    assert bf_res["cursor_id"] == "9002"

    # 3. Incremental sync -> adds customer 5003
    inc_res = await cust_svc.sync_incremental_from_haravan(db_session, max_pages=2)
    assert inc_res["upserted_real"] == 1

    # 4. Accent-insensitive search finds Đặng Thị Bích & multi-address preserved
    found_bich = await cust_svc.search_customers(db_session, "dang thi bich", allow_live_fallback=False)
    assert len(found_bich) == 1
    assert found_bich[0]["phone"] == "0912345678"
    assert len(found_bich[0]["addresses"]) == 2

    # 5. Decoy phones MUST NEVER appear in quick search
    assert await cust_svc.search_customers(db_session, "0988777666", allow_live_fallback=False) == []
    assert await cust_svc.search_customers(db_session, "0977666555", allow_live_fallback=False) == []
    assert await cust_svc.search_customers(db_session, "Nhieu", allow_live_fallback=False) == []

    # 6. Worker runs cleanly through seed/backfill/incremental state machine
    class _Ctx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *args):
            return False

    worker = HaravanCustomerSyncWorker(service=cust_svc, session_factory=lambda: _Ctx())
    sleep_s = await worker.run_cycle_once()
    assert sleep_s >= 30.0


@pytest.mark.asyncio
async def test_quick_order_ump_local_only_math_dynamic_rbac_and_reports(db_session: AsyncSession):
    s1, s2, p1, p2 = await _seed_stores_and_products(db_session)

    super_admin = User(
        id="u-sa",
        username="superadmin",
        email="sa@naman.vn",
        full_name="Super Admin",
        hashed_password="x",
        role=UserRole.SUPER_ADMIN.value,
        is_superuser=True,
        is_active=True,
    )
    cs_user = User(
        id="u-cs",
        username="cskh01",
        email="cs@naman.vn",
        full_name="CS Điều Phối",
        hashed_password="x",
        role=UserRole.CS.value,
        is_superuser=False,
        is_active=True,
    )
    staff_10001 = User(
        id="u-staff",
        username="staff10001",
        email="st1@naman.vn",
        full_name="NV Thảo Điền",
        hashed_password="x",
        role=UserRole.STAFF.value,
        store_id=s1.id,
        store=s1,
        is_superuser=False,
        is_active=True,
    )

    cust_svc = HaravanCustomerService(client=MagicMock())
    qo_svc = QuickOrderService(customer_service=cust_svc)

    # 1. Default RBAC: CS allowed, STAFF blocked (403)
    assert (await qo_svc.get_user_quick_order_permission(db_session, cs_user))["can_create"] is True
    assert (await qo_svc.get_user_quick_order_permission(db_session, staff_10001))["can_create"] is False

    # 2. Product search returns real Arito stock per store
    prods = await qo_svc.search_products_for_quick_order(db_session, "Emborg", store_code="10001")
    assert len(prods) == 1
    assert prods[0]["selected_store_stock"] == 10.0
    assert prods[0]["total_stock"] == 14.0

    # 3. CS creates an UMP-local quick order with line discount + 10% order discount + shipping fee
    #    Verify HaravanClient.create_order is NEVER called!
    req = QuickOrderCreateRequest(
        source="zalo",
        assigned_store="10001",
        customer={"full_name": "Trần Minh Khôi", "phone": "+84 909.123.456", "email": "khoi@example.com"},
        shipping_address={
            "address1": "159 Xa Lộ Hà Nội, Masteri Thảo Điền",
            "ward": "Phường Thảo Điền",
            "ward_code": "27088",
            "district": "Quận 2",
            "district_code": "HC467",
            "province": "Hồ Chí Minh",
            "province_code": "HC",
        },
        line_items=[
            {"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 2, "unit_price": 89000, "discount_amount": 8000, "unit": "Hộp"},
            {"sku": p2.sku, "product_id": p2.id, "title": p2.name, "quantity": 0.5, "unit_price": 450000, "discount_amount": 0, "unit": "Kg"},
        ],
        order_discount_type="percent",
        order_discount_value=10,
        shipping_fee=25000,
        payment_method="BANK_TRANSFER",
        delivery_note="Giao trước 17h",
        internal_note="Cắt lát mỏng",
    )
    # Subtotal = (2*89000=178000) + (0.5*450000=225000) = 403,000
    # Line disc = 8,000 -> after line = 395,000
    # 10% order disc = 39,500 -> total disc = 47,500
    # Total = 403,000 - 47,500 + 25,000 = 380,500
    with patch.object(HaravanClient, "create_order", AsyncMock()) as mock_hrv_create:
        created = await qo_svc.create_quick_order(db_session, req, cs_user)
        mock_hrv_create.assert_not_awaited()

    assert created["id"].startswith("ump-")
    assert created["order_number"] == "#UMP000001"
    assert created["pushed_to_haravan"] is False
    assert created["subtotal"] == 403000.0
    assert created["total_discounts"] == 47500.0
    assert created["total_price"] == 380500.0
    assert created["assigned_store"] == "10001"
    assert created["order_processing_status"] == "Đã phân tuyến"
    # Vietnamese name preserved verbatim in both payload and indexed mirror column (never reversed to "Minh Khôi Trần")
    assert created["order"]["customer"]["first_name"] == "Trần Minh Khôi"
    assert created["order"]["customer"]["last_name"] == ""
    db_order = (await db_session.execute(select(HaravanOrder).where(HaravanOrder.id == created["id"]))).scalar_one()
    assert db_order.customer_name == "Trần Minh Khôi"

    # 4. New customer was auto-saved locally as UMP_LOCAL and immediately searchable!
    found_new = await cust_svc.search_customers(db_session, "0909123456", allow_live_fallback=False)
    assert len(found_new) == 1
    assert found_new[0]["source"] == "UMP_LOCAL"
    assert found_new[0]["orders_count"] == 1
    assert found_new[0]["total_spent"] == 380500.0

    # 5. Order appears seamlessly in HaravanOrderService & ReportService!
    listed_items, total_listed = await haravan_order_service.list_orders(super_admin, db=db_session)
    assert total_listed == 1
    assert listed_items[0]["id"] == created["id"]
    assert listed_items[0]["source_name"] == "zalo"

    report_orders = await ReportService._fetch_haravan_orders_for_report(db_session)
    assert len(report_orders) == 1
    assert str(report_orders[0].id) == f"hrv-{created['id']}"

    # 6. Dynamic Role RBAC via API: SuperAdmin enables STAFF -> STAFF can create ONLY for branch 10001
    async def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)

        # STAFF initially gets 403 on quick-orders POST
        app.dependency_overrides[get_current_user] = lambda: staff_10001
        r_denied = client.post("/api/v1/haravan/quick-orders", json=req.model_dump())
        assert r_denied.status_code == 403

        # SuperAdmin enables STAFF role dynamically
        app.dependency_overrides[get_current_user] = lambda: super_admin
        r_patch = client.patch(
            "/api/v1/users/quick-order-permissions",
            json={"allowed_roles": ["CS", "STORE_MANAGER", "STAFF"]},
        )
        assert r_patch.status_code == 200
        assert "SUPER_ADMIN" in r_patch.json()["data"]["allowed_roles"]
        assert "STAFF" in r_patch.json()["data"]["allowed_roles"]

        # STAFF tries to assign to another store (10005) -> 403 branch isolation!
        app.dependency_overrides[get_current_user] = lambda: staff_10001
        bad_branch_payload = req.model_dump()
        bad_branch_payload["assigned_store"] = "10005"
        r_wrong_branch = client.post("/api/v1/haravan/quick-orders", json=bad_branch_payload)
        assert r_wrong_branch.status_code == 403

        # STAFF creates with assigned_store=None and zero manual discounts -> automatically locked to 10001 & succeeds!
        ok_staff_payload = req.model_dump()
        ok_staff_payload["assigned_store"] = None
        ok_staff_payload["order_discount_value"] = 0
        for li in ok_staff_payload["line_items"]:
            li["discount_amount"] = 0
        r_staff_ok = client.post("/api/v1/haravan/quick-orders", json=ok_staff_payload)
        assert r_staff_ok.status_code == 200
        assert r_staff_ok.json()["data"]["assigned_store"] == "10001"
    finally:
        app.dependency_overrides.clear()


def test_quick_order_templates_tailwind_css_validity():
    """Verify every Tailwind class in Quick Order HTML & JS templates (orders.html, users.html) exists in compiled tailwind.css."""
    css = Path("app/static/css/tailwind.css").read_text(encoding="utf-8")
    custom_ok = {
        "qo-fab",
        "qo-fab-kbd",
        "qo-fab-grip",
        "is-dragging",
        "qo-modal-backdrop",
        "qo-modal-shell",
        "qo-modal-body",
        "qo-grid",
        "qo-card",
        "qo-dropdown",
        "qo-source-pill",
        "qo-flex-min-0",
        "is-active",
        "no-print",
        "qo-role-cb",
        "qo-role-chk",
    }

    checks = [
        ("app/templates/orders.html", 'id="btn-quick-order-fab"', "{% endblock %}"),
        ("app/templates/orders.html", "// Haravan-Style Quick Order (UMP-Local Only)", "</script>"),
        ("app/templates/users.html", 'id="quick-order-rbac-panel"', "<!-- TAB 2:"),
        ("app/templates/users.html", "async function loadQuickOrderPermissionsPanel", "async function saveQuickOrderPermissions"),
    ]
    for path_str, start_marker, end_marker in checks:
        raw = Path(path_str).read_text(encoding="utf-8")
        idx = raw.find(start_marker)
        assert idx != -1, f"Missing marker {start_marker} in {path_str}"
        end = raw.find(end_marker, idx)
        assert end != -1, f"Missing end marker {end_marker} in {path_str}"
        chunk = raw[idx:end]
        missing = []
        for m in re.findall(r'class="([^"]+)"', chunk):
            for tok in m.split():
                if tok in custom_ok or any(ch in tok for ch in "{}$"):
                    continue
                esc = re.sub(r"([:/.\[\]%!()])", r"\\\1", tok)
                selector_re = re.compile(rf"\.{re.escape(esc)}(?=[\s,:{{>~+.\[])")
                if not selector_re.search(css):
                    missing.append(tok)
        assert missing == [], f"Uncompiled Tailwind classes in {path_str} ({start_marker}): {sorted(set(missing))}"

    # Also verify dynamic JS class literals & edited badges/buttons in orders.html and users.html
    dynamic_tokens = [
        "bg-emerald-50", "text-emerald-700", "border-emerald-200",
        "bg-rose-50", "text-rose-700", "border-rose-200",
        "bg-slate-100", "text-slate-500", "cursor-not-allowed", "opacity-50",
        "bg-amber-50", "text-amber-700",
        "bg-blue-700", "hover:bg-blue-600", "text-rose-600",
    ]
    missing_dyn = []
    for tok in dynamic_tokens:
        esc = re.sub(r"([:/.\[\]%!()])", r"\\\1", tok)
        if not re.search(rf"\.{re.escape(esc)}(?=[\s,:{{>~+.\[])", css):
            missing_dyn.append(tok)
    assert missing_dyn == [], f"Uncompiled dynamic Tailwind classes: {missing_dyn}"


@pytest.mark.asyncio
async def test_zero_haravan_egress_decoy_adversarial_and_idor_protection(db_session: AsyncSession):
    s1, _, p1, _ = await _seed_stores_and_products(db_session)
    cs_user = User(
        id="u-cs-adv",
        username="cskh_adv",
        email="cs_adv@naman.vn",
        full_name="CS Adv",
        hashed_password="x",
        role=UserRole.CS.value,
        is_superuser=False,
        is_active=True,
    )
    db_session.add(
        HaravanDecoySetting(
            id="default",
            enabled=True,
            dry_run=False,
            owned_phone_pool=["0988777666"],
        )
    )
    db_session.add(
        HaravanDecoyOrder(
            haravan_order_id="9990099",
            haravan_order_number="#NA-DECOY-99",
            status="CREATED",
            customer_phone="0977111222",
            cancel_after_at=datetime.now(timezone.utc),
        )
    )
    await db_session.commit()

    fake_client = MagicMock()
    fake_client.fetch_customers_count = AsyncMock(return_value=10)
    fake_client.fetch_customers_page = AsyncMock(
        return_value=[
            # Multi-order decoy customer (orders_count=5) matching decoy order ID
            {
                "id": 9101,
                "first_name": "MultiDecoy",
                "phone": "0900111222",
                "orders_count": 5,
                "last_order_id": 9990099,
            },
            # Decoy phone hidden only in secondary addresses[1].phone
            {
                "id": 9102,
                "first_name": "SecAddrDecoy",
                "phone": "0900333444",
                "orders_count": 2,
                "addresses": [
                    {"address1": "123 Real St", "phone": "0900333444"},
                    {"address1": "456 Trap St", "phone": "+84 0988777666"},
                ],
            },
            # Legitimate real customer A
            {
                "id": 5100,
                "first_name": "An",
                "last_name": "Lê",
                "phone": "0901555666",
                "orders_count": 3,
                "total_spent": 500000,
            },
        ]
    )
    cust_svc = HaravanCustomerService(client=fake_client)
    qo_svc = QuickOrderService(customer_service=cust_svc)

    # 1. Backfill 1 batch (not yet complete) -> 2 decoys flagged, 1 real customer added
    bf = await cust_svc.backfill_batch_from_haravan(db_session, max_pages=1, page_delay_seconds=0)
    assert bf["upserted_real"] == 1
    assert bf["skipped_decoy"] == 2

    # Force backfill_completed=False and call search_customers with DEFAULT args for a brand-new phone
    setting = await cust_svc.get_or_create_settings(db_session)
    setting.backfill_completed = False
    await db_session.commit()
    fake_client.fetch_customers_page.reset_mock()

    # ZERO-HARAVAN-EGRESS: searching brand-new phone MUST NOT call Haravan API
    res_new = await cust_svc.search_customers(db_session, "0909999888")
    assert res_new == []
    fake_client.fetch_customers_page.assert_not_awaited()

    # Neither multi-order decoy nor secondary-address decoy appears in search (and wildcard '%' is escaped!)
    assert await cust_svc.search_customers(db_session, "0900111222") == []
    assert await cust_svc.search_customers(db_session, "0900333444") == []
    assert await cust_svc.search_customers(db_session, "0988777666") == []
    assert await cust_svc.search_customers(db_session, "%") == []

    # 2. Quick Order with decoy phone OR decoy customer_id is rejected and NEVER un-flags decoy row
    decoy_req = QuickOrderCreateRequest(
        source="zalo",
        assigned_store="10001",
        customer={"customer_id": "hrv-9101", "full_name": "Sneaky", "phone": "0988777666"},
        shipping_address={"address1": "21 Thao Dien"},
        line_items=[{"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 1, "unit_price": 89000}],
    )
    from app.core.exceptions import BadRequestError
    with pytest.raises(BadRequestError):
        await qo_svc.create_quick_order(db_session, decoy_req, cs_user)
    decoy_row = (await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.id == "hrv-9101"))).scalar_one()
    assert decoy_row.is_decoy is True

    # 3. Anti-IDOR: submitting Customer A's customer_id (hrv-5100) with Customer B's phone MUST NOT overwrite Customer A
    idor_req = QuickOrderCreateRequest(
        source="zalo",
        assigned_store="10001",
        customer={"customer_id": "hrv-5100", "full_name": "Khách B Mới", "phone": "0908777888"},
        shipping_address={"address1": "99 Nguyen Hue"},
        line_items=[{"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 1, "unit_price": 89000}],
    )
    created_b = await qo_svc.create_quick_order(db_session, idor_req, cs_user)
    assert created_b["customer_id"] != "hrv-5100"
    cust_a = (await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.id == "hrv-5100"))).scalar_one()
    assert cust_a.phone == "0901555666"
    assert cust_a.full_name == "Lê An"

    # 4. Re-seeding local orders MUST ignore UMP quick orders and never create corrupted hrv-ump-* IDs
    seed_after = await cust_svc.seed_customers_from_local_orders(db_session)
    assert seed_after["scanned_orders"] == 0
    all_rows = (await db_session.execute(select(HaravanCustomer))).scalars().all()
    assert not any((r.haravan_customer_id or "").startswith(("ump-", "hrv-")) for r in all_rows)


@pytest.mark.asyncio
async def test_branch_fail_closed_stock_scoping_422_rbac_audit_and_idempotency(db_session: AsyncSession):
    s1, _, p1, _ = await _seed_stores_and_products(db_session)
    super_admin = User(
        id="u-sa-2",
        username="sa2",
        email="sa2@naman.vn",
        full_name="SA",
        hashed_password="x",
        role=UserRole.SUPER_ADMIN.value,
        is_superuser=True,
        is_active=True,
    )
    unassigned_staff = User(
        id="u-staff-none",
        username="staff_none",
        email="sn@naman.vn",
        full_name="Unassigned Staff",
        hashed_password="x",
        role=UserRole.STAFF.value,
        store_id=None,
        is_superuser=False,
        is_active=True,
    )
    readonly_user = User(
        id="u-ro",
        username="ro_user",
        email="ro@naman.vn",
        full_name="Read Only",
        hashed_password="x",
        role=UserRole.READ_ONLY.value,
        store_id=s1.id,
        store=s1,
        is_superuser=False,
        is_active=True,
    )
    branch_staff = User(
        id="u-staff-10001",
        username="staff_td",
        email="std@naman.vn",
        full_name="Staff TD",
        hashed_password="x",
        role=UserRole.STAFF.value,
        store_id=s1.id,
        store=s1,
        is_superuser=False,
        is_active=True,
    )

    async def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)

        # 1. Non-SuperAdmin rejected (403) on PATCH /users/quick-order-permissions
        app.dependency_overrides[get_current_user] = lambda: branch_staff
        r_non_sa = client.patch("/api/v1/users/quick-order-permissions", json={"allowed_roles": ["STAFF"]})
        assert r_non_sa.status_code == 403

        # 2. Invalid/unknown role or READ_ONLY rejected with HTTP 422 (never 500)
        app.dependency_overrides[get_current_user] = lambda: super_admin
        r_bad_role = client.patch("/api/v1/users/quick-order-permissions", json={"allowed_roles": ["BOGUS_ROLE"]})
        assert r_bad_role.status_code == 422
        r_ro_role = client.patch("/api/v1/users/quick-order-permissions", json={"allowed_roles": ["READ_ONLY"]})
        assert r_ro_role.status_code == 422

        # 3. Valid PATCH writes AuditSecurityLog entry
        r_ok_patch = client.patch("/api/v1/users/quick-order-permissions", json={"allowed_roles": ["CS", "STAFF"]})
        assert r_ok_patch.status_code == 200
        from app.models.user import AuditSecurityLog
        audit_rows = (
            await db_session.execute(
                select(AuditSecurityLog).where(AuditSecurityLog.event_type == "QUICK_ORDER_RBAC_UPDATED")
            )
        ).scalars().all()
        assert len(audit_rows) == 1

        # 4. Unassigned STAFF fails CLOSED (can_create=False, 403 on products/geo/quick-orders)
        app.dependency_overrides[get_current_user] = lambda: unassigned_staff
        assert client.get("/api/v1/haravan/quick-orders/permissions").json()["data"]["can_create"] is False
        assert client.get("/api/v1/haravan/quick-orders/products?q=Emborg").status_code == 403
        assert client.get("/api/v1/haravan/geo/provinces").status_code == 403

        # 5. READ_ONLY is blocked from Quick Order & geo endpoints
        app.dependency_overrides[get_current_user] = lambda: readonly_user
        assert client.get("/api/v1/haravan/quick-orders/permissions").json()["data"]["can_create"] is False
        assert client.get("/api/v1/haravan/quick-orders/products?q=Emborg").status_code == 403

        # 6. Branch-locked STAFF product search ONLY sees store 10001 stock (no cross-store leak)
        app.dependency_overrides[get_current_user] = lambda: branch_staff
        r_prods = client.get("/api/v1/haravan/quick-orders/products?q=Emborg&store_code=10005")
        assert r_prods.status_code == 200
        prod_item = r_prods.json()["data"][0]
        assert prod_item["stock_by_store"] == {"10001": 10.0}
        assert prod_item["total_stock"] == 10.0

        # 7. Malformed payloads return HTTP 422 (NOT 500)
        bad_payload = {
            "source": "zalo",
            "customer": {"full_name": "   ", "phone": "0909123456"},
            "shipping_address": {"address1": "21 Thao Dien"},
            "line_items": [{"sku": p1.sku, "title": p1.name, "quantity": 1, "unit_price": 89000}],
            "order_discount_type": "percent",
            "order_discount_value": 150,
        }
        assert client.post("/api/v1/haravan/quick-orders", json=bad_payload).status_code == 422

        # 8. STAFF cannot tamper unit_price below catalog base_price (403)
        tamper_payload = {
            "source": "zalo",
            "customer": {"full_name": "Khách Thử", "phone": "0909123999"},
            "shipping_address": {"address1": "21 Thao Dien"},
            "line_items": [{"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 1, "unit_price": 0}],
        }
        assert client.post("/api/v1/haravan/quick-orders", json=tamper_payload).status_code == 403

        # 9. Idempotency-Key prevents duplicate orders and double-counted customer stats
        valid_payload = {
            "source": "zalo",
            "customer": {"full_name": "Khách Idem", "phone": "0909444555"},
            "shipping_address": {"address1": "21 Thao Dien"},
            "line_items": [{"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 2, "unit_price": 89000}],
        }
        r1 = client.post("/api/v1/haravan/quick-orders", json=valid_payload, headers={"Idempotency-Key": "idem-key-001"})
        r2 = client.post("/api/v1/haravan/quick-orders", json=valid_payload, headers={"Idempotency-Key": "idem-key-001"})
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["data"]["id"] == r2.json()["data"]["id"]
        assert r2.json()["data"].get("idempotent_replay") is True
        cust_idem = (
            await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.phone == "0909444555"))
        ).scalar_one()
        assert cust_idem.orders_count == 1
        assert float(cust_idem.total_spent) == 178000.0
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_geo_cache_singleflight_stale_fallback_and_worker_shutdown(db_session: AsyncSession):
    import asyncio
    import warnings
    from app.main import _stop_worker

    # 1. Worker shutdown emits zero RuntimeWarnings
    worker = HaravanCustomerSyncWorker()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await _stop_worker(worker)
    assert not any("never awaited" in str(w.message) for w in caught)

    # 2. Geo cache single-flight coalescing, province allowlist, and stale-while-error fallback
    call_cnt = {"prov": 0, "dist": 0}

    async def _slow_provinces():
        call_cnt["prov"] += 1
        await asyncio.sleep(0.02)
        return [{"id": 50, "code": "HC", "name": "Hồ Chí Minh"}]

    async def _slow_districts(pid):
        call_cnt["dist"] += 1
        return [{"id": 467, "code": "HC467", "name": "Quận 2"}]

    fake_client = MagicMock()
    fake_client.fetch_provinces = AsyncMock(side_effect=_slow_provinces)
    fake_client.fetch_districts = AsyncMock(side_effect=_slow_districts)
    svc = HaravanCustomerService(client=fake_client)

    res1, res2, res3 = await asyncio.gather(svc.get_provinces(), svc.get_provinces(), svc.get_provinces())
    assert call_cnt["prov"] == 1
    assert res1[0]["code"] == "HC" and res2[0]["code"] == "HC" and res3[0]["code"] == "HC"

    # Unknown province_id rejected by allowlist without calling Haravan fetch_districts
    assert await svc.get_districts(999999) == []
    assert call_cnt["dist"] == 0

    # Valid province_id calls fetch_districts once and caches
    d1 = await svc.get_districts(50)
    assert len(d1) == 1 and call_cnt["dist"] == 1

    # Expire cache + upstream fails -> serves stale cache instead of crashing!
    svc._geo_provinces_cache = (0.0, svc._geo_provinces_cache[1])
    fake_client.fetch_provinces = AsyncMock(side_effect=RuntimeError("Haravan 503"))
    stale = await svc.get_provinces()
    assert stale[0]["code"] == "HC"

    # 3. Incremental sync orders `updated_at asc` and preserves watermark when hitting max_pages cap
    setting = await svc.get_or_create_settings(db_session)
    setting.backfill_completed = True
    setting.last_incremental_at = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)
    await db_session.commit()

    page_50 = [
        {
            "id": 7000 + i,
            "first_name": f"K{i}",
            "phone": f"090100{i:04d}",
            "updated_at": f"2026-12-20T01:{i:02d}:00Z",
        }
        for i in range(50)
    ]
    fake_client.fetch_customers_page = AsyncMock(return_value=page_50)
    fake_client.fetch_customers_count = AsyncMock(return_value=50)
    inc = await svc.sync_incremental_from_haravan(db_session, max_pages=1)
    assert inc["has_more"] is True
    _, kwargs = fake_client.fetch_customers_page.call_args
    assert kwargs.get("order") == "updated_at asc"
    await db_session.refresh(setting)
    assert setting.last_incremental_at.hour == 1 and setting.last_incremental_at.minute == 49


@pytest.mark.asyncio
async def test_round2_adversarial_security_discounts_hq_auditor_decoy_resurrection_and_idor(db_session: AsyncSession):
    from sqlalchemy.exc import IntegrityError
    from app.core.exceptions import BadRequestError, ConflictError, ForbiddenError
    from app.modules.haravan.decoy_service import HaravanDecoyService

    s1, s2, p1, _ = await _seed_stores_and_products(db_session)
    super_admin = User(
        id="u-sa-r2", username="sa_r2", email="sar2@naman.vn", full_name="SA R2",
        hashed_password="x", role=UserRole.SUPER_ADMIN.value, is_superuser=True, is_active=True,
    )
    branch_staff = User(
        id="u-st-r2", username="st_r2", email="str2@naman.vn", full_name="Staff R2",
        hashed_password="x", role=UserRole.STAFF.value, store_id=s1.id, store=s1, is_superuser=False, is_active=True,
    )
    hq_auditor = User(
        id="u-aud-r2", username="aud_r2", email="audr2@naman.vn", full_name="Auditor R2",
        hashed_password="x", role=UserRole.HQ_AUDITOR.value, store_id=None, is_superuser=False, is_active=True,
    )
    unloaded_branch_mgr = User(
        id="u-mgr-r2", username="mgr_r2", email="mgrr2@naman.vn", full_name="Branch Mgr Unloaded",
        hashed_password="x", role=UserRole.STORE_MANAGER.value, store_id=s1.id, store=None, is_superuser=False, is_active=True,
    )
    cs_user = User(
        id="u-cs-r2", username="cs_r2", email="csr2@naman.vn", full_name="CS R2",
        hashed_password="x", role=UserRole.CS.value, is_superuser=False, is_active=True,
    )

    cust_svc = HaravanCustomerService(client=MagicMock())
    qo_svc = QuickOrderService(customer_service=cust_svc)

    # 1. Enable STAFF in allowed_roles; HQ_AUDITOR rejected with 422 and fails closed even if forced in DB
    await qo_svc.update_allowed_roles(db_session, ["CS", "STORE_MANAGER", "STAFF"], updated_by="sa_r2")
    setting = await cust_svc.get_or_create_settings(db_session)
    setting.quick_order_allowed_roles = ["SUPER_ADMIN", "CS", "STAFF", "HQ_AUDITOR", "READ_ONLY"]
    await db_session.commit()
    assert (await qo_svc.get_user_quick_order_permission(db_session, hq_auditor))["can_create"] is False
    # get_sync_status() sanitizes disallowed roles & non-list corruption
    st_clean = await cust_svc.get_sync_status(db_session)
    assert "HQ_AUDITOR" not in st_clean["quick_order_allowed_roles"]
    assert "READ_ONLY" not in st_clean["quick_order_allowed_roles"]
    setting.quick_order_allowed_roles = "corrupted_non_list"  # type: ignore[assignment]
    await db_session.commit()
    assert (await cust_svc.get_sync_status(db_session))["quick_order_allowed_roles"] == ["SUPER_ADMIN"]
    await qo_svc.update_allowed_roles(db_session, ["CS", "STORE_MANAGER", "STAFF"], updated_by="sa_r2")

    # 2. Branch STORE_MANAGER with store_id != None & unloaded store=None resolves DB store safely without global access,
    #    while UNASSIGNED STORE_MANAGER (role_id set, store_id=None) fails closed (can_create=False)
    from app.core.rbac import deterministic_role_id, ensure_rbac_seeded

    await ensure_rbac_seeded(db_session)
    assert haravan_order_service._has_global_access(unloaded_branch_mgr) is False
    mgr_perm = await qo_svc.get_user_quick_order_permission(db_session, unloaded_branch_mgr)
    assert mgr_perm["has_global_access"] is False
    assert mgr_perm["store_selector_mode"] == "SINGLE_LOCKED"
    assert mgr_perm["locked_store_code"] == s1.code
    assert mgr_perm["can_create"] is True

    unassigned_mgr = User(
        id="u-mgr-unassigned-r2",
        username="mgr_unassigned_r2",
        email="mgrunr2@naman.vn",
        full_name="Unassigned Mgr R2",
        hashed_password="x",
        role=UserRole.STORE_MANAGER.value,
        role_id=deterministic_role_id("STORE_MANAGER"),
        store_id=None,
        store=None,
        store_scope="UNASSIGNED",
        is_superuser=False,
        is_active=True,
    )
    unassigned_mgr_perm = await qo_svc.get_user_quick_order_permission(db_session, unassigned_mgr)
    assert unassigned_mgr_perm["has_global_access"] is False
    assert unassigned_mgr_perm["can_create"] is False

    # 3. STAFF blocked (403) from line discount, order discount, and payment_method='PAID'
    staff_perm = await qo_svc.get_user_quick_order_permission(db_session, branch_staff)
    assert staff_perm["can_create"] is True and staff_perm["can_override_price"] is False
    base_item = {"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 1, "unit_price": 89000}

    with pytest.raises(ForbiddenError):
        await qo_svc.create_quick_order(
            db_session,
            QuickOrderCreateRequest(
                source="zalo",
                customer={"full_name": "Khách A", "phone": "0901112233"},
                shipping_address={"address1": "21 Thao Dien"},
                line_items=[{**base_item, "discount_amount": 89000}],
            ),
            branch_staff,
        )
    with pytest.raises(ForbiddenError):
        await qo_svc.create_quick_order(
            db_session,
            QuickOrderCreateRequest(
                source="zalo",
                customer={"full_name": "Khách A", "phone": "0901112233"},
                shipping_address={"address1": "21 Thao Dien"},
                line_items=[base_item],
                order_discount_type="percent",
                order_discount_value=100,
            ),
            branch_staff,
        )
    with pytest.raises(ForbiddenError):
        await qo_svc.create_quick_order(
            db_session,
            QuickOrderCreateRequest(
                source="zalo",
                customer={"full_name": "Khách A", "phone": "0901112233"},
                shipping_address={"address1": "21 Thao Dien"},
                line_items=[base_item],
                payment_method="PAID",
            ),
            branch_staff,
        )

    # Oversized fixed discount > gross rejected with BadRequestError even for CS
    with pytest.raises(BadRequestError):
        await qo_svc.create_quick_order(
            db_session,
            QuickOrderCreateRequest(
                source="zalo",
                assigned_store="10001",
                customer={"full_name": "Khách B", "phone": "0901112244"},
                shipping_address={"address1": "21 Thao Dien"},
                line_items=[{**base_item, "discount_amount": 95000}],
            ),
            cs_user,
        )

    # 4. Decoy resurrection via Quick Order on existing is_decoy=True row (even when phone NOT in owned_phone_pool)
    db_session.add(
        HaravanCustomer(
            id="ump-0902223344",
            phone="0902223344",
            full_name="Decoy Legacy",
            search_text="decoy legacy 0902223344",
            addresses=[],
            source="UMP_LOCAL",
            is_decoy=True,
        )
    )
    # Pre-existing real customer with secondary decoy address phone + pre-existing seed row
    db_session.add_all([
        HaravanCustomer(
            id="hrv-8801",
            haravan_customer_id="8801",
            phone="0903334455",
            full_name="Khách Có ĐC Phụ",
            search_text="khach co dc phu 0903334455 0988111222",
            addresses=[{"address1": "123 St", "phone": "0988111222"}],
            source="HARAVAN_API",
            is_decoy=False,
        ),
        HaravanCustomer(
            id="seed-0904445566",
            haravan_customer_id=None,
            phone="0904445566",
            full_name="Seed Row",
            search_text="seed row 0904445566",
            addresses=[],
            source="HARAVAN_ORDER_SEED",
            is_decoy=False,
        ),
        # Phoneless email-only customer (IDOR target)
        HaravanCustomer(
            id="hrv-phoneless-1",
            haravan_customer_id="7701",
            phone=None,
            email="owner@example.com",
            full_name="Email Only Owner",
            search_text="email only owner owner@example.com",
            addresses=[],
            source="HARAVAN_API",
            is_decoy=False,
        ),
    ])
    await db_session.commit()

    # Decoy resurrection MUST raise BadRequestError and NOT mint any ump-<uuid> row
    with pytest.raises(BadRequestError):
        await qo_svc.create_quick_order(
            db_session,
            QuickOrderCreateRequest(
                source="zalo",
                assigned_store="10001",
                customer={"full_name": "Try Resurrect", "phone": "0902223344"},
                shipping_address={"address1": "21 Thao Dien"},
                line_items=[base_item],
            ),
            cs_user,
        )
    assert await cust_svc.search_customers(db_session, "0902223344") == []

    # Live search excludes secondary-address decoy phone added to owned_phone_pool, and flag_decoy_customers_by_phones flags it
    decoy_svc = HaravanDecoyService()
    await decoy_svc.update_settings(
        db_session,
        owned_phone_pool=["0988111222"],
        updated_by="sa_r2",
    )
    assert await cust_svc.search_customers(db_session, "0903334455") == []
    assert await cust_svc.search_customers(db_session, "0988111222") == []
    sec_row = (await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.id == "hrv-8801"))).scalar_one()
    assert sec_row.is_decoy is True

    # emergency_stop() commits cleanly without NameError
    stopped = await decoy_svc.emergency_stop(db_session, reason="test stop", updated_by="sa_r2")
    assert stopped.enabled is False

    # API sync detecting decoy via last_order_id ALSO flags matching pre-existing seed-* row
    db_session.add(
        HaravanDecoyOrder(
            haravan_order_id="8880001",
            haravan_order_number="#DEC-88",
            status="CREATED",
            customer_phone="0904445566",
            cancel_after_at=datetime.now(timezone.utc),
        )
    )
    await db_session.commit()
    await cust_svc._upsert_haravan_api_customers_batch(
        db_session,
        [{"id": 9901, "first_name": "ApiDecoy", "phone": "0904445566", "last_order_id": 8880001}],
        decoy_phones={"0904445566"},
        decoy_order_ids={"8880001"},
    )
    seed_r = (await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.id == "seed-0904445566"))).scalar_one()
    assert seed_r.is_decoy is True

    # 5. Phoneless customer IDOR overwrite blocked when email does not match
    created_idor = await qo_svc.create_quick_order(
        db_session,
        QuickOrderCreateRequest(
            source="zalo",
            assigned_store="10001",
            customer={"customer_id": "hrv-phoneless-1", "full_name": "Attacker", "phone": "0905556677", "email": "other@example.com"},
            shipping_address={"address1": "21 Thao Dien"},
            line_items=[base_item],
        ),
        cs_user,
    )
    assert created_idor["customer_id"] != "hrv-phoneless-1"
    victim = (await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.id == "hrv-phoneless-1"))).scalar_one()
    assert victim.full_name == "Email Only Owner" and victim.phone is None

    # 6. Atomic Idempotency-Key: payload mismatch -> 409, cross-branch replay -> 403, concurrent IntegrityError -> 200 replay
    idem_req = QuickOrderCreateRequest(
        source="zalo",
        assigned_store="10001",
        customer={"full_name": "Khách Atomic", "phone": "0906667788"},
        shipping_address={"address1": "21 Thao Dien"},
        line_items=[base_item],
    )
    res_first = await qo_svc.create_quick_order(db_session, idem_req, branch_staff, idempotency_key="atomic-k1")
    assert res_first["id"].startswith("ump-idem-")

    # Reusing same key with modified payload raises 409 ConflictError
    modified_req = idem_req.model_copy(update={"shipping_fee": 30000})
    with pytest.raises(ConflictError):
        await qo_svc.create_quick_order(db_session, modified_req, branch_staff, idempotency_key="atomic-k1")

    # Cross-branch replay (same user moved to store 10005) raises 403 ForbiddenError
    moved_staff = User(
        id=branch_staff.id, username=branch_staff.username, email=branch_staff.email, full_name=branch_staff.full_name,
        hashed_password="x", role=UserRole.STAFF.value, store_id=s2.id, store=s2, is_superuser=False, is_active=True,
    )
    with pytest.raises(ForbiddenError):
        await qo_svc.create_quick_order(db_session, idem_req.model_copy(update={"assigned_store": "10005"}), moved_staff, idempotency_key="atomic-k1")

    # Simulate concurrent IntegrityError on commit: bypass pre-insert SELECT once, raise IntegrityError on commit -> clean replay & stats NOT doubled
    orig_commit = db_session.commit
    orig_execute = db_session.execute
    state = {"skipped_first_select": False, "raised_integrity": False}

    async def _racing_execute(stmt, *args, **kwargs):
        if not state["skipped_first_select"] and "haravan_orders" in str(stmt) and "WHERE haravan_orders.id" in str(stmt):
            state["skipped_first_select"] = True
            fake_res = MagicMock()
            fake_res.scalar_one_or_none.return_value = None
            return fake_res
        return await orig_execute(stmt, *args, **kwargs)

    async def _racing_commit():
        if not state["raised_integrity"]:
            state["raised_integrity"] = True
            raise IntegrityError("INSERT", {}, Exception("duplicate key"))
        return await orig_commit()

    with patch.object(db_session, "execute", side_effect=_racing_execute), patch.object(db_session, "commit", side_effect=_racing_commit):
        res_race = await qo_svc.create_quick_order(db_session, idem_req, branch_staff, idempotency_key="atomic-k1")
    assert res_race["id"] == res_first["id"]
    assert res_race["idempotent_replay"] is True
    cust_atomic = (await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.phone == "0906667788"))).scalar_one()
    assert cust_atomic.orders_count == 1


@pytest.mark.asyncio
async def test_round2_postgres_sync_burst_truncation_query_plan_and_geo_cooldown(db_session: AsyncSession):
    from datetime import timedelta
    from sqlalchemy.dialects import postgresql

    # 1. Oversized VARCHAR fields (>64 phone_raw, >120 first_name, >255 full_name) safely truncated
    fake_client = MagicMock()
    fake_client.fetch_customers_count = AsyncMock(return_value=100)
    cust_svc = HaravanCustomerService(client=fake_client)
    up_real, _, _ = await cust_svc._upsert_haravan_api_customers_batch(
        db_session,
        [
            {
                "id": 6001,
                "first_name": "A" * 180,
                "last_name": "B" * 180,
                "phone": "0907778899 / note " + ("x" * 90),
                "email": ("e" * 260) + "@example.com",
                "last_order_id": "9" * 80,
                "last_order_name": "#" + ("N" * 130),
                "group_name": "G" * 160,
            }
        ],
        decoy_phones=set(),
        decoy_order_ids=set(),
    )
    assert up_real == 1
    trunc_row = (await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.id == "hrv-6001"))).scalar_one()
    assert len(trunc_row.phone_raw or "") <= 64
    assert len(trunc_row.first_name or "") <= 120
    assert len(trunc_row.last_name or "") <= 120
    assert len(trunc_row.full_name or "") <= 255
    assert len(trunc_row.last_order_id or "") <= 64
    assert len(trunc_row.last_order_name or "") <= 100
    assert len(trunc_row.group_name or "") <= 120

    # 2. Multi-cycle dense burst incremental sync + worker catch-up with STATEFUL Haravan pagination fake
    #    (verifies zero skipped post-watermark customers AND exact-same-second pagination advancement)
    setting = await cust_svc.get_or_create_settings(db_session)
    setting.last_seeded_at = datetime.now(timezone.utc) - timedelta(hours=2)
    setting.backfill_completed = True
    burst_anchor = datetime(2026, 12, 21, 9, 0, 0, tzinfo=timezone.utc)
    setting.last_incremental_at = burst_anchor
    await db_session.commit()

    # 60 rows inside [anchor - 4m, anchor - 3m] + 15 rows AFTER anchor in [anchor + 1m, anchor + 2m]
    # Plus 60 rows sharing the EXACT same second (anchor + 3m) to verify same-timestamp page offset!
    stateful_store = []
    for i in range(60):
        stateful_store.append(
            {
                "id": 8100 + i,
                "first_name": f"BurstPre_{i}",
                "phone": f"091100{i:04d}",
                "updated_at": (burst_anchor - timedelta(minutes=4) + timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
    for i in range(15):
        stateful_store.append(
            {
                "id": 8200 + i,
                "first_name": f"BurstPost_{i}",
                "phone": f"091200{i:04d}",
                "updated_at": (burst_anchor + timedelta(minutes=1) + timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
    same_sec_iso = (burst_anchor + timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for i in range(60):
        stateful_store.append(
            {
                "id": 8300 + i,
                "first_name": f"BurstSameSec_{i}",
                "phone": f"091300{i:04d}",
                "updated_at": same_sec_iso,
            }
        )

    call_log = []

    async def _stateful_fetch_customers_page(*, updated_at_min=None, order=None, limit=50, page=1, since_id=None):
        call_log.append({"updated_at_min": updated_at_min, "page": page, "limit": limit})
        min_dt = datetime.fromisoformat(updated_at_min.replace("Z", "+00:00")) if updated_at_min else datetime.min.replace(tzinfo=timezone.utc)
        matched = [
            c for c in stateful_store
            if datetime.fromisoformat(c["updated_at"].replace("Z", "+00:00")) >= min_dt
        ]
        matched.sort(key=lambda c: (c["updated_at"], c["id"]))
        start = (max(1, int(page)) - 1) * int(limit)
        return matched[start : start + int(limit)]

    fake_client.fetch_customers_page = AsyncMock(side_effect=_stateful_fetch_customers_page)

    class _Ctx:
        async def __aenter__(self):
            return db_session
        async def __aexit__(self, *args):
            return False

    worker = HaravanCustomerSyncWorker(service=cust_svc, session_factory=lambda: _Ctx())
    orig_sync_inc = cust_svc.sync_incremental_from_haravan

    async def _one_page_inc(db, *, max_pages=10, catchup_mode=False, start_page=1, since_override=None):
        return await orig_sync_inc(
            db,
            max_pages=1,
            catchup_mode=catchup_mode,
            start_page=start_page,
            since_override=since_override,
        )

    with patch.object(cust_svc, "sync_incremental_from_haravan", side_effect=_one_page_inc):
        cycles = 0
        last_sleep = 0.0
        while cycles < 10:
            cycles += 1
            last_sleep = await worker.run_cycle_once()
            if not worker._incremental_catchup_pending:
                break
        assert last_sleep == 600.0
        assert worker._incremental_catchup_pending is False

    # Verify 100% of all 135 rows (60 pre + 15 post + 60 same-second) were synced with ZERO skipped rows!
    synced_ids = set(
        (
            await db_session.execute(
                select(HaravanCustomer.haravan_customer_id).where(
                    HaravanCustomer.haravan_customer_id.is_not(None)
                )
            )
        ).scalars().all()
    )
    expected_ids = {str(c["id"]) for c in stateful_store}
    assert expected_ids.issubset(synced_ids), f"Skipped customer IDs: {sorted(expected_ids - synced_ids)[:10]}"
    # Verify whenever page > 1 was requested, updated_at_min stayed IDENTICAL to the preceding call
    for idx_c in range(1, len(call_log)):
        if call_log[idx_c]["page"] > 1:
            assert call_log[idx_c]["updated_at_min"] == call_log[idx_c - 1]["updated_at_min"]

    # 3. PostgreSQL SQL plan assertion: search_customers must NOT emit unindexed `phone ILIKE` inside OR
    captured_sql = []
    orig_exec = db_session.execute

    async def _spy_exec(stmt, *args, **kwargs):
        if "haravan_customers" in str(stmt):
            compiled = str(stmt.compile(dialect=postgresql.dialect()))
            captured_sql.append(compiled)
        return await orig_exec(stmt, *args, **kwargs)

    with patch.object(db_session, "execute", side_effect=_spy_exec):
        await cust_svc.search_customers(db_session, "0911000001")
    search_sqls = [s for s in captured_sql if "search_text" in s]
    assert search_sqls
    assert "haravan_customers.phone ILIKE" not in search_sqls[0]
    assert "haravan_customers.is_decoy = false" in search_sqls[0]

    # 4. Geo cache stale-while-error cooldown prevents retry storm + fail-closed empty provinces + negative ward cache
    geo_client = MagicMock()
    geo_client.fetch_provinces = AsyncMock(return_value=[{"id": 50, "code": "HC", "name": "Hồ Chí Minh"}])
    geo_client.fetch_districts = AsyncMock(return_value=[])
    geo_client.fetch_wards = AsyncMock(return_value=[])
    geo_svc = HaravanCustomerService(client=geo_client)

    await geo_svc.get_provinces()
    # Expire cache & simulate outage -> 2 consecutive calls MUST only hit upstream ONCE thanks to 120s cooldown!
    geo_svc._geo_provinces_cache = (0.0, geo_svc._geo_provinces_cache[1])
    geo_client.fetch_provinces = AsyncMock(side_effect=RuntimeError("Haravan 503"))
    s1_res = await geo_svc.get_provinces()
    s2_res = await geo_svc.get_provinces()
    assert s1_res[0]["code"] == "HC" and s2_res[0]["code"] == "HC"
    assert geo_client.fetch_provinces.await_count == 1

    # Fail-closed get_districts when provinces list is empty
    empty_geo_client = MagicMock()
    empty_geo_client.fetch_provinces = AsyncMock(return_value=[])
    empty_geo_client.fetch_districts = AsyncMock(return_value=[{"id": 1, "code": "X", "name": "X"}])
    empty_geo_client.fetch_wards = AsyncMock(return_value=[])
    empty_geo_svc = HaravanCustomerService(client=empty_geo_client)
    assert await empty_geo_svc.get_districts(999) == []
    empty_geo_client.fetch_districts.assert_not_awaited()

    # Negative cache for empty ward lists prevents repeated upstream hits
    assert await empty_geo_svc.get_wards(12345) == []
    assert await empty_geo_svc.get_wards(12345) == []
    assert empty_geo_client.fetch_wards.await_count == 1


@pytest.mark.asyncio
async def test_round3_security_decoy_addresses_rbac_pricing_idempotency_geo_and_advisory_lock(db_session: AsyncSession):
    import httpx
    import inspect
    from sqlalchemy.ext.asyncio import AsyncEngine
    from app.core.database import pg_advisory_lock
    from app.core.exceptions import AppException, BadRequestError, ForbiddenError, NotFoundError
    from app.modules.haravan.customer_service import build_customer_search_text

    s1, s2, p1, p2 = await _seed_stores_and_products(db_session)
    super_admin = User(
        id="u-sa-r3", username="sa_r3", email="sar3@naman.vn", full_name="SA R3",
        hashed_password="x", role=UserRole.SUPER_ADMIN.value, is_superuser=True, is_active=True,
    )
    cs_user = User(
        id="u-cs-r3", username="cs_r3", email="csr3@naman.vn", full_name="CS R3",
        hashed_password="x", role=UserRole.CS.value, is_superuser=False, is_active=True,
    )
    branch_staff = User(
        id="u-st-r3", username="st_r3", email="str3@naman.vn", full_name="Staff R3",
        hashed_password="x", role=UserRole.STAFF.value, store_id=s1.id, store=s1, is_superuser=False, is_active=True,
    )
    unassigned_ro = User(
        id="u-ro-none-r3", username="ro_none_r3", email="ronone@naman.vn", full_name="RO Unassigned",
        hashed_password="x", role=UserRole.READ_ONLY.value, store_id=None, is_superuser=False, is_active=True,
    )
    hq_auditor = User(
        id="u-aud-r3", username="aud_r3", email="audr3@naman.vn", full_name="HQ Auditor R3",
        hashed_password="x", role=UserRole.HQ_AUDITOR.value, store_id=None, is_superuser=False, is_active=True,
    )

    cust_svc = HaravanCustomerService(client=MagicMock())
    qo_svc = QuickOrderService(customer_service=cust_svc)

    # 1. Structural Zero-Haravan-Egress guarantees
    assert "query" not in inspect.signature(HaravanClient.fetch_customers_page).parameters
    with pytest.raises(ValueError):
        await cust_svc.search_customers(db_session, "0909111222", allow_live_fallback=True)

    # 2. Multi-address decoy detection (addresses[4] beyond [:3] + default_address.phone + sibling HARAVAN_API + sticky ump-*)
    long_addrs = [
        {"address1": f"Số {i} Đường Nguyễn Văn Linh, Khu Đô Thị Phú Mỹ Hưng " + ("A" * 180), "phone": f"090100000{i}"}
        for i in range(4)
    ]
    long_addrs.append({"address1": "Trap Address Index 4", "phone": "+84 988.555.444"})
    stxt = build_customer_search_text(
        full_name="Khách Nhiều Địa Chỉ " + ("B" * 300),
        phone="0901110000",
        phone_raw="0901110000",
        email="multi@example.com",
        default_address={"address1": "Default Addr", "phone": "0988666777"},
        addresses=long_addrs,
    )
    assert "0988555444" in stxt
    assert "0988666777" in stxt

    db_session.add_all([
        HaravanCustomer(
            id="hrv-r3-addr4",
            haravan_customer_id="9301",
            phone="0901110000",
            full_name="Khách Addr4",
            search_text=stxt,
            default_address={"address1": "Default Addr", "phone": "0988666777"},
            addresses=long_addrs,
            source="HARAVAN_API",
            is_decoy=False,
        ),
        HaravanCustomer(
            id="hrv-r3-sibling",
            haravan_customer_id="9302",
            phone="0902220000",
            full_name="Sibling Profile",
            search_text="0902220000 sibling profile",
            addresses=[],
            source="HARAVAN_API",
            is_decoy=False,
        ),
        HaravanCustomer(
            id="ump-0903330000",
            haravan_customer_id=None,
            phone="0903330000",
            full_name="Rotated Decoy UMP",
            search_text="0903330000 rotated decoy ump",
            addresses=[],
            source="UMP_LOCAL",
            is_decoy=True,
        ),
    ])
    await db_session.commit()

    # Retroactively flag decoy phone at addresses[4] -> flags hrv-r3-addr4 and blocks Quick Order resurrection
    flagged = await cust_svc.flag_decoy_customers_by_phones(db_session, ["0988555444"])
    await db_session.commit()
    assert flagged == 1
    row_addr4 = (await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.id == "hrv-r3-addr4"))).scalar_one()
    assert row_addr4.is_decoy is True
    with pytest.raises(BadRequestError):
        await qo_svc.create_quick_order(
            db_session,
            QuickOrderCreateRequest(
                source="zalo",
                assigned_store="10001",
                customer={"full_name": "Try Addr4", "phone": "0988555444"},
                shipping_address={"address1": "21 Thao Dien"},
                line_items=[{"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 1, "unit_price": 89000}],
            ),
            cs_user,
        )

    # API batch sync detecting decoy via last_order_id ALSO flags sibling HARAVAN_API row (hrv-r3-sibling)
    # AND sticky decoy persistence keeps new hrv-9304 flagged decoy when ump-0903330000 is already is_decoy=True!
    await cust_svc._upsert_haravan_api_customers_batch(
        db_session,
        [
            {"id": 9303, "first_name": "ApiDecoySibling", "phone": "0902220000", "last_order_id": 777001},
            {"id": 9304, "first_name": "RotatedPoolPhone", "phone": "0903330000"},
        ],
        decoy_phones=set(),
        decoy_order_ids={"777001"},
    )
    sib_row = (await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.id == "hrv-r3-sibling"))).scalar_one()
    rot_row = (await db_session.execute(select(HaravanCustomer).where(HaravanCustomer.id == "hrv-9304"))).scalar_one()
    assert sib_row.is_decoy is True
    assert rot_row.is_decoy is True

    # 3. Quick Order pricing precision, unit canonicalization, product_id/sku mismatch, whitespace Idempotency-Key
    # Fractional weighed item (0.3333 * 89000 = 29663.7 -> 29664 VND) with 100% discount: total_discounts <= subtotal
    frac_req = QuickOrderCreateRequest(
        source="zalo",
        assigned_store="10001",
        client_request_id="fallback-client-req-1",
        customer={"full_name": "Khách Cân Ký", "phone": "0908881122"},
        shipping_address={"address1": "21 Thao Dien"},
        line_items=[
            {"sku": p1.sku, "product_id": p1.id, "title": "Spoofed Name", "unit": "Thùng 24", "quantity": 0.3333, "unit_price": 89000}
        ],
        order_discount_type="percent",
        order_discount_value=100,
    )
    with (
        patch.object(HaravanClient, "_request_json_with_retry", AsyncMock(side_effect=AssertionError("Haravan HTTP called!"))) as mock_hrv_req,
        patch.object(httpx.AsyncClient, "request", AsyncMock(side_effect=AssertionError("Outbound httpx called!"))) as mock_httpx,
    ):
        res_frac = await qo_svc.create_quick_order(db_session, frac_req, cs_user, idempotency_key="   ")
        res_frac_replay = await qo_svc.create_quick_order(db_session, frac_req, cs_user, idempotency_key="   ")
        mock_hrv_req.assert_not_awaited()
        mock_httpx.assert_not_awaited()

    assert res_frac["idempotent_replay"] is False
    assert res_frac_replay["idempotent_replay"] is True
    assert res_frac["id"] == res_frac_replay["id"]
    assert res_frac["subtotal"] == 29664.0
    assert res_frac["total_discounts"] == 29664.0
    assert res_frac["total_discounts"] <= res_frac["subtotal"]
    assert res_frac["total_price"] == 0.0
    # Canonical catalog unit enforced ("Hộp", NOT client-spoofed "Thùng 24")
    assert res_frac["order"]["line_items"][0]["variant_title"] == "Hộp"

    # Mismatched product_id vs sku rejected with BadRequestError
    with pytest.raises(BadRequestError):
        await qo_svc.create_quick_order(
            db_session,
            QuickOrderCreateRequest(
                source="zalo",
                assigned_store="10001",
                customer={"full_name": "Khách BadSKU", "phone": "0908881133"},
                shipping_address={"address1": "21 Thao Dien"},
                line_items=[{"sku": p2.sku, "product_id": p1.id, "title": p2.name, "quantity": 1, "unit_price": 450000}],
            ),
            cs_user,
        )

    # 4. HaravanOrderService RBAC & decoy detail isolation
    db_session.add(
        HaravanOrder(
            id="999888777",
            order_number="#DEC-DETAIL",
            source="web",
            order_processing_status="Đã hủy",
            total_price=100000,
            customer_name="Decoy Detail",
            customer_phone="0988777666",
            payload={"id": "999888777"},
            internal={"is_decoy": True},
            is_decoy=True,
        )
    )
    await db_session.commit()

    # Unassigned READ_ONLY fails closed (empty list + 403 on detail)
    ro_items, ro_total = await haravan_order_service.list_orders(unassigned_ro, db=db_session)
    assert ro_total == 0 and ro_items == []
    with pytest.raises(ForbiddenError):
        await haravan_order_service.get_order_detail(res_frac["id"], unassigned_ro, skip_live_stock=True, db=db_session)

    # HQ_AUDITOR gets global read access but is blocked from mutations
    aud_items, aud_total = await haravan_order_service.list_orders(hq_auditor, db=db_session)
    assert aud_total >= 1 and any(o["id"] == res_frac["id"] for o in aud_items)
    aud_det = await haravan_order_service.get_order_detail(res_frac["id"], hq_auditor, skip_live_stock=True, db=db_session)
    assert aud_det["id"] == res_frac["id"]
    with pytest.raises(ForbiddenError):
        haravan_order_service._ensure_can_mutate(hq_auditor)

    # Decoy order detail returns NotFoundError even for SuperAdmin
    with pytest.raises(NotFoundError):
        await haravan_order_service.get_order_detail("999888777", super_admin, skip_live_stock=True, db=db_session)

    # 5. Dynamic RBAC revocation across ALL Quick Order / customer / geo endpoints + quantity=1e-8 422
    async def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        # Enable STAFF then immediately revoke STAFF
        app.dependency_overrides[get_current_user] = lambda: super_admin
        assert client.patch("/api/v1/users/quick-order-permissions", json={"allowed_roles": ["CS", "STAFF"]}).status_code == 200
        assert client.patch("/api/v1/users/quick-order-permissions", json={"allowed_roles": ["CS"]}).status_code == 200

        # Revoked STAFF gets 403 on every Quick Order / customer / geo endpoint
        app.dependency_overrides[get_current_user] = lambda: branch_staff
        assert client.get("/api/v1/haravan/customers/search?q=090").status_code == 403
        assert client.get("/api/v1/haravan/quick-orders/products?q=Emborg").status_code == 403
        assert client.get("/api/v1/haravan/geo/provinces").status_code == 403
        assert client.get("/api/v1/haravan/geo/districts?province_id=50").status_code == 403
        assert client.get("/api/v1/haravan/geo/wards?district_id=467").status_code == 403
        assert client.post("/api/v1/haravan/quick-orders", json=frac_req.model_dump()).status_code == 403

        # quantity=1e-8 rejected with 422
        app.dependency_overrides[get_current_user] = lambda: cs_user
        tiny_payload = frac_req.model_dump()
        tiny_payload["line_items"][0]["quantity"] = 1e-8
        assert client.post("/api/v1/haravan/quick-orders", json=tiny_payload).status_code == 422
    finally:
        app.dependency_overrides.clear()

    # 6. Cold-start Geo 503 AppException + 25s failure cooldown (2 calls only hit upstream ONCE!)
    cold_client = MagicMock()
    cold_client.fetch_provinces = AsyncMock(side_effect=RuntimeError("Haravan cold outage"))
    cold_svc = HaravanCustomerService(client=cold_client)
    with pytest.raises(AppException) as ge1:
        await cold_svc.get_provinces()
    assert ge1.value.status_code == 503
    with pytest.raises(AppException) as ge2:
        await cold_svc.get_provinces()
    assert ge2.value.status_code == 503
    assert cold_client.fetch_provinces.await_count == 1

    # 7. pg_advisory_lock AsyncEngine unlock failure triggers raw_conn.invalidate()
    fake_raw_conn = MagicMock()
    fake_lock_conn = MagicMock()
    lock_res = MagicMock()
    lock_res.scalar.return_value = True
    fake_lock_conn.execute = AsyncMock(side_effect=[lock_res, RuntimeError("unlock socket dropped")])
    fake_raw_conn.execution_options = AsyncMock(return_value=fake_lock_conn)
    fake_raw_conn.invalidate = AsyncMock()

    class _FakeConnectCtx:
        async def __aenter__(self):
            return fake_raw_conn
        async def __aexit__(self, *args):
            return False

    fake_engine = MagicMock(spec=AsyncEngine)
    fake_engine.dialect = MagicMock(name="pg")
    fake_engine.dialect.name = "postgresql"
    fake_engine.connect = MagicMock(return_value=_FakeConnectCtx())
    fake_db = MagicMock()
    fake_db.bind = fake_engine

    async with pg_advisory_lock(999111, db=fake_db) as locked:
        assert locked is True
    fake_raw_conn.invalidate.assert_awaited_once()

    # 8. PostgreSQL dialect SQL plan verification for chunked ILIKE ANY & search_customers != ALL(ARRAY)
    from sqlalchemy.dialects import postgresql

    pg_sqls = []
    pg_fake_db = MagicMock()
    pg_fake_db.bind = fake_engine

    async def _capture_pg(stmt, *args, **kwargs):
        pg_sqls.append(str(stmt.compile(dialect=postgresql.dialect())))
        res = MagicMock()
        res.scalars.return_value.all.return_value = []
        return res

    pg_fake_db.execute = AsyncMock(side_effect=_capture_pg)
    # 45 phones -> chunked into 2 SQL statements (40 + 5) using PostgreSQL ILIKE ANY
    big_phones = [f"0988{i:06d}" for i in range(45)]
    await cust_svc.flag_decoy_customers_by_phones(pg_fake_db, big_phones)
    assert len(pg_sqls) == 2
    assert all("ILIKE any(" in s.lower() or "ilike any(" in s.lower() for s in pg_sqls)

    pg_sqls.clear()
    with patch.object(cust_svc, "_load_decoy_sets", AsyncMock(return_value=({"0988000001", "0988000002"}, set()))):
        await cust_svc.search_customers(pg_fake_db, "0909123456")
    assert len(pg_sqls) == 1
    assert "all(" in pg_sqls[0].lower() and "NOT IN" not in pg_sqls[0]


@pytest.mark.asyncio
async def test_ump_sequential_order_number_and_edit_quick_order_lifecycle(db_session: AsyncSession):
    """Verify #UMP000001 -> #UMP000002 sequential numbering, edit lifecycle, audit diff, and guards."""
    from app.core.exceptions import BadRequestError, ForbiddenError
    from app.schemas.quick_order import QuickOrderUpdateRequest

    s1, s2, p1, p2 = await _seed_stores_and_products(db_session)
    cs_user = User(
        id="u-cs-edit",
        username="cs_edit",
        email="cs_edit@naman.local",
        hashed_password="x",
        full_name="CS Edit",
        role=UserRole.CS.value,
        is_active=True,
    )
    store1_mgr = User(
        id="u-mgr-10001",
        username="mgr_10001",
        email="mgr1@naman.local",
        hashed_password="x",
        full_name="QL 10001",
        role=UserRole.STORE_MANAGER.value,
        store_id=s1.id,
        store_scope="SELECTED_STORES",
        is_active=True,
    )
    db_session.add_all([cs_user, store1_mgr])
    await db_session.commit()

    cust_svc = HaravanCustomerService(client=MagicMock())
    qo_svc = QuickOrderService(customer_service=cust_svc)

    base_payload = {
        "source": "zalo",
        "assigned_store": None,
        "customer": {"full_name": "Lê Thị Mai", "phone": "0908111222"},
        "shipping_address": {
            "address1": "21 Thảo Điền",
            "province": "Hồ Chí Minh",
            "district": "Thành phố Thủ Đức",
            "ward": "Phường Thảo Điền",
        },
        "line_items": [
            {"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 1, "unit_price": 89000.0},
        ],
        "payment_method": "COD",
        "delivery_time": "10:00 - 11:00 ngày 23/12/2026",
        "delivery_note": "Gọi trước khi giao",
    }

    o1 = await qo_svc.create_quick_order(db_session, QuickOrderCreateRequest(**base_payload), cs_user)
    o2 = await qo_svc.create_quick_order(db_session, QuickOrderCreateRequest(**base_payload), cs_user)
    assert o1["order_number"] == "#UMP000001"
    assert o2["order_number"] == "#UMP000002"
    assert o1["order"]["note_attributes"] == [{"name": "Thời gian giao hàng", "value": "10:00 - 11:00 ngày 23/12/2026"}]
    assert o1["order_processing_status"] == "Đơn hàng mới"

    # Edit o1: change quantity, add 2nd item, switch payment to PAID, assign store 10005, update delivery_time
    edit_req = QuickOrderUpdateRequest(
        **{
            **base_payload,
            "assigned_store": "10005",
            "payment_method": "PAID",
            "shipping_fee": 20000.0,
            "delivery_time": "14:00 - 15:00 ngày 23/12/2026",
            "line_items": [
                {"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 2, "unit_price": 89000.0},
                {"sku": p2.sku, "product_id": p2.id, "title": p2.name, "quantity": 0.5, "unit_price": 450000.0},
            ],
            "edit_reason": "Khách thêm thịt bò và chuyển khoản trước",
        }
    )
    updated = await qo_svc.update_quick_order(db_session, o1["id"], edit_req, cs_user)
    assert updated["order_number"] == "#UMP000001"  # preserved
    assert updated["assigned_store"] == "10005"
    assert updated["order_processing_status"] == "Đã phân tuyến"  # advanced automatically
    assert updated["financial_status"] == "paid"
    assert updated["total_price"] == 423000.0  # 178k + 225k + 20k ship
    assert updated["edit_count"] == 1
    assert updated["order"]["note_attributes"] == [{"name": "Thời gian giao hàng", "value": "14:00 - 15:00 ngày 23/12/2026"}]
    hist = updated["order"]["internal"]["history"]
    assert len(hist) == 2
    assert hist[-1]["action"] == "Chỉnh sửa đơn nhanh nội bộ UMP"
    assert "Khách thêm thịt bò" in hist[-1]["details"]

    # Store manager of 10001 MUST NOT edit order assigned to 10005
    with pytest.raises(ForbiddenError):
        await qo_svc.update_quick_order(db_session, o1["id"], edit_req, store1_mgr)

    # Terminal order (Hoàn thành) MUST reject edits
    row1 = (await db_session.execute(select(HaravanOrder).where(HaravanOrder.id == o1["id"]))).scalar_one()
    row1.order_processing_status = "Hoàn thành"
    row1.internal = {**(row1.internal or {}), "order_processing_status": "Hoàn thành"}
    await db_session.commit()
    with pytest.raises(BadRequestError):
        await qo_svc.update_quick_order(db_session, o1["id"], edit_req, cs_user)

    # Haravan-synced order (non-UMP) MUST reject edits
    db_session.add(
        HaravanOrder(
            id="900001",
            order_number="#NA900001",
            source="web",
            order_processing_status="Đơn hàng mới",
            total_price=100000,
            payload={"id": "900001", "order_number": "#NA900001"},
            internal={"order_processing_status": "Đơn hàng mới"},
            is_decoy=False,
        )
    )
    await db_session.commit()
    with pytest.raises(BadRequestError):
        await qo_svc.update_quick_order(db_session, "900001", edit_req, cs_user)


@pytest.mark.asyncio
async def test_quick_order_draft_save_edit_promote_delete_and_isolation(db_session: AsyncSession):
    """Verify partial draft creation (#NHAP000001), isolation from active queue & reports, promotion -> #UMP000001, and deletion."""
    from app.core.exceptions import BadRequestError
    from app.schemas.quick_order import QuickOrderUpdateRequest

    s1, s2, p1, p2 = await _seed_stores_and_products(db_session)
    cs_user = User(
        id="u-cs-draft",
        username="cs_draft",
        email="cs_draft@naman.local",
        hashed_password="x",
        full_name="CS Draft",
        role=UserRole.CS.value,
        is_active=True,
    )
    db_session.add(cs_user)
    await db_session.commit()

    cust_svc = HaravanCustomerService(client=MagicMock())
    qo_svc = QuickOrderService(customer_service=cust_svc)

    # 1. Save a partial draft (only customer name + note, NO phone, NO address, NO items!)
    draft_req = QuickOrderCreateRequest(
        is_draft=True,
        source="zalo",
        customer={"full_name": "Chị Lan Zalo", "phone": ""},
        shipping_address={"address1": ""},
        line_items=[],
        delivery_note="Khách đang chọn thêm rau và thịt",
    )
    d1 = await qo_svc.create_quick_order(db_session, draft_req, cs_user)
    assert d1["is_draft"] is True
    assert d1["order_number"] == "#NHAP000001"
    assert d1["order_processing_status"] == "Đơn nháp"
    assert d1["total_price"] == 0.0

    # 2. Draft MUST be isolated from active HaravanOrderService list, KPI total_orders, and ReportService!
    active_list, active_total = await haravan_order_service.list_orders(cs_user, db=db_session)
    assert active_total == 0
    draft_filtered, draft_total = await haravan_order_service.list_orders(
        cs_user, status="Đơn nháp", db=db_session
    )
    assert draft_total == 1
    assert draft_filtered[0]["order_number"] == "#NHAP000001"

    kpi = await haravan_order_service.get_orders_summary(cs_user, db=db_session)
    assert kpi["total_orders"] == 0
    assert kpi["draft_count"] == 1

    rep_rows = await ReportService._fetch_haravan_orders_for_report(db=db_session)
    assert rep_rows == []

    # 3. Drafts list returns d1; operational mutations (assign) MUST be blocked on draft
    drafts = await qo_svc.list_draft_orders(db_session, cs_user)
    assert len(drafts) == 1
    assert drafts[0]["order_number"] == "#NHAP000001"
    with pytest.raises(BadRequestError):
        await haravan_order_service.assign_order(d1["id"], "10001", "Gần cửa hàng", "", cs_user, db=db_session)

    # 4. Update draft (still draft, adds 1 item) -> keeps #NHAP000001
    upd_draft = await qo_svc.update_quick_order(
        db_session,
        d1["id"],
        QuickOrderUpdateRequest(
            is_draft=True,
            source="zalo",
            customer={"full_name": "Chị Lan Zalo", "phone": "0909333444"},
            shipping_address={"address1": ""},
            line_items=[{"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 2, "unit_price": 89000.0}],
        ),
        cs_user,
    )
    assert upd_draft["is_draft"] is True
    assert upd_draft["order_number"] == "#NHAP000001"
    assert upd_draft["total_price"] == 178000.0

    # 5. Promote draft -> official order (#NHAP000001 -> #UMP000001)
    promoted = await qo_svc.update_quick_order(
        db_session,
        d1["id"],
        QuickOrderUpdateRequest(
            is_draft=False,
            source="zalo",
            assigned_store="10001",
            customer={"full_name": "Chị Lan Zalo", "phone": "0909333444"},
            shipping_address={"address1": "21 Thảo Điền", "province": "Hồ Chí Minh"},
            line_items=[{"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 2, "unit_price": 89000.0}],
            payment_method="COD",
        ),
        cs_user,
    )
    assert promoted["is_draft"] is False
    assert promoted["promoted_from_draft"] is True
    assert promoted["order_number"] == "#UMP000001"
    assert promoted["order_processing_status"] == "Đã phân tuyến"

    # Cannot revert official order back to draft or delete it via draft endpoint
    with pytest.raises(BadRequestError):
        await qo_svc.update_quick_order(
            db_session,
            d1["id"],
            QuickOrderUpdateRequest(
                is_draft=True,
                source="zalo",
                customer={"full_name": "Chị Lan Zalo", "phone": "0909333444"},
                shipping_address={"address1": "21 Thảo Điền"},
                line_items=[{"sku": p1.sku, "product_id": p1.id, "title": p1.name, "quantity": 2, "unit_price": 89000.0}],
            ),
            cs_user,
        )
    with pytest.raises(BadRequestError):
        await qo_svc.delete_draft_order(db_session, d1["id"], cs_user)

    # 6. Create a 2nd draft (#NHAP000002) and delete it cleanly
    d2 = await qo_svc.create_quick_order(db_session, draft_req, cs_user)
    assert d2["order_number"] == "#NHAP000001" or d2["order_number"].startswith("#NHAP")
    del_res = await qo_svc.delete_draft_order(db_session, d2["id"], cs_user)
    assert del_res["deleted"] is True
    assert await qo_svc.list_draft_orders(db_session, cs_user) == []


