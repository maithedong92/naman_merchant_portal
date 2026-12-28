"""
Comprehensive test suite for Poppies ERP V2 Kit/SO 4-prefix integration (`281`-`284`)
conforming to Poppies Agent Bridge contract `INQ-20261228-0048`.

Covers:
1. 4-prefix classification (`281` SO, `282` COMBO, `283` GIFT_SET, `284` TRIAL) & 0% legacy Daisy overlap.
2. Defensive payload parsing (`snake_case` + `camelCase`), `Decimal ROUND_HALF_UP`, non-KG `QTY=1`, KG `0.001` kg precision, expiry `to_date`.
3. Component BOM stock calculation (`min(floor(avail / qty))`) with float/Decimal edge cases.
4. `PoppiesClient.get_kits` / `get_kit_by_id` with Fail-Closed 5xx handling & strict SSRF guard on `kit_pull_url_ump`.
5. Strict marketplace block for `281` (`SO`) across Webhook, Pricing Snapshot, Publish Toggle, Channel Push,
   ShopeeMart (sync_menu, sync_inventory, autolist), ShopeeFood, GrabMart, Haravan (`ARITO_DIRECT` & `UMP_POSTGRES`), and Shopee Mall.
6. All 5 webhook events (`KIT_SO_ISSUED`, `KIT_SO_RENEWED`, `KIT_CREATED`, `KIT_UPDATED`, `KIT_SO_SYNC_RETRY`),
   idempotency, out-of-order timestamp protection, and fallback pull.
7. CTTK realtime stock sync preserving virtual Kits and recalculating BOM stock without pushing `281` SO to marketplaces.
8. Order virtual stock reservation, edit delta, cancel release, and delivery consumption expanding `282`/`283`/`284`
   into component SKUs and updating sibling Kits sharing components.
9. Paginated `sync_kits_from_poppies` & `list_local_kits`.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.core.exceptions import ValidationError
from app.models.channel import Channel
from app.models.haravan_inventory import HaravanInventorySyncSetting, HaravanVariantMapping
from app.models.inventory import StoreInventory
from app.models.order import UnifiedOrderStatus
from app.models.product import Category, ChannelProductMapping, Product
from app.models.shopee_mapping import ShopeeItemMapping, ShopeeSyncSetting
from app.models.store import Store, StoreChannelMapping
from app.models.sync_log import WebhookAuditLog
from app.modules.grabmart.adapter import GrabMartChannelAdapter
from app.modules.haravan.inventory_sync_service import HaravanInventorySyncService
from app.modules.shopee.inventory_price_service import ShopeeCatalogPriceStockService
from app.modules.shopeefood.adapter import ShopeeFoodChannelAdapter
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.schemas.order import OrderStatusUpdateSchema
from app.services.channel_registry import channel_registry
from app.services.inventory_service import InventoryService
from app.services.order_service import OrderService
from app.services.poppies_channel_push import (
    apply_channel_governance_to_stock_items,
    propagate_skus_to_external_channel,
)
from app.services.poppies_client import PoppiesClient, PoppiesUpstreamError
from app.services.poppies_kit_service import (
    MARKETPLACE_CANONICAL_CODES,
    classify_kit_prefix,
    compute_kit_component_stock,
    expand_qty_map_for_kits,
    is_kit_expired,
    is_marketplace_blocked_kit,
    is_marketplace_channel,
    parse_kit_payload,
    poppies_kit_service,
    round_vnd_decimal,
)
from app.services.poppies_service import PoppiesMasterDataSyncService


@pytest_asyncio.fixture
async def db_session():
    """Isolated in-memory SQLite async database per test."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await engine.dispose()


def _http_response(status_code: int, json_body=None, url: str = "https://poppies.namanmarket.com/api/v1/ump/kits"):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body if json_body is not None else {}
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            f"HTTP {status_code}",
            request=httpx.Request("GET", url),
            response=httpx.Response(status_code),
        )
    else:
        resp.raise_for_status.return_value = None
    return resp


async def _seed_omnichannel_fixtures(db: AsyncSession):
    """Seed Store 10001, STORE + all 7 marketplace channels, category, and 3 component SKUs."""
    store = Store(id="st-10001", code="10001", name="Thảo Điền", is_active=True)
    cat = Category(id="cat-fresh", code="FRESH", name="Thực phẩm tươi", sequence=1)
    db.add_all([store, cat])

    all_ch_codes = ("STORE",) + MARKETPLACE_CANONICAL_CODES
    channels = {}
    for code in all_ch_codes:
        ch = Channel(
            id=f"ch-{code.lower()}",
            code=code,
            name=f"Channel {code}",
            is_active=True,
            config={"has_partner_pricing": code in ("GRAB", "SHOPEEFOOD", "SHOPEEMART", "SHOPEE")},
        )
        channels[code] = ch
        db.add(ch)
        if code in ("GRAB", "SHOPEEFOOD", "SHOPEEMART"):
            db.add(
                StoreChannelMapping(
                    id=f"scm-{code.lower()}",
                    store_id=store.id,
                    channel_id=ch.id,
                    partner_store_id=f"{code}-10001",
                    is_active=True,
                )
            )

    comp_a = Product(
        id="prod-comp-a",
        sku="290001000001",
        name="Cá hồi Na Uy hộp 500g",
        unit="Hộp",
        base_price=250000.0,
        category_id=cat.id,
        is_active=True,
    )
    comp_b = Product(
        id="prod-comp-b",
        sku="290001000002",
        name="Sốt Teriyaki 250ml",
        unit="Chai",
        base_price=65000.0,
        category_id=cat.id,
        is_active=True,
    )
    comp_kg = Product(
        id="prod-comp-kg",
        sku="290001000003",
        name="Thịt bò Úc cân ký",
        unit="KG",
        base_price=480000.0,
        category_id=cat.id,
        is_active=True,
    )
    db.add_all([comp_a, comp_b, comp_kg])

    inv_a = StoreInventory(
        id="inv-comp-a",
        store_id=store.id,
        product_id=comp_a.id,
        sku=comp_a.sku,
        total_stock=10.0,
        reserved_stock=0.0,
        available_stock=10.0,
        safety_stock=0.0,
        is_out_of_stock=False,
    )
    inv_b = StoreInventory(
        id="inv-comp-b",
        store_id=store.id,
        product_id=comp_b.id,
        sku=comp_b.sku,
        total_stock=10.0,
        reserved_stock=0.0,
        available_stock=10.0,
        safety_stock=0.0,
        is_out_of_stock=False,
    )
    inv_kg = StoreInventory(
        id="inv-comp-kg",
        store_id=store.id,
        product_id=comp_kg.id,
        sku=comp_kg.sku,
        total_stock=2.0,
        reserved_stock=0.0,
        available_stock=2.0,
        safety_stock=0.0,
        is_out_of_stock=False,
    )
    db.add_all([inv_a, inv_b, inv_kg])
    await db.commit()
    return store, channels, {"A": comp_a, "B": comp_b, "KG": comp_kg}


# ---------------------------------------------------------------------------
# 1. Pure Domain Rules: Prefixes, Decimal Rounding, Parsing, BOM Stock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sku,expected",
    [
        ("281000000001", "SO"),
        ("281999999999", "SO"),
        ("282000000001", "COMBO"),
        ("283000000042", "GIFT_SET"),
        ("284000000100", "TRIAL"),
        # Legacy Daisy & normal SKUs -> 0% overlap
        ("280001", None),
        ("280002", None),
        ("280003", None),
        ("280000000001", None),
        ("285000000001", None),
        ("28100001", None),  # wrong length (8 digits)
        ("2810000000001", None),  # wrong length (13 digits)
        ("290001000001", None),
        ("", None),
        (None, None),
    ],
)
def test_classify_kit_prefix_strict_12_digits_no_daisy_overlap(sku, expected):
    assert classify_kit_prefix(sku) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        (12345.5, 12346.0),
        ("12345.5", 12346.0),
        (12345.49, 12345.0),
        (99000, 99000.0),
        (0, 0.0),
        (-500, 0.0),
        ("invalid", 0.0),
        (None, 0.0),
        (True, 0.0),
    ],
)
def test_round_vnd_decimal_half_up(raw, expected):
    assert round_vnd_decimal(raw) == expected


def test_parse_kit_payload_so_non_kg_forces_qty_1_and_blocks_marketplaces():
    raw = {
        "kitId": "281000000123",
        "kitCategory": "SO",
        "kitName": "Xả kho Sữa tươi 1L -30%",
        "salePrice": "34500.5",
        "publishOnMarketplacesDefault": True,  # Even if mis-sent True, SO 281 MUST stay False
        "toDate": "2099-12-31",
        "components": [{"skuCode": "290001000001", "qty": 3, "unit": "Hộp"}],
    }
    parsed = parse_kit_payload(raw)
    assert parsed["kit_id"] == "281000000123"
    assert parsed["kit_category"] == "SO"
    assert parsed["sale_price"] == 34501.0
    assert parsed["publish_on_marketplaces_default"] is False
    assert parsed["components"] == [
        {"sku": "290001000001", "qty": 1.0, "qty_decimal": "1", "is_kg": False, "unit": "Hộp"}
    ]
    assert is_marketplace_blocked_kit("281000000123", "SHOPEEMART") is True
    assert is_marketplace_blocked_kit("281000000123", "GRAB") is True
    assert is_marketplace_blocked_kit("281000000123", "WEB") is True
    assert is_marketplace_blocked_kit("281000000123", "STORE") is False


def test_parse_kit_payload_kg_preserves_0001_precision_and_merges_duplicates():
    raw = {
        "kit_id": "282000000077",
        "kit_category": "COMBO",
        "name": "Combo Steak 0.700kg + Sốt",
        "sale_price": 389900,
        "components": [
            {"sku": "290001000003", "qty": "0.350", "unit": "KG"},
            {"sku": "290001000003", "qty": "0.350", "unit": "KG"},
            {"sku": "290001000002", "qty": 2, "unit": "Chai"},
        ],
    }
    parsed = parse_kit_payload(raw)
    assert parsed["kit_category"] == "COMBO"
    assert parsed["publish_on_marketplaces_default"] is True
    assert len(parsed["components"]) == 2
    by_sku = {c["sku"]: c for c in parsed["components"]}
    assert by_sku["290001000003"]["qty"] == 0.7
    assert by_sku["290001000003"]["is_kg"] is True
    assert by_sku["290001000002"]["qty"] == 2.0


def test_compute_kit_component_stock_multi_and_kg_decimal_boundaries():
    # Multi-component: 1 x A (avail 10), 2 x B (avail 5) -> min(10, 2) = 2
    comps = [{"sku": "A", "qty": 1}, {"sku": "B", "qty": 2}]
    assert compute_kit_component_stock(comps, {"A": 10.0, "B": 5.0}) == 2.0
    # Missing component B -> 0
    assert compute_kit_component_stock(comps, {"A": 10.0}) == 0.0
    # Weighted KG float boundary: 0.3 / 0.1 == 3 (not 2 due to IEEE-754)
    assert compute_kit_component_stock([{"sku": "KG", "qty": 0.1}], {"KG": 0.3}) == 3.0
    # Weighted KG 0.001 precision: 0.350 kg required
    assert compute_kit_component_stock([{"sku": "KG", "qty": 0.350}], {"KG": 1.050}) == 3.0
    assert compute_kit_component_stock([{"sku": "KG", "qty": 0.350}], {"KG": 0.349}) == 0.0
    # Inactive or expired -> 0
    assert compute_kit_component_stock(comps, {"A": 10.0, "B": 10.0}, is_active=False) == 0.0
    assert compute_kit_component_stock(comps, {"A": 10.0, "B": 10.0}, is_expired=True) == 0.0


def test_kit_expiry_vn_date_boundary():
    now_vn_noon = datetime(2026, 12, 28, 5, 0, 0, tzinfo=timezone.utc)  # 12:00 UTC+7
    assert is_kit_expired({"to_date": "2026-12-28"}, now=now_vn_noon) is False
    assert is_kit_expired({"to_date": "2026-12-27"}, now=now_vn_noon) is True
    assert is_marketplace_channel("STORE") is False
    assert is_marketplace_channel("SHOPEEMART") is True
    assert is_marketplace_channel("WEB") is True


# ---------------------------------------------------------------------------
# 2. PoppiesClient: get_kits, get_kit_by_id, Fail-Closed & SSRF Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_poppies_client_get_kits_defaults_poppies_and_fail_closed_on_500():
    client = PoppiesClient()
    mock_http = AsyncMock()
    mock_http.get = AsyncMock(
        return_value=_http_response(200, {"success": True, "category": "POPPIES", "total": 1, "items": [{"kit_id": "282000000001"}]})
    )
    client._get_client = MagicMock(return_value=mock_http)

    res = await client.get_kits()
    assert res["total"] == 1
    call_kwargs = mock_http.get.call_args.kwargs
    assert call_kwargs["params"]["category"] == "POPPIES"
    assert call_kwargs["params"]["include_inactive"] == "false"
    assert "X-POS-API-Key" in call_kwargs["headers"]

    # Fail-Closed on 500 (reproducing live Poppies bug on category=ALL)
    mock_http.get = AsyncMock(return_value=_http_response(500, {"detail": "OperationalError"}))
    with pytest.raises(PoppiesUpstreamError) as exc_info:
        await client.get_kits(category="ALL")
    assert exc_info.value.status_code == 500


@pytest.mark.asyncio
async def test_poppies_client_get_kit_by_id_rejects_untrusted_ssrf_pull_url():
    client = PoppiesClient()
    client.base_url = "https://poppies.namanmarket.com/api/v1/pos/master-data"
    client.pricing_base_url = "https://poppies.namanmarket.com/api/v1/pricing"
    client.pos_pricing_base_url = "https://poppies.namanmarket.com/api/v1/pos/pricing"

    called_urls = []

    async def fake_get(url, headers=None, params=None):
        called_urls.append(url)
        return _http_response(200, {"kit_id": "282000000001", "kit_category": "COMBO"})

    mock_http = AsyncMock()
    mock_http.get = AsyncMock(side_effect=fake_get)
    client._get_client = MagicMock(return_value=mock_http)

    # Evil SSRF URL must NEVER be requested
    evil_url = "https://evil.attacker.example/api/v1/ump/kits/282000000001"
    data = await client.get_kit_by_id("282000000001", pull_url=evil_url)
    assert data["kit_id"] == "282000000001"
    assert all("evil.attacker.example" not in u for u in called_urls)
    assert called_urls[0].endswith("/api/v1/ump/kits/282000000001")

    # Relative path `/api/v1/ump/kits/...` resolves safely to trusted Poppies host
    called_urls.clear()
    await client.get_kit_by_id("282000000001", pull_url="/api/v1/ump/kits/282000000001")
    assert called_urls[0].startswith("https://")
    assert called_urls[0].endswith("/api/v1/ump/kits/282000000001")

    # Path traversal rejected
    with pytest.raises(ValueError):
        await client.get_kit_by_id("../etc/passwd")

    # 404 returns None cleanly
    mock_http.get = AsyncMock(return_value=_http_response(404, {"detail": "Not found"}))
    assert await client.get_kit_by_id("281999999999") is None


# ---------------------------------------------------------------------------
# 3. Webhooks (All 5 Events), Idempotency, Out-of-Order & 281 SO Blocking
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_kit_so_issued_and_renewed_strictly_block_all_marketplaces(db_session):
    await _seed_omnichannel_fixtures(db_session)
    svc = PoppiesMasterDataSyncService()

    now_iso = datetime.now(timezone.utc).isoformat()
    future_date = (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()
    renewed_date = (datetime.now(timezone.utc) + timedelta(days=7)).date().isoformat()

    with patch("app.services.poppies_webhook_handler.propagate_skus_to_external_channel", new_callable=AsyncMock) as mock_prop:
        res_issued = await svc.process_price_change_webhook(
            db=db_session,
            event_id_header="evt-so-001",
            payload={
                "event_id": "evt-so-001",
                "event_type": "KIT_SO_ISSUED",
                "timestamp": now_iso,
                "kit_id": "281000000001",
                "kit_category": "SO",
                "to_date": future_date,
                "kit_snapshot": {
                    "kit_id": "281000000001",
                    "kit_category": "SO",
                    "name": "Cá hồi cận date giảm 40%",
                    "sale_price": 150000,
                    "publishOnMarketplacesDefault": False,
                    "to_date": future_date,
                    "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
                },
            },
        )
        assert res_issued["success"] is True
        assert res_issued["kit_id"] == "281000000001"
        assert res_issued["kit_category"] == "SO"
        assert res_issued["marketplace_blocked"] is True
        assert res_issued["external_channel_sync"] == []
        # CRITICAL: 281 SO clearance code MUST NEVER trigger marketplace push!
        mock_prop.assert_not_awaited()

    prod = (await db_session.execute(select(Product).where(Product.sku == "281000000001"))).scalar_one()
    assert prod.is_active is True
    assert prod.base_price == 150000.0
    assert prod.metadata_json["poppies_kit"]["kit_category"] == "SO"
    assert prod.metadata_json["poppies_kit"]["publish_on_marketplaces_default"] is False

    # Every marketplace channel mapping is explicitly disabled, while STORE is NOT disabled
    cpms = (
        await db_session.execute(
            select(ChannelProductMapping, Channel.code)
            .join(Channel, Channel.id == ChannelProductMapping.channel_id)
            .where(ChannelProductMapping.product_id == prod.id)
        )
    ).all()
    by_ch = {code: m for m, code in cpms}
    for mp_code in MARKETPLACE_CANONICAL_CODES:
        assert mp_code in by_ch
        assert by_ch[mp_code].is_enabled is False
        assert by_ch[mp_code].channel_sync_payload["blocked_by_kit_policy"] is True
    assert "STORE" not in by_ch  # Physical STORE remains allowed!

    # Idempotency: duplicate event_id returns duplicate=True
    dup_res = await svc.process_price_change_webhook(
        db=db_session,
        event_id_header="evt-so-001",
        payload={"event_type": "KIT_SO_ISSUED", "kit_id": "281000000001", "timestamp": now_iso},
    )
    assert dup_res["duplicate"] is True
    assert dup_res["processed_count"] == 0

    # KIT_SO_RENEWED updates to_date while keeping marketplaces blocked
    later_iso = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
    with patch("app.services.poppies_webhook_handler.propagate_skus_to_external_channel", new_callable=AsyncMock) as mock_prop:
        res_renew = await svc.process_price_change_webhook(
            db=db_session,
            event_id_header="evt-so-002",
            payload={
                "event_type": "KIT_SO_RENEWED",
                "timestamp": later_iso,
                "kit_id": "281000000001",
                "kit_category": "SO",
                "to_date": renewed_date,
                "kit_snapshot": {"kit_id": "281000000001", "to_date": renewed_date, "sale_price": 140000},
            },
        )
        assert res_renew["success"] is True
        assert res_renew["marketplace_blocked"] is True
        mock_prop.assert_not_awaited()

    await db_session.refresh(prod)
    assert prod.base_price == 140000.0
    assert prod.metadata_json["poppies_kit"]["to_date"] == renewed_date
    # Preserved existing components when renew snapshot omitted them
    assert len(prod.metadata_json["poppies_kit"]["components"]) == 1

    # Out-of-order protection: older timestamp must NOT overwrite newer price/to_date
    older_iso = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    res_old = await svc.process_price_change_webhook(
        db=db_session,
        event_id_header="evt-so-003-stale",
        payload={
            "event_type": "KIT_SO_RENEWED",
            "timestamp": older_iso,
            "kit_id": "281000000001",
            "kit_snapshot": {"kit_id": "281000000001", "to_date": future_date, "sale_price": 199000},
        },
    )
    assert res_old["skipped_out_of_order"] is True
    await db_session.refresh(prod)
    assert prod.base_price == 140000.0


@pytest.mark.asyncio
async def test_webhook_kit_created_updated_and_retry_pull_for_282_283_284(db_session):
    store, _, _ = await _seed_omnichannel_fixtures(db_session)
    svc = PoppiesMasterDataSyncService()

    # 1. KIT_CREATED for 282 (COMBO) with inline snapshot -> calculates BOM stock & propagates to marketplaces
    now_iso = datetime.now(timezone.utc).isoformat()
    with (
        patch("app.services.poppies_webhook_handler.propagate_skus_to_external_channel", new_callable=AsyncMock, return_value=[{"ok": True}]) as mock_prop,
        patch("app.modules.haravan.inventory_sync_service.haravan_inventory_sync_service.schedule_debounced_skus") as mock_hrv,
    ):
        res = await svc.process_price_change_webhook(
            db=db_session,
            event_id_header="evt-combo-001",
            payload={
                "event_type": "KIT_CREATED",
                "timestamp": now_iso,
                "kit_id": "282000000001",
                "kit_category": "COMBO",
                "kit_snapshot": {
                    "kit_id": "282000000001",
                    "kit_category": "COMBO",
                    "name": "Combo Cá hồi + 2 Sốt Teriyaki",
                    "sale_price": 359000,
                    "components": [
                        {"sku": "290001000001", "qty": 1, "unit": "Hộp"},
                        {"sku": "290001000002", "qty": 2, "unit": "Chai"},
                    ],
                },
            },
        )
        assert res["success"] is True
        assert res["marketplace_blocked"] is False
        assert res["stock_updated_stores"] == 1
        assert mock_prop.await_count == 3  # GRAB, SHOPEEFOOD, SHOPEEMART
        mock_hrv.assert_called_once_with(["282000000001"])

    # Verify derived StoreInventory: min(10/1, 10/2) = 5.0
    kit_inv = (
        await db_session.execute(
            select(StoreInventory).where(StoreInventory.store_id == store.id, StoreInventory.sku == "282000000001")
        )
    ).scalar_one()
    assert kit_inv.available_stock == 5.0
    assert kit_inv.is_out_of_stock is False

    # 2. KIT_UPDATED without inline snapshot -> pulls via client.get_kit_by_id using kit_pull_url_ump
    svc.client.get_kit_by_id = AsyncMock(
        return_value={
            "kit_id": "283000000001",
            "kit_category": "GIFT_SET",
            "name": "Giỏ quà Tết 283",
            "sale_price": 599000,
            "components": [
                {"sku": "290001000001", "qty": 1, "unit": "Hộp"},
                {"sku": "290001000003", "qty": 0.5, "unit": "KG"},
            ],
        }
    )
    with patch("app.services.poppies_webhook_handler.propagate_skus_to_external_channel", new_callable=AsyncMock, return_value=[]):
        res_upd = await svc.process_price_change_webhook(
            db=db_session,
            event_id_header="evt-gift-001",
            payload={
                "event_type": "KIT_UPDATED",
                "timestamp": now_iso,
                "kit_id": "283000000001",
                "kit_category": "GIFT_SET",
                "kit_pull_url_ump": "/api/v1/ump/kits/283000000001",
            },
        )
        assert res_upd["success"] is True
        svc.client.get_kit_by_id.assert_awaited_once_with(
            "283000000001", pull_url="/api/v1/ump/kits/283000000001"
        )

    gift_inv = (
        await db_session.execute(
            select(StoreInventory).where(StoreInventory.store_id == store.id, StoreInventory.sku == "283000000001")
        )
    ).scalar_one()
    # min(10/1, 2.0/0.5) = 4.0
    assert gift_inv.available_stock == 4.0

    # 3. KIT_SO_SYNC_RETRY Fail-Closed: upstream error does NOT persist WebhookAuditLog so outbox retries!
    svc.client.get_kit_by_id = AsyncMock(side_effect=PoppiesUpstreamError("Poppies 503", status_code=503))
    with pytest.raises(PoppiesUpstreamError):
        await svc.process_price_change_webhook(
            db=db_session,
            event_id_header="evt-retry-fail-001",
            payload={
                "event_type": "KIT_SO_SYNC_RETRY",
                "timestamp": now_iso,
                "kit_id": "284000000001",
                "kit_category": "TRIAL",
            },
        )
    audit = (
        await db_session.execute(
            select(WebhookAuditLog).where(WebhookAuditLog.idempotency_key == "evt-retry-fail-001")
        )
    ).scalar_one_or_none()
    assert audit is None


# ---------------------------------------------------------------------------
# 4. Strict Marketplace Guards Across Pricing, Channel Push & All 5 Platforms
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_so_281_blocked_across_pricing_toggle_snapshot_push_and_all_adapters(db_session):
    store, channels, _ = await _seed_omnichannel_fixtures(db_session)

    # Seed a 281 SO kit and a 282 COMBO kit
    await poppies_kit_service.upsert_kit_from_snapshot(
        db_session,
        {
            "kit_id": "281000000009",
            "kit_category": "SO",
            "name": "Hàng xả kho 281",
            "sale_price": 99000,
            "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
        },
    )
    await poppies_kit_service.upsert_kit_from_snapshot(
        db_session,
        {
            "kit_id": "282000000009",
            "kit_category": "COMBO",
            "name": "Combo mở bán sàn 282",
            "sale_price": 320000,
            "components": [
                {"sku": "290001000001", "qty": 1, "unit": "Hộp"},
                {"sku": "290001000002", "qty": 2, "unit": "Chai"},
            ],
        },
    )
    await db_session.commit()

    prod_so = (await db_session.execute(select(Product).where(Product.sku == "281000000009"))).scalar_one()
    prod_combo = (await db_session.execute(select(Product).where(Product.sku == "282000000009"))).scalar_one()

    # 4a. toggle_sku_channel_publish blocks turning ON 281 on SHOPEEMART, allows STORE
    svc = PoppiesMasterDataSyncService()
    with pytest.raises(ValidationError):
        await svc.toggle_sku_channel_publish(
            db_session, sku="281000000009", channel_code="SHOPEEMART", is_published=True, sync_to_poppies=False
        )
    store_toggle = await svc.toggle_sku_channel_publish(
        db_session, sku="281000000009", channel_code="STORE", is_published=True, sync_to_poppies=False
    )
    assert store_toggle["is_published"] is True

    # 4b. sync_channel_pricing_snapshot on SHOPEEMART keeps 281 blocked even if Poppies sends a price without exclusion
    svc.client.get_pricing_snapshot = AsyncMock(
        return_value={
            "snapshot_version": "v-test-281",
            "is_channel_active": True,
            "has_partner_pricing": True,
            "prices": {"281000000009": 99000, "282000000009": 325000},
            "exclusions": [],
        }
    )
    await svc.sync_channel_pricing_snapshot(
        db_session, branch_code="10001", channel_code="SHOPEEMART", auto_propagate=False
    )
    so_sm_map = (
        await db_session.execute(
            select(ChannelProductMapping).where(
                ChannelProductMapping.product_id == prod_so.id,
                ChannelProductMapping.channel_id == channels["SHOPEEMART"].id,
            )
        )
    ).scalar_one()
    assert so_sm_map.is_enabled is False

    # 4c. apply_channel_governance_to_stock_items forces 281 -> OOS=True, stock=0, price=None; allows 282
    gov_items = await apply_channel_governance_to_stock_items(
        db_session,
        "GRAB",
        [
            {"sku": "281000000009", "available_stock": 10, "is_out_of_stock": False, "price": 99000},
            {"sku": "282000000009", "available_stock": 5, "is_out_of_stock": False, "price": 320000},
        ],
    )
    by_sku = {i["sku"]: i for i in gov_items}
    assert by_sku["281000000009"]["available_stock"] == 0
    assert by_sku["281000000009"]["is_out_of_stock"] is True
    assert by_sku["281000000009"]["price"] is None
    assert by_sku["282000000009"]["available_stock"] == 5
    assert by_sku["282000000009"]["is_out_of_stock"] is False

    # 4d. ShopeeMart ensure_sku_listed_on_shopee directly blocks 281 SO autolist
    sm_adapter = ShopeeMartChannelAdapter()
    with (
        patch("app.modules.shopeemart.adapter.shopeemart_client.hydrate_from_db", new_callable=AsyncMock),
        patch("app.modules.shopeemart.adapter.channel_service.is_feature_enabled", new_callable=AsyncMock, return_value=True),
        patch.object(type(sm_adapter), "__init__", lambda self: None),
    ):
        with patch("app.modules.shopeemart.adapter.shopeemart_client") as mock_sm_cli:
            mock_sm_cli.hydrate_from_db = AsyncMock()
            mock_sm_cli.is_configured = True
            autolist_res = await sm_adapter.ensure_sku_listed_on_shopee(
                product=prod_so,
                db=db_session,
                outlet_targets=[(store.id, "55555")],
                effective_price=99000.0,
            )
            assert autolist_res == {"skipped": True, "reason": "so_clearance_kit_blocked"}

    # 4e. propagate_skus_to_external_channel never calls ensure_sku_listed_on_shopee for 281
    fake_sm_adapter = MagicMock()
    fake_sm_adapter.channel_code = "SHOPEEMART"
    fake_sm_adapter.ensure_sku_listed_on_shopee = AsyncMock()
    fake_sm_adapter._resolve_shop_item_id = MagicMock(return_value=None)
    fake_sm_adapter.sync_inventory = AsyncMock(
        return_value=MagicMock(success=True, total_synced=1, message="ok")
    )
    prod_so.image_url = "https://cdn.namanmarket.com/so.jpg"
    await db_session.commit()
    with patch.object(channel_registry, "get", return_value=fake_sm_adapter):
        await propagate_skus_to_external_channel(db_session, "SHOPEEMART", ["281000000009"])
    fake_sm_adapter.ensure_sku_listed_on_shopee.assert_not_awaited()
    pushed_items = fake_sm_adapter.sync_inventory.call_args.kwargs["stock_items"]
    assert pushed_items[0]["sku"] == "281000000009"
    assert pushed_items[0]["available_stock"] == 0
    assert pushed_items[0]["is_out_of_stock"] is True

    # 4f. GrabMart & ShopeeFood build_catalog_menu exclude 281 SO completely while keeping 282 COMBO
    gm_adapter = GrabMartChannelAdapter()
    gm_menu = await gm_adapter.build_catalog_menu(store.id, "GRAB-10001", "GRAB-10001", db=db_session)
    gm_sections = gm_menu.get("sections") or []
    gm_cats = gm_menu.get("categories") or [cat for sec in gm_sections for cat in sec.get("categories", [])]
    gm_item_ids = {
        itm["id"]
        for cat in gm_cats
        for sub in cat.get("subCategories", [])
        for itm in sub.get("items", [])
    }
    assert "281000000009" not in gm_item_ids
    assert "282000000009" in gm_item_ids

    sf_adapter = ShopeeFoodChannelAdapter()
    sf_menu = await sf_adapter.build_catalog_menu(store.id, "SHOPEEFOOD-10001", db=db_session)
    sf_sections = sf_menu.get("sections") or []
    sf_cats = sf_menu.get("categories") or [cat for sec in sf_sections for cat in sec.get("categories", [])]
    sf_item_ids = {
        itm["id"]
        for cat in sf_cats
        for itm in cat.get("items", [])
    }
    assert "281000000009" not in sf_item_ids
    assert "282000000009" in sf_item_ids

    # 4g. Haravan sync_catalog & _evaluate_targets (ARITO_DIRECT): blocks 281, computes BOM for 282!
    hrv_setting = HaravanInventorySyncSetting(
        id="default",
        auto_sync_enabled=False,
        stock_source="ARITO_DIRECT",
        location_id=476571,
        location_name="Nam An Market",
        source_store_codes=["10001"],
        batch_size=100,
        interval_seconds=1800,
        full_reconcile_hours=24,
    )
    db_session.add(hrv_setting)
    db_session.add_all([
        HaravanVariantMapping(
            id="hvm-so",
            haravan_variant_id=9001,
            haravan_product_id=8001,
            sku="281000000009",
            product_id=prod_so.id,
            inventory_management="haravan",
            is_published=True,
            sync_eligible=True,
        ),
        HaravanVariantMapping(
            id="hvm-combo",
            haravan_variant_id=9002,
            haravan_product_id=8002,
            sku="282000000009",
            product_id=prod_combo.id,
            inventory_management="haravan",
            is_published=True,
            sync_eligible=True,
        ),
    ])
    await db_session.commit()

    fake_arito = MagicMock()
    # Arito dbo.cttk only has physical component SKUs (NOT virtual kit 282000000009!)
    fake_arito.fetch_stock_by_branches = AsyncMock(
        return_value={("290001000001", "10001"): 8.0, ("290001000002", "10001"): 7.0}
    )
    hrv_svc = HaravanInventorySyncService(client=MagicMock(), arito_client=fake_arito)
    eval_items, _, _ = await hrv_svc._evaluate_targets(db_session, hrv_setting, fetch_live_haravan=False)
    eval_by_sku = {e["sku"]: e for e in eval_items}
    assert eval_by_sku["281000000009"]["target_qty"] == 0
    assert eval_by_sku["281000000009"]["reason"] == "so_clearance_kit_blocked"
    # 282 COMBO: min(floor(8/1), floor(7/2)) = 3 packs directly from Arito component stock!
    assert eval_by_sku["282000000009"]["target_qty"] == 3
    assert eval_by_sku["282000000009"]["reason"] == "ok"

    # 4h. Shopee Mall sync_stock & sync_price: blocks 281, computes BOM for 282!
    sh_setting = ShopeeSyncSetting(
        id="default",
        shop_id="77777",
        warehouse_mode="SINGLE",
        source_store_codes=["10001"],
        stock_source="ARITO_DIRECT",
        auto_stock_sync_enabled=False,
        auto_price_sync_enabled=False,
    )
    db_session.add(sh_setting)
    db_session.add_all([
        ShopeeItemMapping(
            id="sim-so",
            shop_id="77777",
            item_id=1001,
            model_id=0,
            matched_sku="281000000009",
            product_id=prod_so.id,
            item_status="NORMAL",
            current_shopee_stock=5,
            current_shopee_price=120000.0,
            sync_eligible=True,
        ),
        ShopeeItemMapping(
            id="sim-combo",
            shop_id="77777",
            item_id=1002,
            model_id=0,
            matched_sku="282000000009",
            product_id=prod_combo.id,
            item_status="NORMAL",
            current_shopee_stock=0,
            current_shopee_price=300000.0,
            sync_eligible=True,
        ),
    ])
    await db_session.commit()

    fake_sh_client = MagicMock()
    fake_sh_client.hydrate_from_db = AsyncMock()
    fake_sh_client.get_active_shop_id = MagicMock(return_value="77777")
    sh_svc = ShopeeCatalogPriceStockService(client=fake_sh_client, arito_client=fake_arito)
    stock_preview = await sh_svc.sync_stock(db_session, dry_run=True, force_all=True)
    sh_by_sku = {row["sku"]: row for row in stock_preview["preview"]}
    assert sh_by_sku["281000000009"]["target_stock"] == 0
    assert sh_by_sku["281000000009"]["enabled_on_shopee"] is False
    assert sh_by_sku["282000000009"]["target_stock"] == 3
    assert sh_by_sku["282000000009"]["enabled_on_shopee"] is True

    price_preview = await sh_svc.sync_price(db_session, dry_run=True, force_all=True)
    price_skus = {row["sku"] for row in price_preview["preview"]}
    assert "281000000009" not in price_skus
    assert "282000000009" in price_skus


# ---------------------------------------------------------------------------
# 5. CTTK Stock Sync + Order Virtual Stock Expansion & Sibling Kit Recalc
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cttk_sync_preserves_virtual_kits_and_recalculates_from_components(db_session):
    store, _, _ = await _seed_omnichannel_fixtures(db_session)

    # Seed 281 SO and 282 COMBO kits
    await poppies_kit_service.upsert_kit_from_snapshot(
        db_session,
        {
            "kit_id": "281000000050",
            "kit_category": "SO",
            "name": "SO 281",
            "sale_price": 120000,
            "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
        },
    )
    await poppies_kit_service.upsert_kit_from_snapshot(
        db_session,
        {
            "kit_id": "282000000050",
            "kit_category": "COMBO",
            "name": "COMBO 282",
            "sale_price": 350000,
            "components": [
                {"sku": "290001000001", "qty": 1, "unit": "Hộp"},
                {"sku": "290001000002", "qty": 2, "unit": "Chai"},
            ],
        },
    )
    await db_session.commit()

    # Arito CTTK updates physical components ONLY (neither 281 nor 282 appears in dbo.cttk)
    # Component A drops to 6, Component B drops to 4 -> COMBO 282 should drop from 5 -> min(6/1, 4/2) = 2!
    svc = PoppiesMasterDataSyncService()
    with patch(
        "app.services.poppies_service.arito_sql_client.fetch_stock_by_branches",
        new_callable=AsyncMock,
        return_value={
            ("290001000001", "10001"): 6.0,
            ("290001000002", "10001"): 4.0,
            ("290001000003", "10001"): 2.0,
        },
    ), patch.object(svc, "_resolve_arito_stock_error_isolated", new_callable=AsyncMock):
        cttk_res = await svc.sync_stock_cttk_realtime(db_session, store_code="10001")

    assert cttk_res["success"] is True
    assert cttk_res["kit_inventories_updated"] >= 2

    # 282 COMBO updated to 2.0 and included in marketplace availability_changed_skus
    combo_inv = (
        await db_session.execute(
            select(StoreInventory).where(StoreInventory.store_id == store.id, StoreInventory.sku == "282000000050")
        )
    ).scalar_one()
    assert combo_inv.available_stock == 2.0
    assert "282000000050" in cttk_res["availability_changed_skus"]

    # 281 SO updated locally to 6.0 (usable in-store), but MUST NOT be pushed in marketplace availability_changed_skus!
    so_inv = (
        await db_session.execute(
            select(StoreInventory).where(StoreInventory.store_id == store.id, StoreInventory.sku == "281000000050")
        )
    ).scalar_one()
    assert so_inv.available_stock == 6.0
    assert "281000000050" not in cttk_res["availability_changed_skus"]


@pytest.mark.asyncio
async def test_order_lifecycle_expands_kit_components_and_recalculates_sibling_kits(db_session):
    store, _, _ = await _seed_omnichannel_fixtures(db_session)

    # Seed 2 kits sharing component A (`290001000001`):
    # - 282000000010 (COMBO): 1 x A + 2 x B -> initial stock = min(10/1, 10/2) = 5
    # - 283000000010 (GIFT_SET): 1 x A + 0.500 kg x KG -> initial stock = min(10/1, 2.0/0.5) = 4
    await poppies_kit_service.upsert_kit_from_snapshot(
        db_session,
        {
            "kit_id": "282000000010",
            "kit_category": "COMBO",
            "name": "Combo A+2B",
            "sale_price": 360000,
            "components": [
                {"sku": "290001000001", "qty": 1, "unit": "Hộp"},
                {"sku": "290001000002", "qty": 2, "unit": "Chai"},
            ],
        },
    )
    await poppies_kit_service.upsert_kit_from_snapshot(
        db_session,
        {
            "kit_id": "283000000010",
            "kit_category": "GIFT_SET",
            "name": "Gift Set A+0.5kg",
            "sale_price": 490000,
            "components": [
                {"sku": "290001000001", "qty": 1, "unit": "Hộp"},
                {"sku": "290001000003", "qty": 0.5, "unit": "KG"},
            ],
        },
    )
    await db_session.commit()

    # 1. Inbound order arrives for 2 x 282000000010 -> reserves 2 x A + 4 x B on component StoreInventories!
    order, created = await OrderService.create_or_get_inbound_order(
        channel_code="GRAB",
        partner_store_id="GRAB-10001",
        channel_order_id="GM-KIT-ORDER-001",
        order_data={"total_amount": 720000, "subtotal_amount": 720000},
        items_data=[
            {"sku": "282000000010", "item_name": "Combo A+2B", "quantity": 2, "unit_price": 360000, "total_price": 720000}
        ],
        db=db_session,
    )
    assert created is True
    assert order.stock_reservation_status == "RESERVED"
    assert order.raw_payload["_ump_reserved_qty_map"] == {
        "290001000001": 2.0,
        "290001000002": 4.0,
    }

    async def _get_inv(sku_code: str) -> StoreInventory:
        return (
            await db_session.execute(
                select(StoreInventory).where(StoreInventory.store_id == store.id, StoreInventory.sku == sku_code)
            )
        ).scalar_one()

    inv_a = await _get_inv("290001000001")
    inv_b = await _get_inv("290001000002")
    inv_combo = await _get_inv("282000000010")
    inv_gift = await _get_inv("283000000010")
    assert inv_a.reserved_stock == 2.0 and inv_a.available_stock == 8.0
    assert inv_b.reserved_stock == 4.0 and inv_b.available_stock == 6.0
    # Derived COMBO stock recalculated: min(8/1, 6/2) = 3.0!
    assert inv_combo.available_stock == 3.0
    # Sibling GIFT_SET stock stays min(8/1, 2.0/0.5) = 4.0
    assert inv_gift.available_stock == 4.0

    # 2. Second order for 3 x 283000000010 (GIFT_SET) -> reserves 3 x A + 1.5 kg x KG!
    order2, _ = await OrderService.create_or_get_inbound_order(
        channel_code="GRAB",
        partner_store_id="GRAB-10001",
        channel_order_id="GM-KIT-ORDER-002",
        order_data={"total_amount": 1470000, "subtotal_amount": 1470000},
        items_data=[
            {"sku": "283000000010", "item_name": "Gift Set A+0.5kg", "quantity": 3, "unit_price": 490000, "total_price": 1470000}
        ],
        db=db_session,
    )
    assert order2.raw_payload["_ump_reserved_qty_map"] == {
        "290001000001": 3.0,
        "290001000003": 1.5,
    }
    inv_a = await _get_inv("290001000001")
    inv_kg = await _get_inv("290001000003")
    inv_combo = await _get_inv("282000000010")
    inv_gift = await _get_inv("283000000010")
    assert inv_a.reserved_stock == 5.0 and inv_a.available_stock == 5.0
    assert inv_kg.reserved_stock == 1.5 and inv_kg.available_stock == 0.5
    # Sibling GIFT_SET recalculated: min(5/1, 0.5/0.5) = 1.0!
    assert inv_gift.available_stock == 1.0
    # COMBO stays min(5/1, 6/2) = 3.0
    assert inv_combo.available_stock == 3.0

    # 3. Edit order1 from 2 x COMBO down to 1 x COMBO -> releases 1 x A + 2 x B!
    await OrderService.reconcile_edited_inbound_order(
        order_id=order.id,
        order_data={"total_amount": 360000, "subtotal_amount": 360000},
        items_data=[
            {"sku": "282000000010", "item_name": "Combo A+2B", "quantity": 1, "unit_price": 360000, "total_price": 360000}
        ],
        db=db_session,
        changed_by="TEST",
        note="Giảm 1 combo",
    )
    inv_a = await _get_inv("290001000001")
    inv_b = await _get_inv("290001000002")
    inv_combo = await _get_inv("282000000010")
    assert inv_a.reserved_stock == 4.0 and inv_a.available_stock == 6.0
    assert inv_b.reserved_stock == 2.0 and inv_b.available_stock == 8.0
    # COMBO recalculated: min(6/1, 8/2) = 4.0!
    assert inv_combo.available_stock == 4.0

    # 4. Cancel order2 -> releases 3 x A + 1.5 kg x KG -> restores GIFT_SET to 4.0 & COMBO to 4.0!
    await OrderService.update_order_status(
        order_id=order2.id,
        update_data=OrderStatusUpdateSchema(
            new_status=UnifiedOrderStatus.CANCELLED,
            changed_by="CHANNEL_WEBHOOK",
            cancellation_reason="Khách hủy đơn",
            note="Hủy đơn test",
        ),
        db=db_session,
        sync_to_channel=False,
    )
    inv_a = await _get_inv("290001000001")
    inv_kg = await _get_inv("290001000003")
    inv_gift = await _get_inv("283000000010")
    assert inv_a.reserved_stock == 1.0 and inv_a.available_stock == 9.0
    assert inv_kg.reserved_stock == 0.0 and inv_kg.available_stock == 2.0
    assert inv_gift.available_stock == 4.0

    # 5. Deliver order1 -> CONSUMED, releases remaining 1 x A + 2 x B, COMBO returns to 5.0!
    await OrderService.update_order_status(
        order_id=order.id,
        update_data=OrderStatusUpdateSchema(
            new_status=UnifiedOrderStatus.DELIVERED,
            changed_by="CHANNEL_WEBHOOK",
            note="Giao thành công",
        ),
        db=db_session,
        sync_to_channel=False,
    )
    inv_a = await _get_inv("290001000001")
    inv_b = await _get_inv("290001000002")
    inv_combo = await _get_inv("282000000010")
    assert inv_a.reserved_stock == 0.0 and inv_a.available_stock == 10.0
    assert inv_b.reserved_stock == 0.0 and inv_b.available_stock == 10.0
    assert inv_combo.available_stock == 5.0


# ---------------------------------------------------------------------------
# 6. Paginated Pull Sync (`sync_kits_from_poppies`) & `list_local_kits`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paginated_sync_kits_from_poppies_and_list_local_kits(db_session):
    await _seed_omnichannel_fixtures(db_session)
    svc = PoppiesMasterDataSyncService()

    page_1 = {
        "success": True,
        "category": "POPPIES",
        "total": 3,
        "items": [
            {
                "kit_id": "281000000101",
                "kit_category": "SO",
                "name": "SO Clearance 1",
                "sale_price": 80000,
                "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
            },
            {
                "kit_id": "282000000102",
                "kit_category": "COMBO",
                "name": "Combo 2",
                "sale_price": 300000,
                "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
            },
        ],
    }
    page_2 = {
        "success": True,
        "category": "POPPIES",
        "total": 3,
        "items": [
            {
                "kit_id": "284000000103",
                "kit_category": "TRIAL",
                "name": "Trial Pack 3",
                "sale_price": 45000,
                "components": [{"sku": "290001000002", "qty": 1, "unit": "Chai"}],
            }
        ],
    }
    svc.client.get_kits = AsyncMock(side_effect=[page_1, page_2])

    with (
        patch("app.services.poppies_channel_push.propagate_skus_to_external_channel", new_callable=AsyncMock, return_value=[]) as mock_prop,
        patch("app.modules.haravan.inventory_sync_service.haravan_inventory_sync_service.schedule_debounced_skus") as mock_hrv,
    ):
        res = await svc.sync_kits_from_poppies(db_session, category="POPPIES", limit=2, auto_propagate=True)

    assert res["success"] is True
    assert res["synced_count"] == 3
    assert res["created_count"] == 3
    assert res["so_marketplace_blocked_count"] == 1
    assert res["marketplace_eligible_skus"] == ["282000000102", "284000000103"]
    assert mock_prop.await_count == 3
    # Verify 281 SO is NEVER passed to marketplace propagation or Haravan!
    for call in mock_prop.await_args_list:
        assert "281000000101" not in call.kwargs["skus"]
        assert set(call.kwargs["skus"]) == {"282000000102", "284000000103"}
    mock_hrv.assert_called_once_with(["282000000102", "284000000103"])

    # Verify list_local_kits filtering
    all_kits = await svc.list_local_kits(db_session)
    assert all_kits["total"] == 3
    so_only = await svc.list_local_kits(db_session, category="SO")
    assert so_only["total"] == 1
    assert so_only["items"][0]["kit_id"] == "281000000101"
    assert so_only["items"][0]["marketplace_blocked"] is True


@pytest.mark.asyncio
async def test_accidental_preexisting_281_marketplace_listing_gets_deactivated_on_webhook(db_session):
    _, channels, _ = await _seed_omnichannel_fixtures(db_session)
    # Simulate an accidental legacy mapping where 281 was enabled on SHOPEEMART
    prod_so = Product(
        id="prod-281-accidental",
        sku="281000000888",
        name="Accidental SO",
        unit="Gói",
        base_price=50000.0,
        is_active=True,
    )
    db_session.add(prod_so)
    await db_session.flush()
    db_session.add(
        ChannelProductMapping(
            id="cpm-281-accidental",
            product_id=prod_so.id,
            channel_id=channels["SHOPEEMART"].id,
            is_enabled=True,
        )
    )
    await db_session.commit()

    svc = PoppiesMasterDataSyncService()
    with patch(
        "app.services.poppies_webhook_handler.propagate_skus_to_external_channel",
        new_callable=AsyncMock,
        return_value=[{"channel": "SHOPEEMART", "success": True}],
    ) as mock_prop:
        res = await svc.process_price_change_webhook(
            db=db_session,
            event_id_header="evt-so-deactivate-888",
            payload={
                "event_type": "KIT_SO_ISSUED",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "kit_id": "281000000888",
                "kit_category": "SO",
                "kit_snapshot": {
                    "kit_id": "281000000888",
                    "kit_category": "SO",
                    "name": "SO Deactivate",
                    "sale_price": 45000,
                    "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
                },
            },
        )
    assert res["marketplace_blocked"] is True
    assert res["marketplace_deactivated"] is True
    # Must propagate OFF (is_enabled=False -> OOS=0) to clear the accidental listing
    assert mock_prop.await_count == 3


@pytest.mark.asyncio
async def test_haravan_catalog_sync_marks_281_so_ineligible(db_session):
    await _seed_omnichannel_fixtures(db_session)
    await poppies_kit_service.upsert_kit_from_snapshot(
        db_session,
        {
            "kit_id": "281000000777",
            "kit_category": "SO",
            "name": "SO 281 Haravan Test",
            "sale_price": 75000,
            "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
        },
    )
    await db_session.commit()

    fake_hrv_client = MagicMock()
    fake_hrv_client.fetch_products_catalog = AsyncMock(
        return_value=[
            {
                "id": 77701,
                "title": "SO 281 Haravan Test",
                "published_scope": "web",
                "updated_at": "2026-12-28T05:00:00Z",
                "variants": [
                    {
                        "id": 77702,
                        "sku": "281000000777",
                        "title": "Default Title",
                        "inventory_management": "haravan",
                        "inventory_policy": "deny",
                    }
                ],
            }
        ]
    )
    hrv_svc = HaravanInventorySyncService(client=fake_hrv_client, arito_client=MagicMock())
    cat_res = await hrv_svc.sync_catalog_mappings(db_session, full_sync=False)
    assert cat_res["success"] is True
    assert cat_res["variants_eligible"] == 0
    assert cat_res["variants_ineligible"] == 1

    row = (
        await db_session.execute(
            select(HaravanVariantMapping).where(HaravanVariantMapping.haravan_variant_id == 77702)
        )
    ).scalar_one()
    assert row.sync_eligible is False
    assert row.ineligible_reason == "so_clearance_kit_blocked"


@pytest.mark.asyncio
async def test_api_endpoints_kits_list_sync_and_webhook_auth(db_session):
    """Verify HTTP routes `GET /api/v1/pricing/kits`, `POST /api/v1/pricing/kits/sync`, and Kit webhook."""
    from fastapi.testclient import TestClient

    from app.api.deps import get_current_user
    from app.api.v1 import pricing as pricing_api
    from app.core.database import get_db
    from app.main import app
    from app.models.user import User, UserRole

    await _seed_omnichannel_fixtures(db_session)

    async def _override_get_db():
        yield db_session

    fake_admin = User(
        id="usr-kit-admin",
        username="kit_admin",
        email="kit_admin@namanmarket.com",
        hashed_password="x",
        full_name="Kit Admin",
        role=UserRole.SUPER_ADMIN,
        is_active=True,
        is_superuser=True,
    )

    prev_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _override_get_db
    try:
        with (
            patch.object(pricing_api.settings, "POPPIES_WEBHOOK_KEY", "test-kit-webhook-secret"),
            patch("app.services.poppies_webhook_handler.propagate_skus_to_external_channel", new_callable=AsyncMock, return_value=[]),
            patch("app.services.poppies_channel_push.propagate_skus_to_external_channel", new_callable=AsyncMock, return_value=[]),
            patch(
                "app.services.poppies_service.poppies_service.client.get_kits",
                new_callable=AsyncMock,
                return_value={
                    "success": True,
                    "category": "POPPIES",
                    "total": 1,
                    "items": [
                        {
                            "kit_id": "282000000556",
                            "kit_category": "COMBO",
                            "name": "HTTP Sync Combo 282",
                            "sale_price": 299000,
                            "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
                        }
                    ],
                },
            ),
        ):
            client = TestClient(app)

            # 1. Bad webhook key -> 401
            bad_wh = client.post(
                "/api/v1/pricing/webhook/price-changed",
                headers={"X-Poppies-Webhook-Key": "wrong-key"},
                json={"event_type": "KIT_SO_ISSUED", "kit_id": "281000000555"},
            )
            assert bad_wh.status_code == 401

            # 2. Valid webhook KIT_SO_ISSUED -> 200 & blocked on marketplaces
            wh_resp = client.post(
                "/api/v1/pricing/webhook/price-changed",
                headers={"X-Poppies-Webhook-Key": "test-kit-webhook-secret", "X-Event-Id": "evt-http-so-001"},
                json={
                    "event_type": "KIT_SO_ISSUED",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "kit_id": "281000000555",
                    "kit_category": "SO",
                    "kit_snapshot": {
                        "kit_id": "281000000555",
                        "kit_category": "SO",
                        "name": "HTTP Test SO 281",
                        "sale_price": 59000,
                        "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
                    },
                },
            )
            assert wh_resp.status_code == 200
            wh_data = wh_resp.json()["data"]
            assert wh_data["kit_id"] == "281000000555"
            assert wh_data["marketplace_blocked"] is True
            assert wh_data["external_channel_sync"] == []

            # 3. Unauthenticated GET /api/v1/pricing/kits -> 401/403
            unauth_resp = client.get("/api/v1/pricing/kits")
            assert unauth_resp.status_code in (401, 403)

            # 4. Authenticated SUPER_ADMIN GET /api/v1/pricing/kits & POST /api/v1/pricing/kits/sync
            app.dependency_overrides[get_current_user] = lambda: fake_admin
            sync_resp = client.post("/api/v1/pricing/kits/sync?category=POPPIES")
            assert sync_resp.status_code == 200
            sync_data = sync_resp.json()["data"]
            assert sync_data["synced_count"] == 1
            assert sync_data["marketplace_eligible_skus"] == ["282000000556"]

            list_resp = client.get("/api/v1/pricing/kits")
            assert list_resp.status_code == 200
            list_data = list_resp.json()["data"]
            assert list_data["total"] == 2
            by_kid = {k["kit_id"]: k for k in list_data["items"]}
            assert by_kid["281000000555"]["marketplace_blocked"] is True
            assert by_kid["282000000556"]["marketplace_blocked"] is False
    finally:
        app.dependency_overrides = prev_overrides


@pytest.mark.asyncio
async def test_webhook_kit_component_price_changed_multi_kits_cascade(db_session):
    """Verify `KIT_COMPONENT_PRICE_CHANGED` batch cascade pulls affected 28* kits & only propagates 282-284."""
    await _seed_omnichannel_fixtures(db_session)
    svc = PoppiesMasterDataSyncService()

    remote_kits = {
        "281000000901": {
            "kit_id": "281000000901",
            "kit_category": "SO",
            "name": "SO Cascade 281",
            "sale_price": 115000,
            "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
        },
        "282000000902": {
            "kit_id": "282000000902",
            "kit_category": "COMBO",
            "name": "Combo Cascade 282",
            "sale_price": 379000,
            "components": [{"sku": "290001000001", "qty": 1, "unit": "Hộp"}],
        },
    }
    svc.client.get_kit_by_id = AsyncMock(side_effect=lambda kid, pull_url=None: remote_kits[kid])

    with (
        patch("app.services.poppies_webhook_handler.propagate_skus_to_external_channel", new_callable=AsyncMock, return_value=[]) as mock_prop,
        patch("app.modules.haravan.inventory_sync_service.haravan_inventory_sync_service.schedule_debounced_skus") as mock_hrv,
    ):
        res = await svc.process_price_change_webhook(
            db=db_session,
            event_id_header="evt-cascade-001",
            payload={
                "event_type": "KIT_COMPONENT_PRICE_CHANGED",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "affected_skus": ["281000000901", "282000000902"],
            },
        )

    assert res["success"] is True
    assert res["processed_count"] == 2
    assert set(res["kit_ids"]) == {"281000000901", "282000000902"}
    # Only 282 COMBO is pushed to marketplaces; 281 SO is strictly excluded!
    assert mock_prop.await_count == 3
    for call in mock_prop.await_args_list:
        assert call.kwargs["skus"] == ["282000000902"]
    mock_hrv.assert_called_once_with(["282000000902"])



