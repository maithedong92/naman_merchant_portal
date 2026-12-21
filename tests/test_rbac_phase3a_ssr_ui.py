import json
from pathlib import Path
import re
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base, get_optional_db
from app.core.rbac import ROLE_PRESET_MAP, ensure_rbac_seeded
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models.rbac import Role, UserStore
from app.models.store import Store
from app.models.user import User, UserRole


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


async def _setup_v2_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as db:
        role_ids = await ensure_rbac_seeded(db)
        st1 = Store(id="st-10001", code="10001", name="Thảo Điền", is_active=True)
        st4 = Store(id="st-10004", code="10004", name="Hưng Phúc", is_active=True)
        db.add_all([st1, st4])
        await db.flush()

        def _mk(uid, username, role_code, store_scope, store_id=None, auth_source="LOCAL", store_ids=()):
            preset = ROLE_PRESET_MAP[role_code]
            u = User(
                id=uid,
                username=username,
                email=f"{username}@namanmarket.com",
                hashed_password=hash_password("StrongPass123!"),
                full_name=f"Name {username}",
                role=preset.legacy_role,
                role_id=role_ids[role_code],
                store_scope=store_scope,
                store_id=store_id,
                auth_source=auth_source,
                is_active=True,
                portal_disabled=False,
                is_superuser=(role_code == "SUPER_ADMIN"),
                authz_version=3,
            )
            db.add(u)
            for idx, sid in enumerate(store_ids):
                db.add(UserStore(user_id=uid, store_id=sid, is_primary=(idx == 0)))
            return u

        users = {
            "super": _mk("u-sa", "superadmin1", "SUPER_ADMIN", "ALL_STORES"),
            "ho": _mk("u-ho", "homgr1", "HEAD_OFFICE_MANAGER", "ALL_STORES"),
            "mkt": _mk("u-mkt", "mktops1", "MARKETING_OPS", "ALL_STORES"),
            "cs": _mk("u-cs", "csdisp1", "CS_DISPATCHER", "ALL_STORES"),
            "fin": _mk("u-fin", "finaud1", "FINANCE_AUDITOR", "ALL_STORES"),
            "bm": _mk("u-bm", "bm10004", "STORE_MANAGER", "SELECTED_STORES", store_id="st-10004", store_ids=("st-10004",)),
            "staff": _mk("u-stf", "staff10001", "STORE_STAFF", "SELECTED_STORES", store_id="st-10001", store_ids=("st-10001",)),
            "multi_bm": _mk("u-mbm", "multibm", "CLUSTER_MANAGER", "SELECTED_STORES", store_id="st-10001", store_ids=("st-10001", "st-10004")),
            "unassigned": _mk("u-una", "poppies_new", "STORE_STAFF", "UNASSIGNED", store_id=None, auth_source="POPPIES_SYNCED"),
        }
        await db.commit()
    return engine, session_factory, users


@pytest.mark.asyncio
async def test_ssr_fail_closed_503_unassigned_and_route_gates(client):
    engine, session_factory, users = await _setup_v2_db()
    try:
        # 1. DB error in _get_authenticated_web_user -> 503 WITHOUT deleting cookie or redirecting to login
        tok, _ = create_access_token({"sub": "u-sa", "ver": 0})
        failing_db = AsyncMock()
        failing_db.execute = AsyncMock(side_effect=SQLAlchemyError("PostgreSQL down"))
        app.dependency_overrides[get_optional_db] = lambda: failing_db
        client.cookies.set("naman_access_token", tok)
        res_503 = client.get("/admin/orders", follow_redirects=False)
        assert res_503.status_code == 503
        assert "naman_access_token" not in res_503.headers.get("set-cookie", "")
        client.cookies.clear()
        app.dependency_overrides.clear()

        # 2. Unauthenticated request preserves ?redirect=
        res_anon = client.get("/admin/reports?tab=1", follow_redirects=False)
        assert res_anon.status_code == 302
        assert res_anon.headers["location"].startswith("/admin/login?redirect=")

        async with session_factory() as db:
            async def _override_db():
                yield db

            app.dependency_overrides[get_optional_db] = _override_db

            async def _as_user(key):
                from sqlalchemy import select
                from sqlalchemy.orm import selectinload

                u_id = users[key].id
                u = (
                    await db.execute(
                        select(User)
                        .options(
                            selectinload(User.store),
                            selectinload(User.rbac_role).selectinload(Role.permissions),
                            selectinload(User.assigned_stores).selectinload(UserStore.store),
                        )
                        .where(User.id == u_id)
                    )
                ).scalar_one()
                return patch("app.web.router._get_authenticated_web_user", new=AsyncMock(return_value=u))

            # 3. UNASSIGNED POPPIES_SYNCED user redirects to /admin/onboarding-pending and renders 200 holding screen
            with await _as_user("unassigned"):
                for protected_path in ("/", "/admin", "/admin/orders", "/admin/inventory", "/admin/users"):
                    r = client.get(protected_path, follow_redirects=False)
                    assert r.status_code == 302
                    assert r.headers["location"] == "/admin/onboarding-pending"

                r_ob = client.get("/admin/onboarding-pending", follow_redirects=False)
                assert r_ob.status_code == 200
                assert "X-Authz-Version" in r_ob.headers
                assert "Name poppies_new" in r_ob.text
                assert "@poppies_new" in r_ob.text
                assert "Kiểm tra lại quyền truy cập" in r_ob.text
                assert "⚠️ Chưa gán chi nhánh" in r_ob.text
                html_body_only = r_ob.text.split("<script")[0]
                assert "Toàn chuỗi" not in html_body_only
                assert "🌐 Toàn chuỗi" not in html_body_only

            # 4. Assigned STORE_STAFF: /admin -> /admin/orders, /admin/onboarding-pending -> /admin/orders,
            #    /admin/users & /system-status & /admin/haravan-decoy -> 403 HTML!
            with await _as_user("staff"):
                assert client.get("/admin", follow_redirects=False).headers["location"] == "/admin/orders"
                assert client.get("/admin/onboarding-pending", follow_redirects=False).headers["location"] == "/admin/orders"
                assert client.get("/admin/orders").status_code == 200
                assert client.get("/admin/inventory").status_code == 200
                assert client.get("/admin/stock-check").status_code == 200
                assert client.get("/admin/promotions").status_code == 200
                for forbidden_path in ("/admin/users", "/system-status", "/admin/haravan-decoy", "/admin/reports"):
                    r_403 = client.get(forbidden_path, follow_redirects=False)
                    assert r_403.status_code == 403, f"Expected 403 on {forbidden_path}, got {r_403.status_code}"
                    assert "text/html" in r_403.headers["content-type"]

            # 4b. FINANCE_AUDITOR: /admin/reports 200, /admin/stock-check & /admin/users -> 403 HTML
            with await _as_user("fin"):
                assert client.get("/admin/reports").status_code == 200
                assert client.get("/admin/stock-check", follow_redirects=False).status_code == 403
                assert client.get("/admin/users", follow_redirects=False).status_code == 403

            # 5. HEAD_OFFICE_MANAGER: /admin/users & /system-status 200 read-only; /admin/haravan-decoy 403
            with await _as_user("ho"):
                r_users = client.get("/admin/users")
                assert r_users.status_code == 200
                assert "Quản Lý Người Dùng & Phân Quyền Chi Nhánh" in r_users.text
                assert 'id="btn-open-create-local"' not in r_users.text
                assert 'id="btn-open-poppies-sync"' in r_users.text

                r_sys = client.get("/system-status")
                assert r_sys.status_code == 200
                assert 'id="btn-bulk-resolve-errors"' not in r_sys.text
                assert 'id="btn-run-audit-now"' not in r_sys.text

                assert client.get("/admin/haravan-decoy", follow_redirects=False).status_code == 403

            # 6. STORE_MANAGER (channels.view without system.view_health or system.admin):
            #    /admin 200 without system health cards/banner/polling or system.admin OAuth buttons
            with await _as_user("bm"):
                r_dash = client.get("/admin")
                assert r_dash.status_code == 200
                assert 'id="kpi-status-badge"' not in r_dash.text
                assert 'id="kpi-open-errors"' not in r_dash.text
                assert 'id="btn-sync-poppies-channels"' not in r_dash.text
                assert 'id="btn-shopeemart-oauth"' not in r_dash.text
                assert "window.can('system.view_health')" in r_dash.text

            # 7. STORE_MANAGER (10004): orders & inventory & stock-check SSR checks
            with await _as_user("bm"):
                r_ord = client.get("/admin/orders")
                assert r_ord.status_code == 200
                assert 'id="kpi-revenue-today"' in r_ord.text
                assert 'id="auth-ctx-json"' in r_ord.text
                ctx_match = re.search(r'<script id="auth-ctx-json" type="application/json">(.*?)</script>', r_ord.text)
                assert ctx_match is not None
                ctx_json = json.loads(ctx_match.group(1))
                assert ctx_json["primary_store_code"] == "10004"
                assert ctx_json["store_scope"] == "SELECTED_STORES"

                r_inv = client.get("/admin/inventory")
                assert r_inv.status_code == 200
                assert 'data-store="10004"' in r_inv.text
                assert 'data-store="10001"' not in r_inv.text

                r_sc = client.get("/admin/stock-check")
                assert r_sc.status_code == 200
                assert 'id="chk-sync-price"' not in r_sc.text

            # 8. CS_DISPATCHER & STORE_STAFF: /admin/orders hides revenue KPI; /admin/reports hides financial KPIs & CSV export
            with await _as_user("staff"):
                r_ord_stf = client.get("/admin/orders")
                assert r_ord_stf.status_code == 200
                assert 'id="kpi-revenue-today"' not in r_ord_stf.text

            with await _as_user("cs"):
                r_ord_cs = client.get("/admin/orders")
                assert r_ord_cs.status_code == 200
                assert 'id="kpi-revenue-today"' not in r_ord_cs.text

                r_rep = client.get("/admin/reports")
                assert r_rep.status_code == 200
                assert 'id="kpi-card-gross"' not in r_rep.text
                assert 'id="kpi-card-net"' not in r_rep.text
                assert 'id="reconciliation-ledger-section"' not in r_rep.text
                assert 'id="btn-export-reconciliation"' not in r_rep.text

            # 9. SUPER_ADMIN: full access incl. /admin/haravan-decoy & matrix save & create local user
            with await _as_user("super"):
                assert client.get("/admin/haravan-decoy").status_code == 200
                r_users_sa = client.get("/admin/users")
                assert r_users_sa.status_code == 200
                assert 'id="btn-open-create-local"' in r_users_sa.text
                assert 'id="modal-blast-radius"' in r_users_sa.text

                r_sc_sa = client.get("/admin/stock-check")
                assert r_sc_sa.status_code == 200
                assert 'id="chk-sync-price"' in r_sc_sa.text

                r_rep_sa = client.get("/admin/reports")
                assert r_rep_sa.status_code == 200
                assert 'id="kpi-card-gross"' in r_rep_sa.text
                assert 'id="reconciliation-ledger-section"' in r_rep_sa.text
                assert 'id="btn-export-reconciliation"' in r_rep_sa.text

            # 10. /preview* gated behind settings.DEBUG
            with patch("app.web.router.settings.DEBUG", False):
                assert client.get("/preview").status_code == 404
                assert client.get("/preview/option3").status_code == 404
            with patch("app.web.router.settings.DEBUG", True):
                assert client.get("/preview").status_code == 200

            # 11. /admin redirect-loop protection when channels.view is revoked from STORE_MANAGER (default_route='/admin')
            from sqlalchemy import delete, select
            from app.models.rbac import RolePermission
            bm_role_id = users["bm"].role_id
            await db.execute(
                delete(RolePermission).where(
                    RolePermission.role_id == bm_role_id,
                    RolePermission.permission_key == "channels.view",
                )
            )
            await db.commit()
            db.expire_all()
            with await _as_user("bm"):
                r_no_ch = client.get("/admin", follow_redirects=False)
                assert r_no_ch.status_code == 302
                assert r_no_ch.headers["location"] == "/admin/orders"

            # 12. If ALL page capabilities are revoked from STORE_MANAGER, /admin returns 403 HTML (never loops!)
            await db.execute(delete(RolePermission).where(RolePermission.role_id == bm_role_id))
            await db.commit()
            db.expire_all()
            with await _as_user("bm"):
                r_no_caps = client.get("/admin", follow_redirects=False)
                assert r_no_caps.status_code == 403
                assert "text/html" in r_no_caps.headers["content-type"]
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


def test_ssr_templates_static_invariants_and_tailwind_coverage():
    base_html = Path("app/templates/base.html").read_text(encoding="utf-8")
    assert 'id="authz-updated-banner"' in base_html
    assert "X-Authz-Version" in base_html
    assert "window.can = function(cap)" in base_html
    assert "window.hasAnyCap = function(...caps)" in base_html
    assert "window.currentStoreScope = function()" in base_html
    assert "if (window.can('orders.view') && window.currentStoreScope().store_scope !== 'UNASSIGNED')" in base_html
    assert "acct-poppies-pw-notice" in base_html
    assert "acct-change-pw-form" in base_html

    login_html = Path("app/templates/login.html").read_text(encoding="utf-8")
    assert "/admin/onboarding-pending" in login_html
    assert "default_route" in login_html

    users_html = Path("app/templates/users.html").read_text(encoding="utf-8")
    assert "Quản Lý Người Dùng & Phân Quyền Chi Nhánh" in users_html
    assert users_html.count("/api/v1/users/${encodeURIComponent(userId)}") == 4
    assert "naman_internal_app" not in users_html
    assert "users-tab-accounts" in users_html
    assert "users-tab-roles" in users_html
    assert "users-tab-audits" in users_html
    assert "modal-blast-radius" in users_html
    assert "edit-all-stores-confirm-chk" in users_html
    assert "edit-poppies-readonly-banner" in users_html
    assert not re.search(r"\b(?:bg|text|border|ring)-(?:purple|violet|fuchsia)-\d+\b", users_html)

    reports_html = Path("app/templates/reports.html").read_text(encoding="utf-8")
    assert "function escapeHtml(" not in reports_html
    assert "hasReportsGlobalAccess" not in reports_html
    assert "Tất cả 5 chi nhánh Nam An" not in reports_html

    stock_html = Path("app/templates/stock_check.html").read_text(encoding="utf-8")
    assert "window.can('inventory.update_stock')" in stock_html

    inv_html = Path("app/templates/inventory.html").read_text(encoding="utf-8")
    assert "<!-- Store Branch Selector Tabs -->" in inv_html
    assert "/api/v1/inventory/poppies/sync-stock?store_code=${encodeURIComponent(currentStoreCode)}" in inv_html
    assert "confirmMsg" in inv_html

    orders_html = Path("app/templates/orders.html").read_text(encoding="utf-8")
    assert "btn-download-shopee-awb-pdf" in orders_html
    assert "getOrderCaps().canProcess" in orders_html

    promo_html = Path("app/templates/promotions.html").read_text(encoding="utf-8")
    assert "data-promo-code" in promo_html
    assert "this.dataset.promoCode" in promo_html

    css = Path("app/static/css/tailwind.css").read_text(encoding="utf-8")
    for req_tok in ("shadow-2xs", "backdrop-blur-xs", "shadow-apple-card", "shadow-apple-dropdown"):
        assert req_tok in css

    # Verify newly added classes in onboarding_pending.html and static HTML of users.html exist in compiled CSS
    for tpl_path in ("app/templates/onboarding_pending.html", "app/templates/users.html"):
        raw = Path(tpl_path).read_text(encoding="utf-8")
        html_part = raw.split("<script>")[0]
        clean_html = re.sub(r"\{\%.*?\%\}|\{\{.*?\}\}", " ", html_part, flags=re.DOTALL)
        for cls_attr in re.findall(r'class="([^"]+)"', clean_html):
            for tok in cls_attr.split():
                if not tok or "{" in tok or "}" in tok:
                    continue
                escaped = (
                    tok.replace(":", r"\:")
                    .replace("/", r"\/")
                    .replace("[", r"\[")
                    .replace("]", r"\]")
                    .replace(".", r"\.")
                )
                assert (f".{escaped}" in css or f".{tok}" in css), f"Missing Tailwind class '{tok}' in {tpl_path}"
