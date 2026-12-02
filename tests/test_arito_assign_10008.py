from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.services.arito_service import AritoInventoryService

ROOT_DIR = Path(__file__).resolve().parent.parent
ORDERS_TEMPLATE = ROOT_DIR / "app" / "templates" / "orders.html"


def test_haravan_assign_modal_includes_10008_column_and_stock_cell():
    html = ORDERS_TEMPLATE.read_text(encoding="utf-8")

    assign_start = html.find('id="haravan-assign-modal"')
    ship_start = html.find('id="haravan-ship-modal"')
    assert assign_start != -1 and ship_start != -1
    assign_modal_html = html[assign_start:ship_start]

    assert "10008 (Ecom)" in assign_modal_html
    assert "max-w-4xl" in assign_modal_html
    assert "5 Chi Nhánh &amp; Kho" in assign_modal_html

    fn_start = html.find("async function openHaravanAssignModal(orderId)")
    fn_end = html.find("function selectAssignStore(storeCode)", fn_start)
    assert fn_start != -1 and fn_end != -1
    assign_fn = html[fn_start:fn_end]

    assert 'colspan="7"' in assign_fn
    assert 'colspan="6"' not in assign_fn
    assert "readBranchStock(skuStock, '10008')" in assign_fn
    assert "${getCell(b10008)}" in assign_fn
    assert "Thực - Giữ" in assign_modal_html
    assert "getStockBreakdownForLocation" in html
    assert "Định dạng: Thực-Giữ" in html
    assert html.count('accept=".pdf,image/png,image/jpeg,image/webp"') == 4
    assert "function escapeHtml(" not in html

    # KPI stage cards: Card 6 removed, 5-column desktop grid preserved
    assert 'id="pipeline-stage-tabs"' in html
    assert "lg:grid-cols-5" in html
    assert "pipeline-tab-all" not in html
    assert "kpi-all-count" not in html
    assert "6. Tất Cả Đơn" not in html


@pytest.mark.asyncio
async def test_arito_recommend_best_store_supports_10008_and_prefers_retail_on_tie():
    service = AritoInventoryService()
    items = [{"sku": "SKU-1", "quantity": 2}, {"sku": "SKU-2", "quantity": 1}]

    # Case 1: Tie between 10001 and 10008 -> 10001 retail store wins tie, 10008 still ranked
    tie_stock = {
        "SKU-1": {
            "branches": {
                "10001": {"branch_name": "21TD", "stock": 5},
                "10004": {"branch_name": "46NLB", "stock": 0},
                "10005": {"branch_name": "17MCT", "stock": 0},
                "10006": {"branch_name": "303NVT", "stock": 0},
                "10008": {"branch_name": "Kho Tổng / Ecom", "stock": 20},
            }
        },
        "SKU-2": {
            "branches": {
                "10001": {"branch_name": "21TD", "stock": 3},
                "10004": {"branch_name": "46NLB", "stock": 0},
                "10005": {"branch_name": "17MCT", "stock": 0},
                "10006": {"branch_name": "303NVT", "stock": 0},
                "10008": {"branch_name": "Kho Tổng / Ecom", "stock": 10},
            }
        },
    }

    with patch.object(service, "get_inventory_by_skus", new=AsyncMock(return_value=tie_stock)):
        res_tie = await service.recommend_best_store_for_order(items)

    assert res_tie["recommended_store"] == "10001"
    assert res_tie["fulfilled_items_count"] == 2
    assert [r["store_code"] for r in res_tie["ranking"]] == ["10001", "10008", "10004", "10005", "10006"]

    # Case 2: Only warehouse 10008 has sufficient stock -> recommends 10008
    ecom_only_stock = {
        "SKU-1": {
            "branches": {
                "10001": {"branch_name": "21TD", "stock": 1},
                "10004": {"branch_name": "46NLB", "stock": 0},
                "10005": {"branch_name": "17MCT", "stock": 0},
                "10006": {"branch_name": "303NVT", "stock": 0},
                "10008": {"branch_name": "Kho Tổng / Ecom", "stock": 8},
            }
        },
        "SKU-2": {
            "branches": {
                "10001": {"branch_name": "21TD", "stock": 0},
                "10004": {"branch_name": "46NLB", "stock": 0},
                "10005": {"branch_name": "17MCT", "stock": 0},
                "10006": {"branch_name": "303NVT", "stock": 0},
                "10008": {"branch_name": "Kho Tổng / Ecom", "stock": 5},
            }
        },
    }

    with patch.object(service, "get_inventory_by_skus", new=AsyncMock(return_value=ecom_only_stock)):
        res_ecom = await service.recommend_best_store_for_order(items)

    assert res_ecom["recommended_store"] == "10008"
    assert res_ecom["fulfilled_items_count"] == 2
    assert res_ecom["missing_items"] == []


@pytest.mark.asyncio
async def test_arito_recommend_best_store_10008_from_postgresql_store_inventories():
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.inventory import StoreInventory
    from app.models.product import Product
    from app.models.store import Store

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with session_local() as db:
            st1 = Store(id="st-10001", code="10001", name="21TD", is_active=True)
            st8 = Store(id="st-10008", code="10008", name="Kho Ecom", is_active=True)
            prod = Product(id="p-1", sku="SKU-ECOM", name="Online SKU", base_price=50000.0, is_active=True)
            db.add_all([st1, st8, prod])
            await db.flush()
            db.add_all([
                StoreInventory(
                    store_id=st1.id,
                    product_id=prod.id,
                    sku="SKU-ECOM",
                    total_stock=0.0,
                    reserved_stock=0.0,
                    available_stock=0.0,
                    safety_stock=2.0,
                ),
                StoreInventory(
                    store_id=st8.id,
                    product_id=prod.id,
                    sku="SKU-ECOM",
                    total_stock=12.0,
                    reserved_stock=0.0,
                    available_stock=10.0,
                    safety_stock=2.0,
                ),
            ])
            await db.commit()

            svc = AritoInventoryService(session_factory=session_local)
            rec = await svc.recommend_best_store_for_order([{"sku": "SKU-ECOM", "quantity": 3}], db=db)
            assert rec["recommended_store"] == "10008"
            assert rec["stock_details"]["SKU-ECOM"]["branches"]["10008"]["stock"] == 12.0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_arito_service_uses_net_total_minus_reserved_stock():
    """Level 1 Thực - Giữ: get_inventory_by_skus exposes total/reserved/net and recommendation uses Thực − Giữ."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.core.database import Base
    from app.models.inventory import StoreInventory
    from app.models.product import Product
    from app.models.store import Store

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with session_local() as db:
            st1 = Store(id="st-n1", code="10001", name="21TD", is_active=True)
            st4 = Store(id="st-n4", code="10004", name="46HP", is_active=True)
            prod = Product(id="p-net-1", sku="SKU-NET-1", name="Oil 750ml", base_price=215000.0, is_active=True)
            db.add_all([st1, st4, prod])
            await db.flush()
            # 10001 has higher total (5) than 10004 (4), but 3 reserved -> net = 2 < 4 needed
            db.add_all([
                StoreInventory(
                    store_id=st1.id,
                    product_id=prod.id,
                    sku="SKU-NET-1",
                    total_stock=5.0,
                    reserved_stock=3.0,
                    available_stock=0.0,
                    safety_stock=2.0,
                ),
                StoreInventory(
                    store_id=st4.id,
                    product_id=prod.id,
                    sku="SKU-NET-1",
                    total_stock=4.0,
                    reserved_stock=0.0,
                    available_stock=2.0,
                    safety_stock=2.0,
                ),
            ])
            await db.commit()

            svc = AritoInventoryService(session_factory=session_local)
            inv = await svc.get_inventory_by_skus(["SKU-NET-1"], db=db)
            b1 = inv["SKU-NET-1"]["branches"]["10001"]
            assert b1["total_stock"] == 5.0
            assert b1["reserved_stock"] == 3.0
            assert b1["stock"] == 2.0
            assert b1["safety_stock"] == 2.0
            assert b1["available_stock"] == 0.0
            assert inv["SKU-NET-1"]["raw_location_details"]["10001"]["total_stock"] == 5.0
            assert inv["SKU-NET-1"]["raw_location_details"]["10001"]["reserved_stock"] == 3.0
            assert inv["SKU-NET-1"]["raw_location_details"]["10001"]["stock"] == 2.0
            assert inv["SKU-NET-1"]["total_stock_all_branches"] == 6.0

            rec = await svc.recommend_best_store_for_order([{"sku": "SKU-NET-1", "quantity": 4}], db=db)
            assert rec["recommended_store"] == "10004"
            assert rec["fulfilled_items_count"] == 1
    finally:
        await engine.dispose()

