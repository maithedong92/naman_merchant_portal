"""
Milestone 2 Comprehensive RBAC v2 Verification Suite.

Covers:
1. `AuthZService.resolve_context` (DB SSOT ignoring `is_superuser`, `SELECTED_STORES` 0-row
   fail-closed, `role_id=None` compatibility fallback incl. virtual `READ_ONLY`, `assert_partner_shop_access`).
2. 4 Privilege-Escalation Invariants (Strict Rank Dominance, Self-Lockout + Last-`SUPER_ADMIN`
   409 `LAST_SUPER_ADMIN_PROTECTED` + advisory lock key 20261222, atomic `RbacAuditLog`,
   Scope-Role compatibility + `MAX 1 store` + `bulk-assign-stores` safety lock).
3. Q2 Role Capability Matrix (`PUT /api/v1/users/roles/{role_code}/permissions`: `CAPABILITY_IT_LOCKED`,
   `ROLE_IMMUTABLE`, bulk Tier-2 session kill on sensitive cap revocation).
4. 2-Tier Freshness (`X-Authz-Version` on 2xx and 403, `/auth/me` `auth_ctx`, Tier-2 kill revoking
   `RefreshToken` and bumping `token_version`/`authz_version`, `/users/sync-poppies` guard).
5. 2-Tier Shadow Mode (`RBAC_ENFORCEMENT_MODE=shadow` JSONL diff log + fail-open behavior).
6. Complete Endpoint Hardening (`PATCH /orders/{id}/status` CANCELLED payload bypass, revenue/CSV
   redaction, `/system/*` infra redaction, Q5 `/haravan/customers/search`, `/inventory/cross-channel/*`,
   GrabMart fail-closed reconcile, Shopee Mall & ShopeeMart routes + `assert_partner_shop_access`).
"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_auth_ctx, get_current_active_user, get_current_user
from app.core.config import get_settings
from app.core.database import Base, get_db, get_optional_db
from app.core.exceptions import ForbiddenError
from app.core.rbac import (
    ALL_CAPABILITY_KEYS,
    ROLE_PRESET_MAP,
    deterministic_role_id,
    ensure_rbac_seeded,
)
from app.core.security import hash_password
from app.main import app
from app.models.channel import Channel
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.rbac import RbacAuditLog, Role, RolePermission, UserStore
from app.models.store import Store, StoreChannelMapping
from app.models.user import RefreshToken, User, UserRole
from app.services.authz_service import (
    LAST_SUPER_ADMIN_LOCK_KEY,
    EffectiveAuthContext,
    StoreScopeFilter,
    authz_service,
)


@pytest_asyncio.fixture
async def rbac_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as db:
        await ensure_rbac_seeded(db)
        s1 = Store(id="st-10001-id", code="10001", name="Nam An Thao Dien", is_active=True)
        s2 = Store(id="st-10004-id", code="10004", name="Nam An Phu My Hung", is_active=True)
        ch_sm = Channel(id="ch-sm-id", code="SHOPEEMART", name="ShopeeMart", is_active=True)
        ch_sh = Channel(id="ch-sh-id", code="SHOPEE", name="Shopee Mall", is_active=True)
        db.add_all([s1, s2, ch_sm, ch_sh])
        await db.flush()
        db.add_all([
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
        ])
        await db.commit()

    yield session_factory
    await engine.dispose()


async def _create_v2_user(
    db: AsyncSession,
    *,
    uid: str,
    username: str,
    role_code: str,
    store_scope: str,
    store_ids: list[str] = (),
    is_superuser: bool = False,
    is_active: bool = True,
    portal_disabled: bool = False,
    authz_version: int = 1,
    token_version: int = 1,
) -> User:
    legacy_role = {
        "SUPER_ADMIN": UserRole.SUPER_ADMIN.value,
        "HEAD_OFFICE_MANAGER": UserRole.STORE_MANAGER.value,
        "CLUSTER_MANAGER": UserRole.STORE_MANAGER.value,
        "STORE_MANAGER": UserRole.STORE_MANAGER.value,
        "CS_DISPATCHER": UserRole.CS.value,
        "FINANCE_AUDITOR": UserRole.HQ_AUDITOR.value,
        "MARKETING_OPS": UserRole.CS.value,
        "STORE_STAFF": UserRole.STAFF.value,
    }[role_code]
    primary_store = store_ids[0] if store_ids else None
    u = User(
        id=uid,
        username=username,
        email=f"{username}@namanmarket.com.vn",
        hashed_password=hash_password("StrongPass123!"),
        full_name=username,
        role=legacy_role,
        role_id=deterministic_role_id(role_code),
        store_scope=store_scope,
        store_id=primary_store,
        is_superuser=is_superuser,
        is_active=is_active,
        portal_disabled=portal_disabled,
        authz_version=authz_version,
        token_version=token_version,
    )
    db.add(u)
    await db.flush()
    for idx, sid in enumerate(store_ids):
        db.add(UserStore(user_id=u.id, store_id=sid, is_primary=(idx == 0)))
    await db.commit()
    await db.refresh(u)
    return u


# ---------------------------------------------------------------------------
# 1. AuthZService Resolution, Fail-Closed & Partner Shop Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_context_db_ssot_ignores_is_superuser_and_fails_closed(rbac_db):
    async with rbac_db() as db:
        # Even if is_superuser=True on a DB-backed STORE_STAFF user, role_id SSOT wins!
        staff_with_stale_flag = await _create_v2_user(
            db,
            uid="u-staff-flag",
            username="staff_stale_super",
            role_code="STORE_STAFF",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
            is_superuser=True,
        )
        ctx = await authz_service.resolve_context(staff_with_stale_flag, db)
        assert ctx.role_code == "STORE_STAFF"
        assert ctx.store_scope == "SELECTED_STORES"
        assert ctx.allowed_store_codes == frozenset({"10001"})
        assert ctx.can("system.admin") is False
        assert ctx.can("reports.view_financial") is False

        # SELECTED_STORES with 0 user_stores MUST fail closed (is_empty=True, NEVER ALL_STORES)
        broken_mgr = await _create_v2_user(
            db,
            uid="u-broken-sel",
            username="broken_sel",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=[],
        )
        broken_ctx = await authz_service.resolve_context(broken_mgr, db)
        assert broken_ctx.scope_filter.is_empty is True
        assert broken_ctx.scope_filter.is_all_stores is False
        assert broken_ctx.allowed_store_ids == frozenset()
        assert broken_ctx.store_scope == "SELECTED_STORES"

        # Legacy fallback when role_id is None
        legacy_ho = User(
            id="u-leg-ho",
            username="leg_ho",
            email="legho@naman.vn",
            role=UserRole.STORE_MANAGER.value,
            store_id=None,
            is_active=True,
            is_superuser=False,
        )
        ho_ctx = await authz_service.resolve_context(legacy_ho, db)
        assert ho_ctx.role_code == "HEAD_OFFICE_MANAGER"
        assert ho_ctx.store_scope == "ALL_STORES"

        legacy_ro = User(
            id="u-leg-ro",
            username="leg_ro",
            email="legro@naman.vn",
            role=UserRole.READ_ONLY.value,
            store_id=None,
            is_active=True,
            is_superuser=False,
        )
        ro_ctx = await authz_service.resolve_context(legacy_ro, db)
        assert ro_ctx.role_code == "READ_ONLY"
        assert ro_ctx.can("orders.view") is True
        assert ro_ctx.can("orders.process") is False
        assert ro_ctx.can("inventory.update_stock") is False

        # Partner shop isolation
        await ctx.assert_partner_shop_access(db, "SHOPEEMART", "1925850293")
        with pytest.raises(ForbiddenError):
            await ctx.assert_partner_shop_access(db, "SHOPEEMART", "1925850999")
        with pytest.raises(ForbiddenError):
            await ctx.assert_partner_shop_access(db, "SHOPEEMART", "UNMAPPED_SHOP_ID")
        with pytest.raises(ForbiddenError):
            await broken_ctx.assert_partner_shop_access(db, "SHOPEEMART", "1925850293")


# ---------------------------------------------------------------------------
# 2. Privilege-Escalation Invariants & Admin API
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_4_privilege_escalation_invariants_and_last_super_admin(rbac_db):
    async with rbac_db() as db:
        sa = await _create_v2_user(
            db, uid="sa-1", username="root_sa", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        ho = await _create_v2_user(
            db, uid="ho-1", username="ho_mgr", role_code="HEAD_OFFICE_MANAGER", store_scope="ALL_STORES"
        )
        sm = await _create_v2_user(
            db,
            uid="sm-1",
            username="sm_10001",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )
        staff = await _create_v2_user(
            db,
            uid="st-1",
            username="staff_10001",
            role_code="STORE_STAFF",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )
        cs = await _create_v2_user(
            db, uid="cs-1", username="cs_disp", role_code="CS_DISPATCHER", store_scope="ALL_STORES"
        )
        db.add(
            RefreshToken(
                user_id=sm.id,
                token_hash="hash-sm-1-" + ("0" * 54),
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
        )
        await db.commit()

    async def override_get_db():
        async with rbac_db() as s:
            yield s

    active_user = {"u": ho}
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: active_user["u"]
    app.dependency_overrides[get_current_active_user] = lambda: active_user["u"]

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # Invariant 1: HEAD_OFFICE_MANAGER (rank 80) CANNOT edit SA or equal rank HO, nor promote to HO
            assert (await ac.put(f"/api/v1/users/{sa.id}", json={"full_name": "Hacked"})).status_code == 403
            assert (await ac.put(f"/api/v1/users/{ho.id}", json={"is_active": False})).status_code in (400, 403)
            assert (
                await ac.put(f"/api/v1/users/{staff.id}", json={"role_code": "HEAD_OFFICE_MANAGER", "store_scope": "ALL_STORES"})
            ).status_code == 403

            # Inactive Phase 3B role cannot be assigned
            assert (
                await ac.put(
                    f"/api/v1/users/{staff.id}/stores",
                    json={"store_scope": "SELECTED_STORES", "store_ids": ["st-10001-id"], "role_code": "CLUSTER_MANAGER"},
                )
            ).status_code == 400

            # Invariant 4: Scope-role compatibility & MAX 1 store constraint
            assert (
                await ac.put(
                    f"/api/v1/users/{staff.id}/stores",
                    json={"store_scope": "ALL_STORES", "store_ids": [], "role_code": "STORE_STAFF"},
                )
            ).status_code == 400
            assert (
                await ac.put(
                    f"/api/v1/users/{staff.id}/stores",
                    json={"store_scope": "SELECTED_STORES", "store_ids": ["st-10001-id", "st-10004-id"]},
                )
            ).status_code == 400

            # Bulk assign safety lock: rejects ALL_STORES (422 schema / 400 domain) & rejects non-store roles (400)
            assert (
                await ac.post(
                    "/api/v1/users/bulk-assign-stores",
                    json={"user_ids": [staff.id], "store_scope": "ALL_STORES", "store_ids": []},
                )
            ).status_code in (400, 422)
            assert (
                await ac.post(
                    "/api/v1/users/bulk-assign-stores",
                    json={"user_ids": [staff.id, cs.id], "store_scope": "SELECTED_STORES", "store_ids": ["st-10004-id"]},
                )
            ).status_code == 400

            # Valid bulk assign succeeds & writes atomic RbacAuditLog + X-Authz-Version
            r_bulk = await ac.post(
                "/api/v1/users/bulk-assign-stores",
                json={"user_ids": [staff.id], "store_scope": "SELECTED_STORES", "store_ids": ["st-10004-id"], "reason": "Move branch"},
            )
            assert r_bulk.status_code == 200
            assert r_bulk.headers.get("x-authz-version")

            # Invariant 2: Self-lockout & Last-SUPER_ADMIN protection (409 LAST_SUPER_ADMIN_PROTECTED)
            active_user["u"] = sa
            r_self = await ac.put(f"/api/v1/users/{sa.id}", json={"is_active": False})
            assert r_self.status_code == 403

            # Last-SUPER_ADMIN protection (HTTP 409 LAST_SUPER_ADMIN_PROTECTED via advisory lock 20261222)
            async with rbac_db() as check_db:
                sa_loaded = (await check_db.execute(select(User).where(User.id == sa.id))).scalar_one()
                sa_ctx = await authz_service.resolve_context(sa_loaded, check_db)
                with pytest.raises(Exception) as exc_info:
                    await authz_service.assert_not_last_super_admin(
                        check_db,
                        target_user=sa_loaded,
                        target_ctx=sa_ctx,
                        will_be_active=False,
                        will_be_portal_disabled=False,
                        new_role_code="SUPER_ADMIN",
                    )
                assert getattr(exc_info.value, "status_code", None) == 409
                assert getattr(exc_info.value, "error_code", None) == "LAST_SUPER_ADMIN_PROTECTED"
            assert LAST_SUPER_ADMIN_LOCK_KEY == 20261222

            # Tier-2 Hard Session Kill on Demotion (STORE_MANAGER -> STORE_STAFF) revokes RefreshToken + bumps token_version
            r_demote = await ac.put(f"/api/v1/users/{sm.id}", json={"role": "STAFF"})
            assert r_demote.status_code == 200
            async with rbac_db() as check_db:
                sm_after = (await check_db.execute(select(User).where(User.id == sm.id))).scalar_one()
                rt_after = (await check_db.execute(select(RefreshToken).where(RefreshToken.user_id == sm.id))).scalar_one()
                audits = (await check_db.execute(select(RbacAuditLog))).scalars().all()
                assert sm_after.token_version >= 2
                assert sm_after.authz_version >= 2
                assert rt_after.revoked_at is not None
                assert len(audits) >= 2
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 3. Q2 Role Matrix Editing, 2-Tier Freshness & Poppies Sync Flag Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_q2_role_matrix_freshness_headers_and_poppies_sync_flags(rbac_db):
    async with rbac_db() as db:
        sa = await _create_v2_user(
            db, uid="sa-q2", username="sa_q2", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        ho = await _create_v2_user(
            db, uid="ho-q2", username="ho_q2", role_code="HEAD_OFFICE_MANAGER", store_scope="ALL_STORES"
        )
        sm = await _create_v2_user(
            db, uid="sm-q2", username="sm_q2", role_code="STORE_MANAGER", store_scope="SELECTED_STORES", store_ids=["st-10001-id"]
        )
        db.add(
            RefreshToken(
                user_id=sm.id,
                token_hash="hash-q2-sm-" + ("0" * 53),
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
        )
        await db.commit()

    async def override_get_db():
        async with rbac_db() as s:
            yield s

    active_user = {"u": ho}
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: active_user["u"]
    app.dependency_overrides[get_current_active_user] = lambda: active_user["u"]

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # HO cannot edit role matrix (403) and gets X-Authz-Version EVEN on 403!
            r_ho_role = await ac.put(
                "/api/v1/users/roles/STORE_MANAGER/permissions",
                json={"permissions": sorted(ROLE_PRESET_MAP["STORE_MANAGER"].permissions)},
            )
            assert r_ho_role.status_code == 403
            assert r_ho_role.headers.get("x-authz-version")

            # HO cannot pass full_sync=True or include_inactive_new=True to Poppies sync
            assert (await ac.post("/api/v1/users/sync-poppies", json={"full_sync": True})).status_code == 403
            assert (await ac.post("/api/v1/users/sync-poppies", json={"include_inactive_new": True})).status_code == 403

            # /auth/me includes auth_ctx & X-Authz-Version
            r_me = await ac.get("/api/v1/auth/me")
            assert r_me.status_code == 200
            assert r_me.headers.get("x-authz-version")
            me_ctx = r_me.json()["data"]["auth_ctx"]
            assert me_ctx["role_code"] == "HEAD_OFFICE_MANAGER"
            assert me_ctx["store_scope"] == "ALL_STORES"

            # Switch to SUPER_ADMIN
            active_user["u"] = sa
            # SUPER_ADMIN role is immutable (403 ROLE_IMMUTABLE)
            r_sa_mut = await ac.put(
                "/api/v1/users/roles/SUPER_ADMIN/permissions",
                json={"permissions": sorted(ALL_CAPABILITY_KEYS)},
            )
            assert r_sa_mut.status_code == 403
            assert r_sa_mut.json()["error_code"] == "ROLE_IMMUTABLE"

            # IT-locked capabilities rejected (403 CAPABILITY_IT_LOCKED)
            r_it_lock = await ac.put(
                "/api/v1/users/roles/STORE_MANAGER/permissions",
                json={"permissions": sorted(ROLE_PRESET_MAP["STORE_MANAGER"].permissions | {"users.manage"})},
            )
            assert r_it_lock.status_code == 403
            assert r_it_lock.json()["error_code"] == "CAPABILITY_IT_LOCKED"

            # Revoking sensitive cap `reports.view_financial` from STORE_MANAGER triggers bulk Tier-2 kill
            reduced_perms = sorted(ROLE_PRESET_MAP["STORE_MANAGER"].permissions - {"reports.view_financial"})
            r_rev = await ac.put(
                "/api/v1/users/roles/STORE_MANAGER/permissions",
                json={"permissions": reduced_perms, "reason": "Audit policy"},
            )
            assert r_rev.status_code == 200
            assert r_rev.json()["data"]["sessions_killed"] >= 1

            async with rbac_db() as check_db:
                sm_after = (await check_db.execute(select(User).where(User.id == sm.id))).scalar_one()
                rt_after = (await check_db.execute(select(RefreshToken).where(RefreshToken.user_id == sm.id))).scalar_one()
                assert sm_after.token_version >= 2
                assert rt_after.revoked_at is not None

            # CSV export of RBAC audit logs
            r_csv = await ac.get("/api/v1/users/rbac-audit-logs/export")
            assert r_csv.status_code == 200
            assert "text/csv" in r_csv.headers["content-type"]
            assert "ROLE_PERMISSIONS_UPDATED" in r_csv.text
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 4. 2-Tier Shadow Mode
# ---------------------------------------------------------------------------


def test_shadow_mode_writes_jsonl_diff_on_mismatch(tmp_path):
    diff_log = tmp_path / "shadow_diffs.jsonl"
    ctx = EffectiveAuthContext(
        user_id="u-sh-1",
        username="staff_shadow",
        full_name="Staff Shadow",
        role_code="STORE_STAFF",
        role_name_vi="Nhân viên cửa hàng",
        role_rank=20,
        default_route="/admin/orders",
        store_scope="SELECTED_STORES",
        allowed_store_ids=frozenset({"st-10001-id"}),
        allowed_store_codes=frozenset({"10001"}),
        allowed_stores=({"id": "st-10001-id", "code": "10001", "name": "Thao Dien", "is_primary": True},),
        primary_store_id="st-10001-id",
        primary_store_code="10001",
        permissions=frozenset(ROLE_PRESET_MAP["STORE_STAFF"].permissions),
        auth_source="LOCAL",
        authz_version=1,
        role_updated_at_ts=100,
        x_authz_version="1:100",
        needs_scope_review=False,
        is_active=True,
        portal_disabled=False,
    )
    fake_settings = SimpleNamespace(
        RBAC_ENFORCEMENT_MODE="shadow",
        RBAC_SHADOW_DIFF_LOG_PATH=str(diff_log),
    )
    with patch("app.services.authz_service.get_settings", return_value=fake_settings):
        authz_service.evaluate_shadow_diff(
            path="/api/v1/reports/analytics",
            method="GET",
            ctx=ctx,
            required_caps=("reports.view_operational",),
            require_all=False,
            v1_allow=True,
            v2_allow=False,
            v1_stores=[],
            v2_stores=["10001"],
        )
    assert diff_log.exists()
    lines = diff_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["v1_allow"] is True and entry["v2_allow"] is False
    assert entry["v1_stores"] == [] and entry["v2_stores"] == ["10001"]


# ---------------------------------------------------------------------------
# 5. Complete Endpoint Hardening & Un-Double-Mounting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_endpoint_hardening_payload_bypass_redaction_and_channels(rbac_db):
    async with rbac_db() as db:
        sa = await _create_v2_user(
            db, uid="sa-ep", username="sa_ep", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        ho = await _create_v2_user(
            db, uid="ho-ep", username="ho_ep", role_code="HEAD_OFFICE_MANAGER", store_scope="ALL_STORES"
        )
        cs = await _create_v2_user(
            db, uid="cs-ep", username="cs_ep", role_code="CS_DISPATCHER", store_scope="ALL_STORES"
        )
        auditor = await _create_v2_user(
            db, uid="aud-ep", username="aud_ep", role_code="FINANCE_AUDITOR", store_scope="ALL_STORES"
        )
        sm_10001 = await _create_v2_user(
            db, uid="sm-ep", username="sm_ep", role_code="STORE_MANAGER", store_scope="SELECTED_STORES", store_ids=["st-10001-id"]
        )
        unassigned_mgr = await _create_v2_user(
            db, uid="un-ep", username="un_ep", role_code="STORE_MANAGER", store_scope="UNASSIGNED", store_ids=[]
        )
        # Create staff without orders.cancel (simulate Q7 toggled off via DB RolePermission)
        staff_10001 = await _create_v2_user(
            db, uid="st-ep", username="st_ep", role_code="STORE_STAFF", store_scope="SELECTED_STORES", store_ids=["st-10001-id"]
        )

    async def override_get_db():
        async with rbac_db() as s:
            yield s

    active_user = {"u": staff_10001}
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_optional_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: active_user["u"]
    app.dependency_overrides[get_current_active_user] = lambda: active_user["u"]

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # A. PATCH /orders/{id}/status CANCELLED payload bypass check when lacking orders.cancel
            async with rbac_db() as mod_db:
                from sqlalchemy import delete as sa_delete
                await mod_db.execute(
                    sa_delete(RolePermission).where(
                        RolePermission.role_id == staff_10001.role_id,
                        RolePermission.permission_key == "orders.cancel",
                    )
                )
                mod_db.add(
                    UnifiedOrder(
                        id="ord-1",
                        order_code="NAM-TEST-1",
                        channel_order_id="CH-ORD-1",
                        channel_id="ch-sm-id",
                        store_id="st-10001-id",
                        status=UnifiedOrderStatus.PENDING,
                        total_amount=100000.0,
                        subtotal_amount=100000.0,
                    )
                )
                await mod_db.commit()
                active_user["u"] = (
                    await mod_db.execute(select(User).where(User.id == staff_10001.id))
                ).scalar_one()

            r_cancel_bypass = await ac.patch(
                "/api/v1/orders/ord-1/status",
                json={"new_status": "CANCELLED", "cancellation_reason": "Khách hủy đơn hàng"},
            )
            assert r_cancel_bypass.status_code == 403, r_cancel_bypass.text

            # B. Revenue & CSV financial redaction for CS_DISPATCHER (has operational, lacks reports.view_financial)
            active_user["u"] = cs
            with patch(
                "app.api.v1.reports.report_service.get_full_analytics",
                AsyncMock(
                    return_value={
                        "summary": {
                            "total_orders": 5,
                            "total_gross_revenue": 1500000.0,
                            "estimated_net_payout": 1200000.0,
                            "average_order_value": 300000.0,
                        },
                        "channels": [
                            {
                                "channel_code": "GRAB",
                                "channel_name": "GrabMart",
                                "order_count": 5,
                                "revenue": 1500000.0,
                                "share_percentage": 100.0,
                            }
                        ],
                        "stores": [
                            {
                                "store_id": "st-10001-id",
                                "store_code": "10001",
                                "store_name": "Thao Dien",
                                "order_count": 5,
                                "revenue": 1500000.0,
                                "share_percentage": 100.0,
                            }
                        ],
                        "daily_trends": [],
                    }
                ),
            ):
                r_rep = await ac.get("/api/v1/reports/analytics")
                assert r_rep.status_code == 200
                rep_data = r_rep.json()["data"]
                assert rep_data["summary"]["total_orders"] == 5
                assert rep_data["summary"]["total_gross_revenue"] is None
                assert rep_data["summary"]["estimated_net_payout"] is None
                assert rep_data["channels"][0]["revenue"] is None
                assert rep_data["stores"][0]["revenue"] is None

            assert (await ac.get("/api/v1/reports/reconciliation")).status_code == 403

            # Q5 customer search: CS & (enabled) STAFF allowed, FINANCE_AUDITOR 403
            from app.services.quick_order_service import quick_order_service

            async with rbac_db() as qo_db:
                await quick_order_service.update_allowed_roles(
                    qo_db, ["CS", "STORE_MANAGER", "STAFF"], updated_by="sa_ep"
                )
            with patch(
                "app.modules.haravan.customer_service.haravan_customer_service.search_customers",
                AsyncMock(return_value=[{"id": "c-1", "full_name": "Khach A"}]),
            ):
                assert (await ac.get("/api/v1/haravan/customers/search?q=090")).status_code == 200
                active_user["u"] = staff_10001
                assert (await ac.get("/api/v1/haravan/customers/search?q=090")).status_code == 200
                active_user["u"] = auditor
                assert (await ac.get("/api/v1/haravan/customers/search?q=090")).status_code == 403

            # C. System endpoints: HEAD_OFFICE_MANAGER gets redacted health/errors, 403 on mutations
            active_user["u"] = ho
            fake_err = SimpleNamespace(
                id="err-1",
                error_code="DB_CONN_ERR",
                module="DATABASE",
                severity="ERROR",
                resolution_status="OPEN",
                message="DB fail at 10.0.0.5:5432",
                endpoint="/api/v1/orders",
                http_method="GET",
                http_status_code=500,
                stack_trace="Traceback secret",
                request_payload={"password": "secret"},
                client_ip="10.0.0.99",
                user_id=None,
                occurrence_count=1,
                resolved_by=None,
                resolved_at=None,
                resolution_notes=None,
                last_occurred_at=datetime.now(timezone.utc),
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            with patch(
                "app.api.v1.system.error_service.list_errors",
                AsyncMock(return_value=([fake_err], 1)),
            ):
                r_errs = await ac.get("/api/v1/system/errors")
                assert r_errs.status_code == 200
                err_item = r_errs.json()["data"]["items"][0]
                assert err_item["stack_trace"] is None
                assert err_item["request_payload"] is None
                assert err_item["client_ip"] is None
                assert "10.0.0.5:5432" not in err_item["message"]

            assert (await ac.post("/api/v1/system/test-error")).status_code == 403
            assert (await ac.post("/api/v1/system/audits/run")).status_code == 403

            # D. Cross-channel inspect & sync_price privilege check
            active_user["u"] = auditor
            assert (await ac.get("/api/v1/inventory/cross-channel/search?q=SKU")).status_code == 403
            assert (await ac.get("/api/v1/system/health")).status_code == 403

            active_user["u"] = sm_10001
            assert (
                await ac.post(
                    "/api/v1/inventory/cross-channel/SKU-1/resync",
                    json={"store_codes": ["10001"], "sync_stock": True, "sync_price": True},
                )
            ).status_code == 403

            # E. GrabMart reconcile fail-closed for UNASSIGNED + un-double-mounted root 404
            active_user["u"] = unassigned_mgr
            assert (await ac.post("/api/v1/grabmart/orders/reconcile")).status_code == 403
            assert (await ac.post("/grabmart/orders/reconcile")).status_code == 404

            # F. Shopee Mall & ShopeeMart un-double-mounted root 404 + partner shop isolation
            assert (await ac.get("/shopee/status")).status_code == 404
            assert (await ac.get("/shopeemart/orders/SN123/escrow")).status_code == 404
            active_user["u"] = sm_10001
            assert (await ac.get("/api/v1/shopeemart/orders/SN123/escrow?shop_id=1925850999")).status_code == 403
            assert (
                await ac.post(
                    "/api/v1/shopeemart/product/batch-outlet-stock",
                    json={"outlet_stock_list": [{"item_id": 1, "outlet_shop_id": 1925850999, "normal_stock": 5}]},
                )
            ).status_code == 403
            assert (await ac.get("/api/v1/shopee/returns")).status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_gate_regressions_fixes_1_through_8(rbac_db):
    from app.api.deps import require_super_admin
    from app.models.haravan_order import HaravanOrder
    from app.models.product import Product
    from app.services.cross_channel_stock_service import CrossChannelStockService
    from app.services.haravan_order_service import haravan_order_service
    from app.services.report_service import ReportService

    async with rbac_db() as db:
        sa = await _create_v2_user(
            db, uid="sa-g1", username="sa_g1", role_code="SUPER_ADMIN", store_scope="ALL_STORES", is_superuser=True
        )
        # Backfilled STORE_STAFF with stale is_superuser=True MUST NOT satisfy Last-SUPER_ADMIN count!
        stale_staff = await _create_v2_user(
            db,
            uid="st-stale-sa",
            username="st_stale_sa",
            role_code="STORE_STAFF",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
            is_superuser=True,
        )
        sm = await _create_v2_user(
            db,
            uid="sm-g1",
            username="sm_g1",
            role_code="STORE_MANAGER",
            store_scope="SELECTED_STORES",
            store_ids=["st-10001-id"],
        )
        sm_id = str(sm.id)

        # Item 3: Last-SUPER_ADMIN still returns 409 even when stale_staff has is_superuser=True
        sa_ctx = await authz_service.resolve_context(sa, db)
        with pytest.raises(Exception) as exc_info:
            await authz_service.assert_not_last_super_admin(
                db,
                target_user=sa,
                target_ctx=sa_ctx,
                will_be_active=False,
                will_be_portal_disabled=False,
                new_role_code="SUPER_ADMIN",
            )
        assert getattr(exc_info.value, "status_code", None) == 409
        assert getattr(exc_info.value, "error_code", None) == "LAST_SUPER_ADMIN_PROTECTED"

        # Item 1: UNASSIGNED / 0-row SELECTED_STORES never falls back to user.store.code
        fake_store = Store(id="st-10001-id", code="10001", name="Thao Dien")
        unassigned_u = User(
            id="un-leak-1",
            username="un_leak",
            email="unleak@naman.vn",
            role="STAFF",
            role_id=deterministic_role_id("STORE_STAFF"),
            store_scope="UNASSIGNED",
            store_id=fake_store.id,
            store=fake_store,
            is_active=True,
        )
        assert haravan_order_service._get_user_store_codes(unassigned_u) == []
        assert haravan_order_service._get_user_store(unassigned_u) is None

        # Item 4: ReportService multi-store Haravan filter
        db.add_all([
            HaravanOrder(
                id="hrv-1",
                order_number="#H1",
                assigned_store="10001",
                is_decoy=False,
                total_price=100000.0,
                internal={"assigned_store": "10001"},
            ),
            HaravanOrder(
                id="hrv-2",
                order_number="#H2",
                assigned_store="10004",
                is_decoy=False,
                total_price=200000.0,
                internal={"assigned_store": "10004"},
            ),
        ])
        db.add(Product(id="prod-g1", sku="SKU-G1", name="Test SKU", base_price=10000.0, is_active=True))
        await db.commit()
        hrv_res = await ReportService._fetch_haravan_orders_for_report(db=db, store_codes=["10001"])
        assert [o.store_code for o in hrv_res] == ["10001"]
        assert await ReportService._fetch_haravan_orders_for_report(db=db, store_codes=[]) == []

        # Item 8: CrossChannelStockService skips chain-wide HARAVAN & SHOPEE when branch-scoped
        resync_out = await CrossChannelStockService.resync_product_stock(
            db,
            "SKU-G1",
            channels=["HARAVAN", "SHOPEE"],
            allowed_store_codes={"10001"},
            refresh_from_arito=False,
            verify_after=False,
        )
        by_ch = {c["channel_code"]: c for c in resync_out["channel_results"]}
        assert by_ch["HARAVAN"]["skipped"] is True
        assert by_ch["SHOPEE"]["skipped"] is True
        await db.refresh(sa)

    # Item 6: MagicMock safety & _CompatUserGuard legacy mode
    magic_sa = MagicMock(is_active=True, is_superuser=True, role="SUPER_ADMIN")
    magic_ctx = await authz_service.resolve_context(magic_sa, None)
    assert magic_ctx.role_code == "SUPER_ADMIN"
    assert magic_ctx.can("system.admin") is True

    with patch("app.api.deps.get_settings", return_value=SimpleNamespace(RBAC_ENFORCEMENT_MODE="legacy")):
        assert await require_super_admin(magic_sa) is magic_sa

    # Item 2 & 5: portal_disabled True -> False preserves SELECTED_STORES & primary_store_id validated
    async def override_get_db():
        async with rbac_db() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: sa
    app.dependency_overrides[get_current_active_user] = lambda: sa
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r_off = await ac.put(f"/api/v1/users/{sm_id}", json={"portal_disabled": True})
            assert r_off.status_code == 200
            r_on = await ac.put(f"/api/v1/users/{sm_id}", json={"portal_disabled": False})
            assert r_on.status_code == 200
            u_data = r_on.json()["data"]
            assert u_data["store_scope"] == "SELECTED_STORES"
            assert u_data["store_id"] == "st-10001-id"

            # primary_store_id outside store_ids -> 400
            r_bad_prim = await ac.post(
                "/api/v1/users",
                json={
                    "username": "bad_prim_u",
                    "email": "badprim@naman.vn",
                    "full_name": "Bad Primary",
                    "password": "StrongPassword99!",
                    "role": "STAFF",
                    "store_scope": "SELECTED_STORES",
                    "store_ids": ["10001"],
                    "primary_store_id": "10004",
                },
            )
            assert r_bad_prim.status_code == 400
    finally:
        app.dependency_overrides.clear()
