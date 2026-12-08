"""Tests for ShopeeMart PendingRollback recovery, GrabMart transient retries, and GrabMart category routing."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.exc import PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import StoreInventory
from app.models.product import Category, Product
from app.modules.grabmart.adapter import GrabMartChannelAdapter, _resolve_grab_category
from app.modules.grabmart.service import GrabMartClient
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter


@pytest.mark.asyncio
async def test_shopeemart_handle_order_webhook_recovers_from_pending_rollback():
    """Verify handle_order_webhook rolls back and retries once on PendingRollbackError."""
    adapter = ShopeeMartChannelAdapter()
    fake_db = MagicMock()
    fake_db.rollback = AsyncMock()
    fake_db.commit = AsyncMock()

    fake_order = SimpleNamespace(
        channel_order_id="2612079YVXKBG6",
        order_code="NAM-SM-20261207-VXKBG6-AE86",
        status="ACCEPTED",
        id="uo-1",
    )

    payload_bytes = json.dumps({
        "shop_id": "1925850293",
        "data": {
            "order_sn": "2612079YVXKBG6",
            "status": "READY_TO_SHIP",
            "item_list": [{"model_sku": "290001", "item_name": "Test Item", "model_quantity_purchased": 1, "model_discounted_price": 50000}],
            "total_amount": 50000,
        },
    }).encode("utf-8")

    call_count = 0

    async def _flaky_create(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise PendingRollbackError("stale tx")
        return fake_order, False

    with (
        patch("app.modules.shopeemart.adapter.channel_service.is_feature_enabled", new_callable=AsyncMock, return_value=True),
        patch("app.modules.shopeemart.adapter.OrderService.create_or_get_inbound_order", side_effect=_flaky_create),
    ):
        res = await adapter.handle_order_webhook({}, payload_bytes, fake_db)

    assert res["code"] == 0
    assert res["order_sn"] == "2612079YVXKBG6"
    assert call_count == 2
    fake_db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_shopeemart_poll_recent_orders_commits_per_order():
    """Verify poll_recent_orders commits after each successful order so transactions don't stay open across HTTP calls."""
    adapter = ShopeeMartChannelAdapter()
    mock_db = MagicMock(spec=AsyncSession)
    mock_db.commit = AsyncMock()
    mock_db.rollback = AsyncMock()

    order_entries = [
        {"order_sn": "SN-1", "order_status": "READY_TO_SHIP"},
        {"order_sn": "SN-2", "order_status": "COMPLETED"},
    ]

    with (
        patch("app.modules.shopeemart.adapter.shopeemart_client.hydrate_from_db", new_callable=AsyncMock),
        patch("app.modules.shopeemart.adapter.shopeemart_client._pick_best_shop_id", side_effect=lambda s: s),
        patch("app.modules.shopeemart.adapter.shopeemart_client.get_order_list", new_callable=AsyncMock, return_value={"response": {"order_list": order_entries}}),
        patch.object(adapter, "handle_order_webhook", new_callable=AsyncMock, side_effect=[
            {"code": 0, "created": True},
            {"code": 500, "message": "err"},
        ]),
    ):
        res = await adapter.poll_recent_orders(db=mock_db, shop_id="1925850293", hours_back=24)

    assert res["total_checked"] == 2
    assert res["newly_created"] == 1
    mock_db.commit.assert_awaited_once()
    mock_db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_grabmart_client_retries_transient_connect_error_and_not_http_status():
    """Verify GrabMartClient retries transient ConnectError and immediately surfaces HTTPStatusError."""
    client = GrabMartClient()
    client.client_id = "cid"
    client.client_secret = "csec"
    client._cached_token = "tok"
    client._token_expires_at = 9999999999.0

    ok_resp = MagicMock()
    ok_resp.content = b'{"ok":true}'
    ok_resp.json.return_value = {"ok": True}
    ok_resp.raise_for_status = MagicMock()

    mock_http = MagicMock()
    mock_http.is_closed = False
    mock_http.request = AsyncMock(side_effect=[
        httpx.ConnectError("[Errno -5] No address associated with hostname"),
        ok_resp,
    ])
    client._http_client = mock_http

    with patch("app.modules.grabmart.service.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        res = await client.call_api("PUT", "/partner/v1/menu", body={"test": 1})

    assert res == {"ok": True}
    assert mock_http.request.await_count == 2
    mock_sleep.assert_awaited_once()

    # Non-retryable 409 HTTPStatusError must fail on first attempt
    req = httpx.Request("POST", "https://partner-api.grab.com/partner/v1/merchant/menu/notification")
    resp_409 = httpx.Response(409, text="retry after 60 seconds", request=req)
    mock_http.request = AsyncMock(side_effect=httpx.HTTPStatusError("409", request=req, response=resp_409))

    with (
        patch("app.modules.grabmart.service.asyncio.sleep", new_callable=AsyncMock) as mock_sleep_409,
        pytest.raises(httpx.HTTPStatusError),
    ):
        await client.call_api("POST", "/partner/v1/merchant/menu/notification", body={})

    assert mock_http.request.await_count == 1
    mock_sleep_409.assert_not_awaited()


@pytest.mark.asyncio
async def test_grabmart_category_classification_and_multi_subcategory_builder():
    """Verify expanded GrabMart category mapper handles Poppies codes & POPPIES_MASTER names and allows multiple subcategories per cat_id."""
    # Exact Poppies categories
    assert _resolve_grab_category("DRIED_WINE_RED_ROSE_WHITE_CHAMPAGNE")["sub_name"] == "Rượu vang"
    assert _resolve_grab_category("DRIED_CHILL_CHEESE")["sub_name"] == "Phô mai"
    assert _resolve_grab_category("DRIED_OIL_MIX_OIL_VINEGAR")["sub_name"] == "Dầu ăn, dấm"
    assert _resolve_grab_category("NON_PERSONALCARE")["sub_name"] == "Chăm sóc da mặt"
    # Generic POPPIES_MASTER classified by product name into same parent cat_id but different subcategories!
    rice = _resolve_grab_category("POPPIES_MASTER", "Gạo Nhật Hokkaido 2kg")
    oat = _resolve_grab_category("POPPIES_MASTER", "Yến mạch cán dày Bob's Red Mill")
    assert rice["cat_id"] == oat["cat_id"]
    assert rice["sub_id"] != oat["sub_id"]

    adapter = GrabMartChannelAdapter()
    cat_master = Category(id="cat-m", code="POPPIES_MASTER", name="Poppies", sequence=1)
    p1 = Product(id="p-1", sku="SKU-RICE", name="Gạo Nhật Hokkaido 2kg", base_price=120000, category=cat_master, is_active=True)
    p2 = Product(id="p-2", sku="SKU-OAT", name="Yến mạch cán dày Bob's Red Mill", base_price=95000, category=cat_master, is_active=True)
    inv1 = StoreInventory(store_id="s-1", product_id="p-1", available_stock=10, is_out_of_stock=False)
    inv2 = StoreInventory(store_id="s-1", product_id="p-2", available_stock=10, is_out_of_stock=False)

    mock_result = MagicMock()
    mock_result.all.return_value = [(p1, inv1), (p2, inv2)]
    mock_db = MagicMock()
    mock_db.execute = AsyncMock(return_value=mock_result)

    with patch("app.modules.grabmart.adapter.load_channel_governance_for_products", new_callable=AsyncMock, return_value=(True, True, {})):
        menu = await adapter.build_catalog_menu("s-1", "10001", "10001", mock_db)

    cats = menu["categories"]
    assert len(cats) == 1
    assert len(cats[0]["subCategories"]) == 2
