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
    service = AritoInventoryService(mongo_uri="mongodb://localhost:27017")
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
