from unittest.mock import AsyncMock, PropertyMock, patch
import httpx
import pytest

from app.models.order import UnifiedOrderStatus
from app.modules.shopeemart.adapter import (
    ShopeeMartChannelAdapter,
    clear_ship_order_dedup_cache,
    evaluate_shopee_order_ship_readiness,
)
from app.modules.shopeemart.service import (
    ShopeeMartAPIError,
    ShopeeMartClient,
    ShopeeMartShipPrecheckError,
    shopeemart_client,
)


def test_evaluate_shopee_order_ship_readiness_all_states():
    # Already shipped/processed statuses -> skip ship_order idempotently
    for st in ("PROCESSED", "SHIPPED", "TO_CONFIRM_RECEIVE", "COMPLETED"):
        action, pkgs, _ = evaluate_shopee_order_ship_readiness({"order_status": st})
        assert action == "already_shipped"
        assert pkgs == []

    # Non-shippable statuses -> block ship_order
    for st in ("UNPAID", "CANCELLED", "IN_CANCEL", "TO_RETURN"):
        action, pkgs, _ = evaluate_shopee_order_ship_readiness({"order_status": st})
        assert action == "not_ready"
        assert pkgs == []

    # READY_TO_SHIP but package already arranged -> skip ship_order idempotently
    action, pkgs, _ = evaluate_shopee_order_ship_readiness(
        {
            "order_status": "READY_TO_SHIP",
            "package_list": [
                {"package_number": "OFG100", "logistics_status": "LOGISTICS_REQUEST_CREATED"}
            ],
        }
    )
    assert action == "already_shipped"
    assert pkgs == []

    # READY_TO_SHIP single unshipped package -> ship with single-package default (None)
    action, pkgs, _ = evaluate_shopee_order_ship_readiness(
        {
            "order_status": "READY_TO_SHIP",
            "package_list": [
                {"package_number": "OFG101", "logistics_status": "LOGISTICS_NOT_START"}
            ],
        }
    )
    assert action == "ship"
    assert pkgs == [None]

    # Multi-package split order: 1 arranged + 1 unshipped -> ship ONLY unshipped package_number
    action, pkgs, _ = evaluate_shopee_order_ship_readiness(
        {
            "order_status": "READY_TO_SHIP",
            "package_list": [
                {"package_number": "OFG201", "logistics_status": "LOGISTICS_REQUEST_CREATED"},
                {"package_number": "OFG202", "logistics_status": "LOGISTICS_NOT_START"},
            ],
        }
    )
    assert action == "ship"
    assert pkgs == ["OFG202"]

    # RETRY_SHIP with LOGISTICS_PICKUP_FAILED -> allowed to re-arrange shipment
    action, pkgs, _ = evaluate_shopee_order_ship_readiness(
        {
            "order_status": "RETRY_SHIP",
            "package_list": [
                {"package_number": "OFG301", "logistics_status": "LOGISTICS_PICKUP_FAILED"}
            ],
        }
    )
    assert action == "ship"
    assert pkgs == [None]


@pytest.mark.asyncio
async def test_adapter_preflight_blocks_duplicate_unpaid_and_arranged_packages():
    clear_ship_order_dedup_cache()
    adapter = ShopeeMartChannelAdapter()
    mock_db = AsyncMock()

    # 1. Single READY_TO_SHIP order ships once, then rapid duplicate click is deduplicated (0 extra API calls)
    with (
        patch.object(
            shopeemart_client,
            "get_order_detail",
            AsyncMock(
                return_value={
                    "response": {
                        "order_list": [
                            {
                                "order_sn": "261221SHIPOK1",
                                "order_status": "READY_TO_SHIP",
                                "package_list": [
                                    {"package_number": "OFG1", "logistics_status": "LOGISTICS_NOT_START"}
                                ],
                            }
                        ]
                    }
                }
            ),
        ),
        patch.object(shopeemart_client, "ship_order", AsyncMock(return_value={"error": "", "response": {}})) as mock_ship,
    ):
        ok1 = await adapter.update_order_status("261221SHIPOK1", "1925850293", UnifiedOrderStatus.READY, mock_db)
        ok2 = await adapter.update_order_status("261221SHIPOK1", "1925850293", UnifiedOrderStatus.READY, mock_db)
        assert ok1 is True
        assert ok2 is True
        assert mock_ship.await_count == 1

    # 2. Split-package order ships ONLY the unshipped package with explicit package_number
    with (
        patch.object(
            shopeemart_client,
            "get_order_detail",
            AsyncMock(
                return_value={
                    "response": {
                        "order_list": [
                            {
                                "order_sn": "261221SPLIT1",
                                "order_status": "READY_TO_SHIP",
                                "package_list": [
                                    {"package_number": "OFG-A", "logistics_status": "LOGISTICS_PICKUP_DONE"},
                                    {"package_number": "OFG-B", "logistics_status": "LOGISTICS_NOT_START"},
                                ],
                            }
                        ]
                    }
                }
            ),
        ),
        patch.object(shopeemart_client, "ship_order", AsyncMock(return_value={"error": "", "response": {}})) as mock_ship_split,
    ):
        ok_split = await adapter.update_order_status("261221SPLIT1", "1925850293", UnifiedOrderStatus.READY, mock_db)
        assert ok_split is True
        mock_ship_split.assert_awaited_once_with(
            order_sn="261221SPLIT1",
            shop_id="1925850293",
            package_number="OFG-B",
        )

    # 3. Configured live shop where get_order_detail fails -> blocks blind ship_order call
    with (
        patch.object(type(shopeemart_client), "is_configured", new_callable=PropertyMock, return_value=True),
        patch.object(shopeemart_client, "get_order_detail", AsyncMock(side_effect=RuntimeError("API down"))),
        patch.object(shopeemart_client, "ship_order", AsyncMock()) as mock_ship_blocked,
    ):
        ok_blocked = await adapter.update_order_status("261221FAILCHK", "1925850293", UnifiedOrderStatus.READY, mock_db)
        assert ok_blocked is False
        mock_ship_blocked.assert_not_awaited()

    clear_ship_order_dedup_cache()


@pytest.mark.asyncio
async def test_client_ship_order_no_blind_fallback_and_strict_info_needed():
    client = ShopeeMartClient()

    # 1. If get_shipping_parameter fails -> MUST raise ShopeeMartShipPrecheckError and NEVER call POST ship_order
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(side_effect=ShopeeMartAPIError("ShopeeMart Error [logistics.ship_order_not_ready_to_ship]: Not ready")),
        ),
        patch.object(client, "call_api", AsyncMock()) as mock_call,
    ):
        with pytest.raises(ShopeeMartShipPrecheckError) as exc_info:
            await client.ship_order(order_sn="261221NOTREADY", shop_id="1925850293")
        assert exc_info.value.reason_code == "not_ready"
        mock_call.assert_not_awaited()

    # 2. If info_needed requires pickup address_id & pickup_time_id, but time_slot_list is empty -> block before POST
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(
                return_value={
                    "response": {
                        "info_needed": {"pickup": ["address_id", "pickup_time_id"]},
                        "pickup": {"address_list": [{"address_id": 123, "time_slot_list": []}]},
                    }
                }
            ),
        ),
        patch.object(client, "call_api", AsyncMock()) as mock_call2,
    ):
        with pytest.raises(ShopeeMartShipPrecheckError) as exc_info2:
            await client.ship_order(order_sn="261221NOTIME", shop_id="1925850293")
        assert exc_info2.value.reason_code == "invalid_param"
        mock_call2.assert_not_awaited()

    # 3. Valid pickup parameters -> calls POST /api/v2/logistics/ship_order with exact pickup_address & time_slot
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(
                return_value={
                    "response": {
                        "info_needed": {"pickup": ["address_id", "pickup_time_id"]},
                        "pickup": {
                            "address_list": [
                                {"address_id": 100, "address_flag": [], "time_slot_list": [{"pickup_time_id": "T0"}]},
                                {
                                    "address_id": 200,
                                    "address_flag": ["pickup_address"],
                                    "time_slot_list": [{"pickup_time_id": "T1"}],
                                },
                            ]
                        },
                    }
                }
            ),
        ),
        patch.object(client, "call_api", AsyncMock(return_value={"error": "", "response": {}})) as mock_call3,
    ):
        res = await client.ship_order(order_sn="261221GOOD1", shop_id="1925850293", package_number="OFG-99")
        assert res["error"] == ""
        mock_call3.assert_awaited_once_with(
            method="POST",
            path="/api/v2/logistics/ship_order",
            shop_id="1925850293",
            body={
                "order_sn": "261221GOOD1",
                "package_number": "OFG-99",
                "pickup": {"address_id": 200, "pickup_time_id": "T1"},
            },
        )


@pytest.mark.asyncio
async def test_client_ship_order_transient_retry_checks_live_status_and_tracks_metrics():
    client = ShopeeMartClient()

    # Transient timeout on attempt 1 -> before attempt 2, get_order_detail shows PROCESSED -> succeeds without 2nd POST!
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(return_value={"response": {"info_needed": {"dropoff": []}, "dropoff": {}}}),
        ),
        patch.object(client, "call_api", AsyncMock(side_effect=httpx.ReadTimeout("timed out"))) as mock_post,
        patch.object(
            client,
            "get_order_detail",
            AsyncMock(return_value={"response": {"order_list": [{"order_sn": "261221RETRY1", "order_status": "PROCESSED"}]}}),
        ) as mock_det,
        patch("app.modules.shopeemart.service.asyncio.sleep", AsyncMock()),
    ):
        res = await client.ship_order(order_sn="261221RETRY1", shop_id="1925850293")
        assert res["message"] == "verified_after_transient_retry"
        assert mock_post.await_count == 1
        assert mock_det.await_count == 1

    metrics = client.get_ship_order_metrics()
    assert metrics["attempted"] == 1
    assert metrics["succeeded"] == 1
    assert metrics["failed"] == 0
    assert metrics["success_rate_pct"] == 100.0
