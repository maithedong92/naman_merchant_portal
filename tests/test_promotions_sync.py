from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user
from app.api.v1 import pricing as pricing_api
from app.core.database import Base, get_db, get_optional_db
from app.core.security import hash_password
from app.main import app
from app.models.channel import Channel
from app.models.product import ChannelProductMapping, Product
from app.models.promotion import (
    ChannelPromotionMapping,
    PoppiesPromotion,
    PromotionSyncSetting,
)
from app.models.store import Store, StoreChannelMapping
from app.models.user import User, UserRole
from app.modules.grabmart.service import grabmart_client
from app.modules.shopeemart.service import shopeemart_client
from app.services.poppies_channel_push import load_channel_governance_for_products
from app.services.poppies_client import PoppiesClient, poppies_client
from app.services.promotion_sync_service import (
    clamp_grab_window,
    clamp_shopee_window,
    evaluate_promotion_eligibility,
    promotion_sync_service,
    resolve_item_channel_prices,
)
from app.services.promotion_sync_worker import promotion_sync_worker
from app.web import router as web_router


@pytest_asyncio.fixture
async def promo_db():
    """Isolated in-memory SQLite engine + seeded channels, stores, and products."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as db:
        ch_grab = Channel(code="GRAB", name="GrabMart Express", is_active=True, config={"has_partner_pricing": True})
        ch_shp = Channel(code="SHOPEEMART", name="ShopeeMart", is_active=True, config={"has_partner_pricing": True})
        st_10001 = Store(code="10001", name="Nam An Thảo Điền", is_active=True)
        st_10004 = Store(code="10004", name="Nam An Hưng Phúc", is_active=True)
        db.add_all([ch_grab, ch_shp, st_10001, st_10004])
        await db.flush()

        db.add_all([
            StoreChannelMapping(store_id=st_10001.id, channel_id=ch_grab.id, partner_store_id="5-GRAB-10001", is_active=True),
            StoreChannelMapping(store_id=st_10004.id, channel_id=ch_grab.id, partner_store_id="5-GRAB-10004", is_active=True),
            StoreChannelMapping(store_id=st_10001.id, channel_id=ch_shp.id, partner_store_id="1925850293", is_active=True),
            StoreChannelMapping(store_id=st_10004.id, channel_id=ch_shp.id, partner_store_id="1925852159", is_active=True),
        ])

        p_egg = Product(
            sku="290031441000",
            name="Trứng Gà Sâm Hữu Cơ Kata Farm 6 Quả/Hộp",
            unit="Hộp",
            base_price=109900.0,
            conversion_rate=1.0,
            is_active=True,
            metadata_json={
                "shopee_items_by_shop": {
                    "1925850293": 5622220001,
                    "1925852159": 5622220004,
                }
            },
        )
        p_sauce = Product(
            sku="F115036",
            name="Sốt kem giấm balsamissimo Kuehne 150ml",
            unit="Chai",
            base_price=182900.0,
            conversion_rate=1.0,
            is_active=True,
            metadata_json={
                "shopee_items_by_shop": {
                    "1925850293": 7711110001,
                },
                "shopee_models_by_shop": {
                    "1925850293": [{"model_id": 99001, "model_sku": "F115036"}]
                },
            },
        )
        p_beef = Product(
            sku="290011723000",
            name="Thịt thăn nội bò Úc",
            unit="KG",
            base_price=1599900.0,
            conversion_rate=0.3,
            conversion_rate_source="HARAVAN",
            is_active=True,
            metadata_json={},
        )
        db.add_all([p_egg, p_sauce, p_beef])
        await db.flush()

        db.add_all([
            ChannelProductMapping(product_id=p_egg.id, channel_id=ch_grab.id, is_enabled=True),
            ChannelProductMapping(product_id=p_egg.id, channel_id=ch_shp.id, is_enabled=True),
            ChannelProductMapping(product_id=p_sauce.id, channel_id=ch_grab.id, is_enabled=True),
            ChannelProductMapping(product_id=p_sauce.id, channel_id=ch_shp.id, is_enabled=True),
            ChannelProductMapping(product_id=p_beef.id, channel_id=ch_grab.id, is_enabled=True),
        ])
        await db.commit()

    yield factory
    await engine.dispose()


def _make_user(
    *,
    uid: str = "u-admin",
    username: str = "super_admin_test",
    role: UserRole = UserRole.SUPER_ADMIN,
    is_superuser: bool = True,
    store_id: str | None = None,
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
        store_id=store_id,
    )


def _future_window(days: int = 10):
    now = datetime.now(timezone.utc)
    return (now - timedelta(days=1)).isoformat(), (now + timedelta(days=days)).isoformat()


def _sample_discount_percent_promo(code: str = "KM261130C936", sku: str = "F115036", pct: float = 15.0):
    sa, ea = _future_window(30)
    return {
        "promotion_id": code,
        "code": code,
        "name": "CTKM Sốt kem giấm balsamissimo Kuehne 150ml",
        "description": "Đề xuất mẫu",
        "status": "active",
        "promo_scope": "ITEM",
        "promo_mechanism": "DISCOUNT_PERCENT",
        "is_consumer_promo": True,
        "discount_type": "DISCOUNT_PERCENT",
        "discount_value": pct,
        "discount_cap": None,
        "min_basket_amount": None,
        "quota_total": None,
        "quota_per_user": None,
        "channel_scope": "ALL",
        "channel_codes": ["ALL"],
        "branch_codes": ["10001", "10004"],
        "start_at": sa,
        "end_at": ea,
        "working_hours": None,
        "price_unit_basis": "ERP_BASE_UNIT",
        "items": [
            {
                "sku": sku,
                "product_name": "Sốt kem giấm balsamissimo Kuehne 150ml",
                "unit_name": "CHA",
                "normal_price": 182900.0,
                "promo_price": 155465.0,
                "discount_type": "DISCOUNT_PERCENT",
                "discount_value": pct,
                "conversion_rate": 1.0,
                "channel_normal_price": 182900.0,
                "channel_promo_price": 155465.0,
            }
        ],
        "conditions": {"apply_to_skus": [sku], "min_qty": 0.0, "customer_scope": "ALL"},
        "rewards": {"discount_percent": pct},
        "updated_at": sa,
    }


def _sample_tiered_egg_promo(code: str = "KM2611303975"):
    sa, ea = _future_window(12)
    return {
        "promotion_id": code,
        "code": code,
        "name": "CTKM Trứng Gà Sâm Hữu Cơ Kata Farm 6 Quả/Hộp",
        "status": "active",
        "promo_scope": "ITEM",
        "promo_mechanism": "TIERED_QTY",
        "is_consumer_promo": True,
        "discount_type": "TIERED_QTY",
        "discount_value": 99900.0,
        "channel_scope": "CUSTOM",
        "channel_codes": ["SHOPEE", "GRAB"],
        "branch_codes": ["10001", "10004"],
        "start_at": sa,
        "end_at": ea,
        "working_hours": None,
        "price_unit_basis": "ERP_BASE_UNIT",
        "items": [
            {
                "sku": "290031441000",
                "product_name": "Trứng Gà Sâm Hữu Cơ Kata Farm 6 Quả/Hộp",
                "unit_name": "Hộp",
                "normal_price": 109900.0,
                "promo_price": None,
                "discount_type": "TIERED_QTY",
                "discount_value": 99900.0,
                "conversion_rate": 1.0,
                "channel_normal_price": 109900.0,
                "channel_promo_price": None,
            }
        ],
        "conditions": {"apply_to_skus": ["290031441000"], "min_qty": 1.0, "customer_scope": "ALL"},
        "rewards": {
            "tier_type": "PRICE",
            "tiers": [{"min_qty": 1.0, "tier_type": "PRICE", "value": 99900.0, "fixed_price": 99900.0}],
            "sku_rewards": {
                "290031441000": {
                    "tier_type": "PRICE",
                    "tiers": [{"min_qty": 1.0, "tier_type": "PRICE", "value": 99900.0, "fixed_price": 99900.0}],
                }
            },
            "fixed_price": 99900.0,
        },
        "updated_at": sa,
    }


def test_eligibility_rules_a1_a3_and_price_guardrails():
    """Verify A1/A3 filtering, null promo_price fallback for TIERED_QTY, and fail-closed price guardrails."""
    # 1. Valid DISCOUNT_PERCENT (cr=1.0)
    eligible, reason, items = evaluate_promotion_eligibility(_sample_discount_percent_promo())
    assert eligible is True
    assert reason is None
    assert items[0]["channel_normal_price_vnd"] == 182900
    assert items[0]["channel_promo_price_vnd"] == 155465
    assert items[0]["discount_amount_vnd"] == 27435

    # 2. Valid DISCOUNT_PERCENT on weighed SKU (cr=0.5) using Decimal ROUND_HALF_UP fallback
    weighed_pct = _sample_discount_percent_promo(code="KM_WEIGH_PCT", sku="290011723000", pct=10.0)
    weighed_pct["items"][0].update({
        "normal_price": 129900.0,
        "promo_price": 116910.0,
        "conversion_rate": 0.5,
        "channel_normal_price": 64950.0,
        "channel_promo_price": None,
    })
    el_w, _, it_w = evaluate_promotion_eligibility(weighed_pct)
    assert el_w is True
    assert it_w[0]["channel_normal_price_vnd"] == 64950
    assert it_w[0]["channel_promo_price_vnd"] == 58455

    # 3. Valid TIERED_QTY KM2611303975 (min_qty=1, cr=1, promo_price=None, rewards.fixed_price=99900)
    el_egg, r_egg, it_egg = evaluate_promotion_eligibility(_sample_tiered_egg_promo())
    assert el_egg is True, r_egg
    assert it_egg[0]["channel_normal_price_vnd"] == 109900
    assert it_egg[0]["channel_promo_price_vnd"] == 99900
    assert it_egg[0]["discount_amount_vnd"] == 10000

    # 4. Rule A3: Reject TIERED_QTY with conversion_rate != 1.0
    tiered_weighed = _sample_tiered_egg_promo(code="KM261120C614")
    tiered_weighed["items"][0]["conversion_rate"] = 0.3
    el_a3, r_a3, _ = evaluate_promotion_eligibility(tiered_weighed)
    assert el_a3 is False
    assert "conversion_rate" in (r_a3 or "")

    # 5. Reject TIERED_QTY with min_qty > 1
    tiered_qty2 = _sample_tiered_egg_promo(code="KM_MIN2")
    tiered_qty2["conditions"]["min_qty"] = 2.0
    el_m2, _, _ = evaluate_promotion_eligibility(tiered_qty2)
    assert el_m2 is False

    # 6. Rule A1 exclusions: pending_execution, TIER, SPECIFIC_CUSTOMERS, unsupported discount_type
    pending_p = _sample_discount_percent_promo(code="KM_PEND")
    pending_p["status"] = "pending_execution"
    assert evaluate_promotion_eligibility(pending_p)[0] is False

    tier_p = _sample_discount_percent_promo(code="KM_TIER")
    tier_p["conditions"]["customer_scope"] = "TIER"
    assert evaluate_promotion_eligibility(tier_p)[0] is False

    vip_p = _sample_discount_percent_promo(code="KM_VIP")
    vip_p["conditions"]["customer_scope"] = "SPECIFIC_CUSTOMERS"
    assert evaluate_promotion_eligibility(vip_p)[0] is False

    for unsup in ("BILL_THRESHOLD_PWP", "CATEGORY_DISCOUNT", "BOGO_SAME", "BOGO_DIFF"):
        u_p = _sample_discount_percent_promo(code=f"KM_{unsup}")
        u_p["discount_type"] = unsup
        assert evaluate_promotion_eligibility(u_p)[0] is False

    # 7. Price guardrails (<1000 VND, >85% discount, >= normal price)
    low_item = dict(_sample_discount_percent_promo()["items"][0], channel_normal_price=10000.0, channel_promo_price=500.0)
    _, _, err_low = resolve_item_channel_prices(_sample_discount_percent_promo(), low_item)
    assert "ngưỡng an toàn" in (err_low or "")

    deep_item = dict(_sample_discount_percent_promo()["items"][0], channel_normal_price=100000.0, channel_promo_price=5000.0)
    _, _, err_deep = resolve_item_channel_prices(_sample_discount_percent_promo(), deep_item)
    assert "85%" in (err_deep or "")

    bad_item = dict(_sample_discount_percent_promo()["items"][0], channel_normal_price=100000.0, channel_promo_price=100000.0)
    _, _, err_bad = resolve_item_channel_prices(_sample_discount_percent_promo(), bad_item)
    assert "không hợp lệ" in (err_bad or "")


def test_time_window_clamping_limits():
    """Verify GrabMart (<=59d, >=10m buffer, >=2h) and ShopeeMart (<=179d, >=65m buffer) clamping."""
    now = datetime(2026, 12, 3, 2, 0, 0, tzinfo=timezone.utc)
    past_start = now - timedelta(days=5)
    far_end = datetime(9999, 12, 31, 16, 59, 59, tzinfo=timezone.utc)

    g_start, g_end, g_err = clamp_grab_window(past_start, far_end, now_utc=now)
    assert g_err is None
    assert g_start == now + timedelta(minutes=10)
    assert g_end == g_start + timedelta(days=59)

    s_start, s_end, s_err = clamp_shopee_window(past_start, far_end, now_utc=now)
    assert s_err is None
    assert s_start == int((now + timedelta(minutes=65)).timestamp())
    assert s_end == s_start + 179 * 86400

    # Window shorter than 2h rejected for GrabMart
    short_end = now + timedelta(minutes=90)
    _, _, g_short_err = clamp_grab_window(past_start, short_end, now_utc=now)
    assert g_short_err is not None


@pytest.mark.asyncio
async def test_poppies_client_promotion_methods_and_validation():
    """Verify path-traversal guard and endpoints on PoppiesClient."""
    client = PoppiesClient()
    with pytest.raises(ValueError):
        await client.get_promotion_detail("../secret")
    with pytest.raises(ValueError):
        await client.report_promotion_sync_status(
            "KM/BAD", channel_code="GRAB", branch_code="10001", sync_status="SYNCED"
        )

    mock_http = MagicMock()
    resp_200 = MagicMock(status_code=200)
    resp_200.json.return_value = {"total": 1, "promotions": [_sample_tiered_egg_promo()]}
    mock_http.get = AsyncMock(return_value=resp_200)
    mock_http.post = AsyncMock(return_value=MagicMock(status_code=200, content=b'{"success": true}', json=lambda: {"success": True}))

    with patch.object(client, "_get_client", return_value=mock_http):
        listed = await client.get_promotions(channel_code="GRAB", status="active")
        assert listed["total"] == 1
        cb = await client.report_promotion_sync_status(
            "KM2611303975",
            channel_code="GRAB",
            branch_code="10001",
            sync_status="SYNCED",
            channel_campaign_id="camp-1",
        )
        assert cb["success"] is True


@pytest.mark.asyncio
async def test_pull_dedupes_pagination_and_marks_vanished_promos(promo_db):
    """Pull dedupes duplicate codes across pages and marks vanished promotions via detail lookup."""
    p1 = _sample_tiered_egg_promo(code="KM2611303975")
    p2 = _sample_discount_percent_promo(code="KM261130C936")
    # Seed a previously active promo that vanished from Poppies active page
    async with promo_db() as db:
        db.add(
            PoppiesPromotion(
                promotion_code="KM_OLD_VANISHED",
                name="Vanished Promo",
                status="active",
                discount_type="DISCOUNT_PERCENT",
                is_eligible=True,
            )
        )
        await db.commit()

    async def fake_get_promos(**kwargs):
        if kwargs.get("offset", 0) == 0:
            # 100 entries with duplicate p1 simulating Poppies offset boundary duplicate
            filler = [_sample_discount_percent_promo(code=f"KM_FILL_{i}") for i in range(98)]
            return {"total": 101, "watermark": "wm-1", "promotions": [p1, p1, *filler]}
        return {"total": 101, "watermark": "wm-1", "promotions": [p2, p1]}

    with (
        patch.object(poppies_client, "get_promotions", side_effect=fake_get_promos),
        patch.object(poppies_client, "get_promotion_detail", AsyncMock(return_value=None)),
    ):
        async with promo_db() as db:
            res = await promotion_sync_service.pull_promotions_from_poppies(db, status="active")
            assert res["fetched_raw"] == 102
            assert res["unique_count"] == 100
            assert res["duplicates_removed"] == 2
            assert "KM_OLD_VANISHED" in res["vanished_deactivated"]

            vanished = (
                await db.execute(
                    select(PoppiesPromotion).where(PoppiesPromotion.promotion_code == "KM_OLD_VANISHED")
                )
            ).scalar_one()
            assert vanished.status == "ended"
            assert vanished.is_eligible is False


@pytest.mark.asyncio
async def test_grabmart_dry_run_live_conflict_a2_update_and_stop(promo_db):
    """Verify Dry-Run safety, A2 non-destructive conflict preservation, live net campaign creation, update/failure safety, and stop."""
    async with promo_db() as db:
        p = PoppiesPromotion(
            promotion_code="KM2611303975",
            name="CTKM Trứng Gà Sâm Hữu Cơ Kata Farm",
            status="active",
            discount_type="TIERED_QTY",
            discount_value=99900.0,
            is_consumer_promo=True,
            channel_scope="CUSTOM",
            customer_scope="ALL",
            channel_codes=["SHOPEE", "GRAB"],
            branch_codes=["10001", "10004"],
            start_at=datetime.now(timezone.utc) - timedelta(days=1),
            end_at=datetime.now(timezone.utc) + timedelta(days=15),
            items_json=_sample_tiered_egg_promo()["items"],
            conditions_json=_sample_tiered_egg_promo()["conditions"],
            rewards_json=_sample_tiered_egg_promo()["rewards"],
            payload_hash="hash-v1",
            is_eligible=True,
        )
        db.add(p)
        await db.commit()

    # Mock GrabMart: store 10004 already has a Grab-created overlapping campaign on SKU 290031441000!
    sa_iso = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ea_iso = (datetime.now(timezone.utc) + timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def fake_list_campaigns(mid: str):
        if mid == "5-GRAB-10004":
            return {
                "ongoing": [
                    {
                        "id": "GRAB-OWNED-CAMPAIGN-999",
                        "createdBy": "Grab",
                        "name": "Flash sale Grab",
                        "conditions": {"startTime": sa_iso, "endTime": ea_iso},
                        "discount": {"type": "net", "value": 8000, "scope": {"type": "items", "objectIDs": ["290031441000"]}},
                    }
                ],
                "upcoming": [],
            }
        return {"ongoing": [], "upcoming": []}

    create_mock = AsyncMock(return_value={"id": "UMP-GRAB-CAMP-10001"})
    delete_mock = AsyncMock(return_value={})
    cb_mock = AsyncMock(return_value={"success": True})

    with (
        patch.object(grabmart_client, "list_campaigns", side_effect=fake_list_campaigns),
        patch.object(grabmart_client, "create_campaign", create_mock),
        patch.object(grabmart_client, "delete_campaign", delete_mock),
        patch.object(shopeemart_client, "get_discount_list", AsyncMock(return_value={"response": {"discount_list": [], "more": False}})),
        patch.object(poppies_client, "report_promotion_sync_status", cb_mock),
    ):
        # 1. Dry-Run (default auto_sync_enabled=False): must NEVER create or callback
        async with promo_db() as db:
            dry_res = await promotion_sync_service.sync_promotion(db, "KM2611303975", channel_codes=["GRAB"])
            assert dry_res["dry_run"] is True
            assert create_mock.await_count == 0
            assert delete_mock.await_count == 0
            assert cb_mock.await_count == 0
            statuses = {r["store"]: r["status"] for r in dry_res["results"]}
            assert statuses == {"10001": "DRY_RUN", "10004": "SKIPPED_CONFLICT"}

        # 2. Live sync on GRAB: 10001 creates campaign, 10004 preserves Grab campaign and sends FAILED callback
        async with promo_db() as db:
            live_res = await promotion_sync_service.sync_promotion(
                db, "KM2611303975", dry_run=False, channel_codes=["GRAB"], force=True
            )
            assert create_mock.await_count == 1
            created_payload = create_mock.call_args.args[0]
            assert created_payload["merchantID"] == "5-GRAB-10001"
            assert created_payload["discount"]["type"] == "net"
            assert created_payload["discount"]["value"] == 10000
            assert created_payload["discount"]["scope"]["objectIDs"] == ["290031441000"]
            assert delete_mock.await_count == 0  # Grab campaign was NOT touched!

            # 2 callbacks: 10001 SYNCED, 10004 FAILED (SKIPPED_CONFLICT)
            assert cb_mock.await_count == 2
            cb_by_branch = {c.kwargs["branch_code"]: c.kwargs for c in cb_mock.call_args_list}
            assert cb_by_branch["10001"]["sync_status"] == "SYNCED"
            assert cb_by_branch["10001"]["channel_campaign_id"] == "UMP-GRAB-CAMP-10001"
            assert cb_by_branch["10004"]["sync_status"] == "FAILED"
            assert "SKIPPED_CONFLICT" in cb_by_branch["10004"]["error_message"]

        # 3. Stop promotion: deletes ONLY UMP-owned campaign, never touches GRAB-OWNED-CAMPAIGN-999
        cb_mock.reset_mock()
        async with promo_db() as db:
            stop_res = await promotion_sync_service.stop_promotion_on_channels(
                db, "KM2611303975", target_status="PAUSED"
            )
            assert stop_res["stopped_count"] == 1
            delete_mock.assert_awaited_once_with("UMP-GRAB-CAMP-10001", merchant_id="5-GRAB-10001")
            cb_mock.assert_awaited_once()
            assert cb_mock.call_args.kwargs["sync_status"] == "PAUSED"


@pytest.mark.asyncio
async def test_grabmart_recreate_clears_stale_id_on_create_failure(promo_db):
    """If delete succeeds during ongoing update/recreate and create raises, stale external_campaign_id must stay cleared."""
    async with promo_db() as db:
        p = PoppiesPromotion(
            promotion_code="KM_RECREATE",
            name="CTKM Recreate",
            status="active",
            discount_type="DISCOUNT_PERCENT",
            discount_value=15.0,
            is_consumer_promo=True,
            channel_scope="CUSTOM",
            customer_scope="ALL",
            channel_codes=["GRAB"],
            branch_codes=["10001"],
            start_at=datetime.now(timezone.utc) - timedelta(days=1),
            end_at=datetime.now(timezone.utc) + timedelta(days=10),
            items_json=_sample_discount_percent_promo(code="KM_RECREATE")["items"],
            conditions_json=_sample_discount_percent_promo(code="KM_RECREATE")["conditions"],
            rewards_json={"discount_percent": 15.0},
            payload_hash="new-hash",
            is_eligible=True,
        )
        db.add(p)
        await db.flush()
        db.add(
            ChannelPromotionMapping(
                promotion_id=p.id,
                promotion_code="KM_RECREATE",
                channel_code="GRAB",
                store_code="10001",
                partner_store_id="5-GRAB-10001",
                external_campaign_id="OLD-UMP-ID-1",
                sync_status="SYNCED",
                effective_start_at=datetime.now(timezone.utc) - timedelta(hours=2),
                effective_end_at=datetime.now(timezone.utc) + timedelta(days=5),
                payload_hash="old-hash",
            )
        )
        await db.commit()

    with (
        patch.object(grabmart_client, "list_campaigns", AsyncMock(return_value={"ongoing": [], "upcoming": []})),
        patch.object(grabmart_client, "delete_campaign", AsyncMock(return_value={})),
        patch.object(grabmart_client, "create_campaign", AsyncMock(side_effect=RuntimeError("400 INVALID_PARAMS"))),
        patch.object(poppies_client, "report_promotion_sync_status", AsyncMock(return_value={"success": True})),
    ):
        async with promo_db() as db:
            res = await promotion_sync_service.sync_promotion(db, "KM_RECREATE", dry_run=False, force=True)
            assert res["results"][0]["status"] == "FAILED"
            mapping = (
                await db.execute(
                    select(ChannelPromotionMapping).where(ChannelPromotionMapping.promotion_code == "KM_RECREATE")
                )
            ).scalar_one()
            assert mapping.external_campaign_id is None


@pytest.mark.asyncio
async def test_shopeemart_outlet_sync_conflict_models_and_empty_rollback(promo_db):
    """Verify ShopeeMart outlet conflict preservation, variation models, rollback on item failure, and stop."""
    async with promo_db() as db:
        promo_data = _sample_discount_percent_promo(code="KM261130C936", sku="F115036", pct=15.0)
        p_sauce = PoppiesPromotion(
            promotion_code="KM261130C936",
            name=promo_data["name"],
            status="active",
            discount_type="DISCOUNT_PERCENT",
            discount_value=15.0,
            is_consumer_promo=True,
            channel_scope="ALL",
            customer_scope="ALL",
            channel_codes=["ALL"],
            branch_codes=["10001", "10004"],
            start_at=datetime.now(timezone.utc) - timedelta(days=1),
            end_at=datetime.now(timezone.utc) + timedelta(days=20),
            items_json=promo_data["items"],
            conditions_json=promo_data["conditions"],
            rewards_json=promo_data["rewards"],
            payload_hash="hash-sauce",
            is_eligible=True,
        )
        egg_data = _sample_tiered_egg_promo(code="KM_EGG_ROLLBACK")
        p_egg = PoppiesPromotion(
            promotion_code="KM_EGG_ROLLBACK",
            name=egg_data["name"],
            status="active",
            discount_type="TIERED_QTY",
            discount_value=99900.0,
            is_consumer_promo=True,
            channel_scope="CUSTOM",
            customer_scope="ALL",
            channel_codes=["SHOPEE"],
            branch_codes=["10004"],
            start_at=datetime.now(timezone.utc) - timedelta(days=1),
            end_at=datetime.now(timezone.utc) + timedelta(days=10),
            items_json=egg_data["items"],
            conditions_json=egg_data["conditions"],
            rewards_json=egg_data["rewards"],
            payload_hash="hash-egg",
            is_eligible=True,
        )
        db.add_all([p_sauce, p_egg])
        await db.commit()

    now_ts = int(datetime.now(timezone.utc).timestamp())

    async def fake_get_discount_list(shop_id: str, **kwargs):
        if shop_id == "1925852159":
            return {
                "response": {
                    "discount_list": [
                        {
                            "discount_id": 531778037698837,
                            "discount_name": "Manual Egg Promo",
                            "status": "ongoing",
                            "start_time": now_ts - 3600,
                            "end_time": now_ts + 86400 * 10,
                        }
                    ],
                    "more": False,
                }
            }
        return {"response": {"discount_list": [], "more": False}}

    async def fake_get_discount(shop_id: str, discount_id: int, **kwargs):
        return {"response": {"item_list": [{"item_id": 5622220004}], "more": False}}

    add_disc_mock = AsyncMock(return_value={"error": "", "response": {"discount_id": 8880001}})
    add_item_mock = AsyncMock(return_value={"error": "", "response": {"failure_list": []}})
    del_disc_mock = AsyncMock(return_value={"error": ""})
    end_disc_mock = AsyncMock(return_value={"error": ""})
    cb_mock = AsyncMock(return_value={"success": True})

    with (
        patch.object(shopeemart_client, "hydrate_from_db", AsyncMock()),
        patch.object(shopeemart_client, "get_discount_list", side_effect=fake_get_discount_list),
        patch.object(shopeemart_client, "get_discount", side_effect=fake_get_discount),
        patch.object(shopeemart_client, "add_discount", add_disc_mock),
        patch.object(shopeemart_client, "add_discount_item", add_item_mock),
        patch.object(shopeemart_client, "delete_discount", del_disc_mock),
        patch.object(shopeemart_client, "end_discount", end_disc_mock),
        patch.object(poppies_client, "report_promotion_sync_status", cb_mock),
    ):
        # 1. KM261130C936 on SHOPEEMART: 10001 has model_id=99001 -> SYNCED; 10004 unmapped -> SKIPPED_UNMAPPED
        async with promo_db() as db:
            res = await promotion_sync_service.sync_promotion(
                db, "KM261130C936", dry_run=False, channel_codes=["SHOPEEMART"]
            )
            by_store = {r["store"]: r for r in res["results"]}
            assert by_store["10001"]["status"] == "SYNCED"
            assert by_store["10004"]["status"] == "SKIPPED_UNMAPPED"
            sent_items = add_item_mock.call_args.kwargs["item_list"]
            assert sent_items[0]["item_id"] == 7711110001
            assert sent_items[0]["model_list"] == [{"model_id": 99001, "model_promotion_price": 155465.0}]

        # 2. Stop KM261130C936 on SHOPEEMART -> calls delete/end ONLY on 8880001, never on manual 531778037698837
        async with promo_db() as db:
            stop_res = await promotion_sync_service.stop_promotion_on_channels(
                db, "KM261130C936", target_status="ENDED"
            )
            assert stop_res["stopped_count"] == 1
            assert del_disc_mock.await_count + end_disc_mock.await_count >= 1

        # 3. Conflict preservation: KM_EGG_ROLLBACK on 10004 hits manual 531778037698837 -> SKIPPED_CONFLICT
        add_disc_mock.reset_mock()
        del_disc_mock.reset_mock()
        async with promo_db() as db:
            conf_res = await promotion_sync_service.sync_promotion(
                db, "KM_EGG_ROLLBACK", dry_run=False, channel_codes=["SHOPEEMART"]
            )
            assert conf_res["results"][0]["status"] == "SKIPPED_CONFLICT"
            assert add_disc_mock.await_count == 0
            assert del_disc_mock.await_count == 0  # manual discount untouched!

    # 4. Rollback empty Shopee discount when add_discount_item rejects all items
    add_disc_fail = AsyncMock(return_value={"error": "", "response": {"discount_id": 9990002}})
    add_item_all_fail = AsyncMock(
        return_value={
            "error": "",
            "response": {"failure_list": [{"item_id": 7711110001, "fail_error": "discount.error_price", "fail_message": "Promo price too low"}]},
        }
    )
    del_rollback = AsyncMock(return_value={"error": ""})
    end_rollback = AsyncMock(side_effect=RuntimeError("not started yet"))

    with (
        patch.object(shopeemart_client, "hydrate_from_db", AsyncMock()),
        patch.object(shopeemart_client, "get_discount_list", AsyncMock(return_value={"response": {"discount_list": [], "more": False}})),
        patch.object(shopeemart_client, "add_discount", add_disc_fail),
        patch.object(shopeemart_client, "add_discount_item", add_item_all_fail),
        patch.object(shopeemart_client, "end_discount", end_rollback),
        patch.object(shopeemart_client, "delete_discount", del_rollback),
        patch.object(poppies_client, "report_promotion_sync_status", AsyncMock(return_value={"success": True})),
    ):
        async with promo_db() as db:
            rb_res = await promotion_sync_service.sync_promotion(
                db, "KM261130C936", dry_run=False, channel_codes=["SHOPEEMART"], store_codes=["10001"], force=True
            )
            assert rb_res["results"][0]["status"] == "FAILED"
            del_rollback.assert_awaited_once_with(shop_id="1925850293", discount_id=9990002)


@pytest.mark.asyncio
async def test_promotion_webhooks_idempotency_and_lifecycle(promo_db):
    """Test PROMOTION_ACTIVATED / UPDATED / DEACTIVATED / ENDED webhooks + X-Event-Id idempotency."""
    async def override_get_db():
        async with promo_db() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    promo_payload = _sample_tiered_egg_promo(code="KM_WH_TEST")
    create_mock = AsyncMock(return_value={"id": "UMP-WH-GRAB-1"})
    delete_mock = AsyncMock(return_value={})
    cb_mock = AsyncMock(return_value={"success": True})
    fake_settings = MagicMock(POPPIES_WEBHOOK_KEY="test-wh-secret-123")

    try:
        # Turn auto_sync_enabled=True in DB so webhook exercises live lifecycle end-to-end
        async with promo_db() as db:
            await promotion_sync_service.update_settings(db, auto_sync_enabled=True, updated_by="test")

        with (
            patch.object(pricing_api, "settings", fake_settings),
            patch.object(poppies_client, "get_promotion_detail", AsyncMock(return_value={"success": True, "promotion": promo_payload})),
            patch.object(grabmart_client, "list_campaigns", AsyncMock(return_value={"ongoing": [], "upcoming": []})),
            patch.object(grabmart_client, "create_campaign", create_mock),
            patch.object(grabmart_client, "delete_campaign", delete_mock),
            patch.object(shopeemart_client, "hydrate_from_db", AsyncMock()),
            patch.object(shopeemart_client, "get_discount_list", AsyncMock(return_value={"response": {"discount_list": [], "more": False}})),
            patch.object(shopeemart_client, "add_discount", AsyncMock(return_value={"error": "", "response": {"discount_id": 77701}})),
            patch.object(shopeemart_client, "add_discount_item", AsyncMock(return_value={"error": "", "response": {"failure_list": []}})),
            patch.object(shopeemart_client, "delete_discount", AsyncMock(return_value={"error": ""})),
            patch.object(shopeemart_client, "end_discount", AsyncMock(return_value={"error": ""})),
            patch.object(poppies_client, "report_promotion_sync_status", cb_mock),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                headers = {"X-Poppies-Webhook-Key": "test-wh-secret-123", "X-Event-Id": "evt-promo-act-1"}
                r1 = await ac.post(
                    "/api/v1/pricing/webhook/price-changed",
                    headers=headers,
                    json={
                        "event": "promotion_changed",
                        "event_type": "PROMOTION_ACTIVATED",
                        "promotion_code": "KM_WH_TEST",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    },
                )
                assert r1.status_code == 200
                b1 = r1.json()["data"]
                assert b1["event_type"] == "PROMOTION_ACTIVATED"
                assert b1["action"] == "synced"
                assert create_mock.await_count == 2

                # Duplicate X-Event-Id must be idempotent
                r_dup = await ac.post(
                    "/api/v1/pricing/webhook/price-changed",
                    headers=headers,
                    json={"event": "promotion_changed", "event_type": "PROMOTION_ACTIVATED", "promotion_code": "KM_WH_TEST"},
                )
                assert r_dup.status_code == 200
                assert r_dup.json()["data"]["duplicate"] is True
                assert create_mock.await_count == 2

                # PROMOTION_UPDATED triggers recreate with updated discount value
                updated_promo = _sample_tiered_egg_promo(code="KM_WH_TEST")
                updated_promo["rewards"]["tiers"][0]["fixed_price"] = 94900.0
                updated_promo["rewards"]["sku_rewards"]["290031441000"]["tiers"][0]["fixed_price"] = 94900.0
                updated_promo["rewards"]["fixed_price"] = 94900.0
                with patch.object(poppies_client, "get_promotion_detail", AsyncMock(return_value={"success": True, "promotion": updated_promo})):
                    r_upd = await ac.post(
                        "/api/v1/pricing/webhook/price-changed",
                        headers={"X-Poppies-Webhook-Key": "test-wh-secret-123", "X-Event-Id": "evt-promo-upd-1"},
                        json={"event": "promotion_changed", "event_type": "PROMOTION_UPDATED", "promotion_code": "KM_WH_TEST"},
                    )
                    assert r_upd.status_code == 200
                    assert r_upd.json()["data"]["action"] == "synced"
                    assert delete_mock.await_count == 2  # deleted 2 old Grab campaigns before recreate
                    assert create_mock.await_count == 4

                # PROMOTION_DEACTIVATED webhook stops UMP campaigns with status PAUSED
                paused_promo = {**updated_promo, "status": "paused"}
                with patch.object(poppies_client, "get_promotion_detail", AsyncMock(return_value={"success": True, "promotion": paused_promo})):
                    r_pause = await ac.post(
                        "/api/v1/pricing/webhook/price-changed",
                        headers={"X-Poppies-Webhook-Key": "test-wh-secret-123", "X-Event-Id": "evt-promo-pause-1"},
                        json={
                            "event": "promotion_changed",
                            "event_type": "PROMOTION_DEACTIVATED",
                            "promotion_code": "KM_WH_TEST",
                            "promo_status": "paused",
                        },
                    )
                    assert r_pause.status_code == 200
                    assert r_pause.json()["data"]["action"] == "stopped_paused"
                    assert r_pause.json()["data"]["target_status"] == "PAUSED"

                # Re-activate and verify PROMOTION_ENDED webhook stops UMP campaigns with status ENDED
                with patch.object(poppies_client, "get_promotion_detail", AsyncMock(return_value={"success": True, "promotion": updated_promo})):
                    r_react = await ac.post(
                        "/api/v1/pricing/webhook/price-changed",
                        headers={"X-Poppies-Webhook-Key": "test-wh-secret-123", "X-Event-Id": "evt-promo-react-1"},
                        json={"event": "promotion_changed", "event_type": "PROMOTION_ACTIVATED", "promotion_code": "KM_WH_TEST"},
                    )
                    assert r_react.status_code == 200

                ended_promo = {**updated_promo, "status": "ended"}
                with patch.object(poppies_client, "get_promotion_detail", AsyncMock(return_value={"success": True, "promotion": ended_promo})):
                    r_end = await ac.post(
                        "/api/v1/pricing/webhook/price-changed",
                        headers={"X-Poppies-Webhook-Key": "test-wh-secret-123", "X-Event-Id": "evt-promo-end-1"},
                        json={
                            "event": "promotion_changed",
                            "event_type": "PROMOTION_ENDED",
                            "promotion_code": "KM_WH_TEST",
                            "promo_status": "ended",
                        },
                    )
                    assert r_end.status_code == 200
                    assert r_end.json()["data"]["action"] == "stopped_ended"
                    assert r_end.json()["data"]["target_status"] == "ENDED"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_promotions_api_rbac_and_web_routes(promo_db):
    """Verify RBAC across STAFF, branch STORE_MANAGER, HO STORE_MANAGER, SUPER_ADMIN and /admin/promotions page."""
    async with promo_db() as db:
        st_10001 = (await db.execute(select(Store).where(Store.code == "10001"))).scalar_one()
        st10001_id = str(st_10001.id)
        promo = PoppiesPromotion(
            promotion_code="KM_API_1",
            name="CTKM API Test",
            status="active",
            discount_type="TIERED_QTY",
            discount_value=99900.0,
            is_consumer_promo=True,
            channel_scope="ALL",
            customer_scope="ALL",
            channel_codes=["ALL"],
            branch_codes=["10001", "10004"],
            start_at=datetime.now(timezone.utc) - timedelta(days=1),
            end_at=datetime.now(timezone.utc) + timedelta(days=10),
            items_json=_sample_tiered_egg_promo()["items"],
            conditions_json=_sample_tiered_egg_promo()["conditions"],
            rewards_json=_sample_tiered_egg_promo()["rewards"],
            is_eligible=True,
        )
        db.add(promo)
        await db.flush()
        db.add_all([
            ChannelPromotionMapping(
                promotion_id=promo.id, promotion_code="KM_API_1", channel_code="GRAB",
                store_code="10001", partner_store_id="5-GRAB-10001", sync_status="DRY_RUN", is_dry_run=True
            ),
            ChannelPromotionMapping(
                promotion_id=promo.id, promotion_code="KM_API_1", channel_code="GRAB",
                store_code="10004", partner_store_id="5-GRAB-10004", sync_status="DRY_RUN", is_dry_run=True
            ),
        ])
        await db.commit()

    async def override_get_db():
        async with promo_db() as db:
            yield db

    active_user = {"u": _make_user()}

    async def override_user():
        return active_user["u"]

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_optional_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_user

    try:
        with patch.object(
            web_router,
            "_get_authenticated_web_user",
            AsyncMock(side_effect=lambda *args, **kwargs: active_user["u"]),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                # 0. Unauthenticated web request redirects cleanly to /admin/login
                active_user["u"] = None
                web_anon = await ac.get("/admin/promotions", follow_redirects=False)
                assert web_anon.status_code == 302
                assert web_anon.headers["location"].startswith("/admin/login")

                # 1. STAFF: scoped read (200, only 10001 mappings), mutations blocked (403); Web /admin/promotions renders 200 read-only (promotions.view)
                active_user["u"] = _make_user(uid="u-staff", username="staff1", role=UserRole.STAFF, is_superuser=False, store_id=st10001_id)
                assert (await ac.get("/api/v1/promotions/summary")).status_code == 200
                staff_list = await ac.get("/api/v1/promotions")
                assert staff_list.status_code == 200
                staff_mappings = staff_list.json()["data"]["items"][0]["mappings"]
                assert [m["store_code"] for m in staff_mappings] == ["10001"]
                assert (await ac.put("/api/v1/promotions/settings", json={"auto_sync_enabled": True})).status_code == 403
                assert (await ac.post("/api/v1/promotions/KM_API_1/sync", json={"dry_run": True})).status_code == 403
                web_staff = await ac.get("/admin/promotions", follow_redirects=False)
                assert web_staff.status_code == 200
                assert "Quản Lý Đồng Bộ Khuyến Mãi" in web_staff.text

                # 2. Branch STORE_MANAGER: reads allowed (mappings scoped to 10001), mutations blocked (403)
                active_user["u"] = _make_user(uid="u-bm", username="bm1", role=UserRole.STORE_MANAGER, is_superuser=False, store_id=st10001_id)
                bm_list = await ac.get("/api/v1/promotions")
                assert bm_list.status_code == 200
                bm_mappings = bm_list.json()["data"]["items"][0]["mappings"]
                assert [m["store_code"] for m in bm_mappings] == ["10001"]
                assert (await ac.put("/api/v1/promotions/settings", json={"auto_sync_enabled": True})).status_code == 403
                assert (await ac.post("/api/v1/promotions/KM_API_1/sync", json={"dry_run": True})).status_code == 403
                assert (await ac.get("/admin/promotions")).status_code == 200

                # 3. SUPER_ADMIN / Head-Office Manager: full access
                active_user["u"] = _make_user()
                ho_page = await ac.get("/admin/promotions")
                assert ho_page.status_code == 200
                assert "Quản Lý Đồng Bộ Khuyến Mãi (CTKM)" in ho_page.text

                summary_r = await ac.get("/api/v1/promotions/summary")
                assert summary_r.status_code == 200
                assert summary_r.json()["data"]["settings"]["auto_sync_enabled"] is False

                det_r = await ac.get("/api/v1/promotions/KM_API_1")
                assert det_r.status_code == 200
                assert det_r.json()["data"]["resolved_items"][0]["channel_promo_price_vnd"] == 99900

                upd_set = await ac.put("/api/v1/promotions/settings", json={"auto_sync_enabled": True})
                assert upd_set.status_code == 200
                assert upd_set.json()["data"]["auto_sync_enabled"] is True

                # 4. Head-Office STORE_MANAGER (store_id=None) mutation endpoints work cleanly
                active_user["u"] = _make_user(
                    uid="u-ho", username="ho_mgr", role=UserRole.STORE_MANAGER, is_superuser=False, store_id=None
                )
                with (
                    patch.object(poppies_client, "get_promotions", AsyncMock(return_value={"total": 1, "promotions": [_sample_tiered_egg_promo()]})),
                    patch.object(grabmart_client, "list_campaigns", AsyncMock(return_value={"ongoing": [], "upcoming": []})),
                    patch.object(shopeemart_client, "hydrate_from_db", AsyncMock()),
                    patch.object(shopeemart_client, "get_discount_list", AsyncMock(return_value={"response": {"discount_list": [], "more": False}})),
                ):
                    r_pull = await ac.post("/api/v1/promotions/pull")
                    assert r_pull.status_code == 200
                    assert r_pull.json()["data"]["unique_count"] == 1

                    r_sync_dry = await ac.post("/api/v1/promotions/KM2611303975/sync", json={"dry_run": True})
                    assert r_sync_dry.status_code == 200
                    assert r_sync_dry.json()["data"]["dry_run"] is True

                    r_batch_dry = await ac.post("/api/v1/promotions/sync-all", json={"dry_run": True})
                    assert r_batch_dry.status_code == 200
                    assert r_batch_dry.json()["data"]["dry_run"] is True

                    r_stop = await ac.post("/api/v1/promotions/KM2611303975/stop", json={"target_status": "PAUSED"})
                    assert r_stop.status_code == 200

                assert (await ac.get("/api/v1/promotions/NOT_EXISTS")).status_code == 404
                assert (await ac.post("/api/v1/promotions/NOT_EXISTS/sync", json={"dry_run": True})).status_code == 404
                assert (await ac.post("/api/v1/promotions/NOT_EXISTS/stop", json={"target_status": "PAUSED"})).status_code == 404
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_pull_handles_post_filtered_short_pages(promo_db):
    """Poppies slices LIMIT/OFFSET before Python filtering so len(batch) < limit must still advance offset += limit."""
    calls = []

    async def fake_post_filtered_get_promos(**kwargs):
        off = int(kwargs.get("offset", 0))
        calls.append(off)
        if off == 0:
            items = [_sample_discount_percent_promo(code=f"KM_P0_{i}") for i in range(89)]
        elif off == 100:
            items = [_sample_discount_percent_promo(code=f"KM_P1_{i}") for i in range(82)]
        elif off == 200:
            items = [_sample_discount_percent_promo(code=f"KM_P2_{i}") for i in range(36)]
        else:
            items = []
        return {"total": 250, "watermark": "wm-pf", "promotions": items}

    with patch.object(poppies_client, "get_promotions", side_effect=fake_post_filtered_get_promos):
        async with promo_db() as db:
            res = await promotion_sync_service.pull_promotions_from_poppies(db, status="active")
            assert calls == [0, 100, 200]
            assert res["fetched_raw"] == 207
            assert res["unique_count"] == 207


@pytest.mark.asyncio
async def test_upsert_channel_mapping_recovers_on_integrity_error(promo_db):
    """Concurrent unique constraint collision in _upsert_channel_mapping recovers cleanly via savepoint rollback."""
    async with promo_db() as db:
        promo = PoppiesPromotion(
            promotion_code="KM_RACE_1",
            name="CTKM Race",
            status="active",
            discount_type="DISCOUNT_PERCENT",
            is_eligible=True,
        )
        db.add(promo)
        await db.flush()
        existing = ChannelPromotionMapping(
            promotion_id=promo.id,
            promotion_code="KM_RACE_1",
            channel_code="GRAB",
            store_code="10001",
            partner_store_id="OLD-PARTNER",
            sync_status="DRY_RUN",
        )
        db.add(existing)
        await db.commit()

        # Simulate stale first read returning None right before a concurrent worker commits the row.
        real_execute = db.execute
        select_calls = {"n": 0}

        async def racing_execute(stmt, *args, **kwargs):
            res = await real_execute(stmt, *args, **kwargs)
            if "channel_promotion_mappings" in str(stmt):
                select_calls["n"] += 1
                if select_calls["n"] == 1:
                    fake_empty = MagicMock()
                    fake_empty.scalar_one_or_none.return_value = None
                    return fake_empty
            return res

        with patch.object(db, "execute", side_effect=racing_execute):
            recovered = await promotion_sync_service._upsert_channel_mapping(
                db,
                promo=promo,
                channel_code="GRAB",
                store_code="10001",
                partner_store_id="NEW-PARTNER",
            )
            assert str(recovered.id) == str(existing.id)
            assert recovered.partner_store_id == "NEW-PARTNER"
            assert recovered.sync_status == "DRY_RUN"
            await db.commit()


@pytest.mark.asyncio
async def test_missing_sku_promotion_skips_channel_governance_scan(promo_db):
    """Promotion whose SKUs are absent from products must NEVER trigger load_channel_governance_for_products(..., product_ids=None)."""
    promo_data = _sample_discount_percent_promo(code="KM_MISSING_SKU", sku="MISSING_SKU_999999", pct=15.0)
    async with promo_db() as db:
        p = PoppiesPromotion(
            promotion_code="KM_MISSING_SKU",
            name=promo_data["name"],
            status="active",
            discount_type="DISCOUNT_PERCENT",
            discount_value=15.0,
            is_consumer_promo=True,
            channel_scope="ALL",
            customer_scope="ALL",
            channel_codes=["ALL"],
            branch_codes=["10001", "10004"],
            start_at=datetime.now(timezone.utc) - timedelta(days=1),
            end_at=datetime.now(timezone.utc) + timedelta(days=15),
            items_json=promo_data["items"],
            conditions_json=promo_data["conditions"],
            rewards_json=promo_data["rewards"],
            payload_hash="hash-missing",
            is_eligible=True,
        )
        db.add(p)
        await db.commit()

    mock_load_gov = AsyncMock(side_effect=AssertionError("Must not scan channel_product_mappings for unmapped SKU"))
    with patch("app.services.promotion_sync_service.load_channel_governance_for_products", mock_load_gov):
        async with promo_db() as db:
            res = await promotion_sync_service.sync_promotion(db, "KM_MISSING_SKU", dry_run=True)
            assert mock_load_gov.await_count == 0
            assert res["eligible"] is True
            assert len(res["results"]) == 4  # 2 Grab stores + 2 ShopeeMart stores
            assert all(r["status"] == "SKIPPED_UNMAPPED" for r in res["results"])


@pytest.mark.asyncio
async def test_load_channel_governance_empty_product_ids_returns_empty_without_scan(promo_db):
    """Explicit empty product_ids=[] must short-circuit to empty dict instead of scanning the full table."""
    async with promo_db() as db:
        is_active_empty, has_hpp_empty, map_empty = await load_channel_governance_for_products(
            db=db, raw_channel_code="GRAB", product_ids=[]
        )
        assert is_active_empty is True
        assert has_hpp_empty is True
        assert map_empty == {}

        # Contrast: product_ids=None preserves full-catalog loading for legitimate catalog-wide callers.
        _, _, map_all = await load_channel_governance_for_products(
            db=db, raw_channel_code="GRAB", product_ids=None
        )
        assert len(map_all) == 3
