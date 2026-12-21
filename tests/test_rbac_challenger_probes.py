"""
Gate 2 Empirical Challenger Probes for RBAC v2 Overhaul.

Probes privilege-escalation boundaries, store-scope isolation, payload bypasses,
channel router hardening, 2-tier hard session kill (access + refresh tokens),
last-SUPER_ADMIN protection, and Poppies sync edge cases.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_active_user, get_current_user
from app.core.database import Base, get_db, get_optional_db
from app.core.rbac import ROLE_PRESET_MAP, deterministic_role_id, ensure_rbac_seeded
from app.core.security import hash_password
from app.main import app
from app.models.channel import Channel
from app.models.haravan_order import HaravanOrder
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.product import Product
from app.models.promotion import PoppiesPromotion
from app.models.rbac import RolePermission, UserStore
from app.models.store import Store, StoreChannelMapping
from app.models.user import RefreshToken, User, UserRole
from app.services.authz_service import authz_service
from app.services.poppies_user_sync_service import PoppiesUserSyncService
from app.services.report_service import report_service


@pytest_asyncio.fixture
async def probe_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as db:
        await ensure_rbac_seeded(db)
        s1 = Store(id="st-10001-id", code="10001", name="Nam An Thao Dien", is_active=True)
        s2 = Store(id="st-10004-id", code="10004", name="Nam An Phu My Hung", is_active=True)
        s3 = Store(id="st-10005-id", code="10005", name="Nam An Mai Chi Tho", is_active=True)
        ch_sm = Channel(id="ch-sm-id", code="SHOPEEMART", name="ShopeeMart", is_active=True)
        ch_sh = Channel(id="ch-sh-id", code="SHOPEE", name="Shopee Mall", is_active=True)
        ch_gm = Channel(id="ch-gm-id", code="GRABMART", name="GrabMart", is_active=True)
        db.add_all([s1, s2, s3, ch_sm, ch_sh, ch_gm])
        await db.flush()
        db.add_all(
            [
                StoreChannelMapping(
                    id="scm-sm-1",
                    store_id=s1.id,
                    channel_id=ch_sm.id,
                    partner_store_id="1925850293",
                    is_active=True,
                ),
                StoreChannelMapping(
                    id="scm-sm-2",
                    store_id=s2.id,
                    channel_id=ch_sm.id,
                    partner_store_id="1925850999",
                    is_active=True,
                ),
                StoreChannelMapping(
                    id="scm-sh-2",
                    store_id=s2.id,
                    channel_id=ch_sh.id,
                    partner_store_id="880002",
                    is_active=True,
                ),
            ]
        )
        await db.commit()

    yield session_factory
    await engine.dispose()


async def _mk_user(
    db: AsyncSession,
    *,
    uid: str,
    username: str,
    role_code: str,
    store_scope: str,
    store_ids: list[str] = (),
    legacy_store_id: str | None = None,
    is_superuser: bool = False,
    is_active: bool = True,
    portal_disabled: bool = False,
    auth_source: str = "LOCAL",
    legacy_role: str | None = None,
) -> User:
    default_legacy = {
        "SUPER_ADMIN": UserRole.SUPER_ADMIN.value,
        "HEAD_OFFICE_MANAGER": UserRole.STORE_MANAGER.value,
        "CLUSTER_MANAGER": UserRole.STORE_MANAGER.value,
        "STORE_MANAGER": UserRole.STORE_MANAGER.value,
        "CS_DISPATCHER": UserRole.CS.value,
        "FINANCE_AUDITOR": UserRole.HQ_AUDITOR.value,
        "MARKETING_OPS": UserRole.CS.value,
        "STORE_STAFF": UserRole.STAFF.value,
    }[role_code]
    primary_store = legacy_store_id if legacy_store_id is not None else (store_ids[0] if store_ids else None)
    u = User(
        id=uid,
        username=username,
        email=f"{username}@namanmarket.com.vn",
        hashed_password=hash_password("StrongPass123!"),
        full_name=username,
        role=legacy_role or default_legacy,
        role_id=deterministic_role_id(role_code),
        store_scope=store_scope,
        store_id=primary_store,
        is_superuser=is_superuser,
        is_active=is_active,
        portal_disabled=portal_disabled,
        auth_source=auth_source,
        authz_version=1,
        token_version=1,
    )
    db.add(u)
    await db.flush()
    for idx, sid in enumerate(store_ids):
        db.add(UserStore(user_id=u.id, store_id=sid, is_primary=(idx == 0)))
    await db.commit()
    await db.refresh(u)
    return u


# ---------------------------------------------------------------------------
# 1. Privilege Escalation & Strict Rank Dominance Probes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_head_office_manager_strict_rank_dominance_and_locked_routes(probe_db):
    async with probe_db() as db:
        sa = await _mk_user(
            db, uid="sa-1", username="sa_one", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        ho1 = await _mk_user(
            db, uid="ho-1", username="ho_one", role_code="HEAD_OFFICE_MANAGER", store_scope="ALL_STORES"
        )
        ho2 = await _mk_user(
            db, uid="ho-2", username="ho_two", role_code="HEAD_OFFICE_MANAGER", store_scope="ALL_STORES"
        )
        staff = await _mk_user(
            db,
            uid="st-1",
            username="staff_one",
            role_code="STORE_STAFF",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )

    async def override_get_db():
        async with probe_db() as s:
            yield s

    active_user = {"u": ho1}
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: active_user["u"]
    app.dependency_overrides[get_current_active_user] = lambda: active_user["u"]

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # 1. PUT /users/{id} cannot target SA or peer HO, nor escalate staff to HO/SA
            assert (await ac.put(f"/api/v1/users/{sa.id}", json={"full_name": "Hacked Name"})).status_code == 403
            assert (await ac.put(f"/api/v1/users/{ho2.id}", json={"full_name": "Hacked Name"})).status_code == 403
            assert (await ac.put(f"/api/v1/users/{staff.id}", json={"role": "SUPER_ADMIN"})).status_code == 403
            assert (
                await ac.put(
                    f"/api/v1/users/{staff.id}",
                    json={"role_code": "HEAD_OFFICE_MANAGER", "store_scope": "ALL_STORES"},
                )
            ).status_code == 403

            # 2. PUT /users/{id}/stores cannot target SA or peer HO, nor promote to HO/SA
            assert (
                await ac.put(
                    f"/api/v1/users/{ho2.id}/stores",
                    json={"store_scope": "ALL_STORES", "store_ids": []},
                )
            ).status_code == 403
            assert (
                await ac.put(
                    f"/api/v1/users/{staff.id}/stores",
                    json={"store_scope": "ALL_STORES", "store_ids": [], "role_code": "HEAD_OFFICE_MANAGER"},
                )
            ).status_code == 403

            # 3. POST /users/bulk-assign-stores rejects batch containing peer HO or SA WITHOUT mutating staff
            r_bulk = await ac.post(
                "/api/v1/users/bulk-assign-stores",
                json={
                    "user_ids": [staff.id, ho2.id],
                    "store_scope": "SELECTED_STORES",
                    "store_ids": ["st-10004-id"],
                },
            )
            assert r_bulk.status_code in (400, 403)
            async with probe_db() as check_db:
                st_after = (await check_db.execute(select(User).where(User.id == staff.id))).scalar_one()
                assert st_after.store_id == "st-10001-id"

            # 4. POST /users (create LOCAL) locked to system.admin
            r_create = await ac.post(
                "/api/v1/users",
                json={
                    "username": "new_local",
                    "email": "newlocal@namanmarket.com.vn",
                    "full_name": "New Local",
                    "password": "Password123!",
                    "role": "STAFF",
                },
            )
            assert r_create.status_code == 403

            # 5. PUT /users/roles/{role_code}/permissions locked to system.admin
            assert (
                await ac.put(
                    "/api/v1/users/roles/STORE_STAFF/permissions",
                    json={"permissions": sorted(ROLE_PRESET_MAP["STORE_STAFF"].permissions)},
                )
            ).status_code == 403

            # 6. POST /users/sync-poppies forbids full_sync=True / include_inactive_new=True for HO
            assert (await ac.post("/api/v1/users/sync-poppies", json={"full_sync": True})).status_code == 403
            assert (
                await ac.post("/api/v1/users/sync-poppies", json={"include_inactive_new": True})
            ).status_code == 403
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 2. Endpoint Hardening Probes (Decoy, Channels, ShopeeMart, Shopee, GrabMart,
#    Promotions, Orders, Inventory, Haravan, System Redaction)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_endpoint_hardening_all_channels_decoy_and_system(probe_db):
    async with probe_db() as db:
        ho = await _mk_user(
            db, uid="ho-ep", username="ho_ep", role_code="HEAD_OFFICE_MANAGER", store_scope="ALL_STORES"
        )
        sm1 = await _mk_user(
            db,
            uid="sm1-ep",
            username="sm1_ep",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )
        staff1 = await _mk_user(
            db,
            uid="st1-ep",
            username="st1_ep",
            role_code="STORE_STAFF",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )
        unassigned_staff = await _mk_user(
            db,
            uid="un-ep",
            username="un_ep",
            role_code="STORE_STAFF",
            store_scope="UNASSIGNED",
            store_ids=[],
        )
        auditor = await _mk_user(
            db, uid="aud-ep", username="aud_ep", role_code="FINANCE_AUDITOR", store_scope="ALL_STORES"
        )
        # Multi-store manager (e.g. Phase 3B CLUSTER_MANAGER active role simulation via STORE_MANAGER with 2 stores)
        sm_multi = await _mk_user(
            db,
            uid="sm-multi",
            username="sm_multi",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id", "st-10004-id"],
        )
        db.add_all(
            [
                UnifiedOrder(
                    id="ord-gm-unassigned",
                    order_code="GM-UNASS-1",
                    channel_order_id="GM-CH-1",
                    channel_id="ch-gm-id",
                    store_id="st-10004-id",
                    status=UnifiedOrderStatus.PENDING,
                    total_amount=50000.0,
                    subtotal_amount=50000.0,
                ),
                UnifiedOrder(
                    id="ord-sh-10004",
                    order_code="SH-10004",
                    channel_order_id="SH-SN-10004",
                    channel_id="ch-sh-id",
                    store_id="st-10004-id",
                    status=UnifiedOrderStatus.PENDING,
                    total_amount=90000.0,
                    subtotal_amount=90000.0,
                ),
                PoppiesPromotion(
                    id="promo-1",
                    promotion_code="PROMO-01",
                    poppies_promotion_id="pop-promo-1",
                    name="Khuyen mai 1",
                    status="active",
                    discount_type="DISCOUNT_PERCENT",
                    discount_value=10.0,
                    is_eligible=True,
                ),
            ]
        )
        await db.commit()

    async def override_get_db():
        async with probe_db() as s:
            yield s

    active_user = {"u": ho}
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_optional_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: active_user["u"]
    app.dependency_overrides[get_current_active_user] = lambda: active_user["u"]

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # A. All 7 haravan_decoy routes deny HEAD_OFFICE_MANAGER (system.admin only)
            assert (await ac.get("/api/v1/haravan/decoy/status")).status_code == 403
            assert (await ac.patch("/api/v1/haravan/decoy/settings", json={"dry_run": True})).status_code == 403
            assert (await ac.post("/api/v1/haravan/decoy/emergency-stop", json={"reason": "test"})).status_code == 403
            assert (await ac.get("/api/v1/haravan/decoy/audit-webhooks")).status_code == 403
            assert (await ac.post("/api/v1/haravan/decoy/test-one", json={"dry_run": True})).status_code == 403
            assert (await ac.post("/api/v1/haravan/decoy/cancel-due", json={"max_batch": 5})).status_code == 403
            assert (await ac.get("/api/v1/haravan/decoy/orders")).status_code == 403

            # B. All 6 system.py mutations deny HEAD_OFFICE_MANAGER; audit export redacts infra
            assert (
                await ac.post("/api/v1/system/errors/bulk-resolve", json={"action": "RESOLVED", "error_ids": ["e1"]})
            ).status_code == 403
            assert (
                await ac.post("/api/v1/system/errors/e1/resolve", json={"resolution_notes": "fixed"})
            ).status_code == 403
            assert (await ac.post("/api/v1/system/errors/e1/ignore")).status_code == 403
            assert (await ac.post("/api/v1/system/errors/e1/reopen")).status_code == 403
            assert (await ac.post("/api/v1/system/test-error")).status_code == 403
            assert (await ac.post("/api/v1/system/audits/run")).status_code == 403

            fake_report = SimpleNamespace(
                id="rep-1",
                audit_date="2026-12-21",
                overall_status="WARNING",
                status="COMPLETED",
                trigger_type="MANUAL",
                triggered_by="root",
                total_checks=1,
                passed_checks=0,
                warning_checks=1,
                critical_checks=0,
                error_message="Failed connecting postgresql://user:pass@10.1.2.3:5432/db",
                summary_json={"host": "10.1.2.3:5432", "stack_trace": "secret trace"},
                findings_json=[{"request_payload": {"token": "abc"}, "msg": "mssql://sa:pw@192.168.1.10/db"}],
                duration_ms=100,
                started_at=datetime.now(timezone.utc),
                completed_at=datetime.now(timezone.utc),
                created_at=datetime.now(timezone.utc),
            )
            with patch("app.api.v1.system.daily_audit_service.get_report_by_id", AsyncMock(return_value=fake_report)):
                r_aud_json = await ac.get("/api/v1/system/audits/rep-1/export?format=json")
                assert r_aud_json.status_code == 200
                body_txt = r_aud_json.text
                assert "10.1.2.3" not in body_txt
                assert "192.168.1.10" not in body_txt
                assert "secret trace" not in body_txt

            # C. ShopeeMall: credentials/settings/auth-url deny HO; awb-pdf & returns enforce scope for SM1
            assert (
                await ac.put(
                    "/api/v1/shopee/credentials",
                    json={"partner_id": "123456", "partner_key": "abc"},
                )
            ).status_code == 403
            assert (await ac.get("/api/v1/shopee/auth/url")).status_code == 403
            assert (await ac.put("/api/v1/shopee/settings", json={"order_sync_enabled": False})).status_code == 403

            active_user["u"] = sm1
            assert (await ac.get("/api/v1/shopee/orders/SH-SN-10004/awb-pdf")).status_code == 403
            assert (await ac.get("/api/v1/shopee/returns")).status_code == 403

            # D. ShopeeMart: 9 previously unguarded routes + mixed outlet_shop_id_list + unmapped shop_id
            assert (await ac.get("/api/v1/shopeemart/auth/url")).status_code == 403
            assert (await ac.post("/api/v1/shopeemart/auth/refresh")).status_code == 403
            assert (await ac.get("/api/v1/shopeemart/auth/partner-shops")).status_code == 403
            assert (await ac.get("/api/v1/shopeemart/connection-status?shop_id=UNMAPPED_999")).status_code == 403
            assert (await ac.get("/api/v1/shopeemart/connection-status")).status_code == 403
            assert (await ac.get("/api/v1/shopeemart/returns?shop_id=1925850999")).status_code == 403
            assert (await ac.get("/api/v1/shopeemart/returns/RET-1?shop_id=UNMAPPED")).status_code == 403
            assert (await ac.post("/api/v1/shopeemart/returns/RET-1/confirm?shop_id=1925850999")).status_code == 403
            assert (
                await ac.post(
                    "/api/v1/shopeemart/returns/RET-1/dispute?shop_id=1925850999",
                    json={"return_sn": "RET-1", "dispute_reason": "OTHER"},
                )
            ).status_code == 403
            assert (await ac.get("/api/v1/shopeemart/reviews?shop_id=1925850999")).status_code == 403
            assert (
                await ac.post(
                    "/api/v1/shopeemart/reviews/123/reply?shop_id=1925850999",
                    json={"comment": "Thank you"},
                )
            ).status_code == 403
            # Mixed valid (1925850293 -> 10001) + invalid (1925850999 -> 10004) in batch-outlet-stock MUST 403
            assert (
                await ac.post(
                    "/api/v1/shopeemart/product/batch-outlet-stock",
                    json={
                        "outlet_stock_list": [
                            {"item_id": 1, "outlet_shop_id": 1925850293, "normal_stock": 5},
                            {"item_id": 1, "outlet_shop_id": 1925850999, "normal_stock": 5},
                        ]
                    },
                )
            ).status_code == 403

            # E. channels/sync-menu rejects store_id=None and store_id=ALL for STORE_MANAGER
            assert (await ac.post("/api/v1/channels/GRABMART/sync-menu")).status_code == 403
            assert (await ac.post("/api/v1/channels/GRABMART/sync-menu?store_id=ALL")).status_code == 403

            # F. GrabMart: store_id=None reconcile fails closed for multi-store SELECTED_STORES & FINANCE_AUDITOR
            active_user["u"] = sm_multi
            assert (await ac.post("/api/v1/grabmart/orders/reconcile")).status_code == 403
            active_user["u"] = auditor
            assert (await ac.post("/api/v1/grabmart/orders/reconcile")).status_code == 403

            # GrabMart order with store_id=None fails closed for STORE_STAFF
            async with probe_db() as g_db:
                g_ord = (await g_db.execute(select(UnifiedOrder).where(UnifiedOrder.id == "ord-gm-unassigned"))).scalar_one()
                g_ord.store_id = "st-10004-id"
                await g_db.commit()
            active_user["u"] = staff1
            assert (
                await ac.post(
                    "/api/v1/grabmart/orders/ord-gm-unassigned/prepare",
                    json={"orderID": "GM-CH-1", "toState": "Accepted"},
                )
            ).status_code == 403
            assert (await ac.post("/api/v1/grabmart/orders/ord-gm-unassigned/ready")).status_code == 403
            assert (
                await ac.post(
                    "/api/v1/grabmart/orders/ord-gm-unassigned/cancel",
                    json={"orderID": "GM-CH-1", "merchantID": "GM-1", "cancelCode": 1001},
                )
            ).status_code == 403

            # G. Orders: lowercase "cancelled" fails Pydantic (422), orders/summary & haravan/summary redact revenue_today
            assert (
                await ac.patch("/api/v1/orders/ord-gm-unassigned/status", json={"new_status": "cancelled"})
            ).status_code == 422
            r_os = await ac.get("/api/v1/orders/summary")
            assert r_os.status_code == 200
            assert r_os.json()["data"]["revenue_today"] is None
            r_hs = await ac.get("/api/v1/haravan/summary")
            assert r_hs.status_code == 200
            assert r_hs.json()["data"]["revenue_today"] is None

            # H. Promotions: UNASSIGNED fails closed on /summary (zeros) and /{code} (403)
            active_user["u"] = unassigned_staff
            r_ps = await ac.get("/api/v1/promotions/summary")
            assert r_ps.status_code == 200
            assert r_ps.json()["data"]["total_promotions"] == 0
            assert (await ac.get("/api/v1/promotions/PROMO-01")).status_code == 403

            # I. UNASSIGNED cannot search Haravan customers
            assert (await ac.get("/api/v1/haravan/customers/search?q=090")).status_code == 403
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 3. Real JWT 2-Tier Hard Session Kill + /auth/refresh 401 Probes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier2_hard_session_kill_revokes_access_and_refresh_tokens_end_to_end(probe_db):
    async with probe_db() as db:
        sa = await _mk_user(
            db, uid="sa-jwt", username="sa_jwt", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        sm = await _mk_user(
            db,
            uid="sm-jwt",
            username="sm_jwt",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )
        sm2 = await _mk_user(
            db,
            uid="sm-jwt-2",
            username="sm_jwt_2",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )
        sm3 = await _mk_user(
            db,
            uid="sm-jwt-3",
            username="sm_jwt_3",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )

    async def override_get_db():
        async with probe_db() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_optional_db] = override_get_db

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # Login as SA and SM using real /api/v1/auth/login (no get_current_user override!)
            r_sa_login = await ac.post(
                "/api/v1/auth/login", json={"username": "sa_jwt", "password": "StrongPass123!"}
            )
            assert r_sa_login.status_code == 200
            sa_token = r_sa_login.json()["data"]["access_token"]

            r_sm_login = await ac.post(
                "/api/v1/auth/login", json={"username": "sm_jwt", "password": "StrongPass123!"}
            )
            assert r_sm_login.status_code == 200
            sm_access = r_sm_login.json()["data"]["access_token"]
            sm_refresh = r_sm_login.json()["data"]["refresh_token"]

            # Sanity: SM access token works before revocation
            assert (
                await ac.get("/api/v1/orders/summary", headers={"Authorization": f"Bearer {sm_access}"})
            ).status_code == 200

            # Trigger Tier-2 kill via portal_disabled=True
            r_dis = await ac.put(
                f"/api/v1/users/{sm.id}",
                json={"portal_disabled": True, "reason": "Security test"},
                headers={"Authorization": f"Bearer {sa_token}"},
            )
            assert r_dis.status_code == 200

            # BOTH old access token AND /api/v1/auth/refresh MUST return 401!
            assert (
                await ac.get("/api/v1/orders/summary", headers={"Authorization": f"Bearer {sm_access}"})
            ).status_code == 401
            assert (
                await ac.post("/api/v1/auth/refresh", json={"refresh_token": sm_refresh})
            ).status_code == 401

            # 2. Scope removal via PUT /users/{id}/stores -> both 401
            r_sm_login2 = await ac.post(
                "/api/v1/auth/login", json={"username": "sm_jwt_2", "password": "StrongPass123!"}
            )
            sm_access2 = r_sm_login2.json()["data"]["access_token"]
            sm_refresh2 = r_sm_login2.json()["data"]["refresh_token"]

            r_unassign = await ac.put(
                f"/api/v1/users/{sm2.id}/stores",
                json={"store_scope": "UNASSIGNED", "store_ids": [], "reason": "Scope removal"},
                headers={"Authorization": f"Bearer {sa_token}"},
            )
            assert r_unassign.status_code == 200
            assert (
                await ac.get("/api/v1/orders/summary", headers={"Authorization": f"Bearer {sm_access2}"})
            ).status_code == 401
            assert (
                await ac.post("/api/v1/auth/refresh", json={"refresh_token": sm_refresh2})
            ).status_code == 401

            # 3. Sensitive role permission revocation -> both 401
            r_sm_login3 = await ac.post(
                "/api/v1/auth/login", json={"username": "sm_jwt_3", "password": "StrongPass123!"}
            )
            sm_access3 = r_sm_login3.json()["data"]["access_token"]
            sm_refresh3 = r_sm_login3.json()["data"]["refresh_token"]

            reduced = sorted(ROLE_PRESET_MAP["STORE_MANAGER"].permissions - {"reports.view_financial"})
            r_rev = await ac.put(
                "/api/v1/users/roles/STORE_MANAGER/permissions",
                json={"permissions": reduced, "reason": "Revoke sensitive cap"},
                headers={"Authorization": f"Bearer {sa_token}"},
            )
            assert r_rev.status_code == 200
            assert (
                await ac.get("/api/v1/orders/summary", headers={"Authorization": f"Bearer {sm_access3}"})
            ).status_code == 401
            assert (
                await ac.post("/api/v1/auth/refresh", json={"refresh_token": sm_refresh3})
            ).status_code == 401
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 4. Last-SUPER_ADMIN Protection + Poppies Sync Guards & Rehire Quarantine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_last_super_admin_with_disabled_second_admin_and_poppies_guards(probe_db):
    async with probe_db() as db:
        sa_active = await _mk_user(
            db, uid="sa-act", username="sa_act", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        # Second SUPER_ADMIN exists, but portal_disabled=True -> must NOT allow locking sa_active!
        await _mk_user(
            db,
            uid="sa-dis",
            username="sa_dis",
            role_code="SUPER_ADMIN",
            store_scope="ALL_STORES",
            is_superuser=True,
            portal_disabled=True,
        )
        # Third SUPER_ADMIN exists, but is_active=False -> must NOT allow locking sa_active!
        await _mk_user(
            db,
            uid="sa-inact",
            username="sa_inact",
            role_code="SUPER_ADMIN",
            store_scope="ALL_STORES",
            is_superuser=True,
            is_active=False,
        )
        pop_mgr = await _mk_user(
            db,
            uid="pop-mgr",
            username="pop_mgr",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
            is_active=False,
            portal_disabled=False,
            auth_source="POPPIES_SYNCED",
        )
        pop_sa = await _mk_user(
            db,
            uid="pop-sa",
            username="pop_sa",
            role_code="SUPER_ADMIN",
            store_scope="ALL_STORES",
            is_superuser=True,
            is_active=False,
            portal_disabled=False,
            auth_source="POPPIES_SYNCED",
        )
        legacy_dis = await _mk_user(
            db,
            uid="pop-leg",
            username="pop_leg",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
            is_active=False,
            portal_disabled=True,
            auth_source="LOCAL",
        )
        # Wait: ensure assert_not_last_super_admin ignores pop_sa (is_active=False) and sa_dis (portal_disabled=True)
        sa_ctx = await authz_service.resolve_context(sa_active, db)
        with pytest.raises(Exception) as exc_info:
            await authz_service.assert_not_last_super_admin(
                db,
                target_user=sa_active,
                target_ctx=sa_ctx,
                will_be_active=False,
                will_be_portal_disabled=False,
                new_role_code="SUPER_ADMIN",
            )
        assert getattr(exc_info.value, "status_code", None) == 409

    # Test POPPIES_SYNCED 409 (is_active mutation) and 400 (password mutation)
    async def override_get_db():
        async with probe_db() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: sa_active
    app.dependency_overrides[get_current_active_user] = lambda: sa_active
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            assert (await ac.put(f"/api/v1/users/{pop_mgr.id}", json={"is_active": True})).status_code == 409
            assert (await ac.delete(f"/api/v1/users/{pop_mgr.id}")).status_code == 409
            assert (
                await ac.put(f"/api/v1/users/{pop_mgr.id}", json={"password": "NewPassword123"})
            ).status_code == 400
    finally:
        app.dependency_overrides.clear()

    # Test Poppies Rehire Quarantine Case A (SUPER_ADMIN -> portal_disabled=True) & Case B (non-admin -> STORE_STAFF + UNASSIGNED)
    fake_client = SimpleNamespace(
        is_user_sync_configured=True,
        get_ump_users=AsyncMock(
            return_value={
                "items": [
                    {"username": "pop_mgr", "is_active": True, "full_name": "Pop Mgr"},
                    {"username": "pop_sa", "is_active": True, "full_name": "Pop SA"},
                ],
                "has_more": False,
            }
        ),
    )
    sync_svc = PoppiesUserSyncService(client=fake_client)
    async with probe_db() as db:
        summary = await sync_svc.sync_users(db, full_sync=True, dry_run=False)
        assert summary["rehire_quarantined"] == 2

        mgr_after = (await db.execute(select(User).where(User.id == pop_mgr.id))).scalar_one()
        assert mgr_after.is_active is True
        assert mgr_after.store_scope == "UNASSIGNED"
        assert mgr_after.store_id is None
        assert mgr_after.role_id == deterministic_role_id("STORE_STAFF")
        assert mgr_after.needs_scope_review is True
        us_rows = (await db.execute(select(UserStore).where(UserStore.user_id == pop_mgr.id))).scalars().all()
        assert len(us_rows) == 0

        sa_after = (await db.execute(select(User).where(User.id == pop_sa.id))).scalar_one()
        assert sa_after.is_active is True
        assert sa_after.portal_disabled is True
        assert sa_after.needs_scope_review is True

    # Test reconcile_legacy_portal_disabled=True preserves portal_disabled=True, role_id, user_stores
    fake_client_rec = SimpleNamespace(
        is_user_sync_configured=True,
        get_ump_users=AsyncMock(
            return_value={
                "items": [{"username": "pop_leg", "is_active": True, "full_name": "Leg User"}],
                "has_more": False,
            }
        ),
    )
    sync_svc_rec = PoppiesUserSyncService(client=fake_client_rec)
    async with probe_db() as db:
        rec_sum = await sync_svc_rec.sync_users(
            db, full_sync=True, dry_run=False, reconcile_legacy_portal_disabled=True
        )
        assert rec_sum["rehire_quarantined"] == 0
        leg_after = (await db.execute(select(User).where(User.id == legacy_dis.id))).scalar_one()
        assert leg_after.is_active is True
        assert leg_after.portal_disabled is True
        assert leg_after.auth_source == "POPPIES_SYNCED"
        assert leg_after.role_id == deterministic_role_id("STORE_MANAGER")


# ---------------------------------------------------------------------------
# 5. Empirical Challenger Bug Probes (Regressions for Diagnosed Failures)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug_unassigned_or_0_row_user_with_stale_store_id_must_not_access_haravan_orders(probe_db):
    """
    Bug Probe:
    1) A backfilled STORE_STAFF with store_scope='UNASSIGNED' (or SELECTED_STORES with 0 user_stores)
       who still has stale user.store_id='st-10001-id' MUST NOT see or mutate store 10001 Haravan orders.
    2) PUT /api/v1/users/{id} switching a user to store_scope='UNASSIGNED' MUST clear user.store_id to None.
    """
    async with probe_db() as db:
        sa = await _mk_user(
            db, uid="sa-b1", username="sa_b1", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        unassigned_with_stale_store = await _mk_user(
            db,
            uid="staff-b1",
            username="staff_b1",
            role_code="STORE_STAFF",
            store_scope="UNASSIGNED",
            store_ids=[],
            legacy_store_id="st-10001-id",
        )
        sm_to_unassign = await _mk_user(
            db,
            uid="sm-b1",
            username="sm_b1",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )
        db.add(
            HaravanOrder(
                id="hrv-b1",
                order_number="#NA-B1",
                assigned_store="10001",
                order_processing_status="Đã phân tuyến",
                total_price=250000.0,
                payload={"id": "hrv-b1", "order_number": "#NA-B1", "total_price": 250000.0},
                internal={"assigned_store": "10001", "order_processing_status": "Đã phân tuyến"},
                is_decoy=False,
            )
        )
        await db.commit()

    async def override_get_db():
        async with probe_db() as s:
            yield s

    active_user = {"u": unassigned_with_stale_store}
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: active_user["u"]
    app.dependency_overrides[get_current_active_user] = lambda: active_user["u"]

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r_list = await ac.get("/api/v1/haravan/orders")
            assert r_list.status_code == 200
            assert r_list.json()["data"]["items"] == [], "UNASSIGNED user with stale store_id leaked Haravan orders!"
            assert (await ac.post("/api/v1/haravan/orders/hrv-b1/pack")).status_code == 403

            # Also test PUT /api/v1/users/{id} transitioning STORE_MANAGER -> UNASSIGNED clears store_id
            active_user["u"] = sa
            r_upd = await ac.put(
                f"/api/v1/users/{sm_to_unassign.id}",
                json={"store_scope": "UNASSIGNED"},
            )
            assert r_upd.status_code == 200
            async with probe_db() as check_db:
                sm_after = (await check_db.execute(select(User).where(User.id == sm_to_unassign.id))).scalar_one()
                assert sm_after.store_scope == "UNASSIGNED"
                assert sm_after.store_id is None
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_bug_last_super_admin_protected_even_when_staff_has_stale_is_superuser_true(probe_db):
    """
    Bug Probe:
    A backfilled STORE_STAFF with stale `is_superuser=True` (and `role_id=STORE_STAFF.id`)
    is NOT a SUPER_ADMIN in RBAC v2, so `assert_not_last_super_admin` MUST still block
    disabling/demoting the ONLY real active SUPER_ADMIN with 409 LAST_SUPER_ADMIN_PROTECTED.
    """
    async with probe_db() as db:
        only_sa = await _mk_user(
            db, uid="sa-only", username="sa_only", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        await _mk_user(
            db,
            uid="staff-stale-sa",
            username="staff_stale_sa",
            role_code="STORE_STAFF",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
            is_superuser=True,
            legacy_role="SUPER_ADMIN",
        )
        sa_ctx = await authz_service.resolve_context(only_sa, db)
        with pytest.raises(Exception) as exc_info:
            await authz_service.assert_not_last_super_admin(
                db,
                target_user=only_sa,
                target_ctx=sa_ctx,
                will_be_active=False,
                will_be_portal_disabled=False,
                new_role_code="SUPER_ADMIN",
            )
        assert getattr(exc_info.value, "status_code", None) == 409
        assert getattr(exc_info.value, "error_code", None) == "LAST_SUPER_ADMIN_PROTECTED"


@pytest.mark.asyncio
async def test_bug_multi_store_reports_analytics_and_reconciliation_do_not_leak_haravan_orders(probe_db):
    """
    Bug Probe:
    When a multi-store scoped user (allowed=['10001', '10004']) queries /reports/analytics or
    ReportService.get_reconciliation_orders, Haravan orders from store '10005' MUST NOT leak.
    """
    today_iso = datetime.now(timezone.utc).isoformat()
    async with probe_db() as db:
        db.add_all(
            [
                HaravanOrder(
                    id="hrv-10001",
                    order_number="#NA-10001",
                    assigned_store="10001",
                    order_processing_status="Hoàn thành",
                    total_price=100000.0,
                    haravan_created_at=datetime.now(timezone.utc),
                    payload={"id": "hrv-10001", "order_number": "#NA-10001", "total_price": 100000.0, "created_at": today_iso},
                    internal={"assigned_store": "10001", "order_processing_status": "Hoàn thành"},
                    is_decoy=False,
                ),
                HaravanOrder(
                    id="hrv-10005",
                    order_number="#NA-10005",
                    assigned_store="10005",
                    order_processing_status="Hoàn thành",
                    total_price=999000.0,
                    haravan_created_at=datetime.now(timezone.utc),
                    payload={"id": "hrv-10005", "order_number": "#NA-10005", "total_price": 999000.0, "created_at": today_iso},
                    internal={"assigned_store": "10005", "order_processing_status": "Hoàn thành"},
                    is_decoy=False,
                ),
            ]
        )
        await db.commit()

        analytics = await report_service.get_full_analytics(db=db, store_codes=["10001", "10004"])
        assert analytics.summary.total_orders == 1
        assert analytics.summary.total_gross_revenue == 100000.0

        rec_items, rec_total = await report_service.get_reconciliation_orders(
            db=db, store_codes=["10001", "10004"]
        )
        assert rec_total == 1
        assert [it.store_code for it in rec_items] == ["10001"]


@pytest.mark.asyncio
async def test_bug_put_users_id_primary_store_code_and_membership_validation(probe_db):
    """
    Bug Probe:
    PUT /api/v1/users/{id} with store_ids=['10001'] and primary_store_id='10001' (store code)
    should resolve cleanly instead of 404, and primary_store_id outside store_ids must return 400.
    """
    async with probe_db() as db:
        sa = await _mk_user(
            db, uid="sa-u4", username="sa_u4", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        staff = await _mk_user(
            db, uid="st-u4", username="st_u4", role_code="STORE_STAFF", store_scope="UNASSIGNED", store_ids=[]
        )

    async def override_get_db():
        async with probe_db() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: sa
    app.dependency_overrides[get_current_active_user] = lambda: sa
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r_code = await ac.put(
                f"/api/v1/users/{staff.id}",
                json={
                    "store_scope": "SELECTED_STORES",
                    "store_ids": ["10001"],
                    "primary_store_id": "10001",
                },
            )
            assert r_code.status_code == 200, r_code.text

            r_mismatch = await ac.put(
                f"/api/v1/users/{staff.id}",
                json={
                    "store_scope": "SELECTED_STORES",
                    "store_ids": ["st-10001-id"],
                    "primary_store_id": "st-10004-id",
                },
            )
            assert r_mismatch.status_code == 400
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_bug_reenabling_portal_disabled_must_not_wipe_selected_stores(probe_db):
    """
    Bug Probe:
    Toggling portal_disabled=True then portal_disabled=False via PUT /api/v1/users/{id}
    on a SELECTED_STORES STORE_MANAGER MUST preserve store_scope='SELECTED_STORES' and user_stores.
    """
    async with probe_db() as db:
        sa = await _mk_user(
            db, uid="sa-pd", username="sa_pd", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        sm = await _mk_user(
            db,
            uid="sm-pd",
            username="sm_pd",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )

    async def override_get_db():
        async with probe_db() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: sa
    app.dependency_overrides[get_current_active_user] = lambda: sa
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            assert (await ac.put(f"/api/v1/users/{sm.id}", json={"portal_disabled": True})).status_code == 200
            r_reenable = await ac.put(f"/api/v1/users/{sm.id}", json={"portal_disabled": False})
            assert r_reenable.status_code == 200
            data = r_reenable.json()["data"]
            assert data["portal_disabled"] is False
            assert data["store_scope"] == "SELECTED_STORES"
            assert [s["code"] for s in data["allowed_stores"]] == ["10001"]
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 6. Post-Fix Regression Probes for Newly Repaired Paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compat_user_guard_shadow_mode_evaluates_v1_and_logs_diff(probe_db, tmp_path):
    """Verify _CompatUserGuard logs shadow diff to tmp_path and enforces v1_checker in shadow mode."""
    import json
    from app.api.deps import require_super_admin
    from app.core.security import create_access_token

    diff_file = tmp_path / "compat_shadow_diffs.jsonl"
    async with probe_db() as db:
        # Backfilled STORE_STAFF with stale is_superuser=True (v1_allow=True, v2_allow=False)
        stale_staff = await _mk_user(
            db,
            uid="st-shdw",
            username="st_shdw",
            role_code="STORE_STAFF",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
            is_superuser=True,
        )

    async def override_get_db():
        async with probe_db() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: stale_staff
    app.dependency_overrides[get_current_active_user] = lambda: stale_staff

    fake_settings = SimpleNamespace(
        RBAC_ENFORCEMENT_MODE="shadow",
        RBAC_SHADOW_DIFF_LOG_PATH=str(diff_file),
    )
    try:
        with (
            patch("app.api.deps.get_settings", return_value=fake_settings),
            patch("app.services.authz_service.get_settings", return_value=fake_settings),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                # GET /api/v1/haravan/decoy/status uses require_super_admin (_CompatUserGuard)
                with patch(
                    "app.api.v1.haravan_decoy.haravan_decoy_service.get_status_summary",
                    AsyncMock(return_value={"enabled": False}),
                ):
                    r = await ac.get("/api/v1/haravan/decoy/status")
                assert r.status_code == 200
        assert diff_file.exists()
        rows = [json.loads(line) for line in diff_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(rows) >= 1
        assert rows[-1]["v1_allow"] is True and rows[-1]["v2_allow"] is False
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_atomic_rbac_audit_rollback_on_post_and_put_users(probe_db):
    """Verify POST /users and PUT /users/{id} roll back User/UserStore mutations if RbacAuditLog fails."""
    async with probe_db() as db:
        sa = await _mk_user(
            db, uid="sa-atom", username="sa_atom", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        staff = await _mk_user(
            db,
            uid="st-atom",
            username="st_atom",
            role_code="STORE_STAFF",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )

    async def override_get_db():
        async with probe_db() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: sa
    app.dependency_overrides[get_current_active_user] = lambda: sa
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as ac:
            with patch(
                "app.api.v1.users.authz_service.record_rbac_audit",
                AsyncMock(side_effect=RuntimeError("Simulated audit failure")),
            ):
                r_post = await ac.post(
                    "/api/v1/users",
                    json={
                        "username": "ghost_user",
                        "email": "ghost@namanmarket.com.vn",
                        "full_name": "Ghost User",
                        "password": "Password123!",
                        "role_code": "STORE_STAFF",
                        "store_scope": "SELECTED_STORES",
                        "store_ids": ["st-10001-id"],
                    },
                )
                assert r_post.status_code == 500

                r_put = await ac.put(
                    f"/api/v1/users/{staff.id}",
                    json={
                        "full_name": "Should Rollback",
                        "store_scope": "SELECTED_STORES",
                        "store_ids": ["10004"],
                    },
                )
                assert r_put.status_code == 500

            async with probe_db() as check_db:
                ghost = (await check_db.execute(select(User).where(User.username == "ghost_user"))).scalar_one_or_none()
                assert ghost is None, "POST /users failed to roll back User on audit failure!"
                st_after = (await check_db.execute(select(User).where(User.id == staff.id))).scalar_one()
                assert st_after.full_name == "st_atom", "PUT /users/{id} failed to roll back User on audit failure!"
                assert st_after.store_id == "st-10001-id"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_post_users_inactive_role_and_scope_validation(probe_db):
    """Verify POST /api/v1/users rejects inactive Phase 3B roles & incompatible store_scope."""
    async with probe_db() as db:
        sa = await _mk_user(
            db, uid="sa-crv", username="sa_crv", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )

    async def override_get_db():
        async with probe_db() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: sa
    app.dependency_overrides[get_current_active_user] = lambda: sa
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # Inactive Phase 3B role
            r_inact = await ac.post(
                "/api/v1/users",
                json={
                    "username": "new_cluster",
                    "email": "cluster@namanmarket.com.vn",
                    "full_name": "Cluster Mgr",
                    "password": "Password123!",
                    "role_code": "CLUSTER_MANAGER",
                    "store_scope": "SELECTED_STORES",
                    "store_ids": ["10001"],
                },
            )
            assert r_inact.status_code == 400

            # Incompatible scope: STORE_STAFF + ALL_STORES
            r_bad_scope = await ac.post(
                "/api/v1/users",
                json={
                    "username": "bad_scope_staff",
                    "email": "badscope@namanmarket.com.vn",
                    "full_name": "Bad Scope",
                    "password": "Password123!",
                    "role_code": "STORE_STAFF",
                    "store_scope": "ALL_STORES",
                },
            )
            assert r_bad_scope.status_code == 400

            # Incompatible scope: FINANCE_AUDITOR + SELECTED_STORES
            r_bad_aud = await ac.post(
                "/api/v1/users",
                json={
                    "username": "bad_scope_aud",
                    "email": "badaud@namanmarket.com.vn",
                    "full_name": "Bad Aud",
                    "password": "Password123!",
                    "role_code": "FINANCE_AUDITOR",
                    "store_scope": "SELECTED_STORES",
                    "store_ids": ["10001"],
                },
            )
            assert r_bad_aud.status_code == 400

            # primary_store_id outside store_ids
            r_bad_prim = await ac.post(
                "/api/v1/users",
                json={
                    "username": "bad_prim_staff",
                    "email": "badprim@namanmarket.com.vn",
                    "full_name": "Bad Prim",
                    "password": "Password123!",
                    "role_code": "STORE_STAFF",
                    "store_scope": "SELECTED_STORES",
                    "store_ids": ["10001"],
                    "primary_store_id": "10004",
                },
            )
            assert r_bad_prim.status_code == 400
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_admin_redirect_no_loop_when_channels_view_revoked_and_inventory_store_code(probe_db):
    """
    1. When channels.view is revoked from STORE_MANAGER (whose default_route='/admin'),
       GET /admin redirects 302 -> /admin/orders (no self-loop to /admin).
    2. When ALL capabilities are revoked from STORE_MANAGER, GET /admin returns 403 HTML (no loop).
    3. GET /admin/inventory renders ?store_code= branch sync wiring cleanly.
    """
    from sqlalchemy import delete as sa_delete
    from app.core.security import create_access_token

    async with probe_db() as db:
        sm = await _mk_user(
            db,
            uid="sm-noloop",
            username="sm_noloop",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )
        # Revoke channels.view from STORE_MANAGER
        await db.execute(
            sa_delete(RolePermission).where(
                RolePermission.role_id == sm.role_id,
                RolePermission.permission_key == "channels.view",
            )
        )
        await db.commit()

    async def override_get_db():
        async with probe_db() as s:
            yield s

    sm_token, _ = create_access_token({"sub": sm.id, "username": sm.username, "ver": sm.token_version})
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_optional_db] = override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as ac:
            ac.cookies.set("naman_access_token", sm_token)
            r_admin = await ac.get("/admin")
            assert r_admin.status_code == 302
            assert r_admin.headers["location"] == "/admin/orders"

            r_inv = await ac.get("/admin/inventory")
            assert r_inv.status_code == 200
            assert "/api/v1/inventory/poppies/sync-stock?store_code=" in r_inv.text

            # Now revoke ALL remaining capabilities from STORE_MANAGER
            async with probe_db() as db2:
                await db2.execute(sa_delete(RolePermission).where(RolePermission.role_id == sm.role_id))
                await db2.commit()

            r_admin_all_revoked = await ac.get("/admin")
            assert r_admin_all_revoked.status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_bug_post_users_with_store_code_in_store_ids_must_resolve_to_uuid(probe_db):
    """
    Bug Probe:
    POST /api/v1/users with store_ids=['10001'] (store code) resolves in users.py:367,
    but users.py:396-401 forgot to update payload.store_ids / payload.primary_store_id to UUIDs,
    causing auth_service.create_user:548 to fail with 404 NotFoundError('Store', '10001').
    """
    async with probe_db() as db:
        sa = await _mk_user(
            db, uid="sa-code", username="sa_code", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )

    async def override_get_db():
        async with probe_db() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: sa
    app.dependency_overrides[get_current_active_user] = lambda: sa
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r = await ac.post(
                "/api/v1/users",
                json={
                    "username": "staff_by_code",
                    "email": "staffcode@namanmarket.com.vn",
                    "full_name": "Staff By Code",
                    "password": "Password123!",
                    "role_code": "STORE_STAFF",
                    "store_scope": "SELECTED_STORES",
                    "store_ids": ["10001"],
                    "primary_store_id": "10001",
                },
            )
            assert r.status_code == 200, r.text
            assert r.json()["data"]["store_id"] == "st-10001-id"
            assert [s["code"] for s in r.json()["data"]["allowed_stores"]] == ["10001"]
    finally:
        app.dependency_overrides.clear()



