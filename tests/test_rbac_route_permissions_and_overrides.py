from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from app.core.database import Base, get_db, get_optional_db
from app.core.rbac import ROLE_PRESET_MAP, WEB_ROUTES, ensure_rbac_seeded
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models.rbac import RbacAuditLog, Role, UserStore
from app.models.store import Store
from app.models.user import User
from app.services.authz_service import authz_service


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


async def _setup_route_rbac_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as db:
        role_ids = await ensure_rbac_seeded(db)
        st1 = Store(id="st-10001", code="10001", name="Thảo Điền", is_active=True)
        db.add(st1)
        await db.flush()

        def _mk(uid, username, role_code, store_scope, store_id=None, store_ids=()):
            preset = ROLE_PRESET_MAP[role_code]
            u = User(
                id=uid,
                username=username,
                email=f"{username}@namanmarket.com",
                hashed_password=hash_password("StrongPass123!"),
                full_name=f"User {username}",
                role=preset.legacy_role,
                role_id=role_ids[role_code],
                store_scope=store_scope,
                store_id=store_id,
                auth_source="LOCAL",
                is_active=True,
                portal_disabled=False,
                is_superuser=(role_code == "SUPER_ADMIN"),
                authz_version=1,
            )
            db.add(u)
            for idx, sid in enumerate(store_ids):
                db.add(UserStore(user_id=uid, store_id=sid, is_primary=(idx == 0)))
            return u

        users = {
            "super": _mk("u-sa", "sa_route", "SUPER_ADMIN", "ALL_STORES"),
            "ho": _mk("u-ho", "ho_route", "HEAD_OFFICE_MANAGER", "ALL_STORES"),
            "staff": _mk(
                "u-stf",
                "staff_route",
                "STORE_STAFF",
                "SELECTED_STORES",
                store_id="st-10001",
                store_ids=("st-10001",),
            ),
        }
        await db.commit()
    return engine, session_factory, users


@pytest.mark.asyncio
async def test_role_route_matrix_and_user_overrides_end_to_end(client):
    engine, session_factory, users = await _setup_route_rbac_db()
    try:
        async with session_factory() as db:
            async def _override_db():
                yield db

            app.dependency_overrides[get_db] = _override_db
            app.dependency_overrides[get_optional_db] = _override_db

            sa_tok, _ = create_access_token({"sub": "u-sa", "ver": 0})
            sa_headers = {"Authorization": f"Bearer {sa_tok}"}

            # 1. GET /api/v1/users/roles returns canonical routes + role effective_routes
            r_roles = client.get("/api/v1/users/roles", headers=sa_headers)
            assert r_roles.status_code == 200
            payload = r_roles.json()["data"]
            assert len(payload["routes"]) == len(WEB_ROUTES)
            staff_role = next(r for r in payload["roles"] if r["code"] == "STORE_STAFF")
            assert "route.orders" in staff_role["effective_routes"]
            assert "route.inventory" in staff_role["effective_routes"]
            assert "route.reports" not in staff_role["effective_routes"]

            # 2. IT-locked & immutable guards on Role routes
            r_imm = client.put(
                "/api/v1/users/roles/SUPER_ADMIN/routes",
                headers=sa_headers,
                json={"routes": {"route.orders": False}, "reason": "test"},
            )
            assert r_imm.status_code == 403

            r_lock = client.put(
                "/api/v1/users/roles/STORE_STAFF/routes",
                headers=sa_headers,
                json={"routes": {"route.backup_monitor": True}, "reason": "test"},
            )
            assert r_lock.status_code == 403

            # 3. Role-level update: revoke route.inventory and grant route.reports on STORE_STAFF
            r_upd = client.put(
                "/api/v1/users/roles/STORE_STAFF/routes",
                headers=sa_headers,
                json={
                    "routes": {
                        "route.orders": True,
                        "route.inventory": False,
                        "route.reports": True,
                    },
                    "reason": "Chặn kho, mở báo cáo vận hành cho nhân viên",
                },
            )
            assert r_upd.status_code == 200
            d_upd = r_upd.json()["data"]
            assert "route.inventory" not in d_upd["effective_routes"]
            assert "route.reports" in d_upd["effective_routes"]
            assert "route.inventory" in d_upd["revoked_routes"]

            async def _load_staff():
                return (
                    await db.execute(
                        select(User)
                        .options(
                            selectinload(User.store),
                            selectinload(User.rbac_role).selectinload(Role.permissions),
                            selectinload(User.rbac_role).selectinload(Role.route_permissions),
                            selectinload(User.assigned_stores).selectinload(UserStore.store),
                            selectinload(User.route_overrides),
                        )
                        .where(User.id == "u-stf")
                    )
                ).scalar_one()

            staff_user = await _load_staff()
            staff_ctx = await authz_service.resolve_context(staff_user, db)
            assert not staff_ctx.can_access_route("route.inventory")
            assert staff_ctx.can_access_route("route.reports")
            assert staff_ctx.can("reports.view_operational")  # read API capability granted with route!

            # SSR checks reflect Role route matrix
            with patch("app.web.router._get_authenticated_web_user", new=AsyncMock(return_value=staff_user)):
                res_inv_403 = client.get("/admin/inventory", follow_redirects=False)
                assert res_inv_403.status_code == 403
                res_rep_200 = client.get("/admin/reports", follow_redirects=False)
                assert res_rep_200.status_code == 200
                assert 'data-nav-route="route.reports"' in res_rep_200.text
                assert 'data-nav-route="route.inventory"' not in res_rep_200.text

            # 4. Per-user overrides: ALLOW route.inventory back, DENY route.orders for this specific staff
            r_ov_lock = client.put(
                "/api/v1/users/u-stf/route-overrides",
                headers=sa_headers,
                json={"overrides": {"route.haravan_decoy": "ALLOW"}, "reason": "should fail"},
            )
            assert r_ov_lock.status_code == 403

            r_ov_sa = client.put(
                "/api/v1/users/u-sa/route-overrides",
                headers=sa_headers,
                json={"overrides": {"route.orders": "DENY"}, "reason": "should fail"},
            )
            assert r_ov_sa.status_code == 403

            r_ov = client.put(
                "/api/v1/users/u-stf/route-overrides",
                headers=sa_headers,
                json={
                    "overrides": {
                        "route.inventory": "ALLOW",
                        "route.orders": "DENY",
                    },
                    "reason": "Nhân viên này chỉ làm kho & báo cáo",
                },
            )
            assert r_ov.status_code == 200
            d_ov = r_ov.json()["data"]
            assert d_ov["overrides"] == {"route.inventory": "ALLOW", "route.orders": "DENY"}
            assert "route.inventory" in d_ov["effective_routes"]
            assert "route.orders" not in d_ov["effective_routes"]
            assert "route.orders" in d_ov["revoked_routes"]

            # Verify UserResponse carries route_overrides
            r_get_u = client.get("/api/v1/users/u-stf", headers=sa_headers)
            assert r_get_u.status_code == 200
            assert r_get_u.json()["data"]["route_overrides"] == {
                "route.inventory": "ALLOW",
                "route.orders": "DENY",
            }

            staff_user2 = await _load_staff()
            with patch("app.web.router._get_authenticated_web_user", new=AsyncMock(return_value=staff_user2)):
                # Denied route.orders -> 403; allowed override route.inventory -> 200
                assert client.get("/admin/orders", follow_redirects=False).status_code == 403
                r_inv_ok = client.get("/admin/inventory", follow_redirects=False)
                assert r_inv_ok.status_code == 200
                assert 'data-nav-route="route.inventory"' in r_inv_ok.text
                assert 'data-nav-route="route.orders"' not in r_inv_ok.text

                # Anti-redirect-loop: default_route (/admin/orders) is denied -> '/' redirects to next allowed route!
                r_home = client.get("/", follow_redirects=False)
                assert r_home.status_code == 302
                assert r_home.headers["location"] != "/admin/orders"
                assert r_home.headers["location"] in ("/admin/inventory", "/admin/stock-check", "/admin/reports", "/admin/promotions")

            # 5. Reset override via INHERIT restores Role behavior
            r_ov_reset = client.put(
                "/api/v1/users/u-stf/route-overrides",
                headers=sa_headers,
                json={"overrides": {"route.inventory": "INHERIT", "route.orders": "INHERIT"}, "reason": "reset"},
            )
            assert r_ov_reset.status_code == 200
            assert r_ov_reset.json()["data"]["overrides"] == {}

            # 6. Verify RBAC audit log recorded both role & user route mutations
            audits = (
                await db.execute(
                    select(RbacAuditLog).where(
                        RbacAuditLog.action.in_(["ROLE_PERMISSIONS_UPDATED", "USER_ROUTE_OVERRIDES_UPDATED"])
                    )
                )
            ).scalars().all()
            actions = {a.action for a in audits}
            assert "ROLE_PERMISSIONS_UPDATED" in actions
            assert "USER_ROUTE_OVERRIDES_UPDATED" in actions
    finally:
        await engine.dispose()
