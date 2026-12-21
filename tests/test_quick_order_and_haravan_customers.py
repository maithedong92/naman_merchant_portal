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
    assert created["order_number"].startswith("#NA-UMP-")
    assert created["pushed_to_haravan"] is False
    assert created["subtotal"] == 403000.0
    assert created["total_discounts"] == 47500.0
    assert created["total_price"] == 380500.0
    assert created["assigned_store"] == "10001"
    assert created["order_processing_status"] == "Đã phân tuyến"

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

        # STAFF creates with assigned_store=None -> automatically locked to 10001 & succeeds!
        ok_staff_payload = req.model_dump()
        ok_staff_payload["assigned_store"] = None
        r_staff_ok = client.post("/api/v1/haravan/quick-orders", json=ok_staff_payload)
        assert r_staff_ok.status_code == 200
        assert r_staff_ok.json()["data"]["assigned_store"] == "10001"
    finally:
        app.dependency_overrides.clear()


def test_quick_order_templates_tailwind_css_validity():
    """Verify every Tailwind class added to orders.html and users.html exists in compiled tailwind.css."""
    css = Path("app/static/css/tailwind.css").read_text(encoding="utf-8")
    custom_ok = {
        "qo-fab",
        "qo-fab-kbd",
        "qo-modal-backdrop",
        "qo-modal-shell",
        "qo-modal-body",
        "qo-grid",
        "qo-card",
        "qo-dropdown",
        "qo-source-pill",
        "is-active",
        "no-print",
        "qo-role-cb",
    }

    checks = [
        ("app/templates/orders.html", 'id="btn-quick-order-fab"', "{% endblock %}"),
        ("app/templates/users.html", 'id="quick-order-rbac-panel"', "<!-- Filter & Search Toolbar"),
    ]
    for path_str, start_marker, end_marker in checks:
        raw = Path(path_str).read_text(encoding="utf-8")
        idx = raw.find(start_marker)
        assert idx != -1, f"Missing marker {start_marker} in {path_str}"
        end = raw.find(end_marker, idx)
        chunk = raw[idx:end]
        missing = []
        for m in re.findall(r'class="([^"]+)"', chunk):
            for tok in m.split():
                if tok in custom_ok or any(ch in tok for ch in "{}$"):
                    continue
                esc = re.sub(r"([:/.\[\]%!()])", r"\\\1", tok)
                if f".{esc}" not in css and f".{tok}" not in css:
                    missing.append(tok)
        assert missing == [], f"Uncompiled Tailwind classes in {path_str}: {sorted(set(missing))}"
