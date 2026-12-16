from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.core.security import hash_password, hash_token, verify_password
from app.models.store import Store
from app.models.user import RefreshToken, User, UserRole
from app.services.poppies_client import PoppiesClient
from app.services.poppies_user_sync_service import (
    UNUSABLE_PASSWORD_SENTINEL,
    PoppiesUserSyncService,
)


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


def test_poppies_user_sync_headers_strictly_isolated(monkeypatch):
    client = PoppiesClient()
    monkeypatch.setattr(client, "_get_user_sync_api_key", lambda: "a" * 64)
    headers = client._get_user_sync_headers()
    assert headers["X-UMP-User-Sync-Key"] == "a" * 64
    assert "X-POS-API-Key" not in headers
    assert client.is_user_sync_configured is True


@pytest.mark.asyncio
async def test_poppies_user_sync_rules_preserve_roles_hashes_and_security(db_session: AsyncSession, monkeypatch):
    st_10001 = Store(id="st-10001", code="10001", name="21 Thảo Điền", is_active=True)
    st_10006 = Store(id="st-10006", code="10006", name="303 NVT", is_active=True)
    old_admin_hash = hash_password("OldAdminPass123!")
    new_admin_hash = hash_password("NewPoppiesPass456!")
    new_staff_hash = hash_password("StaffPoppiesPass789!")

    u_admin = User(
        id="u-admin",
        username="maithedong",
        email="dong.mt@namanmarket.com.vn",
        hashed_password=old_admin_hash,
        full_name="Mai Thế Đông (old)",
        role=UserRole.SUPER_ADMIN.value,
        store_id=None,
        is_active=True,
        is_superuser=True,
        token_version=1,
    )
    u_resigned = User(
        id="u-resigned",
        username="nv_nghi_viec",
        email="resigned@namanmarket.com.vn",
        hashed_password=hash_password("KeepPass1!"),
        full_name="NV Nghỉ Việc",
        role=UserRole.CS.value,
        store_id="st-10006",
        is_active=True,
        token_version=0,
    )
    u_portal_locked = User(
        id="u-locked",
        username="locked_on_ump",
        email="locked@namanmarket.com.vn",
        hashed_password=hash_password("KeepPass2!"),
        full_name="Locked On Portal",
        role=UserRole.STAFF.value,
        store_id="st-10001",
        is_active=False,
        portal_disabled=True,
    )
    u_local_only = User(
        id="u-local",
        username="local_ump_only",
        email="local@namanmarket.com.vn",
        hashed_password=hash_password("LocalPass3!"),
        full_name="Local Only Account",
        role=UserRole.SUPER_ADMIN.value,
        is_active=True,
        is_superuser=True,
    )
    rt_admin = RefreshToken(
        user_id="u-admin",
        token_hash=hash_token("rt-admin-1"),
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    rt_resigned = RefreshToken(
        user_id="u-resigned",
        token_hash=hash_token("rt-resigned-1"),
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db_session.add_all([st_10001, st_10006, u_admin, u_resigned, u_portal_locked, u_local_only, rt_admin, rt_resigned])
    await db_session.commit()

    client = PoppiesClient()
    monkeypatch.setattr(client, "_get_user_sync_api_key", lambda: "k" * 64)
    poppies_payload = {
        "items": [
            # 1. Existing SUPER_ADMIN matched case-insensitively: updates hash & name, PRESERVES role & superuser
            {
                "username": "MaiTheDong",
                "employee_code": "00896",
                "full_name": "Mai Thế Đông",
                "email": "dong.mt@namanmarket.com.vn",
                "poppies_store_code": "10001",
                "is_active": True,
                "portal_disabled": False,
                "has_usable_password": True,
                "password_hash": new_admin_hash,
                "updated_at": "2026-12-16T06:00:00+00:00",
            },
            # 2. Duplicate employee_code '00896' with different username 'cht' -> created separately (never collides!)
            {
                "username": "cht",
                "employee_code": "00896",
                "full_name": "Cửa Hàng Trưởng Mới",
                "email": "dong.mt@namanmarket.com.vn",  # duplicate email -> safe fallback synthesized!
                "poppies_store_code": "10006",
                "is_active": True,
                "has_usable_password": True,
                "password_hash": new_staff_hash,
                "updated_at": "2026-12-16T06:01:00+00:00",
            },
            # 3. Existing CS user resigned in Poppies & has no password hash -> deactivated, old hash preserved, role preserved
            {
                "username": "nv_nghi_viec",
                "full_name": "NV Nghỉ Việc",
                "is_active": False,
                "status": "inactive",
                "has_usable_password": False,
                "password_hash": None,
                "updated_at": "2026-12-16T06:02:00+00:00",
            },
            # 4. User locked locally via portal_disabled=True -> stays inactive even though Poppies says active
            {
                "username": "locked_on_ump",
                "full_name": "Locked On Portal",
                "is_active": True,
                "has_usable_password": False,
                "password_hash": None,
                "updated_at": "2026-12-16T06:03:00+00:00",
            },
            # 5. Historical inactive user not in UMP -> skipped by default
            {
                "username": "old_resigned_2022",
                "full_name": "NV Cũ 2022",
                "is_active": False,
                "has_usable_password": False,
                "password_hash": None,
                "updated_at": "2026-12-16T06:04:00+00:00",
            },
            # 6. Brand-new active user without password set yet -> created with unusable sentinel
            {
                "username": "new_no_pwd",
                "full_name": "NV Mới Chưa Đặt MK",
                "email": None,
                "poppies_store_code": "10001",
                "is_active": True,
                "has_usable_password": False,
                "password_hash": None,
                "updated_at": "2026-12-16T06:05:00+00:00",
            },
        ],
        "next_updated_since": "2026-12-16T06:05:00+00:00",
        "has_more": False,
    }
    client.get_ump_users = AsyncMock(return_value=poppies_payload)
    svc = PoppiesUserSyncService(client=client)

    # First verify Dry-Run makes zero DB changes
    dry_res = await svc.sync_users(db_session, full_sync=True, dry_run=True, triggered_by="TEST")
    assert dry_res["dry_run"] is True
    assert dry_res["created"] == 2
    assert dry_res["updated"] == 2
    assert dry_res["skipped_inactive_new"] == 1
    assert dry_res["skipped_portal_disabled"] == 1
    assert (await db_session.execute(select(User).where(User.username == "cht"))).scalar_one_or_none() is None

    # Live run
    res = await svc.sync_users(db_session, full_sync=True, dry_run=False, triggered_by="TEST")
    assert res["success"] is True
    assert res["created"] == 2
    assert res["updated"] == 2
    assert res["password_synced"] == 2
    assert res["deactivated"] == 1
    assert res["skipped_inactive_new"] == 1
    assert res["skipped_portal_disabled"] == 1

    # Verify admin preserved SUPER_ADMIN & store_id=None, updated bcrypt hash, bumped token_version & revoked RT
    admin_db = (await db_session.execute(select(User).where(User.username == "maithedong"))).scalar_one()
    assert admin_db.role == UserRole.SUPER_ADMIN.value
    assert admin_db.is_superuser is True
    assert admin_db.store_id is None
    assert admin_db.full_name == "Mai Thế Đông"
    assert verify_password("NewPoppiesPass456!", admin_db.hashed_password) is True
    assert admin_db.token_version == 2
    rt_a = (await db_session.execute(select(RefreshToken).where(RefreshToken.user_id == "u-admin"))).scalar_one()
    assert rt_a.revoked_at is not None

    # Verify duplicate employee_code user 'cht' created cleanly with safe fallback email & store 10006
    cht_db = (await db_session.execute(select(User).where(User.username == "cht"))).scalar_one()
    assert cht_db.role == UserRole.STAFF.value
    assert cht_db.store_id == "st-10006"
    assert cht_db.email == "cht@poppies.namanmarket.local"
    assert verify_password("StaffPoppiesPass789!", cht_db.hashed_password) is True

    # Verify resigned user deactivated + token_version bumped + RT revoked + CS role preserved
    resigned_db = (await db_session.execute(select(User).where(User.username == "nv_nghi_viec"))).scalar_one()
    assert resigned_db.is_active is False
    assert resigned_db.role == UserRole.CS.value
    assert resigned_db.token_version == 1
    rt_r = (await db_session.execute(select(RefreshToken).where(RefreshToken.user_id == "u-resigned"))).scalar_one()
    assert rt_r.revoked_at is not None

    # Verify portal_disabled user stays inactive
    locked_db = (await db_session.execute(select(User).where(User.username == "locked_on_ump"))).scalar_one()
    assert locked_db.is_active is False

    # Verify local-only account untouched
    local_db = (await db_session.execute(select(User).where(User.username == "local_ump_only"))).scalar_one()
    assert local_db.is_active is True

    # Verify brand-new user with no password cannot authenticate
    nopwd_db = (await db_session.execute(select(User).where(User.username == "new_no_pwd"))).scalar_one()
    assert nopwd_db.hashed_password == UNUSABLE_PASSWORD_SENTINEL
    assert verify_password("", nopwd_db.hashed_password) is False
    assert verify_password("!UNUSABLE_NO_PASSWORD_SET", nopwd_db.hashed_password) is False

    # Verify incremental run sends updated_since = watermark - 60s overlap
    client.get_ump_users.reset_mock()
    client.get_ump_users = AsyncMock(return_value={"items": [], "next_updated_since": "2026-12-16T06:05:00+00:00", "has_more": False})
    inc_res = await svc.sync_users(db_session, full_sync=False, dry_run=False, triggered_by="SCHEDULER")
    assert inc_res["mode"] == "incremental"
    assert client.get_ump_users.await_args.kwargs["updated_since"] == "2026-12-16T06:04:00+00:00"
