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
    ShopeeMartHTTPError,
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

    # Empty order_status fails closed to not_ready
    action, pkgs, _ = evaluate_shopee_order_ship_readiness({"order_status": ""})
    assert action == "not_ready" and pkgs == []

    # READY_TO_SHIP with failed/invalid package logistics MUST return not_ready (NEVER already_shipped)
    for bad_lstat in ("LOGISTICS_INVALID", "LOGISTICS_PICKUP_FAILED", "LOGISTICS_REQUEST_CANCELED"):
        action, pkgs, _ = evaluate_shopee_order_ship_readiness(
            {
                "order_status": "READY_TO_SHIP",
                "package_list": [{"package_number": "OFG401", "logistics_status": bad_lstat}],
            }
        )
        assert action == "not_ready" and pkgs == []

    # Multi-package split order missing package_number fails closed
    action, pkgs, _ = evaluate_shopee_order_ship_readiness(
        {
            "order_status": "READY_TO_SHIP",
            "package_list": [
                {"package_number": "OFG501", "logistics_status": "LOGISTICS_REQUEST_CREATED"},
                {"package_number": "", "logistics_status": "LOGISTICS_NOT_START"},
            ],
        }
    )
    assert action == "not_ready" and pkgs == []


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


@pytest.mark.asyncio
async def test_client_ship_order_pickup_dropoff_fallback_slug_validation_and_real_http_retry():
    client = ShopeeMartClient()

    # 1. Dual pickup+dropoff carrier where pickup has no time slots -> falls back cleanly to dropoff
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(
                return_value={
                    "response": {
                        "info_needed": {"pickup": ["address_id", "pickup_time_id"], "dropoff": []},
                        "pickup": {"address_list": [{"address_id": 123, "time_slot_list": []}]},
                        "dropoff": {},
                    }
                }
            ),
        ),
        patch.object(client, "call_api", AsyncMock(return_value={"error": "", "response": {}})) as mock_fb,
    ):
        await client.ship_order(order_sn="261221DUAL1", shop_id="1925850293")
        mock_fb.assert_awaited_once_with(
            method="POST",
            path="/api/v2/logistics/ship_order",
            shop_id="1925850293",
            body={"order_sn": "261221DUAL1", "dropoff": {}},
        )

    # 2. info_needed with pickup=None and dropoff=[] -> uses dropoff (never sends pickup:{})
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(return_value={"response": {"info_needed": {"pickup": None, "dropoff": []}, "dropoff": {}}}),
        ),
        patch.object(client, "call_api", AsyncMock(return_value={"error": "", "response": {}})) as mock_none_p,
    ):
        await client.ship_order(order_sn="261221NONEP", shop_id="1925850293")
        mock_none_p.assert_awaited_once_with(
            method="POST",
            path="/api/v2/logistics/ship_order",
            shop_id="1925850293",
            body={"order_sn": "261221NONEP", "dropoff": {}},
        )

    # 3. Required dropoff.slug with empty slug_list -> blocks before POST
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(
                return_value={
                    "response": {
                        "info_needed": {"dropoff": ["slug"]},
                        "dropoff": {"slug_list": []},
                    }
                }
            ),
        ),
        patch.object(client, "call_api", AsyncMock()) as mock_no_slug,
    ):
        with pytest.raises(ShopeeMartShipPrecheckError) as slug_exc:
            await client.ship_order(order_sn="261221NOSLUG", shop_id="1925850293")
        assert slug_exc.value.reason_code == "invalid_param"
        mock_no_slug.assert_not_awaited()

    # 4. Real call_api ShopeeMartHTTPError(503) & wrapped empty-msg ReadTimeout ARE recognized as transient
    assert client._is_transient_ship_error(
        ShopeeMartHTTPError("ShopeeMart API Error 503 [/api/v2/logistics/ship_order]: unavailable", status_code=503)
    ) is True
    assert client._is_transient_ship_error(
        ShopeeMartHTTPError("ShopeeMart HTTP Exception [/api/v2/logistics/ship_order]: ", original_exc=httpx.ReadTimeout(""))
    ) is True
    assert client._is_transient_ship_error(
        ShopeeMartHTTPError("ShopeeMart API Error 400 [/api/v2/logistics/ship_order]: bad param", status_code=400)
    ) is False

    # 5. Split-package transient retry checks specific package_number logistics_status and aborts on CANCELLED
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(return_value={"response": {"info_needed": {"dropoff": []}, "dropoff": {}}}),
        ),
        patch.object(
            client,
            "call_api",
            AsyncMock(
                side_effect=ShopeeMartHTTPError(
                    "ShopeeMart API Error 503 [/api/v2/logistics/ship_order]: upstream", status_code=503
                )
            ),
        ) as mock_pkg_post,
        patch.object(
            client,
            "get_order_detail",
            AsyncMock(
                return_value={
                    "response": {
                        "order_list": [
                            {
                                "order_sn": "261221SPLITRETRY",
                                "order_status": "READY_TO_SHIP",
                                "package_list": [
                                    {"package_number": "OFG-P1", "logistics_status": "LOGISTICS_REQUEST_CREATED"},
                                    {"package_number": "OFG-P2", "logistics_status": "LOGISTICS_NOT_START"},
                                ],
                            }
                        ]
                    }
                }
            ),
        ),
        patch("app.modules.shopeemart.service.asyncio.sleep", AsyncMock()),
    ):
        res_pkg = await client.ship_order(order_sn="261221SPLITRETRY", shop_id="1925850293", package_number="OFG-P1")
        assert res_pkg["message"] == "verified_after_transient_retry"
        assert mock_pkg_post.await_count == 1

    # 6. Adapter split-package loop continues to package 2 if package 1 returns already_shipped
    clear_ship_order_dedup_cache()
    adapter = ShopeeMartChannelAdapter()
    mock_db = AsyncMock()
    with (
        patch.object(
            shopeemart_client,
            "get_order_detail",
            AsyncMock(
                return_value={
                    "response": {
                        "order_list": [
                            {
                                "order_sn": "261221SPLITCONT",
                                "order_status": "READY_TO_SHIP",
                                "package_list": [
                                    {"package_number": "OFG-1", "logistics_status": "LOGISTICS_NOT_START"},
                                    {"package_number": "OFG-2", "logistics_status": "LOGISTICS_NOT_START"},
                                ],
                            }
                        ]
                    }
                }
            ),
        ),
        patch.object(
            shopeemart_client,
            "ship_order",
            AsyncMock(
                side_effect=[
                    ShopeeMartShipPrecheckError("already arranged", reason_code="already_shipped"),
                    {"error": "", "response": {}},
                ]
            ),
        ) as mock_split_ship,
    ):
        ok_cont = await adapter.update_order_status("261221SPLITCONT", "1925850293", UnifiedOrderStatus.READY, mock_db)
        assert ok_cont is True
        assert mock_split_ship.await_count == 2
    clear_ship_order_dedup_cache()


@pytest.mark.asyncio
async def test_round2_shopeemart_single_pkg_retry_typed_errors_instant_pickup_and_retry_ship_cache():
    client = ShopeeMartClient()

    # 1. Single-package (package_number=None) retry when Shopee still reports order_status=READY_TO_SHIP
    #    but package_list[0].logistics_status=LOGISTICS_REQUEST_CREATED -> MUST NOT send 2nd POST!
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(return_value={"response": {"info_needed": {"dropoff": []}, "dropoff": {}}}),
        ),
        patch.object(client, "call_api", AsyncMock(side_effect=httpx.ReadTimeout("timed out"))) as mock_single_post,
        patch.object(
            client,
            "get_order_detail",
            AsyncMock(
                return_value={
                    "response": {
                        "order_list": [
                            {
                                "order_sn": "261221SINGLEPKG1",
                                "order_status": "READY_TO_SHIP",
                                "package_list": [
                                    {"package_number": "OFG-SINGLE", "logistics_status": "LOGISTICS_REQUEST_CREATED"}
                                ],
                            }
                        ]
                    }
                }
            ),
        ),
        patch("app.modules.shopeemart.service.asyncio.sleep", AsyncMock()),
    ):
        res_single = await client.ship_order(order_sn="261221SINGLEPKG1", shop_id="1925850293")
        assert res_single["message"] == "verified_after_transient_retry"
        assert mock_single_post.await_count == 1

    # 2. Strict typed error classification: permanent APIError mentioning "timeout" & non-transient InvalidURL are NOT transient!
    assert client._is_transient_ship_error(
        ShopeeMartAPIError("ShopeeMart Error [error_param]: pickup_time_id timeout", error_code="error_param")
    ) is False
    assert client._is_transient_ship_error(
        ShopeeMartHTTPError("ShopeeMart HTTP Exception [/api/v2/logistics/ship_order]: bad url", original_exc=httpx.InvalidURL("bad"))
    ) is False

    # 3. Shopee Instant: info_needed={"pickup": ["address_id"]} chooses pickup_address over slot-bearing non-pickup
    #    and does NOT attach an unsolicited pickup_time_id
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(
                return_value={
                    "response": {
                        "info_needed": {"pickup": ["address_id"]},
                        "pickup": {
                            "address_list": [
                                {"address_id": 100, "address_flag": [], "time_slot_list": [{"pickup_time_id": "T_UNUSED"}]},
                                {"address_id": 200, "address_flag": ["pickup_address"], "time_slot_list": [{"pickup_time_id": "T_INSTANT"}]},
                            ]
                        },
                    }
                }
            ),
        ),
        patch.object(client, "call_api", AsyncMock(return_value={"error": "", "response": {}})) as mock_instant,
    ):
        await client.ship_order(order_sn="261221INSTANT1", shop_id="1925850293")
        mock_instant.assert_awaited_once_with(
            method="POST",
            path="/api/v2/logistics/ship_order",
            shop_id="1925850293",
            body={"order_sn": "261221INSTANT1", "pickup": {"address_id": 200}},
        )

    # 4. Null shipping objects when configured MUST raise precheck error instead of blindly sending dropoff:{}
    with (
        patch.object(type(client), "is_configured", new_callable=PropertyMock, return_value=True),
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(return_value={"response": {"info_needed": {}, "pickup": None, "dropoff": None, "non_integrated": None}}),
        ),
        patch.object(client, "call_api", AsyncMock()) as mock_null_obj,
    ):
        with pytest.raises(ShopeeMartShipPrecheckError) as null_exc:
            await client.ship_order(order_sn="261221NULLOBJ", shop_id="1925850293")
        assert null_exc.value.reason_code == "invalid_param"
        mock_null_obj.assert_not_awaited()

    # 5. RETRY_SHIP webhook invalidates recently-shipped dedup cache so re-arrangement calls get_order_detail() & ship_order()
    from app.modules.shopeemart.adapter import _mark_recently_shipped, _is_recently_shipped
    clear_ship_order_dedup_cache()
    _mark_recently_shipped("261221RETRYWH")
    assert _is_recently_shipped("261221RETRYWH") is True
    adapter = ShopeeMartChannelAdapter()
    mock_db = AsyncMock()
    with (
        patch.object(
            shopeemart_client,
            "get_order_detail",
            AsyncMock(return_value={"response": {"order_list": []}}),
        ),
        patch("app.modules.shopeemart.adapter.channel_service.is_feature_enabled", AsyncMock(return_value=True)),
        patch(
            "app.modules.shopeemart.adapter.OrderService.create_or_get_inbound_order",
            AsyncMock(return_value=(AsyncMock(id="ord-1", channel_order_id="261221RETRYWH", order_code="SM-1", status=UnifiedOrderStatus.ACCEPTED, raw_payload={}), False)),
        ),
    ):
        import json
        await adapter.handle_order_webhook(
            headers={},
            raw_body=json.dumps({"data": {"ordersn": "261221RETRYWH", "status": "RETRY_SHIP"}, "shop_id": "1925850293"}).encode("utf-8"),
            db=mock_db,
        )
    assert _is_recently_shipped("261221RETRYWH") is False
    clear_ship_order_dedup_cache()


@pytest.mark.asyncio
async def test_round3_shopeemart_get_retry_split_recovery_unknown_info_needed_and_retry_metrics():
    from unittest.mock import MagicMock

    client = ShopeeMartClient()

    # 1. call_api() retries idempotent GET once on HTTP 503 and RemoteProtocolError
    resp_503 = MagicMock(status_code=503, text="Service Unavailable")
    resp_503.json.return_value = {"message": "upstream 503"}
    resp_ok = MagicMock(status_code=200, text='{"error":"","response":{"ok":true}}')
    resp_ok.json.return_value = {"error": "", "response": {"ok": True}}
    fake_http = MagicMock()
    fake_http.request = AsyncMock(side_effect=[resp_503, resp_ok])
    with (
        patch.object(type(client), "is_configured", new_callable=PropertyMock, return_value=True),
        patch.object(client, "resolve_shop_and_token", AsyncMock(return_value=("1925850293", "tok-1"))),
        patch.object(client, "_get_http_client", return_value=fake_http),
        patch("app.modules.shopeemart.service.asyncio.sleep", AsyncMock()),
    ):
        res_get = await client.call_api("GET", "/api/v2/order/get_order_detail", shop_id="1925850293", params={"order_sn_list": "O1"})
        assert res_get["response"]["ok"] is True
        assert fake_http.request.await_count == 2

    fake_http_rp = MagicMock()
    fake_http_rp.request = AsyncMock(side_effect=[httpx.RemoteProtocolError("peer closed"), resp_ok])
    with (
        patch.object(type(client), "is_configured", new_callable=PropertyMock, return_value=True),
        patch.object(client, "resolve_shop_and_token", AsyncMock(return_value=("1925850293", "tok-1"))),
        patch.object(client, "_get_http_client", return_value=fake_http_rp),
        patch("app.modules.shopeemart.service.asyncio.sleep", AsyncMock()),
    ):
        res_rp = await client.call_api("GET", "/api/v2/logistics/get_shipping_parameter", shop_id="1925850293", params={"order_sn": "O1"})
        assert res_rp["response"]["ok"] is True
        assert fake_http_rp.request.await_count == 2

    # 2. Retry receiving package_already_shipped after attempt-1 timeout records SUCCEEDED (not failed!)
    client_m = ShopeeMartClient()
    with (
        patch.object(
            client_m,
            "get_shipping_parameter",
            AsyncMock(return_value={"response": {"info_needed": {"dropoff": []}, "dropoff": {}}}),
        ),
        patch.object(
            client_m,
            "get_order_detail",
            AsyncMock(return_value={"response": {"order_list": [{"order_sn": "261221R3LAG", "order_status": "READY_TO_SHIP"}]}}),
        ),
        patch.object(
            client_m,
            "call_api",
            AsyncMock(
                side_effect=[
                    httpx.ReadTimeout("timeout 1"),
                    ShopeeMartAPIError("ShopeeMart Error [logistics.package_already_shipped]: already shipped", error_code="logistics.package_already_shipped"),
                ]
            ),
        ),
        patch("app.modules.shopeemart.service.asyncio.sleep", AsyncMock()),
    ):
        res_lag = await client_m.ship_order(order_sn="261221R3LAG", shop_id="1925850293")
        assert res_lag["message"] == "verified_already_shipped_on_retry"
    m = client_m.get_ship_order_metrics()
    assert m["succeeded"] == 1 and m["failed"] == 0 and m["success_rate_pct"] == 100.0

    # 3. Retry where get_order_detail() fails twice MUST NOT fire a blind 2nd POST
    client_no_blind = ShopeeMartClient()
    with (
        patch.object(
            client_no_blind,
            "get_shipping_parameter",
            AsyncMock(return_value={"response": {"info_needed": {"dropoff": []}, "dropoff": {}}}),
        ),
        patch.object(client_no_blind, "get_order_detail", AsyncMock(side_effect=httpx.ReadTimeout("detail down"))) as mock_det_fail,
        patch.object(client_no_blind, "call_api", AsyncMock(side_effect=httpx.ReadTimeout("post timeout"))) as mock_post_once,
        patch("app.modules.shopeemart.service.asyncio.sleep", AsyncMock()),
    ):
        with pytest.raises(httpx.ReadTimeout):
            await client_no_blind.ship_order(order_sn="261221NOBLIND", shop_id="1925850293")
        assert mock_post_once.await_count == 1
        assert mock_det_fail.await_count == 2

    # 4. Unknown required info_needed keys fail closed pre-flight
    with (
        patch.object(
            client,
            "get_shipping_parameter",
            AsyncMock(
                return_value={
                    "response": {
                        "info_needed": {"pickup": ["address_id", "custom_carrier_pin"]},
                        "pickup": {"address_list": [{"address_id": 100}]},
                    }
                }
            ),
        ),
        patch.object(client, "call_api", AsyncMock()) as mock_unknown_p,
    ):
        with pytest.raises(ShopeeMartShipPrecheckError) as unk_exc:
            await client.ship_order(order_sn="261221UNK", shop_id="1925850293")
        assert unk_exc.value.reason_code == "invalid_param"
        mock_unknown_p.assert_not_awaited()

    # 5. Adapter ship_order_not_ready_to_ship recovery handles 1-remaining-package split order AND single-package LOGISTICS_REQUEST_CREATED
    clear_ship_order_dedup_cache()
    adapter = ShopeeMartChannelAdapter()
    mock_db = AsyncMock()
    # 5a. Split order with 1 remaining package (OFG-2) where OFG-2 flips to LOGISTICS_REQUEST_CREATED before POST
    with (
        patch.object(
            shopeemart_client,
            "get_order_detail",
            AsyncMock(
                side_effect=[
                    {
                        "response": {
                            "order_list": [
                                {
                                    "order_sn": "261221SPLIT1REM",
                                    "order_status": "READY_TO_SHIP",
                                    "package_list": [
                                        {"package_number": "OFG-1", "logistics_status": "LOGISTICS_REQUEST_CREATED"},
                                        {"package_number": "OFG-2", "logistics_status": "LOGISTICS_NOT_START"},
                                    ],
                                }
                            ]
                        }
                    },
                    {
                        "response": {
                            "order_list": [
                                {
                                    "order_sn": "261221SPLIT1REM",
                                    "order_status": "READY_TO_SHIP",
                                    "package_list": [
                                        {"package_number": "OFG-1", "logistics_status": "LOGISTICS_REQUEST_CREATED"},
                                        {"package_number": "OFG-2", "logistics_status": "LOGISTICS_REQUEST_CREATED"},
                                    ],
                                }
                            ]
                        }
                    },
                ]
            ),
        ),
        patch.object(
            shopeemart_client,
            "ship_order",
            AsyncMock(side_effect=ShopeeMartAPIError("logistics.ship_order_not_ready_to_ship")),
        ),
    ):
        ok_split_1 = await adapter.update_order_status("261221SPLIT1REM", "1925850293", UnifiedOrderStatus.READY, mock_db)
        assert ok_split_1 is True

    # 5b. Single-package order (pkg_no=None) still READY_TO_SHIP but package_list[0]=LOGISTICS_REQUEST_CREATED
    with (
        patch.object(
            shopeemart_client,
            "get_order_detail",
            AsyncMock(
                side_effect=[
                    {
                        "response": {
                            "order_list": [
                                {
                                    "order_sn": "261221SINGLEARR",
                                    "order_status": "READY_TO_SHIP",
                                    "package_list": [{"package_number": "OFG-S1", "logistics_status": "LOGISTICS_NOT_START"}],
                                }
                            ]
                        }
                    },
                    {
                        "response": {
                            "order_list": [
                                {
                                    "order_sn": "261221SINGLEARR",
                                    "order_status": "READY_TO_SHIP",
                                    "package_list": [{"package_number": "OFG-S1", "logistics_status": "LOGISTICS_REQUEST_CREATED"}],
                                }
                            ]
                        }
                    },
                ]
            ),
        ),
        patch.object(
            shopeemart_client,
            "ship_order",
            AsyncMock(side_effect=ShopeeMartAPIError("logistics.ship_order_not_ready_to_ship")),
        ),
    ):
        ok_single_arr = await adapter.update_order_status("261221SINGLEARR", "1925850293", UnifiedOrderStatus.READY, mock_db)
        assert ok_single_arr is True
    clear_ship_order_dedup_cache()
