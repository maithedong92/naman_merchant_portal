from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
from unittest.mock import AsyncMock

from alembic import command
from alembic.config import Config
import pytest
import pytest_asyncio
from sqlalchemy import create_engine, inspect as sa_inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import Base
from app.core.exceptions import BadRequestError, ConflictError, UnauthorizedError
from app.core.rbac import (
    ALL_CAPABILITY_KEYS,
    CAPABILITIES,
    CAPABILITY_MAP,
    IT_LOCKED_CAPABILITIES,
    ROLE_PRESETS,
    ROLE_PRESET_MAP,
    ScopeMode,
    ensure_rbac_seeded,
    expand_implied_permissions,
)
from app.core.security import create_refresh_token, hash_password, hash_token
from app.models.rbac import RbacAuditLog, Role, RolePermission, UserStore
from app.models.store import Store
from app.models.user import RefreshToken, User, UserRole
from app.schemas.auth import AuthContextResponse, MeResponse, TokenResponse
from app.schemas.user import UserCreate, UserResponse, UserUpdate
from app.services.auth_service import AuthService
from app.services.poppies_client import PoppiesClient
from app.services.poppies_user_sync_service import PoppiesUserSyncService


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        await ensure_rbac_seeded(session)
        await session.commit()
        yield session
    await engine.dispose()


def test_rbac_ssot_constants_and_settings():
    cfg = Settings()
    assert cfg.RBAC_ENFORCEMENT_MODE == "enforce"
    assert cfg.RBAC_SHADOW_DIFF_LOG_PATH == "./data/rbac_shadow_diffs.jsonl"
    assert cfg.RBAC_MAX_STORES_PER_USER == 1

    assert len(CAPABILITIES) == 22
    assert len(ALL_CAPABILITY_KEYS) == 22
    assert IT_LOCKED_CAPABILITIES == frozenset({"users.manage", "system.admin"})
    assert CAPABILITY_MAP["orders.dispatch"].scope_mode == ScopeMode.GLOBAL_ONLY
    assert CAPABILITY_MAP["orders.quick_create"].scope_mode == ScopeMode.STORE_SCOPED
    assert CAPABILITY_MAP["catalog.manage"].is_sensitive is True
    assert CAPABILITY_MAP["promotions.manage"].is_sensitive is True
    assert CAPABILITY_MAP["reports.view_financial"].is_sensitive is True

    expanded = expand_implied_permissions(["system.admin"])
    assert {"system.admin", "system.view_health", "users.manage", "users.view"}.issubset(expanded)

    assert len(ROLE_PRESETS) == 8
    assert ROLE_PRESET_MAP["CLUSTER_MANAGER"].is_active is False
    assert ROLE_PRESET_MAP["MARKETING_OPS"].is_active is False
    assert ROLE_PRESET_MAP["SUPER_ADMIN"].is_immutable is True
    assert "orders.cancel" in ROLE_PRESET_MAP["STORE_STAFF"].permissions
    assert "orders.price_override" in ROLE_PRESET_MAP["CS_DISPATCHER"].permissions
    assert "orders.cancel" in ROLE_PRESET_MAP["CS_DISPATCHER"].permissions


def test_alembic_upgrade_downgrade_and_seed_parity_sqlite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "alembic_rbac_v2.db"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    sync_url = f"sqlite:///{db_file.as_posix()}"

    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("DATABASE_URL", async_url)
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        alembic_cfg = Config()
        alembic_cfg.set_main_option("script_location", str(repo_root / "alembic"))
        alembic_cfg.set_main_option("sqlalchemy.url", async_url)

        command.upgrade(alembic_cfg, "head")

        sync_engine = create_engine(sync_url)
        try:
            insp = sa_inspect(sync_engine)
            tables = set(insp.get_table_names())
            assert {"roles", "role_permissions", "user_stores", "rbac_audit_logs"}.issubset(tables)

            user_cols = {c["name"] for c in insp.get_columns("users")}
            assert {
                "role_id",
                "store_scope",
                "auth_source",
                "authz_version",
                "needs_scope_review",
                "assignment_note",
            }.issubset(user_cols)

            with sync_engine.connect() as conn:
                rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                assert rev == "o2a3b4c5d6e7"

                roles = conn.execute(
                    text("SELECT id, code, role_rank, is_active, is_immutable, default_route FROM roles")
                ).fetchall()
                assert len(roles) == 8
                by_code = {r[1]: r for r in roles}
                assert bool(by_code["CLUSTER_MANAGER"][3]) is False
                assert bool(by_code["MARKETING_OPS"][3]) is False
                assert bool(by_code["SUPER_ADMIN"][4]) is True
                assert by_code["FINANCE_AUDITOR"][5] == "/admin/reports"

                perms = conn.execute(text("SELECT role_id, permission_key FROM role_permissions")).fetchall()
                perms_by_role = {}
                for role_id, perm_key in perms:
                    perms_by_role.setdefault(role_id, set()).add(perm_key)
                for code, preset in ROLE_PRESET_MAP.items():
                    rid = by_code[code][0]
                    assert perms_by_role.get(rid, set()) == set(preset.permissions)
        finally:
            sync_engine.dispose()

        # Verify clean downgrade to k1f2a3b4c5d6 and re-upgrade
        command.downgrade(alembic_cfg, "k1f2a3b4c5d6")
        sync_engine = create_engine(sync_url)
        try:
            insp = sa_inspect(sync_engine)
            tables = set(insp.get_table_names())
            assert "roles" not in tables
            assert "role_permissions" not in tables
            assert "role_route_permissions" not in tables
            assert "user_route_overrides" not in tables
            assert "channel_sync_events" not in tables
            assert "user_stores" not in tables
            assert "rbac_audit_logs" not in tables
            user_cols = {c["name"] for c in insp.get_columns("users")}
            assert "role_id" not in user_cols
            assert "store_scope" not in user_cols
        finally:
            sync_engine.dispose()

        command.upgrade(alembic_cfg, "head")
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_user_refresh_tokens_noload_and_user_stores_constraints(db_session: AsyncSession):
    assert User.refresh_tokens.property.lazy == "noload"

    store1 = Store(id="st-1", code="10001", name="CN 1", is_active=True)
    store2 = Store(id="st-2", code="10004", name="CN 2", is_active=True)
    store3 = Store(id="st-3", code="10005", name="CN 3", is_active=True)
    u = User(
        id="u-noload-1",
        username="noload_user",
        email="noload@namanmarket.com",
        hashed_password=hash_password("Pass1234!"),
        full_name="No Load User",
        role=UserRole.STAFF.value,
        store_scope="SELECTED_STORES",
        is_active=True,
    )
    rt = RefreshToken(
        user_id="u-noload-1",
        token_hash=hash_token("rt-noload-1"),
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db_session.add_all([store1, store2, store3, u, rt])
    await db_session.flush()
    db_session.add(UserStore(user_id="u-noload-1", store_id="st-1", is_primary=True))
    db_session.add(UserStore(user_id="u-noload-1", store_id="st-2", is_primary=False))
    await db_session.commit()

    db_session.expunge_all()
    loaded = (await db_session.execute(select(User).where(User.id == "u-noload-1"))).scalar_one()
    # With lazy="noload", existing DB RefreshToken rows are NOT loaded onto User.refresh_tokens
    assert loaded.refresh_tokens == []

    # Partial unique index uq_user_stores_one_primary rejects second primary store (different store_id!)
    db_session.add(UserStore(user_id="u-noload-1", store_id="st-3", is_primary=True))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # ON DELETE RESTRICT on user_stores.store_id prevents deleting store with assigned users
    st_to_del = (await db_session.execute(select(Store).where(Store.id == "st-1"))).scalar_one()
    await db_session.delete(st_to_del)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


@pytest.mark.asyncio
async def test_poppies_sync_phase1_rules_rehire_quarantine_and_reconcile(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    st_10001 = Store(id="st-10001", code="10001", name="Thảo Điền", is_active=True)
    st_10006 = Store(id="st-10006", code="10006", name="NVT", is_active=True)
    db_session.add_all([st_10001, st_10006])
    await db_session.flush()

    roles = {r.code: r for r in (await db_session.execute(select(Role))).scalars().all()}

    # 1. Existing user with HEAD_OFFICE_MANAGER / multi-store should preserve role_id, store_scope, user_stores
    u_ho = User(
        id="u-ho",
        username="ho_mgr",
        email="ho@namanmarket.com.vn",
        hashed_password=hash_password("OldPass1!"),
        full_name="HO Old Name",
        role=UserRole.STORE_MANAGER.value,
        role_id=roles["HEAD_OFFICE_MANAGER"].id,
        store_id=None,
        store_scope="ALL_STORES",
        auth_source="POPPIES_SYNCED",
        is_active=True,
        portal_disabled=False,
        needs_scope_review=False,
    )
    # 2. User locked on Portal who resigns on Poppies while portal_disabled=True
    u_resign_locked = User(
        id="u-resign-locked",
        username="resign_while_locked",
        email="resign.locked@namanmarket.com.vn",
        hashed_password=hash_password("Pass1234!"),
        full_name="Resign While Locked",
        role=UserRole.STAFF.value,
        role_id=roles["STORE_STAFF"].id,
        store_id="st-10001",
        store_scope="SELECTED_STORES",
        auth_source="POPPIES_SYNCED",
        is_active=True,
        portal_disabled=True,
        token_version=1,
        authz_version=1,
    )
    # 3. Legacy portal_disabled=True account (historically had is_active=False + portal_disabled=True)
    u_legacy_locked = User(
        id="u-legacy-locked",
        username="legacy_portal_locked",
        email="legacy.locked@namanmarket.com.vn",
        hashed_password=hash_password("Pass1234!"),
        full_name="Legacy Locked",
        role=UserRole.STORE_MANAGER.value,
        role_id=roles["STORE_MANAGER"].id,
        store_id="st-10001",
        store_scope="SELECTED_STORES",
        auth_source="LOCAL",
        is_active=False,
        portal_disabled=True,
    )
    # 4. Non-SUPER_ADMIN manager offboarded previously, now rehired by Poppies -> Case B quarantine
    u_rehire_mgr = User(
        id="u-rehire-mgr",
        username="rehired_mgr",
        email="rehired.mgr@namanmarket.com.vn",
        hashed_password=hash_password("Pass1234!"),
        full_name="Rehired Manager",
        role=UserRole.STORE_MANAGER.value,
        role_id=roles["STORE_MANAGER"].id,
        store_id="st-10006",
        store_scope="SELECTED_STORES",
        auth_source="POPPIES_SYNCED",
        is_active=False,
        portal_disabled=False,
        token_version=2,
        authz_version=3,
    )
    # 5. SUPER_ADMIN offboarded previously, now rehired by Poppies -> Case A quarantine (portal_disabled=True)
    u_rehire_sa = User(
        id="u-rehire-sa",
        username="rehired_sa",
        email="rehired.sa@namanmarket.com.vn",
        hashed_password=hash_password("Pass1234!"),
        full_name="Rehired SA",
        role=UserRole.SUPER_ADMIN.value,
        role_id=roles["SUPER_ADMIN"].id,
        store_id=None,
        store_scope="ALL_STORES",
        auth_source="POPPIES_SYNCED",
        is_active=False,
        portal_disabled=False,
        is_superuser=True,
        token_version=4,
        authz_version=5,
    )
    db_session.add_all([u_ho, u_resign_locked, u_legacy_locked, u_rehire_mgr, u_rehire_sa])
    await db_session.flush()

    db_session.add_all(
        [
            UserStore(user_id="u-resign-locked", store_id="st-10001", is_primary=True),
            UserStore(user_id="u-legacy-locked", store_id="st-10001", is_primary=True),
            UserStore(user_id="u-rehire-mgr", store_id="st-10006", is_primary=True),
            RefreshToken(
                user_id="u-resign-locked",
                token_hash=hash_token("rt-resign-locked"),
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            ),
            RefreshToken(
                user_id="u-rehire-mgr",
                token_hash=hash_token("rt-rehire-mgr"),
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            ),
            RefreshToken(
                user_id="u-rehire-sa",
                token_hash=hash_token("rt-rehire-sa"),
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            ),
        ]
    )
    await db_session.commit()

    client = PoppiesClient()
    monkeypatch.setattr(client, "_get_user_sync_api_key", lambda: "k" * 64)
    svc = PoppiesUserSyncService(client=client)

    # First: one-time legacy reconciliation run (reconcile_legacy_portal_disabled=True)
    client.get_ump_users = AsyncMock(
        return_value={
            "items": [
                {
                    "username": "legacy_portal_locked",
                    "full_name": "Legacy Locked",
                    "is_active": True,
                    "has_usable_password": False,
                    "updated_at": "2026-12-21T01:00:00+00:00",
                }
            ],
            "has_more": False,
        }
    )
    rec_res = await svc.sync_users(
        db_session,
        full_sync=True,
        reconcile_legacy_portal_disabled=True,
        triggered_by="PHASE1_RECONCILE",
    )
    assert rec_res["rehire_quarantined"] == 0
    leg_db = (await db_session.execute(select(User).where(User.id == "u-legacy-locked"))).scalar_one()
    assert leg_db.is_active is True
    assert leg_db.portal_disabled is True
    assert leg_db.auth_source == "POPPIES_SYNCED"
    assert leg_db.role_id == roles["STORE_MANAGER"].id
    assert leg_db.store_scope == "SELECTED_STORES"
    leg_stores = (await db_session.execute(select(UserStore).where(UserStore.user_id == "u-legacy-locked"))).scalars().all()
    assert len(leg_stores) == 1

    # Unlocking portal_disabled=False allows login immediately since is_active=True
    auth_svc = AuthService()
    await auth_svc.update_user(db_session, leg_db.id, UserUpdate(portal_disabled=False))
    _, tok_leg = await auth_svc.authenticate_user(db_session, "legacy_portal_locked", "Pass1234!")
    assert tok_leg.access_token

    # Second: normal sync with all 6 scenarios (new hire matched, new hire unmatched, HO preserve, resign while locked, rehire Case A & Case B)
    new_pw_hash = hash_password("NewPoppiesPass1!")
    client.get_ump_users = AsyncMock(
        return_value={
            "items": [
                {
                    "username": "ho_mgr",
                    "full_name": "HO New Name",
                    "poppies_store_code": "10001",  # must NOT overwrite ALL_STORES / HEAD_OFFICE_MANAGER!
                    "is_active": True,
                    "has_usable_password": True,
                    "password_hash": new_pw_hash,
                    "updated_at": "2026-12-21T02:00:00+00:00",
                },
                {
                    "username": "new_hire_matched",
                    "full_name": "Nhân Viên CN1",
                    "poppies_store_code": "10001",
                    "is_active": True,
                    "has_usable_password": False,
                    "updated_at": "2026-12-21T02:01:00+00:00",
                },
                {
                    "username": "new_hire_unmatched",
                    "full_name": "Nhân Viên Chưa Khớp",
                    "poppies_store_code": "99999",
                    "is_active": True,
                    "has_usable_password": False,
                    "updated_at": "2026-12-21T02:02:00+00:00",
                },
                {
                    "username": "resign_while_locked",
                    "full_name": "Resign While Locked",
                    "is_active": False,
                    "has_usable_password": False,
                    "updated_at": "2026-12-21T02:03:00+00:00",
                },
                {
                    "username": "rehired_mgr",
                    "full_name": "Rehired Manager",
                    "poppies_store_code": "10001",
                    "is_active": True,
                    "has_usable_password": False,
                    "updated_at": "2026-12-21T02:04:00+00:00",
                },
                {
                    "username": "rehired_sa",
                    "full_name": "Rehired SA",
                    "is_active": True,
                    "has_usable_password": False,
                    "updated_at": "2026-12-21T02:05:00+00:00",
                },
            ],
            "has_more": False,
        }
    )

    import sys
    poppies_sync_mod = sys.modules["app.services.poppies_user_sync_service"]
    critical_calls = []
    orig_critical = poppies_sync_mod.logger.critical

    def _capture_critical(msg, *args, **kwargs):
        critical_calls.append(msg % args if args else msg)
        return orig_critical(msg, *args, **kwargs)

    monkeypatch.setattr(poppies_sync_mod.logger, "critical", _capture_critical)
    res = await svc.sync_users(db_session, full_sync=True, triggered_by="SCHEDULER")

    assert res["created"] == 2
    assert res["deactivated"] == 1
    assert res["rehire_quarantined"] == 2
    assert res["unassigned_new_users"] == 1
    assert res["unmatched_branch_codes"] == ["99999"]
    assert any("POPPIES_REHIRE_SUPER_ADMIN_QUARANTINED" in msg for msg in critical_calls)

    # Verify HO Manager preserved
    ho_db = (await db_session.execute(select(User).where(User.id == "u-ho"))).scalar_one()
    assert ho_db.role_id == roles["HEAD_OFFICE_MANAGER"].id
    assert ho_db.store_scope == "ALL_STORES"
    assert ho_db.store_id is None
    assert ho_db.full_name == "HO New Name"

    # Verify matched new hire
    nh_ok = (await db_session.execute(select(User).where(User.username == "new_hire_matched"))).scalar_one()
    assert nh_ok.role_id == roles["STORE_STAFF"].id
    assert nh_ok.store_scope == "SELECTED_STORES"
    assert nh_ok.store_id == "st-10001"
    assert nh_ok.auth_source == "POPPIES_SYNCED"
    nh_ok_stores = (await db_session.execute(select(UserStore).where(UserStore.user_id == nh_ok.id))).scalars().all()
    assert len(nh_ok_stores) == 1 and nh_ok_stores[0].is_primary is True

    # Verify unmatched new hire
    nh_un = (await db_session.execute(select(User).where(User.username == "new_hire_unmatched"))).scalar_one()
    assert nh_un.role_id == roles["STORE_STAFF"].id
    assert nh_un.store_scope == "UNASSIGNED"
    assert nh_un.store_id is None
    assert (await db_session.execute(select(UserStore).where(UserStore.user_id == nh_un.id))).scalars().all() == []

    # Verify resign while portal_disabled=True -> is_active=False & token revoked
    rl_db = (await db_session.execute(select(User).where(User.id == "u-resign-locked"))).scalar_one()
    assert rl_db.is_active is False
    assert rl_db.portal_disabled is True
    assert rl_db.token_version == 2
    assert rl_db.authz_version == 2
    rt_rl = (await db_session.execute(select(RefreshToken).where(RefreshToken.user_id == "u-resign-locked"))).scalar_one()
    assert rt_rl.revoked_at is not None

    # Verify Rehire Case B (non-SUPER_ADMIN -> STORE_STAFF + UNASSIGNED + deleted UserStores + audit)
    rm_db = (await db_session.execute(select(User).where(User.id == "u-rehire-mgr"))).scalar_one()
    assert rm_db.is_active is True
    assert rm_db.role_id == roles["STORE_STAFF"].id
    assert rm_db.role == UserRole.STAFF.value
    assert rm_db.store_scope == "UNASSIGNED"
    assert rm_db.store_id is None
    assert rm_db.needs_scope_review is True
    assert rm_db.token_version == 3
    assert rm_db.authz_version == 4
    assert (await db_session.execute(select(UserStore).where(UserStore.user_id == "u-rehire-mgr"))).scalars().all() == []
    rt_rm = (await db_session.execute(select(RefreshToken).where(RefreshToken.user_id == "u-rehire-mgr"))).scalar_one()
    assert rt_rm.revoked_at is not None

    # Verify Rehire Case A (SUPER_ADMIN -> is_active=True + portal_disabled=True + Tier-2 kill + audit)
    rsa_db = (await db_session.execute(select(User).where(User.id == "u-rehire-sa"))).scalar_one()
    assert rsa_db.is_active is True
    assert rsa_db.portal_disabled is True
    assert rsa_db.needs_scope_review is True
    assert rsa_db.token_version == 5
    assert rsa_db.authz_version == 6
    rt_rsa = (await db_session.execute(select(RefreshToken).where(RefreshToken.user_id == "u-rehire-sa"))).scalar_one()
    assert rt_rsa.revoked_at is not None
    with pytest.raises(UnauthorizedError):
        await auth_svc.authenticate_user(db_session, "rehired_sa", "Pass1234!")

    audit_rows = (await db_session.execute(select(RbacAuditLog))).scalars().all()
    actions = {a.action for a in audit_rows}
    assert {"POPPIES_REHIRE_QUARANTINED", "POPPIES_REHIRE_SUPER_ADMIN_QUARANTINED"}.issubset(actions)


@pytest.mark.asyncio
async def test_poppies_sync_http_pull_completes_before_db_write_locks(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    call_order = []
    orig_execute = db_session.execute

    async def tracked_execute(statement, *args, **kwargs):
        sql_str = str(statement)
        if "FROM users" in sql_str:
            call_order.append("db_users_query")
        return await orig_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", tracked_execute)

    client = PoppiesClient()
    monkeypatch.setattr(client, "_get_user_sync_api_key", lambda: "k" * 64)

    async def fake_fetch(**kwargs):
        call_order.append("http_pull")
        return {"items": [], "has_more": False}

    client.get_ump_users = AsyncMock(side_effect=fake_fetch)
    svc = PoppiesUserSyncService(client=client)
    await svc.sync_users(db_session, full_sync=True, triggered_by="ORDER_TEST")

    assert call_order.index("http_pull") < call_order.index("db_users_query")


@pytest.mark.asyncio
async def test_auth_service_poppies_guards_seed_parity_and_schemas(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    svc = AuthService()
    poppies_user = User(
        id="u-poppies-guard",
        username="poppies.staff",
        email="poppies.staff@namanmarket.com.vn",
        hashed_password=hash_password("OldPass123!"),
        full_name="Poppies Staff",
        phone_number="0909000111",
        role=UserRole.STAFF.value,
        store_scope="UNASSIGNED",
        auth_source="POPPIES_SYNCED",
        is_active=True,
        portal_disabled=False,
    )
    db_session.add(poppies_user)
    await db_session.commit()

    # 1. POPPIES_SYNCED: is_active mutation -> 409 POPPIES_LIFECYCLE_MANAGED
    with pytest.raises(ConflictError) as exc_409:
        await svc.update_user(db_session, poppies_user.id, UserUpdate(is_active=False))
    assert exc_409.value.status_code == 409
    assert exc_409.value.error_code == "POPPIES_LIFECYCLE_MANAGED"

    # 2. POPPIES_SYNCED: password reset -> 400 POPPIES_PASSWORD_MANAGED_EXTERNALLY
    with pytest.raises(BadRequestError) as exc_400_reset:
        await svc.update_user(db_session, poppies_user.id, UserUpdate(password="NewPass123!"))
    assert exc_400_reset.value.status_code == 400
    assert exc_400_reset.value.error_code == "POPPIES_PASSWORD_MANAGED_EXTERNALLY"

    # 3. POPPIES_SYNCED: change_password -> 400 POPPIES_PASSWORD_MANAGED_EXTERNALLY
    with pytest.raises(BadRequestError) as exc_400_cp:
        await svc.change_password(db_session, poppies_user, "OldPass123!", "NewPass123!")
    assert exc_400_cp.value.status_code == 400
    assert exc_400_cp.value.error_code == "POPPIES_PASSWORD_MANAGED_EXTERNALLY"

    # 4. POPPIES_SYNCED: profile override -> 400 POPPIES_PROFILE_MANAGED_EXTERNALLY
    with pytest.raises(BadRequestError) as exc_400_prof:
        await svc.update_user(db_session, poppies_user.id, UserUpdate(full_name="Override Name"))
    assert exc_400_prof.value.status_code == 400
    assert exc_400_prof.value.error_code == "POPPIES_PROFILE_MANAGED_EXTERNALLY"

    # 5. POPPIES_SYNCED: portal_disabled=True succeeds, revokes tokens & blocks login
    _, rt_hash, rt_exp = create_refresh_token({"sub": poppies_user.id})
    db_session.add(RefreshToken(user_id=poppies_user.id, token_hash=rt_hash, expires_at=rt_exp))
    await db_session.commit()

    locked = await svc.update_user(db_session, poppies_user.id, UserUpdate(portal_disabled=True))
    assert locked.portal_disabled is True
    assert locked.is_active is True
    rt_row = (await db_session.execute(select(RefreshToken).where(RefreshToken.token_hash == rt_hash))).scalar_one()
    assert rt_row.revoked_at is not None
    with pytest.raises(UnauthorizedError):
        await svc.authenticate_user(db_session, "poppies.staff", "OldPass123!")

    # 6. Seed parity: seed_initial_superadmin + seed_branch_staff_users dual-write
    import sys
    auth_service_mod = sys.modules["app.services.auth_service"]

    monkeypatch.setattr(auth_service_mod.settings, "INITIAL_ADMIN_PASSWORD", "AdminSeedPass123!")
    admin = await svc.seed_initial_superadmin(db_session)
    assert admin is not None
    roles = {r.code: r for r in (await db_session.execute(select(Role))).scalars().all()}
    assert admin.role_id == roles["SUPER_ADMIN"].id
    assert admin.store_scope == "ALL_STORES"
    assert admin.auth_source == "LOCAL"

    seeded = await svc.seed_branch_staff_users(db_session, default_password="BranchPass123!")
    assert len(seeded) > 0
    mgr = (await db_session.execute(select(User).where(User.username == "manager_10001"))).scalar_one()
    assert mgr.role_id == roles["STORE_MANAGER"].id
    assert mgr.store_scope == "SELECTED_STORES"
    assert mgr.auth_source == "LOCAL"
    mgr_stores = (await db_session.execute(select(UserStore).where(UserStore.user_id == mgr.id))).scalars().all()
    assert len(mgr_stores) == 1 and mgr_stores[0].is_primary is True

    # 7. Schema validation with v2 role codes and AuthContextResponse / MeResponse / TokenResponse
    mgr_resp = UserResponse.model_validate(mgr)
    assert mgr_resp.role_code == "STORE_MANAGER"
    assert mgr_resp.primary_store_code == "10001"

    ctx_resp = AuthContextResponse(
        role_code="HEAD_OFFICE_MANAGER",
        role_name_vi="Quản lý Tổng bộ (HQ)",
        role_rank=80,
        permissions=["orders.view", "users.manage"],
        store_scope="ALL_STORES",
        default_route="/admin",
        authz_version=1,
        auth_source="LOCAL",
    )
    me_resp = MeResponse(**mgr_resp.model_dump(), auth_ctx=ctx_resp)
    assert me_resp.auth_ctx is not None and me_resp.auth_ctx.role_code == "HEAD_OFFICE_MANAGER"
    tok_resp = TokenResponse(
        access_token="a",
        refresh_token="r",
        expires_in=3600,
        user=mgr_resp,
        auth_ctx=ctx_resp,
    )
    assert tok_resp.auth_ctx is not None


@pytest.mark.asyncio
async def test_auth_service_gate2_fixes_atomic_commit_validation_and_last_sa(
    db_session: AsyncSession,
):
    svc = AuthService()
    roles = {r.code: r for r in (await db_session.execute(select(Role))).scalars().all()}

    st1 = Store(id="st-g2-1", code="10001", name="CN 1", is_active=True)
    st2 = Store(id="st-g2-2", code="10004", name="CN 2", is_active=True)
    db_session.add_all([st1, st2])
    await db_session.commit()

    # 1. create_user rejects inactive Phase 3B roles (CLUSTER_MANAGER, MARKETING_OPS) with 400 INACTIVE_ROLE
    for inactive_code in ("CLUSTER_MANAGER", "MARKETING_OPS"):
        with pytest.raises(BadRequestError) as exc_inactive:
            await svc.create_user(
                db_session,
                UserCreate(
                    username=f"u_{inactive_code.lower()}",
                    email=f"{inactive_code.lower()}@namanmarket.com",
                    full_name="Inactive Role User",
                    role_code=inactive_code,
                    store_scope="SELECTED_STORES" if inactive_code == "CLUSTER_MANAGER" else "ALL_STORES",
                    store_id="st-g2-1" if inactive_code == "CLUSTER_MANAGER" else None,
                    password="StrongPass123!",
                ),
            )
        assert exc_inactive.value.status_code == 400
        assert exc_inactive.value.error_code == "INACTIVE_ROLE"

    # 2. create_user validates store_scope against role.allowed_scopes & RBAC_MAX_STORES_PER_USER
    with pytest.raises(BadRequestError):
        await svc.create_user(
            db_session,
            UserCreate(
                username="bad_scope_staff",
                email="bad.scope.staff@namanmarket.com",
                full_name="Bad Scope Staff",
                role_code="STORE_STAFF",
                store_scope="ALL_STORES",
                password="StrongPass123!",
            ),
        )

    with pytest.raises(BadRequestError):
        await svc.create_user(
            db_session,
            UserCreate(
                username="too_many_stores_staff",
                email="too.many.stores@namanmarket.com",
                full_name="Too Many Stores",
                role_code="STORE_STAFF",
                store_scope="SELECTED_STORES",
                store_ids=["st-g2-1", "st-g2-2"],
                password="StrongPass123!",
            ),
        )

    # 3. commit=False on create_user & update_user keeps transaction atomic until caller commits
    uncommitted = await svc.create_user(
        db_session,
        UserCreate(
            username="atomic_user",
            email="atomic.user@namanmarket.com",
            full_name="Atomic User",
            role_code="STORE_STAFF",
            store_scope="SELECTED_STORES",
            store_id="st-g2-1",
            password="StrongPass123!",
        ),
        commit=False,
    )
    assert uncommitted.store_id == "st-g2-1"
    await db_session.rollback()
    assert (
        await db_session.execute(select(User).where(User.username == "atomic_user"))
    ).scalar_one_or_none() is None

    # Commit a real user, then test update_user(..., commit=False) rollback & store_id clearing
    staff_u = await svc.create_user(
        db_session,
        UserCreate(
            username="clear_store_staff",
            email="clear.store@namanmarket.com",
            full_name="Clear Store Staff",
            role_code="STORE_STAFF",
            store_scope="SELECTED_STORES",
            store_id="st-g2-1",
            password="StrongPass123!",
        ),
    )
    assert staff_u.store_id == "st-g2-1"
    staff_id = staff_u.id

    await svc.update_user(
        db_session,
        staff_id,
        UserUpdate(full_name="Should Rollback"),
        commit=False,
    )
    await db_session.rollback()
    reloaded = (await db_session.execute(select(User).where(User.id == staff_id))).scalar_one()
    assert reloaded.full_name == "Clear Store Staff"

    # Setting store_scope='UNASSIGNED' without passing store_id MUST clear stale user.store_id
    unassigned_u = await svc.update_user(
        db_session,
        staff_id,
        UserUpdate(role_code="STORE_STAFF", store_scope="UNASSIGNED"),
    )
    assert unassigned_u.store_scope == "UNASSIGNED"
    assert unassigned_u.store_id is None
    assert (
        await db_session.execute(select(UserStore).where(UserStore.user_id == staff_id))
    ).scalars().all() == []

    # 4. Last-SUPER_ADMIN protection ignores stale is_superuser=True on backfilled non-admin roles
    real_sa = User(
        id="u-real-sa-g2",
        username="real_sa_g2",
        email="real.sa.g2@namanmarket.com",
        hashed_password=hash_password("StrongPass123!"),
        full_name="Real SA",
        role=UserRole.SUPER_ADMIN.value,
        role_id=roles["SUPER_ADMIN"].id,
        store_scope="ALL_STORES",
        auth_source="LOCAL",
        is_active=True,
        portal_disabled=False,
        is_superuser=True,
    )
    stale_staff = User(
        id="u-stale-staff-g2",
        username="stale_staff_g2",
        email="stale.staff.g2@namanmarket.com",
        hashed_password=hash_password("StrongPass123!"),
        full_name="Stale Superuser Staff",
        role=UserRole.STAFF.value,
        role_id=roles["STORE_STAFF"].id,
        store_scope="UNASSIGNED",
        auth_source="LOCAL",
        is_active=True,
        portal_disabled=False,
        is_superuser=True,  # stale flag on a backfilled STORE_STAFF!
    )
    db_session.add_all([real_sa, stale_staff])
    await db_session.commit()

    with pytest.raises(ConflictError):
        await svc.update_user(db_session, real_sa.id, UserUpdate(is_active=False))

    with pytest.raises(ConflictError):
        await svc.update_user(db_session, real_sa.id, UserUpdate(role_code="HEAD_OFFICE_MANAGER"))

